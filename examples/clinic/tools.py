"""Domain code for the clinic demo. Two functions, each named by the rules file:

    match_patient   does a name and a date of birth match exactly one patient record?
    read_slot       one raw record from the scheduling system -> an item, or None

No clinical detail passes through here or is stored by the harness: it books a slot."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

REQUIRED = ("slot_id", "provider", "visit_type", "starts_at", "tz")


def match_patient(values: dict, record) -> dict:
    """Exactly one match is a patient. No match and several matches are both 'not found':
    the caller is never told which, and a near miss opens nobody's record."""
    status, body = record.request("POST", "/patients/match", json={"full_name": values["full_name"],
                                                                   "date_of_birth": values["date_of_birth"]})
    if status == 404:
        return {"result": "ineligible", "reason": "not_found"}
    if status != 200 or not isinstance(body, dict) or not body.get("patient_id"):
        return {"result": "unavailable"}
    return {"result": "eligible", "key": body["patient_id"], "name": body.get("full_name")}


def read_slot(raw: dict) -> dict | None:
    if not isinstance(raw, dict) or any(raw.get(k) in (None, "") for k in REQUIRED):
        return None
    try:
        local = datetime.fromisoformat(raw["starts_at"]).replace(tzinfo=ZoneInfo(raw["tz"]))
    except (ValueError, KeyError, TypeError):      # TypeError: a field of the wrong type, e.g. a number for a time zone
        return None
    return {
        "ref": raw["slot_id"],
        "status": "open" if raw.get("status", "open") == "open" else "closed",
        "direction": "none",                        # nothing to negotiate: no price, no limit
        "starts_at": local,
        "starts_at_raw": raw["starts_at"],
        "tz": raw["tz"],
        "attrs": {k: raw[k] for k in ("provider", "visit_type", "minutes", "location") if raw.get(k) is not None},
        "booked_key": raw.get("booked_key"),
        "booking_ref": raw.get("booking_ref"),
    }
