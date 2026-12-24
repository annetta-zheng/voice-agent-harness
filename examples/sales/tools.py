"""Domain code for the sales desk demo. Three functions, each named by the rules file:

    registry_lookup      is this carrier allowed to operate?
    read_load            one raw record from the system of record -> an item, or None
    concession_schedule  what to answer to a counter-offer

Nothing here touches the database or decides state. The engine does that."""

from __future__ import annotations

from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

REQUIRED = ("load_id", "origin", "destination", "equipment", "pickup_at", "pickup_tz", "posted_rate", "max_rate", "miles")


def registry_lookup(values: dict, record) -> dict:
    """Ask the registry about an MC number. A registry that does not answer is 'unavailable',
    which is not the same as 'ineligible'."""
    status, body = record.request("GET", f"/registry/{values['identifier']}")
    if status == 404:
        return {"result": "ineligible", "reason": "not_found"}
    if status != 200 or not isinstance(body, dict):
        return {"result": "unavailable"}
    if body.get("authority") != "active":
        return {"result": "ineligible", "reason": "no_authority", "key": values["identifier"], "name": body.get("name")}
    return {"result": "eligible", "key": values["identifier"], "name": body.get("name")}


def read_load(raw: dict) -> dict | None:
    """Map one load record to an item. A record with a missing or malformed field is withheld:
    half a load is never pitched."""
    if not isinstance(raw, dict) or any(raw.get(k) in (None, "") for k in REQUIRED):
        return None
    try:
        tz = ZoneInfo(raw["pickup_tz"])
        local = datetime.fromisoformat(raw["pickup_at"]).replace(tzinfo=tz)
        posted, limit = Decimal(str(raw["posted_rate"])), Decimal(str(raw["max_rate"]))
        miles = int(raw["miles"])
    except (ValueError, KeyError, TypeError, ArithmeticError):      # TypeError: a field of the wrong type, e.g. a number for a time zone
        return None
    if not 0 < posted <= limit or miles <= 0:
        return None
    return {
        "ref": raw["load_id"],
        "status": "open" if raw.get("status", "open") == "open" else "closed",
        "direction": "buy",                         # the desk buys capacity: the limit is a ceiling
        "posted_price": posted,
        "limit_price": limit,
        "starts_at": local,
        "starts_at_raw": raw["pickup_at"],
        "tz": raw["pickup_tz"],
        "attrs": {k: raw[k] for k in ("origin", "destination", "equipment", "miles", "weight_lb") if raw.get(k) is not None},
        "booked_key": raw.get("booked_key"),
        "booking_ref": raw.get("booking_ref"),
    }


SCHEDULE = (Decimal("0.35"), Decimal("0.65"), Decimal("0.85"))


def concession_schedule(direction: str, posted, limit, round_no: int, max_rounds: int) -> Decimal:
    """Our offer in a given round: a growing share of the room between the posted price and the
    limit, never all of it. The engine checks the result against the limit again."""
    posted, limit = Decimal(str(posted)), Decimal(str(limit))
    share = SCHEDULE[min(round_no, len(SCHEDULE)) - 1] if round_no < max_rounds else SCHEDULE[-1]
    offer = posted + (limit - posted) * share
    return offer.quantize(Decimal("10"), rounding=ROUND_HALF_UP) if abs(limit - posted) >= 100 else offer.quantize(Decimal("1"))
