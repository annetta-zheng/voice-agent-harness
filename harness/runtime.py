"""Wiring for a real process: configuration from the environment, ports over HTTP."""

from __future__ import annotations

from . import rules as rules_mod
from .config import Config
from .engine import Engine
from .ports import HttpMailbox, HttpRecord


def build_engine(cfg: Config | None = None) -> Engine:
    cfg = cfg or Config.from_env()
    if not cfg.record_url:
        raise SystemExit("missing environment: HARNESS_RECORD_URL (the system of record)")
    if not cfg.mailbox_url:
        raise SystemExit("missing environment: HARNESS_MAILBOX_URL (where codes and notices are sent)")
    return Engine(cfg, rules_mod.load(cfg.rules_path), HttpRecord(cfg.record_url), HttpMailbox(cfg.mailbox_url))
