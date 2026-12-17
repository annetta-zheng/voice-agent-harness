"""The engine over HTTP. A voice platform (or the adapter in front of one) needs four calls, and
the process answers a fifth for whoever watches it:

    POST /v1/calls                         a call started          -> call_id, stage, next_actions
    POST /v1/calls/{id}/tools/{tool}       the model called a tool -> the envelope
    POST /v1/calls/{id}/end                the call ended          -> the outcome, from rows
    GET  /v1/agent                         tool list, prompts and filler lines to configure the agent with
    GET  /healthz                          the process and its database are up (no key needed)

A tool call always answers HTTP 200 with an envelope, also when the answer is a refusal or a
failure: the model must be told what happened in words it can say. Other status codes are for the
adapter, never for the conversation: 401 (no key), 404 (ending a call that does not exist),
409 (a call id that is in use), 422 (a body or an id that is not what this file declares).

Every reply is one of the models below, so a field the engine grows later does not reach a
platform by accident. The API schema is at /openapi.json for holders of the key; there is no
open docs page.

    uvicorn harness.app:app"""

from __future__ import annotations

import hmac
import json
import logging
import uuid
from contextlib import asynccontextmanager
from typing import Annotated, Any, Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Path
from pydantic import BaseModel, Field, field_validator

from .envelope import envelope
from .runtime import build_engine

log = logging.getLogger("harness")
state: dict = {}

MAX_ARGS_BYTES = 16_000          # a tool's arguments are a few spoken values, not a document
MAX_ARGS_KEYS = 50
MAX_TRANSCRIPT_CHARS = 200_000   # a long call is tens of thousands of characters
SORRY = "Something went wrong on my side. Give me a moment and I'll try that again."


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["engine"] = build_engine()
    yield
    state.pop("engine").db.close()


app = FastAPI(title="voice-agent-harness", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def engine(authorization: str | None = Header(default=None)):
    eng = state["engine"]
    key = eng.cfg.api_key
    if key and not hmac.compare_digest(authorization or "", f"Bearer {key}"):
        raise HTTPException(401, "missing or wrong bearer token")
    return eng


# -- what comes in ------------------------------------------------------------------------------------

class StartCall(BaseModel):
    source: Literal["live", "test"] = "test"     # only a call the platform marks live can ever book for real
    call_id: str | None = Field(None, max_length=36)

    @field_validator("call_id")
    @classmethod
    def a_uuid(cls, value):
        if value is None:
            return value
        try:
            if str(uuid.UUID(value)) != value.lower():          # the canonical 36-character form, nothing looser
                raise ValueError
        except ValueError:
            raise ValueError("call_id must be a UUID, like 3f2b8c1e-5d4a-4b6f-9a7e-1c2d3e4f5a6b") from None
        return value.lower()


class ToolCall(BaseModel):
    args: dict = {}
    invocation_id: str | None = Field(None, max_length=200)   # the platform's id for this tool call, if it has one
    turn: int | None = Field(None, ge=0, le=1_000_000)
    caller_text: str | None = Field(None, max_length=2000)    # the caller's last words, as transcribed
    confidence: float | None = Field(None, ge=0, le=1)        # the transcriber's confidence in them

    @field_validator("args")
    @classmethod
    def small(cls, value):
        if len(value) > MAX_ARGS_KEYS:
            raise ValueError(f"args has more than {MAX_ARGS_KEYS} keys")
        if len(json.dumps(value, default=str)) > MAX_ARGS_BYTES:
            raise ValueError(f"args is larger than {MAX_ARGS_BYTES} bytes")
        return value


class EndCall(BaseModel):
    transcript: str | None = Field(None, max_length=MAX_TRANSCRIPT_CHARS)
    reason: str | None = Field(None, max_length=200)


# -- what goes out ------------------------------------------------------------------------------------

class Health(BaseModel):
    ok: bool
    rules_version: str


class AgentTool(BaseModel):
    name: str
    description: str
    input: dict[str, Any]
    filler: str | None = None
    stages: list[str]


class AgentStage(BaseModel):
    instructions: str | None = None
    tools: list[str]


class AgentConfig(BaseModel):
    agent: str
    domain: str
    rules_version: str
    instructions: str | None = None
    stages: dict[str, AgentStage]
    tools: list[AgentTool]
    envelope: list[str]


class Started(BaseModel):
    call_id: str
    mode: Literal["live", "dry_run"]
    stage: str
    next_actions: list[str]


class Envelope(BaseModel):
    """The one shape every tool call answers with. `data` is the tool's own, already stripped of
    hidden fields by the engine; everything else is fixed."""
    status: str
    reason: str | None = None
    say: str | None = None
    ask: str | None = None
    data: dict[str, Any] = {}
    next_actions: list[str] = []
    stage: str | None = None
    quote_version: int | None = None


class Ended(BaseModel):
    status: Literal["closed", "deferred"]
    outcome: str | None = None
    had_system_failure: bool | None = None
    why: str | None = None


# -- the endpoints ------------------------------------------------------------------------------------

@app.get("/openapi.json", include_in_schema=False)
def openapi(eng=Depends(engine)):
    return app.openapi()


@app.get("/healthz", response_model=Health)
def healthz():
    with state["engine"].db.tx() as conn:
        conn.execute("select 1")
    return {"ok": True, "rules_version": state["engine"].rules.version}


@app.get("/v1/agent", response_model=AgentConfig)
def agent(eng=Depends(engine)):
    return eng.agent_config()


@app.post("/v1/calls", response_model=Started)
def start_call(body: StartCall | None = None, eng=Depends(engine)):
    body = body or StartCall()
    started = eng.start_call(body.source, body.call_id)
    if "call_id" not in started:
        raise HTTPException(409, started["reason"])
    return started


@app.post("/v1/calls/{call_id}/tools/{tool}", response_model=Envelope)
def call_tool(call_id: Annotated[str, Path(max_length=100)], tool: Annotated[str, Path(max_length=100)],
              body: ToolCall | None = None, eng=Depends(engine)):
    body = body or ToolCall()
    try:
        return eng.call_tool(call_id, tool, body.args, body.invocation_id, body.turn, body.caller_text, body.confidence)
    except Exception as exc:
        # Whatever went wrong, the caller hears a sentence and the call's journal says that something broke.
        # A half-done invocation is finished by the sweeper.
        log.exception("tool call failed: %s %s", call_id, tool)
        try:
            return eng.failed(call_id, tool, exc)
        except Exception:
            log.exception("and the failure could not be journaled: %s %s", call_id, tool)
            return envelope("failed", "engine_error", say=SORRY)


@app.post("/v1/calls/{call_id}/end", response_model=Ended, response_model_exclude_none=True)
def end_call(call_id: Annotated[str, Path(max_length=100)], body: EndCall | None = None, eng=Depends(engine)):
    body = body or EndCall()
    ended = eng.end_call(call_id, body.transcript, body.reason)
    if ended["status"] == "not_found":
        raise HTTPException(404, "call_not_found")
    return ended
