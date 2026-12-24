"""The identity gate. A caller reaches an item only after two things that the caller cannot do
alone: the registry says the subject may operate, and a one-time code sent to the subject's
contact comes back on this call.

    identity.verify      registry lookup; binds the call to a subject
    identity.send_code   sends a code to the contact on file (or to a confirmed spoken address)
    identity.check_code  compares; three wrong tries lock the challenge

The code exists in memory for the length of one send. The database holds a keyed hash."""

from __future__ import annotations

import hashlib
import hmac
import secrets

from . import handoff, speak
from .config import recipient_allowed
from .envelope import envelope
from .handler import Handler
from .ports import DeliveryError, RecordError, timed
from .rules import CODE_CAP, seconds

MAX_REGISTRY_CHECKS = 5


def code_hash(key: bytes, call_id: str, code: str) -> bytes:
    return hmac.new(key, f"{call_id}:{code}".encode(), hashlib.sha256).digest()


def verified_contact(conn, tenant_id: str, call_id: str) -> str | None:
    row = conn.execute("select destination from challenges where tenant_id = %s and call_id = %s and status = 'verified'",
                       (tenant_id, call_id)).fetchone()
    return row["destination"] if row else None


class Verify(Handler):
    has_outside = True

    def precheck(self, conn, ctx):
        if ctx.call["verified"]:
            return envelope("rejected", "already_verified")
        t = ctx.engine.tenant_id
        if conn.execute("select 1 from challenges where tenant_id = %s and call_id = %s limit 1", (t, ctx.call_id)).fetchone():
            return envelope("rejected", "already_checked", say="I've already sent a code for this call. Read it to me when you have it.")
        checks = conn.execute("select count(*) as n from events where tenant_id = %s and call_id = %s and type = 'registry_checked'",
                              (t, ctx.call_id)).fetchone()["n"]
        if checks >= MAX_REGISTRY_CHECKS:
            return envelope("rejected", "too_many_attempts", say="I wasn't able to verify that. I can have someone call you back.")
        return None

    def outside(self, ctx):
        registry = ctx.rules.doc["identity"]["registry"]
        try:
            return ctx.rules.resolve(registry)(dict(ctx.values), timed(ctx.engine.record, registry))
        except RecordError:
            return {"result": "unavailable"}

    def apply(self, conn, j, ctx, out):
        t, result = ctx.engine.tenant_id, out["result"]
        kind = ctx.rules.doc["identity"]["subject"]
        subject = None
        if result != "unavailable" and out.get("key"):
            subject = conn.execute(
                """insert into subjects (tenant_id, kind, external_key, display_name) values (%s, %s, %s, %s)
                   on conflict (tenant_id, kind, external_key) do update set display_name = coalesce(subjects.display_name, excluded.display_name)
                   returning *""", (t, kind, str(out["key"]), out.get("name"))).fetchone()
        reason = out.get("reason")
        if result == "eligible" and subject is None:
            result, reason = "ineligible", "no_subject"
        if result == "eligible" and subject["status"] == "blocked":
            result, reason = "ineligible", "blocked"          # the registry says yes; this tenant says no
        conn.execute("update calls set subject_id = %s, registry_result = %s, registry_checked_at = now() where tenant_id = %s and call_id = %s",
                     (subject["subject_id"] if subject else None, result, t, ctx.call_id))
        j.add("registry_checked", tool=ctx.tool, key=ctx.key, payload={"result": result, "reason": reason})
        if result == "unavailable":
            return envelope("failed", "registry_unavailable",
                            say="I can't reach the registry right now. I can try again in a moment, or have someone call you back.")
        if result == "ineligible":
            return envelope("rejected", "not_eligible", data={"why": reason},
                            say="I'm not able to verify that number, so I can't go further on this call. I can have someone call you back.")
        name = subject["display_name"] or f"that {kind}"
        if subject["contact_email"]:
            masked = speak.mask_email(subject["contact_email"])
            return envelope("ok", "eligible", data={"subject": name, "contact_on_file": True, "contact": masked},
                            say=f"I found {name}. To verify you I'll send a one-time code to the address on file, {masked}.")
        return envelope("ok", "eligible", data={"subject": name, "contact_on_file": False},
                        ask=f"I found {name}, but I don't have a contact on file. What email address should I send a one-time code to?")


class SendCode(Handler):
    has_outside = True
    claims_first = True          # the send is an outside write: take the ledger row before it

    def precheck(self, conn, ctx):
        t, subject = ctx.engine.tenant_id, ctx.subject
        if ctx.call["verified"]:
            return envelope("rejected", "already_verified")
        if subject is None:
            return envelope("rejected", "not_eligible")
        if subject["contact_email"]:
            ctx.req.args.pop("destination", None)      # a spoken address never replaces the one on file
            ctx.values.pop("destination", None)
        elif not ctx.req.args.get("destination"):
            return envelope("needs_clarification", "destination_needed", ask="What email address should I send the code to?")
        sends = conn.execute("select count(*) as n from challenges where tenant_id = %s and call_id = %s", (t, ctx.call_id)).fetchone()["n"]
        if sends >= min(CODE_CAP, int(ctx.settings.get("code_max_sends", CODE_CAP))):
            ctx._cache["handoff"] = "Reached the limit of one-time codes for one call without verifying."
            return envelope("handoff", "too_many_codes", say="I've sent as many codes as I can on one call. Let me get a person to help.")
        limit = ctx.rules.policy("attempt_limit")
        if limit and "lockout" in limit:
            locked = conn.execute(
                """select 1 from challenges ch join calls c using (tenant_id, call_id)
                    where ch.tenant_id = %s and c.subject_id = %s and ch.status = 'locked'
                      and ch.created_at > now() - make_interval(secs => %s) limit 1""",
                (t, subject["subject_id"], seconds(limit["lockout"]))).fetchone()
            if locked:
                return envelope("rejected", "locked_out", say="Too many wrong codes were entered for this account. Please try again later, "
                                                              "or I can have someone call you back.")
        ctx._cache["sends"] = sends
        return None

    def check(self, conn, ctx):
        subject = ctx.subject
        if subject["contact_email"]:
            dest, source = subject["contact_email"], "on_file"
        else:
            dest, source = ctx.values["destination"], "self_asserted"
        if not recipient_allowed(dest, ctx.engine.cfg.recipient_allowlist):
            return envelope("rejected", "recipient_not_allowed", say="I'm not able to send a code to that address from this line.")
        ctx._cache["dest"] = (dest, source)
        return None

    def outside(self, ctx):
        dest, _ = ctx._cache["dest"]
        n = int(ctx.rules.doc["identity"]["code"]["digits"])
        code = "".join(secrets.choice("0123456789") for _ in range(n))
        try:
            ctx.engine.mailbox.deliver(dest, "Your verification code",
                                       f"Your one-time code is {code}. It expires soon. If you did not ask for it, ignore this message.",
                                       f"code:{ctx.call_id}:{ctx.key}")
        except DeliveryError:
            return {"sent": False}
        return {"sent": True, "hmac": code_hash(ctx.engine.cfg.code_key, ctx.call_id, code)}

    def apply(self, conn, j, ctx, out):
        t = ctx.engine.tenant_id
        dest, source = ctx._cache["dest"]
        if not out["sent"]:
            j.add("code_sent", tool=ctx.tool, key=ctx.key, result="error", payload={"sent": False})
            return envelope("failed", "code_send_failed", say="I couldn't send the code just now. I can try again, or have someone call you back.")
        conn.execute("update challenges set status = 'superseded' where tenant_id = %s and call_id = %s and status = 'pending'", (t, ctx.call_id))
        send_no = conn.execute("select count(*) as n from challenges where tenant_id = %s and call_id = %s", (t, ctx.call_id)).fetchone()["n"] + 1
        heard_id = ctx.heard_ids.get("destination") if source == "self_asserted" else None
        conn.execute(
            """insert into challenges (tenant_id, call_id, destination, destination_source, destination_heard_id, destination_heard_status,
                                       code_hmac, send_no, expires_at)
               values (%s, %s, %s, %s, %s, %s, %s, %s, now() + make_interval(secs => %s))""",
            (t, ctx.call_id, dest, source, heard_id, "confirmed" if heard_id else None, out["hmac"], send_no,
             seconds(ctx.rules.doc["identity"]["code"]["ttl"])))
        masked = speak.mask_email(dest)
        j.add("code_sent", tool=ctx.tool, key=ctx.key, payload={"send_no": send_no, "to": masked, "source": source})
        if source == "self_asserted":
            handoff.open_work(conn, j, ctx, "review", "The caller gave a contact address by voice. Vet it before it goes on file.", role="manager")
        digits = ctx.rules.doc["identity"]["code"]["digits"]
        return envelope("ok", "code_sent", data={"sent_to": masked, "send_no": send_no},
                        say=f"I've sent a {digits} digit code to {masked}. Read it to me when you have it.")


class CheckCode(Handler):
    def check(self, conn, ctx):
        if ctx.call["verified"]:
            return envelope("rejected", "already_verified")
        pending = conn.execute("select 1 from challenges where tenant_id = %s and call_id = %s and status = 'pending'",
                               (ctx.engine.tenant_id, ctx.call_id)).fetchone()
        if pending is None:
            locked = conn.execute("select 1 from challenges where tenant_id = %s and call_id = %s and status = 'locked'",
                                  (ctx.engine.tenant_id, ctx.call_id)).fetchone()
            if locked:
                return envelope("rejected", "locked_out", say="That was too many wrong codes, so I can't verify you on this call. "
                                                              "I can have someone call you back.")
            return envelope("rejected", "no_code_pending", say="I don't have a code waiting for this call. I can send one now.")
        return None

    def apply(self, conn, j, ctx, out):
        t = ctx.engine.tenant_id
        ch = conn.execute("select *, expires_at < now() as expired from challenges where tenant_id = %s and call_id = %s and status = 'pending' for update",
                          (t, ctx.call_id)).fetchone()
        if ch is None:
            return envelope("rejected", "no_code_pending", say="I don't have a code waiting for this call. I can send one now.")
        if ch["expired"]:
            conn.execute("update challenges set status = 'expired' where tenant_id = %s and challenge_id = %s", (t, ch["challenge_id"]))
            j.add("code_checked", tool=ctx.tool, key=ctx.key, payload={"ok": False, "why": "expired"})
            return envelope("rejected", "code_expired", say="That code has expired. I can send you a new one.")
        limit = ctx.rules.policy("attempt_limit")
        cap = min(CODE_CAP, int(ctx.rules.number(limit["max"], ctx.settings) if limit else ctx.settings.get("code_max_attempts", CODE_CAP)))
        given = code_hash(ctx.engine.cfg.code_key, ctx.call_id, str(ctx.values.get("code", "")))
        if not hmac.compare_digest(given, bytes(ch["code_hmac"])):
            attempts = ch["attempts"] + 1
            locked = attempts >= cap
            conn.execute("update challenges set attempts = %s, status = %s where tenant_id = %s and challenge_id = %s",
                         (attempts, "locked" if locked else "pending", t, ch["challenge_id"]))
            j.add("code_checked", tool=ctx.tool, key=ctx.key, payload={"ok": False, "attempts": attempts, "locked": locked})
            if locked:
                return envelope("rejected", "locked_out", say="That's too many wrong codes, so I can't verify you on this call. "
                                                              "I can have someone call you back.")
            return envelope("rejected", "wrong_code", data={"attempts_left": cap - attempts},
                            say="That code doesn't match. Could you read it to me once more?")
        # Order matters: the call may only point at a challenge that already says 'verified'.
        conn.execute("update challenges set status = 'verified' where tenant_id = %s and challenge_id = %s", (t, ch["challenge_id"]))
        conn.execute("update calls set verified_at = now(), verified_challenge_id = %s, verified_challenge_status = 'verified' "
                     "where tenant_id = %s and call_id = %s", (ch["challenge_id"], t, ctx.call_id))
        j.add("code_checked", tool=ctx.tool, key=ctx.key, payload={"ok": True})
        j.add("verified", payload={"source": ch["destination_source"]})
        return envelope("ok", "verified", say="Thank you, you're verified.")
