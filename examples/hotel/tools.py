"""Domain code for the hotel demo. Three functions, each named by the rules file. The only
difference in kind from the sales desk is the direction: the hotel sells, so the hidden limit
is a floor and offers move down toward it."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

REQUIRED = ("offer_id", "room", "check_in", "tz", "nights", "posted_total", "floor_total")


def member_lookup(values: dict, record) -> dict:
    status, body = record.request("GET", f"/registry/{values['member_number']}")
    if status == 404:
        return {"result": "ineligible", "reason": "not_found"}
    if status != 200 or not isinstance(body, dict):
        return {"result": "unavailable"}
    if body.get("membership") != "active":
        return {"result": "ineligible", "reason": "lapsed", "key": values["member_number"], "name": body.get("name")}
    return {"result": "eligible", "key": values["member_number"], "name": body.get("name")}


def read_offer(raw: dict) -> dict | None:
    if not isinstance(raw, dict) or any(raw.get(k) in (None, "") for k in REQUIRED):
        return None
    try:
        local = datetime.fromisoformat(raw["check_in"]).replace(tzinfo=ZoneInfo(raw["tz"]))
        posted, floor = Decimal(str(raw["posted_total"])), Decimal(str(raw["floor_total"]))
        nights = int(raw["nights"])
    except (ValueError, KeyError, TypeError, ArithmeticError):      # TypeError: a field of the wrong type, e.g. a number for a time zone
        return None
    if not 0 < floor <= posted or nights <= 0:
        return None
    return {
        "ref": raw["offer_id"],
        "status": "open" if raw.get("status", "open") == "open" else "closed",
        "direction": "sell",                        # the hotel sells: the limit is a floor
        "posted_price": posted,
        "limit_price": floor,
        "starts_at": local,
        "starts_at_raw": raw["check_in"],
        "tz": raw["tz"],
        "attrs": {k: raw[k] for k in ("room", "nights", "sleeps") if raw.get(k) is not None},
        "booked_key": raw.get("booked_key"),
        "booking_ref": raw.get("booking_ref"),
    }


def discount_schedule(direction: str, posted, limit, round_no: int, max_rounds: int) -> Decimal:
    """Half of the room in the first round, most of it in the last. The engine clamps to the floor."""
    posted, limit = Decimal(str(posted)), Decimal(str(limit))
    share = Decimal("0.5") if round_no < max_rounds else Decimal("0.8")
    return (posted + (limit - posted) * share).quantize(Decimal("1"))
