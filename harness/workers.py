"""Background work. Each job is safe to run twice, at any time, next to a live engine: every
change is a conditional update on the row it concerns.

    sweep_holds        a hold that was taken and never sent is released after a short time
    reconcile          a hold that was sent and not settled: ask the system of record, further apart
                       each time it learns nothing. Never resend
    sweep_invocations  a tool call that died half way gets its answer recorded
    deliver_outbox     repeatable effects, at least once, with a key the receiver can dedupe on
    close_orphans      calls whose end was never reported

    python -m harness.workers            run all of them in a loop
    python -m harness.workers --once     one pass

A person closes what the workers cannot. A manager who has looked at the system of record says
what became of a booking that is still `unknown`:

    python -m harness.workers resolve <hold-id> booked <booking-ref> --by <member-id>
    python -m harness.workers resolve <hold-id> not_booked --by <member-id>"""

from __future__ import annotations

import sys
import time
import traceback

from . import closeout, commit, handoff, items, lifecycle
from .config import recipient_allowed
from .envelope import envelope
from .faults import fault
from .journal import Journal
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


def _tell(engine, conn, j, hold: dict, state: str) -> None:
    """A hold was settled away from its call. Finish the tool call that took it if that is still
    open, and if the booking turned out to have happened, send the confirmation the call could not."""
    key = _hold_key(conn, engine, hold["hold_id"])
    ctx = engine.ctx_for(conn, str(hold["call_id"]), key) if key else None
    if ctx is None:
        return
    item = conn.execute("select * from items where tenant_id = %s and item_id = %s", (engine.tenant_id, hold["item_id"])).fetchone()
    ctx.business_key, ctx.item_row = str(hold["hold_id"]), item
    env = commit.outcome_envelope(engine, conn, str(hold["hold_id"]), item, state)
    if ctx._cache["ledger_status"] == "in_progress":
        engine.finish(conn, j, ctx, env)
    elif state == lifecycle.Hold.COMMITTED and hold["state"] != lifecycle.Hold.COMMITTED:
        engine.notify(conn, j, ctx, env)          # the confirmation the call could not send


def reconcile(engine, older_than: float = 30.0, retry_after: float = 30.0) -> dict:
    """For each hold that was sent and has no recorded outcome: read the item in the system of
    record. If it carries this hold's key, the booking happened. Anything else stays unknown and
    goes to a person. There is no branch here that sends.

    A read that settles nothing pushes the next one out: retry_after, then twice that, up to once
    an hour (commit.postpone). The hold stays unknown, and on a person's list, the whole time.

    One hold that cannot be settled (a bug it runs into) does not cost the others their turn: it is
    postponed like a read that learned nothing, the rest are done, and then the error is raised, so
    the pass is reported as failed and not as a quiet one."""
    guard = engine.rules.policy("commit_guard")
    out = {"committed": 0, "unknown": 0, "skipped": 0}
    if not guard:
        return out
    with engine.db.tx() as conn:
        holds = conn.execute(
            """select h.hold_id, h.call_id, h.item_id, h.state, i.external_ref from holds h join items i using (tenant_id, item_id)
                where h.tenant_id = %s and h.state = any(%s) and h.dispatches = 1
                  and h.dispatched_at <= now() - make_interval(secs => %s)
                  and (h.next_check_at is null or h.next_check_at <= now())""",
            (engine.tenant_id, list(lifecycle.UNSETTLED), older_than)).fetchall()
    method, path = items.target(guard["fresh_read"]["http"])
    first_error = None
    for h in holds:
        try:
            status, body = read_with_retry(engine.record, method, path.format(ref=h["external_ref"]), None, 3.0, 6.0,
                                           auth_headers(guard["fresh_read"]))
        except RecordError:
            out["skipped"] += 1          # the record is not answering: this pass learns nothing
            with engine.db.tx() as conn:
                commit.postpone(engine, conn, h["hold_id"], retry_after)
            continue
        try:
            state = _reconcile_one(engine, h, status, body, retry_after)
        except Exception as exc:         # raised again below, once every other hold has had its turn
            first_error = first_error or exc
            with engine.db.tx() as conn:
                commit.postpone(engine, conn, h["hold_id"], retry_after)
            continue
        out["committed" if state == lifecycle.Hold.COMMITTED else "unknown"] += 1
    if first_error is not None:
        raise first_error
    return out


def _reconcile_one(engine, h: dict, status: int, body, retry_after: float) -> str:
    """Settle one hold from what the system of record answered. Returns the state the hold has now."""
    fresh, broke = items.read_record(engine.rules, body) if status == 200 else (None, None)
    ours = fresh is not None and fresh.get("booked_key") == str(h["hold_id"]) and fresh.get("booking_ref")
    with engine.db.tx() as conn:
        j = Journal(engine, conn, str(h["call_id"]))
        state = commit.settle(engine, conn, j, str(h["hold_id"]), "booked" if ours else "unknown", fresh["booking_ref"] if ours else None)
        _tell(engine, conn, j, h, state)
        if state in lifecycle.UNSETTLED:
            commit.postpone(engine, conn, h["hold_id"], retry_after)
        if broke and not conn.execute("select 1 from events where tenant_id = %s and call_id = %s and type = 'record_unreadable' "
                                      "and payload->>'hold_id' = %s limit 1", (engine.tenant_id, h["call_id"], str(h["hold_id"]))).fetchone():
            # Said once per hold: the reconciler comes back to it for as long as it is unsettled.
            j.add("record_unreadable", item_id=h["item_id"], result="error", reason=broke, payload={"hold_id": str(h["hold_id"])})
        j.flush()
    return state


def resolve(engine, hold_id: str, outcome: str, booking_ref: str | None, member_id: str) -> dict:
    """A manager's answer about an unconfirmed booking, applied in one transaction (commit.resolve).
    Raises commit.NotResolvable, with nothing changed, when the answer cannot be taken."""
    with engine.db.tx() as conn:
        journals = {}

        def j_for(call_id: str) -> Journal:
            return journals.setdefault(call_id, Journal(engine, conn, call_id))
        before = conn.execute("select hold_id, call_id, item_id, state from holds where tenant_id = %s and hold_id = %s",
                              (engine.tenant_id, hold_id)).fetchone() if commit.is_uuid(hold_id) else None
        hold = commit.resolve(engine, conn, j_for, hold_id, outcome, booking_ref, member_id)
        j = j_for(str(hold["call_id"]))
        _tell(engine, conn, j, before, hold["state"])
        j.flush()
    return {"hold_id": str(hold["hold_id"]), "state": hold["state"], "booking_ref": hold["external_ref"], "release_reason": hold["release_reason"]}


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
                changed = conn.execute("update outbox set status = %s, last_error = %s where tenant_id = %s and outbox_id = %s and status = 'pending'",
                                       ("dead" if dead else "pending", error, engine.tenant_id, r["outbox_id"])).rowcount
                if dead and changed:
                    # Given up on. A person hears about it: a confirmation that never arrived is not something to find by query.
                    j = Journal(engine, conn, str(r["call_id"]))
                    j.add("notice_undelivered", result="error", reason=error[:60], payload={"effect": r["effect"], "attempts": r["attempts"]})
                    handoff.open_work(conn, j, str(r["call_id"]), "review",
                                      f"The notice '{r['effect']}' could not be delivered after {r['attempts']} tries ({error[:120]}). "
                                      "The caller has not received it.", role="manager", tenant_id=engine.tenant_id)
                    j.flush()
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
    """One pass of every job. A job that raises does not cost the others their turn: its place in the
    result says {"error": kind}, the traceback goes to stderr, and `failed` names it."""
    jobs = {"holds_released": sweep_holds, "reconciled": reconcile, "invocations_finished": sweep_invocations,
            "outbox": deliver_outbox, "orphans_closed": close_orphans}
    out = {}
    for name, job in jobs.items():
        try:
            out[name] = job(engine)
        except Exception as exc:          # reported below and by `failed`; the next job still runs
            print(f"worker job {name} failed: {exc!r}", file=sys.stderr, flush=True)
            traceback.print_exc(file=sys.stderr)
            out[name] = {"error": type(exc).__name__}
    return out


def failed(result: dict) -> list[str]:
    """The jobs of one pass that raised."""
    return [name for name, value in result.items() if isinstance(value, dict) and "error" in value]


def _resolve_command(engine, args: list[str]) -> int:
    usage = "usage: python -m harness.workers resolve <hold-id> booked <booking-ref> --by <member-id>\n" \
            "       python -m harness.workers resolve <hold-id> not_booked --by <member-id>"
    if "--by" not in args or args.index("--by") + 1 >= len(args):
        print(usage, file=sys.stderr)
        return 2
    at = args.index("--by")
    member, rest = args[at + 1], args[:at] + args[at + 2:]
    if len(rest) not in (2, 3):
        print(usage, file=sys.stderr)
        return 2
    try:
        print(resolve(engine, rest[0], rest[1], rest[2] if len(rest) == 3 else None, member))
    except commit.NotResolvable as exc:
        print(f"not resolved ({exc.reason}): {exc}", file=sys.stderr)
        return 1
    return 0


def main(argv: list[str]) -> int:
    from .runtime import build_engine
    engine = build_engine()
    if argv[:1] == ["resolve"]:
        return _resolve_command(engine, argv[1:])
    if "--once" in argv:
        result = run_once(engine)
        print(result)
        return 1 if failed(result) else 0
    print("workers running", flush=True)
    while True:
        result = run_once(engine)         # each job is fenced in there: a bad one stops neither the others nor the next pass
        if any(v for v in result.values() if v not in (0, {"sent": 0, "failed": 0, "dead": 0}, {"committed": 0, "unknown": 0, "skipped": 0})):
            print(result, flush=True)
        time.sleep(5)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

__all__ = ["sweep_holds", "sweep_invocations", "reconcile", "resolve", "deliver_outbox", "close_orphans", "run_once", "failed", "handoff"]
