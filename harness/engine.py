"""The tool gateway. The model proposes a tool call; this decides.

One tool call takes this path, and no step is skipped for any tool:

    1. snapshot    one short read: the call, its subject, the settings, the ledger
    2. checks      stage, input schema, policies, heard input. Pure, on the snapshot
    3. outside     at most one call to the outside world, with no transaction open
    4. write       one transaction: compare-and-set on the call, ledger row, state change,
                   journal events, stored envelope

State moves only in step 4. A refusal is journaled like anything else. The irreversible commit
has its own path (commit.py), split around the one call that cannot be taken back."""

from __future__ import annotations

import hashlib
import json
import time
from dataclasses import dataclass, field
from datetime import datetime
from string import Formatter
from zoneinfo import ZoneInfo

import jsonschema

from . import closeout, commit, expr, handoff, heard, identity, items, rounds, state
from .config import Config
from .db import Database, Jsonb, psycopg
from .envelope import RESULT, envelope, strip
from .flights import Flights
from .handler import Handler
from .journal import Journal, is_uuid, plain
from .ports import Mailbox, Record, RecordError
from .rules import RESERVED_ARGS, Rules, seconds

BUILTINS = {
    "identity.verify": identity.Verify, "identity.send_code": identity.SendCode,
    "identity.check_code": identity.CheckCode, "rounds.evaluate": rounds.Evaluate,
    "handoff.enqueue": handoff.Enqueue, "handoff.callback": handoff.Callback, "state.get": state.Get,
}
OPERATION_BUDGET = 8.0        # seconds for one outside read, retries included; then offer a person
CAS_RETRIES = 5

# What the agent says when the engine refuses. A rules file may not need any of these.
SAY = {
    "not_verified": "Before I can go into that I need to verify you. It only takes a moment.",
    "not_eligible": "I'm not able to do that on this line. I can have someone call you back.",
    "rate_limited": "I can't do that again right now. I can have someone call you back.",
    "record_unavailable": "I'm having trouble reaching our system. I can try again, or have someone call you back.",
    "too_many_reasks": "I'm having trouble hearing that clearly, so let me get a person to help you.",
    "busy": "One moment.",
    "engine_error": "Something went wrong on my side. Give me a moment and I'll try that again.",
}


class Conflict(Exception):
    """Another tool call of the same conversation wrote first. Take a new snapshot and try again."""


@dataclass
class Request:
    call_id: str
    tool: str
    args: dict
    invocation_id: str | None = None
    turn: int | None = None
    caller_text: str | None = None
    confidence: float | None = None
    started: float = field(default_factory=time.monotonic)
    memo: dict = field(default_factory=dict)        # results of outside calls, kept across CAS retries
    outside_ms: float = 0.0


class Ctx:
    """Everything one attempt at one tool call knows."""

    def __init__(self, engine: "Engine", req: Request, call: dict, subject: dict | None, settings: dict, key: str):
        self.engine, self.req, self.call, self.subject, self.settings, self.key = engine, req, call, subject, settings, key
        self.rules: Rules = engine.rules
        self.tool: str = req.tool
        self.tool_def: dict = engine.rules.tools.get(req.tool, {})
        self.values: dict = {}               # arguments, with heard ones replaced by their one reading
        self.heard_ids: dict = {}            # arg -> heard_values.heard_id, known once written
        self.heard_ops: list = []            # writes to heard_values, applied first in the write step
        self.extra_events: list = []         # journal events decided before the write step
        self.words: str | None = None        # the caller's own words on this turn
        self.business_key: str | None = None
        self.item_row: dict | None = None
        self._cache: dict = {}

    @property
    def call_id(self) -> str:
        return str(self.call["call_id"])

    def item(self, conn) -> dict | None:
        """The item this call names, from the engine's own copy."""
        if "item" not in self._cache:
            ref = self.req.args.get(self.rules.doc["items"]["arg"])
            self._cache["item"] = items.by_ref(conn, self, ref) if ref else None
        return self._cache["item"]

    def negotiation(self, conn) -> dict | None:
        if "negotiation" not in self._cache:
            item = self.item(conn)
            self._cache["negotiation"] = rounds.find(conn, self, item) if item and self.subject else None
        return self._cache["negotiation"]

    def expr_ctx(self, result: dict | None = None) -> dict:
        call = {k: (str(v) if k.endswith("_id") and v is not None else v) for k, v in self.call.items()}
        subject = None
        if self.subject:
            subject = {**(self.subject.get("attrs") or {}), "status": self.subject["status"], "kind": self.subject["kind"],
                       "has_contact": self.subject["contact_email"] is not None}
        return {"call": call, "subject": subject, "args": self.req.args, "result": result, "settings": self.settings,
                "env": self.engine.env, "tool": self.tool}


def _no_nul(value):
    if isinstance(value, str):
        return value.replace("\x00", "")
    if isinstance(value, dict):
        return {_no_nul(k): _no_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_no_nul(v) for v in value]
    return value


class Engine:
    def __init__(self, cfg: Config, rules: Rules, record: Record, mailbox: Mailbox, db: Database | None = None):
        self.cfg, self.rules, self.record, self.mailbox = cfg, rules, record, mailbox
        self.db = db or Database(cfg.dsn, cfg.tenant_id)
        self.tenant_id = str(cfg.tenant_id)
        self.env = {**cfg.env, "BOOKING_MODE": cfg.booking_mode}
        self.flights = Flights()
        self.early: dict = {}                # (call_id, field) -> (flight key of an early read, when it started)
        with self.db.tx() as conn:
            tenant = conn.execute("select tz from tenants where tenant_id = %s", (self.tenant_id,)).fetchone()
            ruleset = conn.execute("select sha256 from rulesets where tenant_id = %s and rules_version = %s",
                                   (self.tenant_id, rules.version)).fetchone()
        if tenant is None:
            raise SystemExit(f"tenant {self.tenant_id} does not exist (or this role cannot see it)")
        if ruleset is None or bytes(ruleset["sha256"]) != rules.sha256:
            raise SystemExit(f"rules version {rules.version} is not registered for this tenant: "
                             f"run `python -m harness.admin register {rules.path}`")
        self.tz = tenant["tz"]

    # -- calls ----------------------------------------------------------------------------------
    def start_call(self, source: str = "test", call_id: str | None = None) -> dict:
        """A call is pinned to the rules it starts with, and its mode is decided once, here.
        A platform that reports the same start twice gets the call it already has."""
        guard = self.rules.policy("commit_guard")
        live = bool(guard) and source == "live" and expr.truthy(guard["dry_run_unless"], {"env": self.env, "call": {"source": source}})
        with self.db.tx() as conn:
            row = conn.execute(
                """insert into calls (tenant_id, call_id, source, mode, rules_version, stage)
                   values (%s, coalesce(%s, gen_random_uuid()), %s, %s, %s, %s)
                   on conflict do nothing returning call_id, mode, stage""",
                (self.tenant_id, call_id, source, "live" if live else "dry_run", self.rules.version, self.rules.first_stage)).fetchone()
            if row is None:
                row = conn.execute("select call_id, mode, stage from calls where tenant_id = %s and call_id = %s",
                                   (self.tenant_id, call_id)).fetchone()
                if row is None:               # the id exists, and not here: say nothing about whose it is
                    return {"status": "rejected", "reason": "call_id_in_use"}
            else:
                j = Journal(self, conn, str(row["call_id"]))
                j.add("call_started", payload={"source": source, "mode": row["mode"], "rules_version": self.rules.version})
                j.flush()
        return {"call_id": str(row["call_id"]), "mode": row["mode"], "stage": row["stage"],
                "next_actions": self.rules.next_actions(row["stage"])}

    def end_call(self, call_id: str, transcript: str | None = None, reason: str | None = None) -> dict:
        with self.db.tx() as conn:
            closed = closeout.close_call(self, conn, call_id, _no_nul(reason) or "ended", _no_nul(transcript))
        if closed["status"] == "closed":
            self._early_forget(lambda call, started: call == str(call_id))       # read-backs nobody will answer now
        return closed

    def failed(self, call_id: str, tool: str, exc: BaseException) -> dict:
        """An exception escaped a tool call. The caller still hears a sentence, and the call's journal
        says that something broke, so the close-out reports a system failure instead of a quiet call.
        Only the kind of error is journaled: its message can carry values and stays in the process log."""
        if is_uuid(call_id):
            with self.db.tx() as conn:
                known = conn.execute("select 1 from calls where tenant_id = %s and call_id = %s for update",
                                     (self.tenant_id, str(call_id))).fetchone()
                if known:
                    j = Journal(self, conn, str(call_id))
                    j.add("engine_error", tool=tool if tool in self.rules.tools else None, result="error",
                          reason=type(exc).__name__[:60], payload={"tool": str(tool)[:100]})
                    j.flush()
        return envelope("failed", "engine_error", say=SAY["engine_error"])

    # -- the gateway ------------------------------------------------------------------------------
    def call_tool(self, call_id: str, tool: str, args: dict | None = None, invocation_id: str | None = None,
                  turn: int | None = None, caller_text: str | None = None, confidence: float | None = None) -> dict:
        # PostgreSQL stores no NUL in text. A transcriber never means one, so it is dropped at the door.
        req = Request(str(call_id), _no_nul(tool), _no_nul(dict(args or {})), _no_nul(invocation_id), turn,
                      _no_nul(caller_text), confidence)
        for _ in range(CAS_RETRIES):
            try:
                return self._attempt(req)
            except Conflict:
                continue
        return envelope("failed", "busy", say=SAY["busy"])

    def _attempt(self, req: Request) -> dict:
        with self.db.tx() as conn:
            call = conn.execute("select * from calls where tenant_id = %s and call_id = %s", (self.tenant_id, req.call_id)).fetchone() \
                if is_uuid(req.call_id) else None
            if call is None:
                return envelope("rejected", "call_not_found")
            settings = {r["key"]: r["value"] for r in conn.execute("select key, value from settings where tenant_id = %s", (self.tenant_id,))}
            key = self._key(conn, req, settings)
            stored = self._ledger(conn, req.call_id, key)
            if stored and req.invocation_id and (stored["tool"] != req.tool or bytes(stored["request_hash"]) != req.memo["hash"]):
                # The platform's id names one request. The same id on another tool or other arguments is a
                # different request, and must not be answered with the first one's stored reply.
                j = Journal(self, conn, req.call_id)
                j.add("invocation_id_reused", tool=req.tool if req.tool in self.rules.tools else None, result="refused",
                      reason="invocation_id_reused", payload={"invocation_id": req.invocation_id[:200], "first_used_for": stored["tool"]})
                j.flush()
                return envelope("rejected", "invocation_id_reused", stage=call["stage"],
                                next_actions=self.rules.next_actions(call["stage"]))
            while stored and stored["status"] == "done" and stored["response"]["status"] == "pending" and not req.invocation_id:
                key += "+"                    # a derived key must not pin a caller to `pending` for ever
                stored = self._ledger(conn, req.call_id, key)
            if stored and not (stored["status"] == "in_progress" and req.memo.get("claimed") == key):
                return stored["response"] if stored["status"] == "done" else envelope("pending", "in_progress", stage=call["stage"])
            subject = conn.execute("select * from subjects where tenant_id = %s and subject_id = %s",
                                   (self.tenant_id, call["subject_id"])).fetchone() if call["subject_id"] else None
            ctx = Ctx(self, req, call, subject, settings, key)
            ctx.words = req.caller_text or req.args.get("caller_confirmation")
            handler = self._handler(ctx)
            early = self._checks(conn, ctx, handler)
            if early is None and handler is not None:
                early = handler.check(conn, ctx)
        if early is not None:
            return self._write(ctx, lambda j, conn: handler.refused(conn, j, ctx, early) if handler is not None else early)
        if ctx.tool == self.rules.commit_tool:
            return commit.run(self, ctx)
        if handler.claims_first and req.memo.get("claimed") != ctx.key:
            # Once per request, not once per attempt: after a lost compare-and-set this request comes back
            # here holding the row it took, and must not mistake it for another delivery's.
            claimed = self._claim(ctx)
            if claimed is not None:
                return claimed
        out = None
        if handler.has_outside:
            if "out" not in req.memo:
                t0 = time.monotonic()
                try:
                    req.memo["out"] = ("ok", handler.outside(ctx))
                except RecordError as exc:
                    req.memo["out"] = ("error", str(exc))
                req.outside_ms += (time.monotonic() - t0) * 1000
            kind, out = req.memo["out"]
            if kind == "error":
                failed = envelope("failed", "record_unavailable", say=SAY["record_unavailable"])
                return self._write(ctx, lambda j, conn: failed, error_detail=out)
        return self._write(ctx, lambda j, conn: handler.apply(conn, j, ctx, out))

    # -- step 1 helpers ---------------------------------------------------------------------------
    def _key(self, conn, req: Request, settings: dict) -> str:
        """The platform's call id when it gives one. Otherwise a derived key: the turn plus a hash of
        the arguments, or with no turn either, the hash inside a short window."""
        body = json.dumps({"tool": req.tool, "args": req.args, "words": req.caller_text}, sort_keys=True, default=str)
        req.memo.setdefault("hash", hashlib.sha256(body.encode()).digest())
        digest = req.memo["hash"].hex()[:16]
        if req.invocation_id:
            return f"id:{req.invocation_id}"
        if req.turn is not None:
            return f"t{req.turn}:{req.tool}:{digest}"
        # No id and no turn: the hash inside a short window. The lookup runs again on every attempt, because
        # a copy of this request may have written its row since the last one. `_one_copy` settles the rest.
        if not req.memo.get("claimed"):
            recent = self._recent(conn, req.call_id, f"{req.tool}:{digest}", settings)
            if recent is not None:
                req.memo["key"] = recent
        return req.memo.setdefault("key", f"w{int(time.time() * 1000)}:{req.tool}:{digest}")

    def _recent(self, conn, call_id: str, what: str, settings: dict, but: str | None = None) -> str | None:
        """The window key a copy of this request (same tool, same arguments) wrote a moment ago, if any."""
        row = conn.execute(
            """select invocation_key from tool_invocations
                where tenant_id = %s and call_id = %s and invocation_key like %s
                  and created_at > now() - make_interval(secs => %s)
                  and (%s::text is null or rtrim(invocation_key, '+') <> %s)
                order by created_at desc limit 1""",
            (self.tenant_id, call_id, f"w%:{what}%", float(settings.get("duplicate_window_seconds", 5)), but, but)).fetchone()
        return row["invocation_key"].rstrip("+") if row else None

    def _one_copy(self, conn, ctx: Ctx) -> None:
        """Two copies of one request with no id and no turn can both look for each other's row before
        either has written one, and so derive two keys. The write is where that is settled: one copy at
        a time per call, tool and arguments, and the copy that now finds the other's row steps back.
        Its next attempt takes that row's key and returns that row's reply."""
        if ctx.req.invocation_id or ctx.req.turn is not None:
            return
        base = ctx.key.rstrip("+")
        what = base.split(":", 1)[1]
        conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{self.tenant_id}:{ctx.call_id}:{what}",))
        if self._recent(conn, ctx.call_id, what, ctx.settings, but=base) is not None:
            raise Conflict()

    def _ledger(self, conn, call_id: str, key: str) -> dict | None:
        return conn.execute("select status, response, tool, request_hash from tool_invocations where tenant_id = %s and call_id = %s and invocation_key = %s",
                            (self.tenant_id, call_id, key)).fetchone()

    def _handler(self, ctx: Ctx):
        if not ctx.tool_def:
            return None
        target = ctx.tool_def["handler"]
        if "builtin" in target:
            return BUILTINS[target["builtin"]]()
        if ctx.tool == self.rules.commit_tool:
            return commit.Precheck()
        return items.Search() if ctx.tool_def.get("returns") == "items" else items.PlainRead()

    # -- step 2: checks -----------------------------------------------------------------------------
    def _checks(self, conn, ctx: Ctx, handler) -> dict | None:
        call, rules, tool = ctx.call, self.rules, ctx.tool
        if not ctx.tool_def:
            return envelope("rejected", "unknown_tool")
        if call["ended_at"] is not None:
            return envelope("rejected", "call_ended")
        if tool not in rules.stages[call["stage"]]["tools"]:
            return envelope("rejected", "not_available_in_stage",
                            say=SAY["not_verified"] if not call["verified"] else None)
        args = {k: v for k, v in ctx.req.args.items() if k not in RESERVED_ARGS}
        # A tool's input is closed unless the rules say otherwise: an argument nobody declared is refused, not ignored.
        schema = {"additionalProperties": False, **ctx.tool_def.get("input", {"type": "object"})}
        errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(args),
                        key=lambda e: list(e.absolute_path))
        if errors:
            return envelope("rejected", "bad_input", data={"problems": [e.message for e in errors[:3]]})
        ectx = ctx.expr_ctx()
        for p in rules.policies.get("require", []):
            if tool in p["tools"] and not expr.truthy(p["when"], ectx):
                return envelope("rejected", p["reason"], say=SAY.get(p["reason"]))
        for p in rules.policies.get("deny_when", []):
            if tool in p["tools"] and expr.truthy(p["when"], ectx):
                return envelope("rejected", p["reason"], say=SAY.get(p["reason"]))
        for p in rules.policies.get("rate_limit", []):
            if p["tool"] == tool and (p["scope"] == "call" or call["subject_id"]):
                used = conn.execute(
                    f"""select count(*) as n from events e join calls c using (tenant_id, call_id)
                         where e.tenant_id = %s and e.type = 'tool_call' and e.tool = %s and e.payload->>'status' = 'ok'
                           and e.at > now() - make_interval(secs => %s)
                           and {'e.call_id = %s' if p['scope'] == 'call' else 'c.subject_id = %s'}""",
                    (self.tenant_id, tool, seconds(p["per"]), call["call_id"] if p["scope"] == "call" else call["subject_id"])).fetchone()["n"]
                if used >= rules.number(p["max"], ctx.settings):
                    return envelope("rejected", "rate_limited", say=SAY["rate_limited"])
        ctx.values = dict(args)
        if handler is not None:
            refused = handler.precheck(conn, ctx)
            if refused is not None:
                return refused
        return self._heard(conn, ctx)

    def _heard(self, conn, ctx: Ctx) -> dict | None:
        """Turn the caller's words into values. One reading, or a question. For the fields that
        matter: read it back first, and proceed only on the caller's yes."""
        cfg = self.rules.doc["heard"]
        for arg, rule in self.rules.heard_fields.get(ctx.tool, []):
            raw = ctx.req.args.get(arg)
            if raw is None:
                continue
            fieldname = f"{ctx.tool}.{arg}"
            kind, store = rule["kind"], rule.get("store", True)
            low = ctx.req.confidence is not None and ctx.req.confidence < cfg.get("low_confidence_below", 0)
            readings = [] if low else heard.read(kind, raw, rule, self._reader_ctx(conn, ctx, rule))
            if len(readings) != 1:
                asked = conn.execute("select count(*) as n from events where tenant_id = %s and call_id = %s and type = 'heard' "
                                     "and payload->>'field' = %s and payload->>'status' = 'ambiguous'",
                                     (self.tenant_id, ctx.call_id, fieldname)).fetchone()["n"]
                reason = "low_confidence" if low else ("ambiguous" if readings else "no_reading")
                if store and str(raw).strip():
                    ctx.heard_ops.append(("insert", arg, {"kind": kind, "field": fieldname, "raw_text": raw, "readings": readings,
                                                          "value": None, "status": "ambiguous", "read_back_text": None,
                                                          "confidence": ctx.req.confidence}))
                ctx.extra_events.append(("heard", {"field": fieldname, "kind": kind, "status": "ambiguous", "why": reason,
                                                   "readings": len(readings)}))
                if asked >= cfg.get("max_reasks", 2):
                    ctx._cache["handoff"] = f"Could not get a clear {kind} for {fieldname} after {asked + 1} tries."
                    return envelope("handoff", "too_many_reasks", say=SAY["too_many_reasks"])
                shown = readings if store else []            # a value that is never stored is never echoed either
                ask = "Sorry, I didn't catch that. Could you say it again?" if low else heard.question(kind, shown, rule)
                return envelope("needs_clarification", reason, ask=ask,
                                data={"field": arg, "readings": [r["label"] for r in shown]})
            value = readings[0]["value"]
            base = {"kind": kind, "field": fieldname, "raw_text": raw, "readings": readings, "value": value,
                    "confidence": ctx.req.confidence}
            if rule["require"] == "resolved":
                ctx.values[arg] = value
                if store:
                    ctx.heard_ops.append(("insert", arg, {**base, "status": "resolved", "read_back_text": None}))
                ctx.extra_events.append(("heard", {"field": fieldname, "kind": kind, "status": "resolved",
                                                   **({"unit": readings[0]["unit"]} if "unit" in readings[0] else {})}))
                continue
            said = heard.read_back(kind, value, rule, {"tz": self.tz})
            verdict = self.confirm(conn, ctx, fieldname, value, said, f"I have {said}. Is that right?", base, arg)
            if verdict is not None:
                if verdict["status"] == "needs_confirmation" and ctx.tool_def.get("early_fetch") and ctx.tool_def["effect"] == "read":
                    self._early_read(ctx, arg, value)
                return verdict
            ctx.values[arg] = value
        return None

    def confirm(self, conn, ctx: Ctx, fieldname: str, value: str, said: str, prompt: str, base: dict, arg: str,
                expires: float | None = None, revocable: bool = False) -> dict | None:
        """The read-back protocol, for a heard field and for the terms of a commit alike.
        Returns None when the value is confirmed, else the envelope to send.

        `revocable` is for a step that cannot be undone: a yes already on record is checked against
        the words that came with this call, and a no takes it back. The confirmed row stays as
        evidence of what was said (a hold may rest on it). The withdrawal is a new, rejected value
        after it, and a value with a later rejection is no longer a yes."""
        last = conn.execute(
            """select h.heard_id, h.value, h.status, extract(epoch from now() - h.read_back_at) as age
                 from heard_values h
                where h.tenant_id = %s and h.call_id = %s and h.field = %s and h.status in ('read_back', 'confirmed')
                  and not exists (select 1 from heard_values w
                                   where w.tenant_id = h.tenant_id and w.call_id = h.call_id and w.field = h.field
                                     and w.value = h.value and w.status = 'rejected' and w.heard_id > h.heard_id)
                order by h.heard_id desc limit 1""", (self.tenant_id, ctx.call_id, fieldname)).fetchone()
        again = envelope("needs_confirmation", "read_back", say=prompt, data={"field": arg})
        low = ctx.req.confidence is not None and ctx.req.confidence < self.rules.doc["heard"].get("low_confidence_below", 0)
        fresh = last is not None and last["value"] == value and (expires is None or float(last["age"]) <= expires)
        if fresh and last["status"] == "confirmed":
            if revocable and heard.affirm(ctx.words) is False:        # the newest words win over an older yes
                ctx.heard_ops.append(("insert", arg, {**base, "raw_text": ctx.words, "status": "rejected", "read_back_text": None}))
                ctx.extra_events.append(("heard", {"field": fieldname, "kind": base["kind"], "status": "rejected", "why": "withdrawn"}))
                return envelope("needs_clarification", "not_confirmed", ask="Sorry about that. What should it be?", data={"field": arg})
            ctx.heard_ids[arg] = last["heard_id"]
            return None
        if fresh:
            answer = heard.affirm(ctx.words) if ctx.words and not low and ctx.words.strip() != str(base["raw_text"]).strip() else None
            if answer is True and float(last["age"]) >= float(ctx.settings.get("read_back_min_seconds", 0)):
                ctx.heard_ops.append(("confirm", arg, {"heard_id": last["heard_id"], "words": ctx.words}))
                ctx.extra_events.append(("heard", {"field": fieldname, "kind": base["kind"], "status": "confirmed"}))
                self._early_done(ctx, fieldname, used=True)
                return None
            if answer is False:
                ctx.heard_ops.append(("reject", arg, {"heard_id": last["heard_id"]}))
                ctx.extra_events.append(("heard", {"field": fieldname, "kind": base["kind"], "status": "rejected"}))
                self._early_done(ctx, fieldname, used=False)
                return envelope("needs_clarification", "not_confirmed", ask="Sorry about that. What should it be?", data={"field": arg})
            again["reason"] = "awaiting_yes" if answer is None else "confirm_too_soon"
            return again
        if last is not None and last["status"] == "read_back":
            ctx.heard_ops.append(("reject", arg, {"heard_id": last["heard_id"]}))        # the caller corrected it
            self._early_done(ctx, fieldname, used=False)
        ctx.heard_ops.append(("insert", arg, {**base, "status": "read_back", "read_back_text": said}))
        ctx.extra_events.append(("heard", {"field": fieldname, "kind": base["kind"], "status": "read_back"}))
        return again

    def _reader_ctx(self, conn, ctx: Ctx, rule: dict) -> dict:
        out = {"tz": self.tz, "now": datetime.now(ZoneInfo(self.tz))}
        if rule["kind"] == "amount":
            item, neg = ctx.item(conn), ctx.negotiation(conn)
            if item:
                out["standing"] = (neg or {}).get("last_offer") or item["posted_price"]
                out["quantities"] = {unit: (item["attrs"] or {}).get(attr)
                                     for unit, attr in self.rules.doc["items"].get("quantities", {}).items()}
        return out

    # -- early reads ----------------------------------------------------------------------------------
    def _early_read(self, ctx: Ctx, arg: str, value: str) -> None:
        """Start the read while the value is being read back. Only ever reached after the stage and
        policy checks passed, and only for a read tool, so nothing runs ahead of the gate."""
        values = {**ctx.values, arg: value}
        key = items.read_key(self, ctx.tool, values)
        self.flights.start(key, lambda: items.fetch(self, ctx.tool_def, values),
                           seconds(ctx.tool_def.get("cache_ttl", "30s")), items.is_empty)
        # A call whose end was never reported here is closed by the orphan sweep, in another process. Past
        # that age nothing can answer its read-back, so its entry goes when the next early read comes in.
        too_old = time.monotonic() - seconds(self.rules.doc.get("closeout", {}).get("orphan_after", "30m"))
        self._early_forget(lambda call, started: started < too_old)
        self.early[(ctx.call_id, f"{ctx.tool}.{arg}")] = (key, time.monotonic())
        ctx.extra_events.append(("early_read", {"tool": ctx.tool, "started": True}))

    def _early_forget(self, gone) -> None:
        for at in [at for at, (_, started) in list(self.early.items()) if gone(at[0], started)]:
            found = self.early.pop(at, None)
            if found is not None:
                self.flights.drop(found[0])

    def _early_done(self, ctx: Ctx, fieldname: str, used: bool) -> None:
        key, _ = self.early.pop((ctx.call_id, fieldname), (None, None))
        if key is not None:
            if not used:
                self.flights.drop(key)          # never spoken: the corrected value is read again
            ctx.extra_events.append(("early_read", {"tool": ctx.tool, "used": used}))

    # -- step 4: the write -----------------------------------------------------------------------------
    def _claim(self, ctx: Ctx) -> dict | None:
        """For a tool that acts on the outside before it can record the result: take the ledger row
        first, so a second delivery of the same call cannot act a second time."""
        with self.db.tx() as conn:
            try:
                self.ledger_insert(conn, ctx, "in_progress")
            except psycopg.errors.UniqueViolation:
                pass
            else:
                ctx.req.memo["claimed"] = ctx.key
                return None
        with self.db.tx() as conn:
            stored = self._ledger(conn, ctx.call_id, ctx.key)
        if stored and stored["status"] == "done":
            return stored["response"]
        return envelope("pending", "in_progress", stage=ctx.call["stage"])

    def ledger_insert(self, conn, ctx: Ctx, status: str, response: dict | None = None) -> None:
        self._one_copy(conn, ctx)
        conn.execute(
            """insert into tool_invocations (tenant_id, call_id, invocation_key, tool, request_hash, status, response, finished_at)
               values (%s, %s, %s, %s, %s, %s, %s, case when %s = 'done' then now() end)""",
            (self.tenant_id, ctx.call_id, ctx.key, ctx.tool, ctx.req.memo["hash"], status,
             Jsonb(response) if response is not None else None, status))

    def cas(self, conn, ctx: Ctx) -> None:
        """One writer per call at a time: the write only goes through on the snapshot it was planned on."""
        won = conn.execute("update calls set version = version + 1 where tenant_id = %s and call_id = %s and version = %s",
                           (self.tenant_id, ctx.call_id, ctx.call["version"])).rowcount
        if won != 1:
            raise Conflict()

    def apply_heard(self, conn, ctx: Ctx, j: Journal) -> None:
        """What was heard is written first, so the journal reads in the order things happened."""
        for op, arg, row in ctx.heard_ops:
            if op == "insert":
                ctx.heard_ids[arg] = conn.execute(
                    """insert into heard_values (tenant_id, call_id, kind, field, raw_text, asr_confidence, readings, value, status,
                                                 read_back_text, read_back_at)
                       values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, case when %s::text is not null then now() end) returning heard_id""",
                    (self.tenant_id, ctx.call_id, row["kind"], row["field"], str(row["raw_text"]), row["confidence"],
                     Jsonb(row["readings"]), row["value"], row["status"], row["read_back_text"], row["read_back_text"])).fetchone()["heard_id"]
            elif op == "confirm":
                conn.execute("update heard_values set status = 'confirmed', confirmed_words = %s, confirmed_at = now() "
                             "where tenant_id = %s and heard_id = %s and status = 'read_back'", (row["words"], self.tenant_id, row["heard_id"]))
                ctx.heard_ids[arg] = row["heard_id"]
            elif op == "reject":
                conn.execute("update heard_values set status = 'rejected' where tenant_id = %s and heard_id = %s and status = 'read_back'",
                             (self.tenant_id, row["heard_id"]))
        ctx.heard_ops = []
        for type_, payload in ctx.extra_events:
            j.add(type_, tool=ctx.tool, key=ctx.key, payload=payload)
        ctx.extra_events = []

    def _write(self, ctx: Ctx, produce, error_detail: str | None = None) -> dict:
        """Step 4. If the compare-and-set loses, the transaction rolls back whole (ledger row
        included) and the caller takes a new snapshot."""
        with self.db.tx() as conn:
            if ctx.req.memo.get("claimed") != ctx.key:
                try:
                    with conn.transaction():
                        self.ledger_insert(conn, ctx, "in_progress")
                except psycopg.errors.UniqueViolation:
                    stored = self._ledger(conn, ctx.call_id, ctx.key)      # the same call, delivered twice at once
                    return stored["response"] if stored["status"] == "done" else envelope("pending", "in_progress", stage=ctx.call["stage"])
            self.cas(conn, ctx)
            j = Journal(self, conn, ctx.call_id)
            self.apply_heard(conn, ctx, j)
            env = produce(j, conn)
            if ctx._cache.get("handoff"):
                handoff.open_work(conn, j, ctx, "handoff", ctx._cache["handoff"])
            return self.finish(conn, j, ctx, env, error_detail)

    def finish(self, conn, j: Journal, ctx: Ctx, env: dict, error_detail: str | None = None) -> dict:
        """Close one tool call: stage, outbox, the journal event that every invocation gets, and
        the stored envelope. All in the transaction that changed the state."""
        for type_, payload in ctx.extra_events:
            j.add(type_, tool=ctx.tool, key=ctx.key, payload=payload)
        ctx.extra_events = []
        call = conn.execute("select * from calls where tenant_id = %s and call_id = %s", (self.tenant_id, ctx.call_id)).fetchone()
        stage = self.rules.stages[call["stage"]]
        if "exit_when" in stage and expr.truthy(stage["exit_when"], {"call": dict(call), "settings": ctx.settings, "env": self.env}):
            conn.execute("update calls set stage = %s, past_gate = %s where tenant_id = %s and call_id = %s",
                         (stage["next"], stage["next"] != self.rules.first_stage, self.tenant_id, ctx.call_id))
            j.add("stage_changed", payload={"from": call["stage"], "to": stage["next"]})
            call = {**call, "stage": stage["next"]}
        env["stage"] = call["stage"]
        if not env["next_actions"]:
            env["next_actions"] = self.rules.next_actions(call["stage"])
        env = strip(plain(env), self.rules.hidden_fields)
        self._outbox(conn, j, ctx, env)
        if ctx._cache.get("recovered"):          # finished by a worker after a crash: no honest latency to report
            duration, payload = None, {"status": env["status"], "recovered": True}
        else:
            total = (time.monotonic() - ctx.req.started) * 1000
            duration = int(total)
            payload = {"status": env["status"], "engine_ms": round(max(0.0, total - ctx.req.outside_ms), 1)}
        if error_detail:
            payload["detail"] = error_detail[:200]
        j.add("tool_call", tool=ctx.tool, key=ctx.key, result=RESULT[env["status"]], reason=env["reason"],
              duration_ms=duration, item_id=(ctx.item_row or {}).get("item_id"), payload=payload)
        j.flush()
        conn.execute("update tool_invocations set status = 'done', response = %s, finished_at = now() "
                     "where tenant_id = %s and call_id = %s and invocation_key = %s",
                     (Jsonb(env), self.tenant_id, ctx.call_id, ctx.key))
        return env

    def _outbox(self, conn, j: Journal, ctx: Ctx, env: dict) -> None:
        """Repeatable effects are decided here, in the transaction, and delivered later."""
        for name, ev in self.rules.doc.get("events", {}).items():
            if not expr.truthy(ev["when"], ctx.expr_ctx(env)):
                continue
            notify = ev["notify"]
            to = notify["to"]
            if to == "subject":
                to = identity.verified_contact(conn, self.tenant_id, ctx.call_id)
            if not to:
                continue
            fields = {**{k: v for k, v in env["data"].items() if isinstance(v, (str, int, float))}, "call_id": ctx.call_id}
            missing = sorted({f for _, f, _, _ in Formatter().parse(notify["template"]) if f and f not in fields})
            if missing:
                # The rule fired on a reply that does not carry what the notice says. A notice with holes in it
                # is not sent, and the journal says so: a wrong `when` must not look like a quiet day.
                j.add("outbox_skipped", tool=ctx.tool, key=ctx.key, payload={"event": name, "effect": notify["effect"], "missing": missing})
                continue
            text = notify["template"].format_map(fields)
            business_key = ctx.business_key or f"{ctx.call_id}:{name}"
            added = conn.execute(
                """insert into outbox (tenant_id, call_id, effect, business_key, payload) values (%s, %s, %s, %s, %s)
                   on conflict (tenant_id, effect, business_key) do nothing""",
                (self.tenant_id, ctx.call_id, notify["effect"], business_key,
                 Jsonb({"to": to, "subject": name.replace("_", " "), "text": text, "dry_run": ctx.call["mode"] == "dry_run"}))).rowcount
            if added:
                j.add("outbox_enqueued", payload={"effect": notify["effect"], "business_key": business_key})

    def ctx_for(self, conn, call_id: str, key: str, tool: str | None = None) -> Ctx | None:
        """A context for work done on behalf of an invocation by someone other than its request:
        the sweeper finishing a call that died, the reconciler settling a booking."""
        row = conn.execute("select tool, request_hash, status from tool_invocations where tenant_id = %s and call_id = %s and invocation_key = %s for update",
                           (self.tenant_id, call_id, key)).fetchone()
        call = conn.execute("select * from calls where tenant_id = %s and call_id = %s", (self.tenant_id, call_id)).fetchone()
        if row is None or call is None:
            return None
        subject = conn.execute("select * from subjects where tenant_id = %s and subject_id = %s",
                               (self.tenant_id, call["subject_id"])).fetchone() if call["subject_id"] else None
        settings = {r["key"]: r["value"] for r in conn.execute("select key, value from settings where tenant_id = %s", (self.tenant_id,))}
        req = Request(str(call_id), row["tool"], {})
        req.memo["hash"] = bytes(row["request_hash"])
        ctx = Ctx(self, req, call, subject, settings, key)
        ctx._cache.update(recovered=True, ledger_status=row["status"])
        return ctx

    def notify(self, conn, j: Journal, ctx: Ctx, env: dict) -> None:
        self._outbox(conn, j, ctx, strip(plain(env), self.rules.hidden_fields))

    # -- what a platform needs to know to drive this agent -------------------------------------------------
    def agent_config(self) -> dict:
        doc = self.rules.doc
        tools = []
        for name, t in doc["tools"].items():
            schema = json.loads(json.dumps(t.get("input", {"type": "object", "properties": {}})))
            needs_yes = name == self.rules.commit_tool or any(r["require"] == "confirmed" for _, r in self.rules.heard_fields.get(name, []))
            if needs_yes:
                schema.setdefault("properties", {})["caller_confirmation"] = {
                    "type": "string", "description": "The caller's own words in answer to the read-back, e.g. 'yes, that's right'"}
            tools.append({"name": name, "description": t["description"], "input": schema, "filler": t.get("filler"),
                          "stages": [s for s, d in doc["stages"].items() if name in d["tools"]]})
        return {"agent": doc["agent"]["name"], "domain": doc["agent"]["domain"], "rules_version": self.rules.version,
                "instructions": self.rules.text(doc["agent"].get("instructions")),
                "stages": {s: {"instructions": self.rules.text(d.get("instructions")), "tools": d["tools"]} for s, d in doc["stages"].items()},
                "tools": tools,
                "envelope": ["status", "reason", "say", "ask", "data", "next_actions", "stage", "quote_version"]}


__all__ = ["Engine", "Ctx", "Journal", "Handler", "Conflict", "SAY", "OPERATION_BUDGET"]
