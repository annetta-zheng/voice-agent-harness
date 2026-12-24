"""Items: the things a caller asks about, negotiates and books. The system of record owns them.
The engine keeps a copy of each item it has spoken about, because holds, negotiations and the
journal need a row to point at, and because the hidden limit must live where the model is not."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from . import lifecycle, speak
from .envelope import envelope
from .handler import Handler
from .lifecycle import Deal
from .ports import auth_headers, read_with_retry, timed
from .rules import seconds

BUDGET = 8.0          # seconds for one read, retries included


def by_ref(conn, ctx, ref: str) -> dict | None:
    return conn.execute("select * from items where tenant_id = %s and kind = %s and external_ref = %s",
                        (ctx.engine.tenant_id, ctx.rules.doc["items"]["kind"], str(ref))).fetchone()


def disclosed(conn, ctx, item_id) -> bool:
    """Was this item read to the caller on this call? The journal is the evidence."""
    return conn.execute("select 1 from events where tenant_id = %s and call_id = %s and item_id = %s and type = 'disclosed' limit 1",
                        (ctx.engine.tenant_id, ctx.call_id, item_id)).fetchone() is not None


def view(rules, item: dict, price=None, quote_version=None) -> dict:
    """What the agent may know about an item. Built from the visible list; the limit is not on it."""
    attrs = item.get("attrs") or {}
    out = {"ref": item["external_ref"], **{k: attrs[k] for k in rules.doc["items"].get("visible", []) if k in attrs}}
    if item.get("starts_at") is not None:
        out["starts_at"] = speak.when(item["starts_at"], item["tz"])
    if price is not None:
        out["price"] = _number(price)
        out["quote_version"] = quote_version
    return out


def spoken(rules, template_key: str, item: dict, price=None) -> str:
    fields = {k: v.replace("_", " ") if isinstance(v, str) and k != "ref" else v for k, v in view(rules, item).items()}
    fields["price"] = speak.money(price) if price is not None else ""
    return rules.doc["items"][template_key].format_map(_Blank(fields))


class _Blank(dict):
    def __missing__(self, key):
        return ""


def _number(value):
    d = Decimal(str(value))
    return int(d) if d == d.to_integral_value() else float(d)


def read_key(engine, tool: str, values: dict) -> str:
    body = json.dumps({k: v for k, v in sorted(values.items()) if v not in (None, "")}, default=str)
    return f"{engine.tenant_id}:{tool}:{hashlib.sha256(body.encode()).hexdigest()[:24]}"


def target(text: str) -> tuple[str, str]:
    method, _, path = text.partition(" ")
    return method.upper(), path.strip()


def fetch(engine, tool_def: dict, values: dict):
    """One read from the system of record. Runs on a reader thread, never inside a transaction."""
    handler = tool_def["handler"]
    body = {k: v for k, v in values.items() if v not in (None, "")}
    if "python" in handler:
        return 200, engine.rules.resolve(handler)(body, timed(engine.record, handler))
    method, path = target(handler["http"])
    return read_with_retry(engine.record, method, path.format_map(_Blank(body)), body if method != "GET" else None,
                           handler.get("timeout_ms", 3000) / 1000, BUDGET, auth_headers(handler))


def read_record(rules, raw) -> tuple[dict | None, str | None]:
    """The domain's reading of one raw record, and the one place the engine calls that function.

        (item, None)     the record is whole
        (None, None)     the domain withholds it: a field is missing or malformed
        (None, kind)     the function raised. That is a bug in the domain's code, not bad data, and it
                         must not become a bug in a search, a booking or a worker pass: the record is
                         withheld like any other the engine cannot read, and the caller of this
                         journals `kind` (the exception's class; its message can carry values)."""
    try:
        return rules.resolve(rules.doc["items"]["validate"])(raw), None
    except Exception as exc:          # whatever a domain's function raises, the engine's answer is the same
        return None, type(exc).__name__[:60]


def is_empty(value) -> bool:
    status, body = value
    return status != 200 or not (isinstance(body, dict) and body.get("items"))


def upsert(conn, engine, item: dict) -> dict:
    """Refresh the engine's copy from the system of record. Direction is fixed at first sight:
    negotiations and holds point at it."""
    return conn.execute(
        """insert into items (tenant_id, kind, external_ref, status, direction, posted_price, limit_price, starts_at, starts_at_raw, tz, attrs)
           values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
           on conflict (tenant_id, kind, external_ref) do update
              set status = excluded.status, posted_price = excluded.posted_price, limit_price = excluded.limit_price,
                  starts_at = excluded.starts_at, starts_at_raw = excluded.starts_at_raw, tz = excluded.tz, attrs = excluded.attrs
           returning *""",
        (engine.tenant_id, engine.rules.doc["items"]["kind"], str(item["ref"]), item.get("status", "open"), item.get("direction", "none"),
         item.get("posted_price"), item.get("limit_price"), item.get("starts_at"), item.get("starts_at_raw"), item.get("tz"),
         _json(item.get("attrs") or {}))).fetchone()


def _json(value):
    from .db import Jsonb
    return Jsonb(value)


def standing(conn, ctx, item: dict) -> dict | None:
    """The offer on the table between this subject and this item. It belongs to the pair, not to
    the call: hanging up and calling back does not reset it."""
    return conn.execute("select * from negotiations where tenant_id = %s and subject_id = %s and item_id = %s",
                        (ctx.engine.tenant_id, ctx.call["subject_id"], item["item_id"])).fetchone()


class Search(Handler):
    """A read tool that returns items. Finds, validates, and pitches one."""
    has_outside = True

    def outside(self, ctx):
        engine, tool = ctx.engine, ctx.tool_def
        key = read_key(engine, ctx.tool, ctx.values)
        values = dict(ctx.values)
        return engine.flights.get(key, lambda: fetch(engine, tool, values), seconds(tool.get("cache_ttl", "0s")),
                                  tool.get("deadline_ms", 3000) / 1000, is_empty)

    def apply(self, conn, j, ctx, out):
        state, value, how = out
        rules, engine, t = ctx.rules, ctx.engine, ctx.engine.tenant_id
        if state == "pending":
            return envelope("pending", "still_searching", say="Still looking, one more moment.", data={"read": how})
        status, body = value
        if status != 200 or not isinstance(body, dict):
            return envelope("failed", "record_unavailable",
                            say="I'm having trouble reaching our system. I can try again, or have someone call you back.")
        found, withheld, unreadable = [], 0, []
        for raw in body.get("items") or []:
            item, broke = read_record(rules, raw)
            if broke:
                unreadable.append(broke)
            if item is None:
                withheld += 1          # half a record is never pitched
                continue
            found.append(upsert(conn, engine, item))
        if unreadable:
            j.add("record_unreadable", tool=ctx.tool, key=ctx.key, result="error", reason=unreadable[0], payload={"records": len(unreadable)})
        open_ones = []
        for row in found:
            if row["status"] != "open":
                continue
            held = conn.execute("select 1 from holds where tenant_id = %s and item_id = %s and mode = %s and state = any(%s) limit 1",
                                (t, row["item_id"], ctx.call["mode"], list(lifecycle.ACTIVE))).fetchone()
            if not held:
                open_ones.append(row)
        data = {"read": how, "withheld": withheld}
        if not open_ones:
            return envelope("ok", "no_match", data=data, say="I don't have anything matching that right now.")
        fresh = [r for r in open_ones if not disclosed(conn, ctx, r["item_id"])]
        item = (fresh or open_ones)[0]          # asking again moves on to the next one
        price, version = item["posted_price"], None
        if item["direction"] != "none":
            rounds_policy = rules.policy("bounded_rounds")
            max_rounds = int(rules.number(rounds_policy["max_rounds"], ctx.settings)) if rounds_policy else 1
            neg = conn.execute(
                """insert into negotiations (tenant_id, subject_id, item_id, call_id, direction, limit_price, max_rounds, last_offer, quote_version)
                   values (%s, %s, %s, %s, %s, %s, %s, %s, 1)
                   on conflict (tenant_id, subject_id, item_id) do update set call_id = excluded.call_id, updated_at = now()
                   returning *""",
                (t, ctx.call["subject_id"], item["item_id"], ctx.call_id, item["direction"], item["limit_price"], max_rounds,
                 item["posted_price"])).fetchone()
            neg = rebase(conn, j, ctx, neg, item) or neg          # the limit may have moved since this pair last spoke
            price, version = neg["agreed_price"] or neg["last_offer"], neg["quote_version"]
        conn.execute("update calls set first_disclosed_at = coalesce(first_disclosed_at, now()) where tenant_id = %s and call_id = %s",
                     (t, ctx.call_id))
        j.add("disclosed", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
              payload={"ref": item["external_ref"], "price": price, "quote_version": version})
        ctx.item_row = item
        data.update(item=view(rules, item, price, version), more=len(open_ones) - 1)
        return envelope("ok", "match", say=spoken(rules, "pitch", item, price), data=data, quote_version=version)


class PlainRead(Handler):
    """A read tool that does not return items: the reply is passed on with hidden keys removed."""
    has_outside = True

    def outside(self, ctx):
        engine, tool = ctx.engine, ctx.tool_def
        values = dict(ctx.values)
        return engine.flights.get(read_key(engine, ctx.tool, values), lambda: fetch(engine, tool, values),
                                  seconds(tool.get("cache_ttl", "0s")), tool.get("deadline_ms", 3000) / 1000)

    def apply(self, conn, j, ctx, out):
        state, value, how = out
        if state == "pending":
            return envelope("pending", "still_working", say="One more moment.")
        status, body = value
        if status == 404:
            return envelope("ok", "not_found", data={})
        if status != 200:
            return envelope("failed", "record_unavailable", say="I'm having trouble reaching our system.")
        return envelope("ok", None, data=body if isinstance(body, dict) else {"result": body})


def _lock(conn, t, negotiation_id) -> dict:
    return conn.execute("select * from negotiations where tenant_id = %s and negotiation_id = %s for update", (t, negotiation_id)).fetchone()


def _bound(conn, t, negotiation_id) -> bool:
    """Does an active hold rest on this negotiation? A released hold is history and binds nothing."""
    return conn.execute("select 1 from holds where tenant_id = %s and negotiation_id = %s and state = any(%s) limit 1",
                        (t, negotiation_id, list(lifecycle.ACTIVE))).fetchone() is not None


def _rounds_used(conn, t, negotiation_id) -> int:
    return conn.execute("select count(*) as n from negotiation_rounds where tenant_id = %s and negotiation_id = %s",
                        (t, negotiation_id)).fetchone()["n"]


def reopen(conn, j, ctx, neg: dict, item: dict, why: str) -> dict | None:
    """Take an agreement back because the caller said so.

    An agreement is provisional until a booking rests on it: until then it is one heard number, and a
    heard number can be wrong. The caller takes it back by saying no at the read-back of the terms,
    or by giving a different number. The standing offer is what it was before the agreement, the
    quote version moves so a yes to the old terms books nothing, and no round is given back: with
    the rounds used up the negotiation returns to `exhausted`, where the final offer stands.

    Returns the row as it is now, or None when it stays agreed: an active hold (held, sent or
    committed) rests on this agreement, or it was already taken back. A hold that was released,
    because nothing was sent or the system of record refused, binds nothing. The row lock orders
    this against the hold step of a commit on another line."""
    t = ctx.engine.tenant_id
    now = _lock(conn, t, neg["negotiation_id"])
    if now["state"] != Deal.AGREED or _bound(conn, t, neg["negotiation_id"]):
        return None
    to = lifecycle.after_take_back(_rounds_used(conn, t, neg["negotiation_id"]), now["max_rounds"])
    row = lifecycle.move_deal(conn, t, neg["negotiation_id"], to, frm=(Deal.AGREED,), bump=True, agreed_price=None, call_id=ctx.call_id)
    j.add("round", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
          payload={"negotiation_id": str(row["negotiation_id"]), "round_no": None, "counter": None, "offer": row["last_offer"],
                   "decision": "reopen", "state": row["state"], "quote_version": row["quote_version"], "agreed_price": None,
                   "was": now["agreed_price"], "why": why})
    return row


def inside(direction: str, price, limit) -> bool:
    """Is this price one the desk may pay or accept? Buying: at or under the ceiling. Selling: at or over the floor."""
    return price <= limit if direction == "buy" else price >= limit


def rebase(conn, j, ctx, neg: dict, item: dict) -> dict | None:
    """Bring a negotiation in line with the item's limit as the system of record has it now.

    The limit is copied when a pair first speaks, and the system of record may move it afterwards.
    Without this the pair is stuck: every commit at the old number is refused by the fresh read
    (`item_changed`), and nothing the caller says can change the number.

        the limit moved, every number still inside it     only the limit changes; nothing the caller heard moves
        the agreed price is now outside it                the agreement is taken back, as in `reopen`
        the standing offer is now outside it              it becomes the closest number the desk can still stand
                                                          behind: the new limit. The quote version moves.

    An active hold leaves everything alone: a booking was attempted on those terms, and the fresh
    read of the commit is what judges it. Returns the row when it changed, else None."""
    t, limit = ctx.engine.tenant_id, item.get("limit_price")
    if limit is None or neg["limit_price"] == limit:
        return None
    now = _lock(conn, t, neg["negotiation_id"])
    if now["limit_price"] == limit or _bound(conn, t, neg["negotiation_id"]):
        return None
    direction, on_the_table = now["direction"], now["agreed_price"] or now["last_offer"]
    agreed_ok = now["agreed_price"] is None or inside(direction, now["agreed_price"], limit)
    offer_ok = now["last_offer"] is None or inside(direction, now["last_offer"], limit)
    changes = {"limit_price": limit}
    if not agreed_ok:
        changes["agreed_price"] = None
    if not offer_ok:
        changes["last_offer"] = limit
    to = None if agreed_ok else lifecycle.after_take_back(_rounds_used(conn, t, neg["negotiation_id"]), now["max_rounds"])
    after = (now["agreed_price"] if agreed_ok else None) or changes.get("last_offer", now["last_offer"])
    if after == on_the_table:          # the number the caller heard still stands: nothing to tell anybody
        return lifecycle.move_deal(conn, t, neg["negotiation_id"], **changes)
    row = lifecycle.move_deal(conn, t, neg["negotiation_id"], to, bump=True, call_id=ctx.call_id, **changes)
    j.add("round", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
          payload={"negotiation_id": str(row["negotiation_id"]), "round_no": None, "counter": None, "offer": row["last_offer"],
                   "decision": "requote", "state": row["state"], "quote_version": row["quote_version"], "agreed_price": row["agreed_price"],
                   "was": on_the_table, "why": "limit_moved"})
    return row
