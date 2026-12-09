"""Background work. Each job is safe to run twice, at any time, next to a live engine: every
change is a conditional update on the row it concerns.

    sweep_holds        a hold that was taken and never sent is released after a short time
    reconcile          a hold that was sent and not settled: ask the system of record. Never resend
    sweep_invocations  a tool call that died half way gets its answer recorded
    deliver_outbox     repeatable effects, at least once, with a key the receiver can dedupe on
    close_orphans      calls whose end was never reported

    python -m harness.workers            run all of them in a loop
    python -m harness.workers --once     one pass"""

from __future__ import annotations

import sys
import time

from . import closeout, commit, handoff, items
from .config import recipient_allowed
from .envelope import envelope
from .faults import fault
from .ports import DeliveryError, RecordError, auth_headers, read_with_retry
from .rules import seconds

MAX_DELIVERY_ATTEMPTS = 8


def _settings(conn, engine) -> dict:
    return {r["key"]: r["value"] for r in conn.execute("select key, value from settings where tenant_id = %s", (engine.tenant_id,))}


def _hold_key(conn, engine, hold_id) -> str | None:
    """The invocation that took a hold. The journal knows."""
    row = conn.execute("select invocation_key from events where tenant_id = %s and type = 'hold_taken' and payload->>'hold_id' = %s",
                       (engine.tenant_id, str(hold_id))).fetchone()
    return row["invocation_key"] if row else None


def sweep_holds(engine, older_than: float | None = None) -> int:
    from .engine import Journal
    n = 0
    with engine.db.tx() as conn:
        age = float(_settings(conn, engine).get("hold_sweep_after_seconds", 120)) if older_than is None else older_than
        rows = conn.execute(
            """select hold_id, item_id, call_id from holds
                where tenant_id = %s and state = 'held' and dispatches = 0 and created_at <= now() - make_interval(secs => %s)
                for update skip locked""", (engine.tenant_id, age)).fetchall()
        for h in rows:
            j = Journal(engine, conn, str(h["call_id"]))
            if commit.release(engine, conn, j, h["hold_id"], h["item_id"], "never_sent"):
                n += 1
            j.flush()
    return n


def sweep_invocations(engine, older_than: float = 180.0) -> int:
    """An invocation still in progress after this long belongs to a process that is gone, unless
    its booking is in flight: that one is the reconciler's."""
    from .engine import Journal
    n = 0
    with engine.db.tx() as conn:
        rows = conn.execute(
            """select i.call_id, i.invocation_key from tool_invocations i
                where i.tenant_id = %s and i.status = 'in_progress' and i.created_at <= now() - make_interval(secs => %s)
                  and not exists (select 1 from events e join holds h on h.tenant_id = e.tenant_id and h.hold_id::text = e.payload->>'hold_id'
                                   where e.tenant_id = i.tenant_id and e.call_id = i.call_id and e.invocation_key = i.invocation_key
                                     and e.type = 'hold_taken' and h.state = 'held')
                for update of i skip locked""", (engine.tenant_id, older_than)).fetchall()
        for r in rows:
            ctx = engine.ctx_for(conn, str(r["call_id"]), r["invocation_key"])
            if ctx is None or ctx._cache["ledger_status"] != "in_progress":
                continue
            j = Journal(engine, conn, ctx.call_id)
            engine.finish(conn, j, ctx, envelope("failed", "interrupted", say="Something went wrong on my side, so that did not go through. "
                                                                             "Shall I try again?"))
            n += 1
    return n


def reconcile(engine, older_than: float = 30.0) -> dict:
    """For each hold that was sent and has no recorded outcome: read the item in the system of
    record. If it carries this hold's key, the booking happened. Anything else stays unknown and
    goes to a person. There is no branch here that sends."""
    from .engine import Journal
    guard = engine.rules.policy("commit_guard")
    out = {"committed": 0, "unknown": 0, "skipped": 0}
    if not guard:
        return out
    with engine.db.tx() as conn:
        holds = conn.execute(
            """select h.hold_id, h.call_id, h.item_id, h.state, i.external_ref from holds h join items i using (tenant_id, item_id)
                where h.tenant_id = %s and h.state in ('held', 'unknown') and h.dispatches = 1
                  and h.dispatched_at <= now() - make_interval(secs => %s)""", (engine.tenant_id, older_than)).fetchall()
    validate = engine.rules.resolve(engine.rules.doc["items"]["validate"])
    method, path = items.target(guard["fresh_read"]["http"])
    for h in holds:
        try:
            status, body = read_with_retry(engine.record, method, path.format(ref=h["external_ref"]), None, 3.0, 6.0,
                                           auth_headers(guard["fresh_read"]))
        except RecordError:
            out["skipped"] += 1          # the record is not answering: this pass learns nothing
            continue
        fresh = validate(body) if status == 200 else None
        ours = fresh is not None and fresh.get("booked_key") == str(h["hold_id"]) and fresh.get("booking_ref")
        with engine.db.tx() as conn:
            j = Journal(engine, conn, str(h["call_id"]))
            state = commit.settle(engine, conn, j, str(h["hold_id"]), "booked" if ours else "unknown", fresh["booking_ref"] if ours else None)
            key = _hold_key(conn, engine, h["hold_id"])
            ctx = engine.ctx_for(conn, str(h["call_id"]), key) if key else None
            if ctx is not None:
                item = conn.execute("select * from items where tenant_id = %s and item_id = %s", (engine.tenant_id, h["item_id"])).fetchone()
                ctx.business_key, ctx.item_row = str(h["hold_id"]), item
                env = commit.outcome_envelope(engine, conn, str(h["hold_id"]), item, state)
                if ctx._cache["ledger_status"] == "in_progress":
                    engine.finish(conn, j, ctx, env)
                elif state == "committed" and h["state"] != "committed":
                    engine.notify(conn, j, ctx, env)          # the confirmation the call could not send
            j.flush()
        out["committed" if state == "committed" else "unknown"] += 1
    return out


def deliver_outbox(engine, limit: int = 20) -> dict:
    out = {"sent": 0, "failed": 0, "dead": 0}
    with engine.db.tx() as conn:          # claim: push the next attempt out, so two workers do not both send
        rows = conn.execute(
            """update outbox set attempts = attempts + 1, next_attempt_at = now() + make_interval(secs => least(600, 5 * power(2, attempts)))
                where outbox_id in (select outbox_id from outbox where tenant_id = %s and status = 'pending' and next_attempt_at <= now()
                                     order by outbox_id limit %s for update skip locked)
            returning *""", (engine.tenant_id, limit)).fetchall()
    for r in rows:
        p, error = r["payload"], None
        if not recipient_allowed(p.get("to", ""), engine.cfg.recipient_allowlist):
            error, dead = "recipient_not_allowed", True
        else:
            try:
                text = ("[dry run] " if p.get("dry_run") else "") + p.get("text", "")
                engine.mailbox.deliver(p["to"], p.get("subject", r["effect"]), text, f"{r['effect']}:{r['business_key']}")
            except DeliveryError as exc:
                error, dead = str(exc)[:200], r["attempts"] >= MAX_DELIVERY_ATTEMPTS
        fault("O1")          # delivered, not yet recorded: the next pass sends again with the same key
        with engine.db.tx() as conn:
            if error is None:
                conn.execute("update outbox set status = 'sent', sent_at = now(), last_error = null where tenant_id = %s and outbox_id = %s "
                             "and status = 'pending'", (engine.tenant_id, r["outbox_id"]))
                out["sent"] += 1
            else:
                conn.execute("update outbox set status = %s, last_error = %s where tenant_id = %s and outbox_id = %s and status = 'pending'",
                             ("dead" if dead else "pending", error, engine.tenant_id, r["outbox_id"]))
                out["dead" if dead else "failed"] += 1
    return out


def close_orphans(engine, idle: float | None = None) -> int:
    idle = seconds(engine.rules.doc.get("closeout", {}).get("orphan_after", "30m")) if idle is None else idle
    with engine.db.tx() as conn:
        calls = conn.execute(
            """select c.call_id from calls c
                where c.tenant_id = %s and c.ended_at is null
                  and coalesce((select max(e.at) from events e where e.tenant_id = c.tenant_id and e.call_id = c.call_id), c.started_at)
                      <= now() - make_interval(secs => %s)""", (engine.tenant_id, idle)).fetchall()
    n = 0
    for c in calls:
        with engine.db.tx() as conn:
            if closeout.close_call(engine, conn, str(c["call_id"]), "orphaned", orphan=True)["status"] == "closed":
                n += 1
    return n


def run_once(engine) -> dict:
    return {"holds_released": sweep_holds(engine), "reconciled": reconcile(engine), "invocations_finished": sweep_invocations(engine),
            "outbox": deliver_outbox(engine), "orphans_closed": close_orphans(engine)}


def main(argv: list[str]) -> int:
    from .runtime import build_engine
    engine = build_engine()
    if "--once" in argv:
        print(run_once(engine))
        return 0
    print("workers running", flush=True)
    while True:
        try:
            result = run_once(engine)
            if any(v for v in result.values() if v not in (0, {"sent": 0, "failed": 0, "dead": 0}, {"committed": 0, "unknown": 0, "skipped": 0})):
                print(result, flush=True)
        except Exception as exc:          # a bad pass must not stop the next one
            print(f"worker pass failed: {exc!r}", file=sys.stderr, flush=True)
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

__all__ = ["sweep_holds", "sweep_invocations", "reconcile", "deliver_outbox", "close_orphans", "run_once", "handoff"]
