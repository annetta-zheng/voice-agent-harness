"""The engine over HTTP. A voice platform (or the adapter in front of one) needs four calls:

    POST /v1/calls                         a call started          -> call_id, stage, next_actions
    POST /v1/calls/{id}/tools/{tool}       the model called a tool -> the envelope
    POST /v1/calls/{id}/end                the call ended          -> the outcome, from rows
    GET  /v1/agent                         tool list, prompts and filler lines to configure the agent with

A tool call always answers HTTP 200 with an envelope, also when the answer is a refusal or a
failure: the model must be told what happened in words it can say. Other status codes are for the
adapter (401, 422), never for the conversation.

    uvicorn harness.app:app"""

from __future__ import annotations

import hmac
import logging
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from .envelope import envelope
from .runtime import build_engine

log = logging.getLogger("harness")
state: dict = {}


@asynccontextmanager
async def lifespan(app: FastAPI):
    state["engine"] = build_engine()
    yield
    state.pop("engine").db.close()


app = FastAPI(title="voice-agent-harness", lifespan=lifespan)


def engine(authorization: str | None = Header(default=None)):
    eng = state["engine"]
    key = eng.cfg.api_key
    if key and not hmac.compare_digest(authorization or "", f"Bearer {key}"):
        raise HTTPException(401, "missing or wrong bearer token")
    return eng


class StartCall(BaseModel):
    source: str = Field("test", pattern="^(live|test)$")     # only a call the platform marks live can ever book for real
    call_id: str | None = Field(None, pattern="^[0-9a-fA-F-]{36}$")


class ToolCall(BaseModel):
    args: dict = {}
    invocation_id: str | None = Field(None, max_length=200)   # the platform's id for this tool call, if it has one
    turn: int | None = Field(None, ge=0)
    caller_text: str | None = Field(None, max_length=2000)    # the caller's last words, as transcribed
    confidence: float | None = Field(None, ge=0, le=1)        # the transcriber's confidence in them


class EndCall(BaseModel):
    transcript: str | None = None
    reason: str | None = Field(None, max_length=200)


@app.get("/healthz")
def healthz():
    with state["engine"].db.tx() as conn:
        conn.execute("select 1")
    return {"ok": True, "rules_version": state["engine"].rules.version}


@app.get("/v1/agent")
def agent(eng=Depends(engine)):
    return eng.agent_config()


@app.post("/v1/calls")
def start_call(body: StartCall | None = None, eng=Depends(engine)):
    body = body or StartCall()
    started = eng.start_call(body.source, body.call_id)
    if "call_id" not in started:
        raise HTTPException(409, started["reason"])
    return started


@app.post("/v1/calls/{call_id}/tools/{tool}")
def call_tool(call_id: str, tool: str, body: ToolCall | None = None, eng=Depends(engine)):
    body = body or ToolCall()
    try:
        return eng.call_tool(call_id, tool, body.args, body.invocation_id, body.turn, body.caller_text, body.confidence)
    except Exception:
        # Whatever went wrong, the caller hears a sentence, and the half-done invocation is finished by the sweeper.
        log.exception("tool call failed: %s %s", call_id, tool)
        return envelope("failed", "engine_error", say="Something went wrong on my side. Give me a moment and I'll try that again.")


@app.post("/v1/calls/{call_id}/end")
def end_call(call_id: str, body: EndCall | None = None, eng=Depends(engine)):
    body = body or EndCall()
    return eng.end_call(call_id, body.transcript, body.reason)
