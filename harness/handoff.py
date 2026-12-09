"""Handing a call to a person. The summary is written by the engine from its own rows, so the
person who picks it up reads what happened, not what the model says happened."""

from __future__ import annotations

from . import speak
from .envelope import envelope
from .handler import Handler


def open_work(conn, j, ctx_or_call, kind: str, summary: str, hold_id=None, role: str = "rep", tenant_id=None) -> None:
    """One open item per call and kind. A second reason is added to the first."""
    call_id = ctx_or_call if isinstance(ctx_or_call, str) else ctx_or_call.call_id
    tenant = tenant_id or ctx_or_call.engine.tenant_id
    row = conn.execute(
        """insert into work_items (tenant_id, call_id, hold_id, kind, required_role, summary) values (%s, %s, %s, %s, %s, %s)
           on conflict (tenant_id, call_id, kind) do update
              set summary = left(work_items.summary || ' | ' || excluded.summary, 2000),
                  hold_id = coalesce(work_items.hold_id, excluded.hold_id), updated_at = now()
            where work_items.status <> 'closed' and position(excluded.summary in work_items.summary) = 0
           returning (xmax = 0) as created""",
        (tenant, call_id, hold_id, kind, role, summary[:1000])).fetchone()
    if row and row["created"]:
        j.add("work_item_opened", payload={"kind": kind, "role": role})


def summarize(conn, ctx, reason: str | None) -> str:
    t = ctx.engine.tenant_id
    parts = []
    if ctx.subject:
        parts.append(f"{ctx.subject['display_name'] or ctx.subject['external_key']} ({ctx.subject['kind']} {ctx.subject['external_key']})")
    parts.append("verified" if ctx.call["verified"] else "not verified")
    if ctx.call["subject_id"]:
        for n in conn.execute(
                """select i.external_ref, n.state, n.last_offer, n.last_counter, n.agreed_price
                     from negotiations n join items i using (tenant_id, item_id)
                    where n.tenant_id = %s and n.call_id = %s order by n.updated_at""", (t, ctx.call_id)):
            if n["state"] == "agreed":
                parts.append(f"{n['external_ref']}: agreed at {speak.money(n['agreed_price'])}")
            else:
                theirs = f", they asked {speak.money(n['last_counter'])}" if n["last_counter"] else ""
                parts.append(f"{n['external_ref']}: our offer {speak.money(n['last_offer'])}{theirs} ({n['state']})")
    for h in conn.execute("select i.external_ref, h.state from holds h join items i using (tenant_id, item_id) "
                          "where h.tenant_id = %s and h.call_id = %s", (t, ctx.call_id)):
        parts.append(f"{h['external_ref']}: booking {h['state']}")
    if reason:
        parts.append(f"agent's note: {reason.strip()[:200]}")
    return "; ".join(parts)


class Enqueue(Handler):
    def apply(self, conn, j, ctx, out):
        summary = summarize(conn, ctx, ctx.req.args.get("reason"))
        open_work(conn, j, ctx, "handoff", summary)
        return envelope("ok", "handoff_queued", data={"summary": summary},
                        say="I'm getting a rep for you now. They'll have everything we've covered.")


class Callback(Handler):
    def apply(self, conn, j, ctx, out):
        summary = summarize(conn, ctx, ctx.req.args.get("reason"))
        open_work(conn, j, ctx, "callback", summary)
        return envelope("ok", "callback_queued", data={"summary": summary}, say="Someone from the team will call you back.")
