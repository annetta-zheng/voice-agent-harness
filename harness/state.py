"""Where the call stands, read from the rows. The model's own memory of the call is not consulted."""

from __future__ import annotations

from .envelope import envelope
from .handler import Handler


class Get(Handler):
    def apply(self, conn, j, ctx, out):
        t, call = ctx.engine.tenant_id, ctx.call
        data = {"verified": call["verified"], "registry_result": call["registry_result"], "mode": call["mode"],
                "subject": (ctx.subject or {}).get("display_name"), "offers": [], "bookings": []}
        if call["verified"]:
            for n in conn.execute(
                    """select i.external_ref, n.state, n.last_offer, n.agreed_price, n.quote_version
                         from negotiations n join items i using (tenant_id, item_id)
                        where n.tenant_id = %s and n.call_id = %s order by n.updated_at""", (t, ctx.call_id)):
                data["offers"].append({"ref": n["external_ref"], "state": n["state"], "price": n["agreed_price"] or n["last_offer"],
                                       "quote_version": n["quote_version"]})
            for h in conn.execute("select i.external_ref, h.state, h.external_ref as booking_ref from holds h "
                                  "join items i using (tenant_id, item_id) where h.tenant_id = %s and h.call_id = %s", (t, ctx.call_id)):
                data["bookings"].append({"ref": h["external_ref"], "state": h["state"], "booking_ref": h["booking_ref"]})
        return envelope("ok", None, data=data)
