"""Close-out. A call ends in exactly one way, and this is the only code that says which.
It runs when the platform says the call ended, and again from the orphan sweep for calls whose
end was never reported. The outcome is derived from rows, never from what the model said."""

from __future__ import annotations

from . import commit, handoff


def close_call(engine, conn, call_id: str, reason: str = "ended", transcript: str | None = None, orphan: bool = False) -> dict:
    from .engine import Journal, _is_uuid
    t = engine.tenant_id
    call = conn.execute("select * from calls where tenant_id = %s and call_id = %s for update", (t, call_id)).fetchone() \
        if _is_uuid(call_id) else None
    if call is None:
        return {"status": "not_found"}
    if call["ended_at"] is not None:
        return {"status": "closed", "outcome": call["outcome"], "had_system_failure": call["had_system_failure"]}
    j = Journal(engine, conn, str(call_id))
    holds = conn.execute("select * from holds where tenant_id = %s and call_id = %s", (t, call_id)).fetchall()
    for h in holds:
        if h["state"] == "held" and h["dispatches"] == 0:
            commit.release(engine, conn, j, h["hold_id"], h["item_id"], "never_sent")     # nothing left the building
    if any(h["state"] == "held" and h["dispatches"] == 1 for h in holds):
        j.flush()          # a booking is in flight: the reconciler settles it, then the call can close
        return {"status": "deferred", "why": "a booking request is in flight"}
    kinds = {r["kind"] for r in conn.execute("select kind from work_items where tenant_id = %s and call_id = %s", (t, call_id))}
    committed = any(h["state"] == "committed" for h in holds)
    unknown = any(h["state"] == "unknown" for h in holds)
    errors = conn.execute("select 1 from events where tenant_id = %s and call_id = %s and result = 'error' limit 1", (t, call_id)).fetchone()
    if committed:
        outcome = "committed"
    elif unknown:
        outcome = "failed"
    elif "handoff" in kinds:
        outcome = "handoff"
    elif "callback" in kinds:
        outcome = "callback"
    elif not call["verified"]:
        outcome = "not_verified"
    else:
        outcome = "abandoned" if orphan else "no_deal"
    said = (transcript or "").lower()
    claim = next((p for p in engine.rules.doc.get("closeout", {}).get("commit_claims", []) if p.lower() in said), None)
    if claim and not committed:
        # The agent told the caller it was done and the rows say it was not. A person looks at it.
        j.add("claim_without_commit", result="error", payload={"phrase": claim})
        handoff.open_work(conn, j, str(call_id), "review", f"The agent said \"{claim}\" on a call with no committed booking.",
                          role="manager", tenant_id=t)
        errors = True
    conn.execute("update calls set ended_at = now(), outcome = %s, exit_reason = %s, had_system_failure = %s, version = version + 1 "
                 "where tenant_id = %s and call_id = %s", (outcome, reason[:200], bool(errors or unknown), t, call_id))
    j.add("call_ended", payload={"outcome": outcome, "reason": reason[:200], "orphan": orphan})
    j.flush()
    return {"status": "closed", "outcome": outcome, "had_system_failure": bool(errors or unknown)}
