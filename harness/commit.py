"""The irreversible step. A booking in the system of record cannot be taken back by rolling
back a transaction here, so the path is split around the one call that cannot be undone:

    read-back   the terms are read to the caller; nothing proceeds without the caller's yes
    T1          one transaction: the yes is recorded, the hold is taken (one active hold per item)
        F1
    fresh read  the item is read again from the system of record, uncached
    T2          one transaction: dispatches 0 -> 1. From here on the engine never sends again
        F2
    send        exactly one request, keyed by the hold
        F3
    T3          one transaction: committed, released on an explicit refusal, or unknown
        F4

F1..F4 are the points where a process can die. After F1 nothing was sent: the sweeper releases
the hold. After F2 or F3 the engine cannot know: the reconciler asks the system of record, and
what it cannot settle goes to a person. No timer ever turns `unknown` into a second request.

An `unknown` hold ends in one of two ways, and only these two: the system of record shows the
booking (`settle`, from the reconciler), or a person who looked says what happened (`resolve`).
Until then the reconciler keeps asking, further apart each time (`postpone`)."""

from __future__ import annotations

import hashlib
from decimal import Decimal

from . import handoff, items, lifecycle, speak
from .db import psycopg
from .envelope import envelope
from .faults import fault
from .handler import Handler
from .journal import Journal, is_uuid
from .lifecycle import Deal, Hold
from .ports import RecordError, auth_headers, read_with_retry, timed
from .rules import seconds

ACTIVE = list(lifecycle.ACTIVE)


def terms_key(item: dict, price, version, terms: str) -> str:
    """What a yes is a yes to: this item, at this price and quote version, with the details as they
    were read out. The digest of the spoken terms is part of the key, so when a pickup time or
    anything else the caller heard moves, the earlier yes is a yes to something else."""
    said = hashlib.sha256(terms.encode()).hexdigest()[:12]
    return f"{item['external_ref']}|{said}" if price is None else f"{item['external_ref']}|{price}|{version}|{said}"


def booked_envelope(rules, item: dict, price, version, booking_ref, dry_run: bool) -> dict:
    terms = items.spoken(rules, "terms", item, price)
    data = {"ref": item["external_ref"], "booking_ref": booking_ref, "terms": terms, "dry_run": dry_run}
    if price is not None:
        data["price"] = price
    return envelope("ok", "booked_dry_run" if dry_run else "booked", quote_version=version, data=data,
                    say=f"You're booked: {terms}. A confirmation is on its way.")


TAKEN = "I'm sorry, that one was just taken. Let me see what else I have."
UNCONFIRMED = ("I've sent the booking, but I don't have the confirmation back yet, so I won't tell you it's booked. "
               "A person will confirm it with you shortly.")


class Precheck(Handler):
    """Step 2 of the commit: is there something to commit, and has the caller said yes to exactly it?"""

    def precheck(self, conn, ctx):
        t, item = ctx.engine.tenant_id, ctx.item(conn)
        if item is None or not items.disclosed(conn, ctx, item["item_id"]):
            return envelope("rejected", "unknown_item", say="Let me pull that one up first.")
        neg, price, version = None, None, None
        if item["direction"] != "none":
            neg = ctx.negotiation(conn)
            if neg is None:
                return envelope("rejected", "unknown_item", say="Let me pull that one up first.")
            price, version = neg["agreed_price"] or neg["last_offer"], neg["quote_version"]
            asked = ctx.req.args.get("quote_version")
            if asked is not None and asked != version:
                return envelope("rejected", "stale_quote", quote_version=version, data={"ref": item["external_ref"], "price": price},
                                say=f"The number on that one has moved: it's {_money(price)} now.")
        hold = conn.execute("select * from holds where tenant_id = %s and item_id = %s and mode = %s and state = any(%s)",
                            (t, item["item_id"], ctx.call["mode"], ACTIVE)).fetchone()
        if hold is not None:
            if str(hold["call_id"]) != ctx.call_id:
                return envelope("rejected", "item_taken", say=TAKEN)
            if hold["state"] == Hold.COMMITTED:
                ctx.business_key = str(hold["hold_id"])       # the same booking: its notice is the one already queued
                return booked_envelope(ctx.rules, item, hold["price"], hold["quote_version"], hold["external_ref"], ctx.call["mode"] == "dry_run")
            if hold["state"] == Hold.UNKNOWN:
                return envelope("handoff", "commit_unconfirmed", say=UNCONFIRMED)
            return envelope("pending", "in_progress")
        if item["status"] != "open":
            return envelope("rejected", "item_gone", say="I'm sorry, that one is no longer available.")
        ctx._cache["commit"] = (item, neg, price, version)
        ctx.item_row = item
        return None

    def check(self, conn, ctx):
        item, neg, price, version = ctx._cache["commit"]
        terms = items.spoken(ctx.rules, "terms", item, price)
        key = terms_key(item, price, version, terms)
        base = {"kind": "confirmation", "field": "commit_terms", "raw_text": key, "value": key,
                "readings": [{"value": key, "label": terms}], "confidence": ctx.req.confidence}
        verdict = ctx.engine.confirm(conn, ctx, "commit_terms", key, terms, f"To confirm: {terms}. Shall I book it?", base,
                                     "commit_terms", seconds(ctx.rules.policy("confirm_before")["expires"]), revocable=True)
        if verdict is None:
            return None
        if verdict["reason"] == "not_confirmed":
            return envelope("ok", "not_confirmed", quote_version=version, say="No problem, I haven't booked anything.")
        verdict["quote_version"] = version
        verdict["data"] = {"ref": item["external_ref"], "terms": terms, **({"price": price} if price is not None else {})}
        return verdict

    def refused(self, conn, j, ctx, env):
        """A no to the terms is a no to the number in them. If that number was an agreement nothing
        rests on yet, it is taken back, so the caller is not held to a price they just refused."""
        if env["reason"] != "not_confirmed" or "commit" not in ctx._cache:
            return env
        item, neg, _, _ = ctx._cache["commit"]
        if neg is None or neg["state"] != Deal.AGREED:
            return env
        row = items.reopen(conn, j, ctx, neg, item, "refused_at_read_back")
        if row is None:
            return env
        return {**env, "quote_version": row["quote_version"], "data": {"ref": item["external_ref"], "price": row["last_offer"]},
                "say": f"No problem, I haven't booked anything. We're back at {_money(row['last_offer'])} on that one."}


def _money(amount) -> str:
    return speak.money(amount)


def _stored(engine, conn, ctx) -> dict | None:
    """The reply already recorded for this invocation, if a worker finished it while we were away."""
    row = conn.execute("select status, response from tool_invocations where tenant_id = %s and call_id = %s and invocation_key = %s for update",
                       (engine.tenant_id, ctx.call_id, ctx.key)).fetchone()
    return row["response"] if row and row["status"] == "done" else None


def run(engine, ctx) -> dict:
    rules, t = engine.rules, engine.tenant_id
    item, neg, price, version = ctx._cache["commit"]
    guard = rules.policy("commit_guard")
    live = ctx.call["mode"] == "live"

    # -- T1: the yes, the agreement, the hold -----------------------------------------------------
    with engine.db.tx() as conn:
        try:
            with conn.transaction():
                engine.ledger_insert(conn, ctx, "in_progress")
        except psycopg.errors.UniqueViolation:
            return _stored(engine, conn, ctx) or envelope("pending", "in_progress", stage=ctx.call["stage"])
        engine.cas(conn, ctx)
        j = Journal(engine, conn, ctx.call_id)
        engine.apply_heard(conn, ctx, j)
        if live:
            conn.execute("select pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{t}:live_cap",))
            used = conn.execute(
                """select count(*) as n from holds where tenant_id = %s and mode = 'live' and state = any(%s)
                      and created_at >= date_trunc('day', now() at time zone %s) at time zone %s""", (t, ACTIVE, engine.tz, engine.tz)).fetchone()["n"]
            if used >= rules.number(guard.get("daily_cap", 0), ctx.settings):
                handoff.open_work(conn, j, ctx, "handoff", "Live booking cap for today reached; the caller wants to book "
                                                           f"{item['external_ref']}. " + handoff.summarize(conn, ctx, None))
                return engine.finish(conn, j, ctx, envelope("handoff", "live_cap_reached",
                                                           say="I can't complete the booking myself right now, so I'm getting a rep to finish it with you."))
        if neg is not None and neg["state"] != Deal.AGREED:        # the caller took the standing offer
            took = lifecycle.move_deal(conn, t, neg["negotiation_id"], Deal.AGREED, agreed_price=price, call_id=ctx.call_id,
                                       expect={"quote_version": version, "last_offer": price})
            now = conn.execute("select state, agreed_price, quote_version from negotiations where tenant_id = %s and negotiation_id = %s",
                               (t, neg["negotiation_id"])).fetchone() if took is None else None
            if took is None and not (now["state"] == Deal.AGREED and now["agreed_price"] == price and now["quote_version"] == version):
                return engine.finish(conn, j, ctx, envelope("rejected", "stale_quote", say="That number has changed. Let me check where we are."))
            # Not taken here, with the same agreement: this subject said yes on another line a moment ago. The hold decides.
            if took is not None:
                j.add("round", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
                      payload={"negotiation_id": str(neg["negotiation_id"]), "round_no": None, "counter": None, "offer": price,
                               "decision": "accept_standing", "state": "agreed", "quote_version": version, "agreed_price": price})
        elif neg is not None:
            # Agreed when step 2 read it. The same subject may have taken it back on another line since
            # (items.reopen). The lock makes the order definite: either this hold is in before the
            # agreement can be reopened, or the agreement is gone and the yes was to an old number.
            still = conn.execute(
                """select 1 from negotiations where tenant_id = %s and negotiation_id = %s
                      and state = 'agreed' and agreed_price = %s and quote_version = %s for share""",
                (t, neg["negotiation_id"], price, version)).fetchone()
            if still is None:
                return engine.finish(conn, j, ctx, envelope("rejected", "stale_quote", say="That number has changed. Let me check where we are."))
        try:
            with conn.transaction():
                hold_id = str(conn.execute(
                    """insert into holds (tenant_id, item_id, item_direction, call_id, subject_id, mode, negotiation_id, price, quote_version, terms_heard_id)
                       values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) returning hold_id""",
                    (t, item["item_id"], item["direction"], ctx.call_id, ctx.call["subject_id"], ctx.call["mode"],
                     neg["negotiation_id"] if neg else None, price, version if neg else None, ctx.heard_ids["commit_terms"])).fetchone()["hold_id"])
        except psycopg.errors.UniqueViolation:
            # Somebody else holds it. The database decided; this is the whole race.
            return engine.finish(conn, j, ctx, envelope("rejected", "item_taken", say=TAKEN))
        ctx.business_key = hold_id
        j.add("hold_taken", item_id=item["item_id"], tool=ctx.tool, key=ctx.key, payload={"hold_id": hold_id, "mode": ctx.call["mode"], "price": price})
        if not live:
            # A dry run stops here: same rows, same journal, nothing sent to the system of record.
            ref = f"DRY-{hold_id[:8].upper()}"
            lifecycle.move_hold(conn, t, hold_id, Hold.COMMITTED, frm=(Hold.HELD,), sent=False, external_ref=ref)
            j.add("commit_outcome", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
                  payload={"hold_id": hold_id, "state": "committed", "dry_run": True, "booking_ref": ref})
            return engine.finish(conn, j, ctx, booked_envelope(rules, item, price, version, ref, True))
        j.flush()
    fault("F1")

    # -- the item, read again, uncached, with no transaction open ---------------------------------
    problem, refreshed, broke = None, None, None
    try:
        method, path = items.target(guard["fresh_read"]["http"])
        status, body = read_with_retry(engine.record, method, path.format(ref=item["external_ref"]), None,
                                       guard["fresh_read"].get("timeout_ms", 2000) / 1000, 4.0, auth_headers(guard["fresh_read"]))
        refreshed, broke = items.read_record(rules, body) if status == 200 else (None, None)
        if status == 404 or (refreshed is not None and refreshed["status"] != "open"):
            problem = envelope("rejected", "item_gone", say="I'm sorry, that one is no longer available.")
        elif refreshed is None:
            problem = envelope("failed", "record_unavailable", say="I couldn't confirm that with our system just now, so I haven't booked it.")
        elif _changed(rules, item, refreshed, neg, price):
            problem = envelope("rejected", "item_changed", say="That one has changed since I read it to you, so I haven't booked it. "
                                                               "Let me read you the current details.")
    except RecordError:
        problem = envelope("failed", "record_unavailable", say="I couldn't confirm that with our system just now, so I haven't booked it.")
    if problem is not None:
        with engine.db.tx() as conn:
            done = _stored(engine, conn, ctx)
            if done is not None:
                return done
            j = Journal(engine, conn, ctx.call_id)
            release(engine, conn, j, hold_id, item["item_id"], "never_sent")
            if broke:
                j.add("record_unreadable", item_id=item["item_id"], tool=ctx.tool, key=ctx.key, result="error", reason=broke,
                      payload={"hold_id": hold_id})
            if refreshed is not None:
                row = items.upsert(conn, engine, refreshed)
                if problem["reason"] == "item_changed":
                    problem = _current(engine, conn, j, ctx, problem, neg, row)
            elif problem["reason"] == "item_gone":
                conn.execute("update items set status = 'closed' where tenant_id = %s and item_id = %s", (t, item["item_id"]))
            return engine.finish(conn, j, ctx, problem)

    # -- T2: from here on, this hold has been sent ------------------------------------------------
    with engine.db.tx() as conn:
        done = _stored(engine, conn, ctx)
        if done is not None:
            return done
        sent = conn.execute("update holds set dispatches = 1, dispatched_at = now(), updated_at = now() "
                            "where tenant_id = %s and hold_id = %s and state = 'held' and dispatches = 0", (t, hold_id)).rowcount
        j = Journal(engine, conn, ctx.call_id)
        if sent != 1:
            return engine.finish(conn, j, ctx, envelope("failed", "interrupted", say="That took too long, so I haven't booked it. Shall I try again?"))
        j.add("commit_dispatched", item_id=item["item_id"], tool=ctx.tool, key=ctx.key, payload={"hold_id": hold_id})
        j.flush()
    fault("F2")

    # -- the one request ----------------------------------------------------------------------------
    outcome, booking_ref = send(engine, ctx.tool_def["handler"], item["external_ref"], hold_id, price, ctx.subject)
    fault("F3")

    # -- T3: what came back -------------------------------------------------------------------------
    with engine.db.tx() as conn:
        done = _stored(engine, conn, ctx)
        if done is not None:
            return done
        j = Journal(engine, conn, ctx.call_id)
        state = settle(engine, conn, j, hold_id, outcome, booking_ref)
        env = outcome_envelope(engine, conn, hold_id, item, state)
        env = engine.finish(conn, j, ctx, env)
    fault("F4")
    return env


def _current(engine, conn, j, ctx, problem: dict, neg: dict | None, row: dict) -> dict:
    """The item changed under a yes. Say where things stand now, so the agent can read the current
    details and the current number instead of guessing: if the limit moved past the price, the
    negotiation moves with it here (items.rebase), and the pair is not left at a number that can
    never be booked."""
    price, version = row["posted_price"], None
    if neg is not None:
        fresh = items.rebase(conn, j, ctx, neg, row) or conn.execute(
            "select * from negotiations where tenant_id = %s and negotiation_id = %s", (engine.tenant_id, neg["negotiation_id"])).fetchone()
        price, version = fresh["agreed_price"] or fresh["last_offer"], fresh["quote_version"]
    return {**problem, "quote_version": version, "data": {"ref": row["external_ref"], "item": items.view(engine.rules, row, price, version)}}


def _changed(rules, item: dict, fresh: dict, neg: dict | None, price) -> bool:
    """Did anything the caller agreed to change? What was read out, and whether the price still fits."""
    if fresh.get("starts_at") != item.get("starts_at"):
        return True
    visible = rules.doc["items"].get("visible", [])
    old, new = item.get("attrs") or {}, fresh.get("attrs") or {}
    if any(old.get(k) != new.get(k) for k in visible):
        return True
    if neg is not None and fresh.get("limit_price") is not None:
        limit, agreed = Decimal(str(fresh["limit_price"])), Decimal(str(price))
        return agreed > limit if neg["direction"] == "buy" else agreed < limit
    return False


def send(engine, handler: dict, ref: str, hold_id: str, price, subject: dict | None) -> tuple[str, str | None]:
    """Exactly one request. Returns ('booked', ref) | ('refused', None) | ('unknown', None).
    Anything that is not an explicit yes or an explicit no is unknown: a success code alone, without
    the word and a reference, is not a yes."""
    body = {"key": hold_id, "subject": (subject or {}).get("external_key")}
    if price is not None:
        body["price"] = float(price)
    try:
        if "python" in handler:
            reply = engine.rules.resolve(handler)(ref, body, timed(engine.record, handler))
            status = 200 if reply.get("status") == "booked" else 409 if reply.get("status") == "refused" else 500
        else:
            method, path = items.target(handler["http"])
            status, reply = engine.record.request(method, path.format(ref=ref), json=body, timeout=handler.get("timeout_ms", 8000) / 1000,
                                                  headers={"Idempotency-Key": hold_id, **auth_headers(handler)})
    except Exception:          # a timeout, a reset, a bug in an adapter: all the same question mark
        return "unknown", None
    reply = reply if isinstance(reply, dict) else {}
    if 200 <= status < 300 and reply.get("status") == "booked" and reply.get("ref"):      # 201 Created is a yes too
        return "booked", str(reply["ref"])
    if status in (404, 409, 410, 422) and reply.get("status") == "refused":
        return "refused", None
    return "unknown", None


def release(engine, conn, j, hold_id: str, item_id, reason: str) -> bool:
    """Release a hold that was never sent. A hold that was sent is not released by this path."""
    freed = lifecycle.move_hold(conn, engine.tenant_id, hold_id, Hold.RELEASED, frm=(Hold.HELD,), sent=False, release_reason=reason)
    if freed:
        j.add("hold_released", item_id=item_id, payload={"hold_id": str(hold_id), "reason": reason})
    return freed


def settle(engine, conn, j, hold_id: str, outcome: str, booking_ref: str | None = None) -> str:
    """Record what became of a hold that was sent. Used by T3 and by the reconciler; whoever comes
    second finds nothing left to change. Returns the state the hold has now."""
    t = engine.tenant_id
    hold = conn.execute("select * from holds where tenant_id = %s and hold_id = %s for update", (t, hold_id)).fetchone()
    if hold["state"] not in lifecycle.UNSETTLED or hold["dispatches"] != 1:
        return hold["state"]
    if outcome == "booked":
        lifecycle.move_hold(conn, t, hold_id, Hold.COMMITTED, sent=True, external_ref=booking_ref)
        conn.execute("update items set status = 'closed' where tenant_id = %s and item_id = %s", (t, hold["item_id"]))
        j.add("commit_outcome", item_id=hold["item_id"], payload={"hold_id": str(hold_id), "state": "committed", "booking_ref": booking_ref})
        if hold["state"] == Hold.UNKNOWN:
            handoff.open_work(conn, j, str(hold["call_id"]), "unknown_commit", f"The system of record now shows this booking: {booking_ref}.",
                              hold_id=hold_id, role="manager", tenant_id=t)
        return "committed"
    if outcome == "refused":
        lifecycle.move_hold(conn, t, hold_id, Hold.RELEASED, sent=True, release_reason="refused_by_record")
        j.add("hold_released", item_id=hold["item_id"], payload={"hold_id": str(hold_id), "reason": "refused_by_record"})
        return "released"
    if hold["state"] == Hold.HELD:
        lifecycle.move_hold(conn, t, hold_id, Hold.UNKNOWN, sent=True)
        j.add("commit_outcome", item_id=hold["item_id"], result="error", payload={"hold_id": str(hold_id), "state": "unknown"})
        handoff.open_work(conn, j, str(hold["call_id"]), "unknown_commit",
                          "A booking request was sent and no answer came back. Check the system of record before telling the caller anything. "
                          "Do not send it again.", hold_id=hold_id, role="manager", tenant_id=t)
    return "unknown"


RECHECK_CAP = 3600.0          # seconds: an unsettled hold is asked about at least once an hour, for as long as it is unsettled


def postpone(engine, conn, hold_id, base: float) -> None:
    """A read of the system of record settled nothing. Ask again later, twice as far apart each
    time up to the cap, so one stuck booking is not a read every few seconds for ever."""
    conn.execute(
        """update holds set checks = least(checks + 1, 30000),
                           next_check_at = now() + make_interval(secs => least(%s, %s * power(2, least(checks, 20))))
            where tenant_id = %s and hold_id = %s and state = any(%s) and dispatches = 1""",
        (RECHECK_CAP, base, engine.tenant_id, hold_id, list(lifecycle.UNSETTLED)))


class NotResolvable(Exception):
    """A person's answer about a hold could not be taken. `reason` says why, in a word."""

    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason


def resolve(engine, conn, j_for, hold_id: str, outcome: str, booking_ref: str | None, member_id: str) -> dict:
    """A person looked at the system of record and says what became of a booking the engine could
    not confirm. Only an `unknown` hold can be resolved this way, only by a manager of this tenant,
    and only to one of two answers:

        booked       committed with the booking reference the person read; the item is closed
        not_booked   released with reason `resolved_by_person`; the item and the agreement are free again

    The work item is closed in the same transaction, with the person as its owner. Nothing is sent
    to the system of record. `j_for(call_id)` gives the journal of the hold's call.
    Returns the hold as it is now. Raises NotResolvable, and changes nothing, on anything else."""
    t = engine.tenant_id
    if outcome not in ("booked", "not_booked"):
        raise NotResolvable("bad_outcome", "the answer is 'booked' or 'not_booked'")
    booking_ref = (booking_ref or "").strip()
    if outcome == "booked" and not booking_ref:
        raise NotResolvable("missing_booking_ref", "a booking needs the reference the system of record shows")
    if outcome == "not_booked" and booking_ref:
        raise NotResolvable("unexpected_booking_ref", "a booking reference was given for a booking that did not happen")
    if not is_uuid(hold_id) or not is_uuid(member_id):
        raise NotResolvable("not_found", "no such hold or member")
    member = conn.execute("select role from members where tenant_id = %s and member_id = %s", (t, member_id)).fetchone()
    if member is None or member["role"] != "manager":
        raise NotResolvable("not_allowed", "only a manager of this tenant resolves an unconfirmed booking")
    hold = conn.execute("select * from holds where tenant_id = %s and hold_id = %s for update", (t, hold_id)).fetchone()
    if hold is None:
        raise NotResolvable("not_found", "no such hold or member")
    if hold["state"] != Hold.UNKNOWN:
        raise NotResolvable("not_unknown", f"this hold is {hold['state']}; only an unknown one is resolved by a person")
    j = j_for(str(hold["call_id"]))
    if outcome == "booked":
        lifecycle.move_hold(conn, t, hold_id, Hold.COMMITTED, frm=(Hold.UNKNOWN,), sent=True, external_ref=booking_ref[:200])
        conn.execute("update items set status = 'closed' where tenant_id = %s and item_id = %s", (t, hold["item_id"]))
        j.add("commit_outcome", item_id=hold["item_id"],
              payload={"hold_id": str(hold_id), "state": "committed", "booking_ref": booking_ref[:200], "resolved_by": str(member_id)})
    else:
        lifecycle.move_hold(conn, t, hold_id, Hold.RELEASED, frm=(Hold.UNKNOWN,), sent=True, release_reason="resolved_by_person")
        j.add("hold_released", item_id=hold["item_id"],
              payload={"hold_id": str(hold_id), "reason": "resolved_by_person", "resolved_by": str(member_id)})
    closed = conn.execute(
        """update work_items set status = 'closed', owner_member_id = %s, closed_reason = %s, version = version + 1, updated_at = now()
            where tenant_id = %s and hold_id = %s and kind = 'unknown_commit' and status <> 'closed'""",
        (member_id, f"resolved: {outcome}", t, hold_id)).rowcount
    if closed:
        j.add("work_item_closed", payload={"kind": "unknown_commit", "reason": f"resolved: {outcome}", "by": str(member_id)})
    return conn.execute("select * from holds where tenant_id = %s and hold_id = %s", (t, hold_id)).fetchone()


def outcome_envelope(engine, conn, hold_id: str, item: dict, state: str) -> dict:
    hold = conn.execute("select * from holds where tenant_id = %s and hold_id = %s", (engine.tenant_id, hold_id)).fetchone()
    if state == "committed":
        return booked_envelope(engine.rules, item, hold["price"], hold["quote_version"], hold["external_ref"], hold["mode"] == "dry_run")
    if state == "released":
        return envelope("rejected", "item_taken", say=TAKEN)
    return envelope("handoff", "commit_unconfirmed", say=UNCONFIRMED)
