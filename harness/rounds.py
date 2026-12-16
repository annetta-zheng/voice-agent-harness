"""Negotiation in bounded rounds, against a limit the model never sees.

The standing offer belongs to the pair (subject, item), so it survives a hang-up. The engine
decides every number: the model passes the caller's words, and gets back an offer to say.

    counter at or inside our standing offer   agreed at the counter; no round is used
    counter beyond it                         one round: our next offer from the strategy,
                                              clamped to the limit by the engine and again by the table
    last round                                the offer is final; a later, higher counter changes nothing

An agreement is provisional until a hold rests on it, because it is one heard number:

    agreed, the same number again             already agreed; nothing changes
    agreed, a different number                the agreement is taken back (items.reopen), then judged as above
    agreed, a no at the read-back of terms    the agreement is taken back; the standing offer is on the table again
    agreed, and a hold points at it           it stays: a booking was attempted on it

Taking an agreement back moves the quote version and gives back no rounds.

An amount with two plausible readings never reaches this code: it is a question, and uses no round."""

from __future__ import annotations

from decimal import Decimal

from . import items, speak
from .envelope import envelope
from .handler import Handler


def find(conn, ctx, item: dict | None) -> dict | None:
    return items.standing(conn, ctx, item) if item else None


def better_or_equal(direction: str, theirs: Decimal, ours: Decimal) -> bool:
    """Is their number at least as good for us as ours? Buying: lower. Selling: higher."""
    return theirs <= ours if direction == "buy" else theirs >= ours


class Evaluate(Handler):
    def precheck(self, conn, ctx):
        item = ctx.item(conn)
        if item is None or not items.disclosed(conn, ctx, item["item_id"]):
            return envelope("rejected", "unknown_item", say="Let me pull that one up first.")
        if item["direction"] == "none":
            return envelope("rejected", "not_negotiable", say="That one is at a set price.")
        neg = ctx.negotiation(conn)
        if neg is None:
            return envelope("rejected", "unknown_item", say="Let me pull that one up first.")
        return None

    def apply(self, conn, j, ctx, out):
        t, rules = ctx.engine.tenant_id, ctx.rules
        item = ctx.item(conn)
        neg = conn.execute("select * from negotiations where tenant_id = %s and negotiation_id = %s for update",
                           (t, ctx.negotiation(conn)["negotiation_id"])).fetchone()
        arg = next(a for a, r in rules.heard_fields[ctx.tool] if r["kind"] == "amount")
        counter = Decimal(ctx.values[arg])
        direction, ours, limit = neg["direction"], neg["last_offer"], neg["limit_price"]
        ref = item["external_ref"]
        ctx.item_row = item

        if neg["state"] == "agreed":
            # The same number again changes nothing. A different number is a correction: the agreement
            # is taken back and the number is judged like any other. Decided here, under the row lock,
            # and not in step 2, so two lines of one subject cannot both act on the agreement.
            reopened = items.reopen(conn, j, ctx, neg, item, "corrected") if counter != neg["agreed_price"] else None
            if reopened is None:
                return envelope("rejected", "already_agreed", quote_version=neg["quote_version"],
                                data={"agreed_price": neg["agreed_price"], "ref": ref},
                                say=f"We already agreed on {speak.money(neg['agreed_price'])} for that one. Shall I book it?")
            neg, ours = reopened, reopened["last_offer"]

        def record(decision, round_no=None, **changes):
            sets = ", ".join(f"{k} = %s" for k in changes)
            row = conn.execute(f"update negotiations set {sets}, last_counter = %s, call_id = %s, quote_version = quote_version + 1, "
                               "updated_at = now() where tenant_id = %s and negotiation_id = %s returning *",
                               (*changes.values(), counter, ctx.call_id, t, neg["negotiation_id"])).fetchone()
            j.add("round", item_id=item["item_id"], tool=ctx.tool, key=ctx.key,
                  payload={"negotiation_id": str(neg["negotiation_id"]), "round_no": round_no, "counter": counter,
                           "offer": row["last_offer"], "decision": decision, "state": row["state"],
                           "quote_version": row["quote_version"], "agreed_price": row["agreed_price"]})
            return row

        def agreed(row):
            return envelope("ok", "agreed", quote_version=row["quote_version"],
                            data={"decision": "accept", "ref": ref, "agreed_price": row["agreed_price"]},
                            say=f"We can do {speak.money(row['agreed_price'])}. Shall I book it?")

        if better_or_equal(direction, counter, ours):
            return agreed(record("accept", state="agreed", agreed_price=counter))
        if neg["state"] != "open":           # exhausted: the final offer stands, whatever comes next
            return envelope("rejected", "final_offer_stands", quote_version=neg["quote_version"],
                            data={"offer": ours, "ref": ref},
                            say=f"{speak.money(ours)} is the best I can do on that one. I can book it at that, or get a rep on the line.")
        round_no = conn.execute("select count(*) as n from negotiation_rounds where tenant_id = %s and negotiation_id = %s",
                                (t, neg["negotiation_id"])).fetchone()["n"] + 1
        policy = rules.policy("bounded_rounds")
        offer = Decimal(str(rules.resolve(policy["strategy"])(direction, item["posted_price"], limit, round_no, neg["max_rounds"])))
        if direction == "buy":               # never past the limit, never back from what was already offered
            offer = max(min(offer, limit), ours)
        else:
            offer = min(max(offer, limit), ours)
        last = round_no >= neg["max_rounds"]
        if better_or_equal(direction, counter, offer):
            decision, row = "accept", record("accept", round_no, state="agreed", agreed_price=counter)
        elif last:
            decision, row = "final", record("final", round_no, state="exhausted", last_offer=offer)
        else:
            decision, row = "counter", record("counter", round_no, last_offer=offer)
        conn.execute(
            """insert into negotiation_rounds (tenant_id, negotiation_id, round_no, max_rounds, call_id, invocation_key, heard_id, counter, offer, decision)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (t, neg["negotiation_id"], round_no, neg["max_rounds"], ctx.call_id, ctx.key, ctx.heard_ids[arg], counter,
             None if decision == "accept" else offer, decision))
        if decision == "accept":
            return agreed(row)
        left = neg["max_rounds"] - round_no
        if decision == "final":
            return envelope("ok", "final_offer", quote_version=row["quote_version"],
                            data={"decision": "final", "ref": ref, "offer": offer, "rounds_left": 0},
                            say=f"I can't do {speak.money(counter)}. The best I can do is {speak.money(offer)}, and that's my final number.")
        return envelope("ok", "counter", quote_version=row["quote_version"],
                        data={"decision": "counter", "ref": ref, "offer": offer, "rounds_left": left},
                        say=f"I can't do {speak.money(counter)}, but I can do {speak.money(offer)}.")
