"""A small world for one fixture: a fresh tenant in a real PostgreSQL, the real engine logged in
as its own unprivileged role, and the mock system of record in process.

Needs two connections, the same two a deployment has:
    HARNESS_ADMIN_DSN   owner; creates the tenant, registers the rules, reads rows for assertions
    HARNESS_DSN         the engine's login, a plain member of harness_engine"""

from __future__ import annotations

import copy
import os
import re
import uuid
from pathlib import Path

from harness import admin, rules as rules_mod, workers
from harness.config import Config
from harness.db import admin as admin_conn
from harness.engine import Engine
from mock.record import LocalMailbox, LocalRecord, RecordStore

ROOT = Path(__file__).resolve().parent.parent
SEED_TENANT = re.compile(r"[0-9a-f]{8}-0000-4000-8000-000000000001")


class Lab:
    def __init__(self, example: str = "sales", settings: dict | None = None, booking_mode: str = "dry_run",
                 allowlist: tuple = ("*",), patch=None):
        self.admin_dsn, self.dsn = os.environ["HARNESS_ADMIN_DSN"], os.environ["HARNESS_DSN"]
        self.tenant_id = str(uuid.uuid4())
        folder = ROOT / "examples" / example
        path = folder / "agent.yaml"
        if patch is None:
            self.rules = rules_mod.load(path)
        else:
            doc = copy.deepcopy(rules_mod.load_doc(path))
            patch(doc)
            self.rules = rules_mod.compile_rules(doc, path)
        seed = (folder / "seed.sql").read_text()
        seed = SEED_TENANT.sub(self.tenant_id, seed)
        seed = re.sub(r"'Demo [^']*'", f"'lab {self.tenant_id[:8]}'", seed, count=1)
        with admin_conn(self.admin_dsn) as conn:
            conn.execute(seed)
            conn.commit()
        admin.register(self.admin_dsn, self.rules, self.tenant_id)
        self.set(**{"read_back_min_seconds": 0, **(settings or {})})
        self.store = RecordStore.from_file(folder / "records.json")
        cfg = Config(dsn=self.dsn, tenant_id=self.tenant_id, rules_path=str(path), code_key=b"lab-code-key",
                     recipient_allowlist=allowlist, booking_mode=booking_mode)
        self.engine = Engine(cfg, self.rules, LocalRecord(self.store), LocalMailbox(self.store))

    # -- driving a call -------------------------------------------------------------------------
    def call(self, source: str = "test") -> str:
        return self.engine.start_call(source)["call_id"]

    def tool(self, call_id: str, name: str, args: dict | None = None, **kw) -> dict:
        return self.engine.call_tool(call_id, name, args or {}, **kw)

    def end(self, call_id: str, transcript: str | None = None) -> dict:
        return self.engine.end_call(call_id, transcript)

    def last_code(self, to: str | None = None) -> str:
        """The code the caller would read from their inbox. Only the mailbox ever holds it."""
        mail = [m for m in self.store.messages(to) if m["key"].startswith("code:")]
        return re.search(r"\b(\d{4,8})\b", mail[-1]["text"]).group(1)

    def verified_call(self, key: str = "990001", source: str = "test", say_key: str | None = None) -> str:
        call = self.call(source)
        r = self.tool(call, self.first_tool("identity.verify"), self.verify_args(say_key or key))
        assert r["status"] == "ok", r
        r = self.tool(call, self.first_tool("identity.send_code"))
        assert r["status"] == "ok", r
        r = self.tool(call, self.first_tool("identity.check_code"), {"code": " ".join(self.last_code())})
        assert r["status"] == "ok" and r["stage"] != self.rules.first_stage, r
        return call

    def first_tool(self, builtin: str) -> str:
        return next(t for t, d in self.rules.tools.items() if d["handler"].get("builtin") == builtin)

    def verify_args(self, key: str) -> dict:
        tool = self.rules.tools[self.first_tool("identity.verify")]
        return {next(iter(tool["input"]["properties"])): key}

    # -- looking at the result ------------------------------------------------------------------
    def set(self, **settings) -> None:
        with admin_conn(self.admin_dsn) as conn:
            for key, value in settings.items():
                conn.execute("update settings set value = %s where tenant_id = %s and key = %s", (value, self.tenant_id, key))
            conn.commit()

    def rows(self, query: str, *params) -> list[dict]:
        """Rows of this tenant. `{t}` in the query is the tenant id."""
        with admin_conn(self.admin_dsn) as conn:
            return conn.execute(query.replace("{t}", f"'{self.tenant_id}'"), params).fetchall()

    def one(self, query: str, *params):
        rows = self.rows(query, *params)
        return next(iter(rows[0].values())) if rows else None

    def alarms(self) -> dict:
        """The three views that must always be empty."""
        return {v: self.one(f"select count(*) from {v} where tenant_id = {{t}}") for v in ("audit_gaps", "work_gaps", "stale_holds")}

    def workers(self, **ages) -> dict:
        return {"holds": workers.sweep_holds(self.engine, ages.get("holds")),
                "reconciled": workers.reconcile(self.engine, ages.get("reconcile", 0), ages.get("retry_after", 0)),
                "invocations": workers.sweep_invocations(self.engine, ages.get("invocations", 0)),
                "outbox": workers.deliver_outbox(self.engine)}

    def close(self) -> None:
        self.engine.db.close()
