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
what it cannot settle goes to a person. No timer ever turns `unknown` into a second request."""

from __future__ import annotations

from decimal import Decimal

from . import handoff, items, speak
from .db import psycopg
from .envelope import envelope
from .faults import fault
from .handler import Handler
from .journal import Journal
from .ports import RecordError, auth_headers, read_with_retry
from .rules import seconds

ACTIVE = ("held", "committed", "unknown")


def terms_key(item: dict, price, version) -> str:
    return item["external_ref"] if price is None else f"{item['external_ref']}|{price}|{version}"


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
            if neg is None or neg["state"] == "declined":
                return envelope("rejected", "unknown_item", say="Let me pull that one up first.")
            price, version = neg["agreed_price"] or neg["last_offer"], neg["quote_version"]
            asked = ctx.req.args.get("quote_version")
            if asked is not None and asked != version:
                return envelope("rejected", "stale_quote", quote_version=version, data={"ref": item["external_ref"], "price": price},
                                say=f"The number on that one has moved: it's {_money(price)} now.")
        hold = conn.execute(f"select * from holds where tenant_id = %s and item_id = %s and mode = %s and state in {ACTIVE}",
                            (t, item["item_id"], ctx.call["mode"])).fetchone()
        if hold is not None:
            if str(hold["call_id"]) != ctx.call_id:
                return envelope("rejected", "item_taken", say=TAKEN)
            if hold["state"] == "committed":
                ctx.business_key = str(hold["hold_id"])       # the same booking: its notice is the one already queued
                return booked_envelope(ctx.rules, item, hold["price"], hold["quote_version"], hold["external_ref"], ctx.call["mode"] == "dry_run")
            if hold["state"] == "unknown":
                return envelope("handoff", "commit_unconfirmed", say=UNCONFIRMED)
            return envelope("pending", "in_progress")
        if item["status"] != "open":
            return envelope("rejected", "item_gone", say="I'm sorry, that one is no longer available.")
        ctx._cache["commit"] = (item, neg, price, version)
        ctx.item_row = item
        return None

    def check(self, conn, ctx):
        item, neg, price, version = ctx._cache["commit"]
        key, terms = terms_key(item, price, version), items.spoken(ctx.rules, "terms", item, price)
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
        if neg is None or neg["state"] != "agreed":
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
                f"""select count(*) as n from holds where tenant_id = %s and mode = 'live' and state in {ACTIVE}
                      and created_at >= date_trunc('day', now() at time zone %s) at time zone %s""", (t, engine.tz, engine.tz)).fetchone()["n"]
            if used >= rules.number(guard.get("daily_cap", 0), ctx.settings):
                handoff.open_work(conn, j, ctx, "handoff", "Live booking cap for today reached; the caller wants to book "
                                                           f"{item['external_ref']}. " + handoff.summarize(conn, ctx, None))
                return engine.finish(conn, j, ctx, envelope("handoff", "live_cap_reached",
                                                           say="I can't complete the booking myself right now, so I'm getting a rep to finish it with you."))
        if neg is not None and neg["state"] != "agreed":        # the caller took the standing offer
            took = conn.execute(
                """update negotiations set state = 'agreed', agreed_price = last_offer, call_id = %s, updated_at = now()
                    where tenant_id = %s and negotiation_id = %s and state in ('open', 'exhausted') and quote_version = %s and last_offer = %s""",
                (ctx.call_id, t, neg["negotiation_id"], version, price)).rowcount
            now = conn.execute("select state, agreed_price, quote_version from negotiations where tenant_id = %s and negotiation_id = %s",
                               (t, neg["negotiation_id"])).fetchone() if took != 1 else None
            if took != 1 and not (now["state"] == "agreed" and now["agreed_price"] == price and now["quote_version"] == version):
                return engine.finish(conn, j, ctx, envelope("rejected", "stale_quote", say="That number has changed. Let me check where we are."))
            # took == 0 with the same agreement: this subject said yes on another line a moment ago. The hold decides.
            if took == 1:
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
            conn.execute("update holds set state = 'committed', external_ref = %s, updated_at = now() where tenant_id = %s and hold_id = %s",
                         (ref, t, hold_id))
            j.add("commit_outcome", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
                  payload={"hold_id": hold_id, "state": "committed", "dry_run": True, "booking_ref": ref})
            return engine.finish(conn, j, ctx, booked_envelope(rules, item, price, version, ref, True))
        j.flush()
    fault("F1")

    # -- the item, read again, uncached, with no transaction open ---------------------------------
    problem, refreshed = None, None
    try:
        method, path = items.target(guard["fresh_read"]["http"])
        status, body = read_with_retry(engine.record, method, path.format(ref=item["external_ref"]), None,
                                       guard["fresh_read"].get("timeout_ms", 2000) / 1000, 4.0, auth_headers(guard["fresh_read"]))
        refreshed = rules.resolve(rules.doc["items"]["validate"])(body) if status == 200 else None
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
            if refreshed is not None:
                items.upsert(conn, engine, refreshed)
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
    Anything that is not an explicit yes or an explicit no is unknown."""
    body = {"key": hold_id, "subject": (subject or {}).get("external_key")}
    if price is not None:
        body["price"] = float(price)
    try:
        if "python" in handler:
            reply = engine.rules.resolve(handler)(ref, body, engine.record)
            status = 200 if reply.get("status") == "booked" else 409 if reply.get("status") == "refused" else 500
        else:
            method, path = items.target(handler["http"])
            status, reply = engine.record.request(method, path.format(ref=ref), json=body, timeout=handler.get("timeout_ms", 8000) / 1000,
                                                  headers={"Idempotency-Key": hold_id, **auth_headers(handler)})
    except Exception:          # a timeout, a reset, a bug in an adapter: all the same question mark
        return "unknown", None
    reply = reply if isinstance(reply, dict) else {}
    if status == 200 and reply.get("status") == "booked" and reply.get("ref"):
        return "booked", str(reply["ref"])
    if status in (404, 409, 410, 422) and reply.get("status") == "refused":
        return "refused", None
    return "unknown", None


def release(engine, conn, j, hold_id: str, item_id, reason: str) -> bool:
    """Release a hold that was never sent. A hold that was sent is not released by this path."""
    n = conn.execute("update holds set state = 'released', release_reason = %s, updated_at = now() "
                     "where tenant_id = %s and hold_id = %s and state = 'held' and dispatches = 0", (reason, engine.tenant_id, hold_id)).rowcount
    if n:
        j.add("hold_released", item_id=item_id, payload={"hold_id": str(hold_id), "reason": reason})
    return bool(n)


def settle(engine, conn, j, hold_id: str, outcome: str, booking_ref: str | None = None) -> str:
    """Record what became of a hold that was sent. Used by T3 and by the reconciler; whoever comes
    second finds nothing left to change. Returns the state the hold has now."""
    t = engine.tenant_id
    hold = conn.execute("select * from holds where tenant_id = %s and hold_id = %s for update", (t, hold_id)).fetchone()
    if hold["state"] not in ("held", "unknown") or hold["dispatches"] != 1:
        return hold["state"]
    if outcome == "booked":
        conn.execute("update holds set state = 'committed', external_ref = %s, updated_at = now() where tenant_id = %s and hold_id = %s",
                     (booking_ref, t, hold_id))
        conn.execute("update items set status = 'closed' where tenant_id = %s and item_id = %s", (t, hold["item_id"]))
        j.add("commit_outcome", item_id=hold["item_id"], payload={"hold_id": str(hold_id), "state": "committed", "booking_ref": booking_ref})
        if hold["state"] == "unknown":
            handoff.open_work(conn, j, str(hold["call_id"]), "unknown_commit", f"The system of record now shows this booking: {booking_ref}.",
                              hold_id=hold_id, role="manager", tenant_id=t)
        return "committed"
    if outcome == "refused":
        conn.execute("update holds set state = 'released', release_reason = 'refused_by_record', updated_at = now() "
                     "where tenant_id = %s and hold_id = %s", (t, hold_id))
        j.add("hold_released", item_id=hold["item_id"], payload={"hold_id": str(hold_id), "reason": "refused_by_record"})
        return "released"
    if hold["state"] == "held":
        conn.execute("update holds set state = 'unknown', updated_at = now() where tenant_id = %s and hold_id = %s", (t, hold_id))
        j.add("commit_outcome", item_id=hold["item_id"], result="error", payload={"hold_id": str(hold_id), "state": "unknown"})
        handoff.open_work(conn, j, str(hold["call_id"]), "unknown_commit",
                          "A booking request was sent and no answer came back. Check the system of record before telling the caller anything. "
                          "Do not send it again.", hold_id=hold_id, role="manager", tenant_id=t)
    return "unknown"


def outcome_envelope(engine, conn, hold_id: str, item: dict, state: str) -> dict:
    hold = conn.execute("select * from holds where tenant_id = %s and hold_id = %s", (engine.tenant_id, hold_id)).fetchone()
    if state == "committed":
        return booked_envelope(engine.rules, item, hold["price"], hold["quote_version"], hold["external_ref"], hold["mode"] == "dry_run")
    if state == "released":
        return envelope("rejected", "item_taken", say=TAKEN)
    return envelope("handoff", "commit_unconfirmed", say=UNCONFIRMED)
