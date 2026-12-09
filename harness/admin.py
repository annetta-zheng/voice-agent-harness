"""Owner-side setup. Runs with an owner connection (HARNESS_ADMIN_DSN), never on the call path.

    python -m harness.admin migrate                      load db/schema.sql; create the engine's login
    python -m harness.admin seed examples/sales/seed.sql
    python -m harness.admin register examples/sales/agent.yaml [tenant-id]
    python -m harness.admin init                         all three, from the environment (docker compose)

The engine's own role cannot write rulesets or settings bounds. That is why this is a separate
program with a separate credential."""

from __future__ import annotations

import os
import sys
from pathlib import Path

from psycopg import sql

from . import rules as rules_mod
from .db import admin

ROOT = Path(__file__).resolve().parent.parent
APP_ROLE = "harness_app"


def _dsn() -> str:
    dsn = os.environ.get("HARNESS_ADMIN_DSN")
    if not dsn:
        raise SystemExit("missing environment: HARNESS_ADMIN_DSN")
    return dsn


def migrate(dsn: str, app_password: str | None = None) -> str:
    with admin(dsn) as conn:
        exists = conn.execute("select 1 from information_schema.schemata where schema_name = 'harness'").fetchone()
        if not exists:
            conn.execute((ROOT / "db" / "schema.sql").read_text())
        if app_password:
            # The engine logs in as a plain member of harness_engine: no ownership, no bypass of row-level security.
            have = conn.execute("select 1 from pg_roles where rolname = %s", (APP_ROLE,)).fetchone()
            verb = sql.SQL("alter role {} login password {}") if have else sql.SQL("create role {} login password {}")
            conn.execute(verb.format(sql.Identifier(APP_ROLE), sql.Literal(app_password)))
            conn.execute(sql.SQL("grant harness_engine to {}").format(sql.Identifier(APP_ROLE)))
        conn.commit()
    return "schema already present" if exists else "schema loaded"


def seed(dsn: str, path: str) -> None:
    with admin(dsn) as conn:
        conn.execute(Path(path).read_text())
        conn.commit()


def register(dsn: str, path_or_rules, tenant_id: str) -> str:
    """Record the rules version (name + hash of the file) and sync the settings it declares.
    A value already set by the tenant is kept, clamped to the new bounds."""
    rules = path_or_rules if isinstance(path_or_rules, rules_mod.Rules) else rules_mod.load(path_or_rules)
    with admin(dsn) as conn:
        conn.execute("insert into rulesets (tenant_id, rules_version, domain, sha256) values (%s, %s, %s, %s) on conflict do nothing",
                     (tenant_id, rules.version, rules.domain, rules.sha256))
        for key, s in rules.doc["settings"].items():
            conn.execute(
                """insert into settings (tenant_id, key, value, min_value, max_value) values (%s, %s, %s, %s, %s)
                   on conflict (tenant_id, key) do update
                      set min_value = excluded.min_value, max_value = excluded.max_value,
                          value = least(greatest(settings.value, excluded.min_value), excluded.max_value)""",
                (tenant_id, key, s["default"], s["min"], s["max"]))
        conn.commit()
    return rules.version


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 2
    cmd, args = argv[0], argv[1:]
    if cmd == "migrate":
        print(migrate(_dsn(), os.environ.get("HARNESS_APP_PASSWORD")))
    elif cmd == "seed":
        seed(_dsn(), args[0])
        print("seeded", args[0])
    elif cmd == "register":
        tenant = args[1] if len(args) > 1 else os.environ.get("HARNESS_TENANT_ID")
        if not tenant:
            raise SystemExit("give a tenant id, or set HARNESS_TENANT_ID")
        print("registered", register(_dsn(), args[0], tenant))
    elif cmd == "init":
        print(migrate(_dsn(), os.environ.get("HARNESS_APP_PASSWORD")))
        for path in filter(None, os.environ.get("HARNESS_SEED", "").split(",")):
            seed(_dsn(), path.strip())
            print("seeded", path.strip())
        print("registered", register(_dsn(), os.environ["HARNESS_RULES"], os.environ["HARNESS_TENANT_ID"]))
    else:
        print(__doc__)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
