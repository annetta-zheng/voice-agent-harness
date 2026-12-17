"""Configuration from the environment. Secrets and addresses come from here and nowhere else;
behaviour comes from the rules file; tunable numbers live in the settings table."""

from __future__ import annotations

import os
from dataclasses import dataclass, field


ENV_VISIBLE = ("BOOKING_MODE", "HARNESS_ENV")     # the only environment a rules file's expressions can read


@dataclass(frozen=True)
class Config:
    dsn: str                              # the engine's own login: a member of harness_engine, no more
    tenant_id: str
    rules_path: str
    code_key: bytes                       # keys the hash of one-time codes
    record_url: str | None = None         # the system of record
    mailbox_url: str | None = None        # where codes and notices are sent
    recipient_allowlist: tuple[str, ...] = ()      # empty means nobody
    booking_mode: str = "dry_run"         # 'real' lets a live call commit for real
    api_key: str | None = None            # bearer token the adapter must present, if set
    env: dict = field(default_factory=dict)

    @staticmethod
    def from_env(environ: dict | None = None) -> "Config":
        e = dict(os.environ if environ is None else environ)
        missing = [k for k in ("HARNESS_DSN", "HARNESS_TENANT_ID", "HARNESS_RULES", "HARNESS_CODE_KEY") if not e.get(k)]
        if missing:
            raise SystemExit(f"missing environment: {', '.join(missing)}")
        allow = tuple(a.strip().lower() for a in e.get("HARNESS_RECIPIENT_ALLOWLIST", "").split(",") if a.strip())
        return Config(
            dsn=e["HARNESS_DSN"], tenant_id=e["HARNESS_TENANT_ID"], rules_path=e["HARNESS_RULES"],
            code_key=e["HARNESS_CODE_KEY"].encode(), record_url=e.get("HARNESS_RECORD_URL") or None,
            mailbox_url=e.get("HARNESS_MAILBOX_URL") or None, recipient_allowlist=allow,
            booking_mode=e.get("BOOKING_MODE", "dry_run"), api_key=e.get("HARNESS_API_KEY") or None,
            env={k: v for k, v in e.items() if k in ENV_VISIBLE},
        )


def recipient_allowed(address: str, allowlist: tuple[str, ...]) -> bool:
    """'*' is everyone (production). '@domain' or '.suffix' matches the end. Anything else is exact."""
    address = address.lower()
    for entry in allowlist:
        if entry == "*" or address == entry:
            return True
        if entry[0] in "@." and address.endswith(entry):
            return True
    return False
