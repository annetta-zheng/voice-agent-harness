"""Items: the things a caller asks about, negotiates and books. The system of record owns them.
The engine keeps a copy of each item it has spoken about, because holds, negotiations and the
journal need a row to point at, and because the hidden limit must live where the model is not."""

from __future__ import annotations

import hashlib
import json
from decimal import Decimal

from . import speak
from .envelope import envelope
from .handler import Handler
from .ports import auth_headers, read_with_retry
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
        return 200, engine.rules.resolve(handler)(body, engine.record)
    method, path = target(handler["http"])
    return read_with_retry(engine.record, method, path.format_map(_Blank(body)), body if method != "GET" else None,
                           handler.get("timeout_ms", 3000) / 1000, BUDGET, auth_headers(handler))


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
        validate = rules.resolve(rules.doc["items"]["validate"])
        found, withheld = [], 0
        for raw in body.get("items") or []:
            item = validate(raw)
            if item is None:
                withheld += 1          # half a record is never pitched
                continue
            found.append(upsert(conn, engine, item))
        open_ones = []
        for row in found:
            if row["status"] != "open":
                continue
            held = conn.execute("select 1 from holds where tenant_id = %s and item_id = %s and mode = %s "
                                "and state in ('held', 'committed', 'unknown') limit 1", (t, row["item_id"], ctx.call["mode"])).fetchone()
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


def reopen(conn, j, ctx, neg: dict, item: dict, why: str) -> dict | None:
    """Take an agreement back. This is the one place `agreed` is left.

    An agreement is provisional until a hold rests on it: until then it is one heard number, and a
    heard number can be wrong. The caller takes it back by saying no at the read-back of the terms,
    or by giving a different number. The standing offer is what it was before the agreement, the
    quote version moves so a yes to the old terms books nothing, and no round is given back: with
    the rounds used up the negotiation returns to `exhausted`, where the final offer stands.

    Returns the row as it is now, or None when it stays agreed: a hold points at this agreement
    (holds reference the agreed price and version, released ones included), or it was already
    taken back. The row lock orders this against the hold step of a commit on another line."""
    t = ctx.engine.tenant_id
    conn.execute("select 1 from negotiations where tenant_id = %s and negotiation_id = %s for update", (t, neg["negotiation_id"]))
    row = conn.execute(
        """update negotiations n
              set state = case when (select count(*) from negotiation_rounds r
                                      where r.tenant_id = n.tenant_id and r.negotiation_id = n.negotiation_id) >= n.max_rounds
                               then 'exhausted' else 'open' end,
                  agreed_price = null, quote_version = n.quote_version + 1, call_id = %s, updated_at = now()
            where n.tenant_id = %s and n.negotiation_id = %s and n.state = 'agreed'
              and not exists (select 1 from holds h where h.tenant_id = n.tenant_id and h.negotiation_id = n.negotiation_id)
            returning *""", (ctx.call_id, t, neg["negotiation_id"])).fetchone()
    if row is None:
        return None
    j.add("round", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
          payload={"negotiation_id": str(row["negotiation_id"]), "round_no": None, "counter": None, "offer": row["last_offer"],
                   "decision": "reopen", "state": row["state"], "quote_version": row["quote_version"], "agreed_price": None,
                   "was": neg["agreed_price"], "why": why})
    return row
