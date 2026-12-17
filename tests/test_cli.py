"""The programs around the engine: configuration, wiring, the rules check and owner-side setup."""

import os

import pytest

from conftest import needs_db
from harness import admin, runtime, validate
from harness.config import Config, recipient_allowed

ENV = {"HARNESS_DSN": "host=nowhere", "HARNESS_TENANT_ID": "t", "HARNESS_RULES": "examples/sales/agent.yaml", "HARNESS_CODE_KEY": "k"}


def test_config_names_what_is_missing():
    with pytest.raises(SystemExit, match="HARNESS_DSN, HARNESS_TENANT_ID, HARNESS_RULES, HARNESS_CODE_KEY"):
        Config.from_env({})
    with pytest.raises(SystemExit, match="^missing environment: HARNESS_CODE_KEY$"):
        Config.from_env({k: v for k, v in ENV.items() if k != "HARNESS_CODE_KEY"})


def test_config_defaults_are_the_safe_ones():
    cfg = Config.from_env(ENV)
    assert cfg.booking_mode == "dry_run" and cfg.api_key is None and cfg.recipient_allowlist == ()
    cfg = Config.from_env({**ENV, "BOOKING_MODE": "real", "HARNESS_API_KEY": "x", "HARNESS_ENV": "prod", "UNRELATED": "1",
                           "HARNESS_RECIPIENT_ALLOWLIST": " @Demo.example , ops@x.example ,, "})
    assert cfg.recipient_allowlist == ("@demo.example", "ops@x.example")
    assert cfg.env == {"BOOKING_MODE": "real", "HARNESS_ENV": "prod"} and cfg.api_key == "x"


@pytest.mark.parametrize("address,allowlist,expected", [
    ("a@b.example", (), False),                              # an empty list is nobody
    ("a@b.example", ("*",), True),
    ("A@B.example", ("a@b.example",), True),
    ("a@b.example", ("@b.example",), True),
    ("a@evil-b.example", ("@b.example",), False),
    ("a@b.example", (".example",), True),
    ("a@b.example.com", (".example",), False),
    ("xa@b.example", ("a@b.example",), False),              # a full address is exact, never a suffix
    ("a@b.example", ("b.example",), False),                  # a bare domain is not a pattern: write "@b.example"
])
def test_recipient_allowlist(address, allowlist, expected):
    assert recipient_allowed(address, allowlist) is expected


def test_a_process_without_its_outside_addresses_does_not_start():
    with pytest.raises(SystemExit, match="HARNESS_RECORD_URL"):
        runtime.build_engine(Config.from_env(ENV))
    with pytest.raises(SystemExit, match="HARNESS_MAILBOX_URL"):
        runtime.build_engine(Config.from_env({**ENV, "HARNESS_RECORD_URL": "http://record.example"}))


@needs_db
def test_a_process_is_wired_from_its_configuration(lab):
    import dataclasses
    cfg = dataclasses.replace(lab.engine.cfg, record_url="http://record.example", mailbox_url="http://mail.example/hook")
    engine = runtime.build_engine(cfg)
    try:
        assert engine.rules.version == lab.rules.version and engine.start_call()["stage"] == "verify"
    finally:
        engine.db.close()


@needs_db
def test_an_engine_refuses_rules_nobody_registered(lab):
    import dataclasses
    from harness.engine import Engine
    with pytest.raises(SystemExit, match="does not exist"):
        Engine(dataclasses.replace(lab.engine.cfg, tenant_id="00000000-0000-4000-8000-00000000dead"), lab.rules, None, None)
    from harness import rules as rules_mod
    other = rules_mod.load("examples/clinic/agent.yaml")
    with pytest.raises(SystemExit, match="is not registered for this tenant"):
        Engine(lab.engine.cfg, other, None, None)


def test_validate_reports_each_file(tmp_path, capsys):
    good = ["examples/sales/agent.yaml", "examples/clinic/agent.yaml", "examples/hotel/agent.yaml"]
    assert validate.main(good) == 0
    out = capsys.readouterr().out
    assert out.count(": ok (") == 3
    broken = tmp_path / "agent.yaml"
    broken.write_text(open(good[0]).read().replace("tools: [find_items, evaluate_offer,", "tools: [find_things, evaluate_offer,"))
    assert validate.main([good[0], str(broken)]) == 1
    out = capsys.readouterr().out
    assert f"{broken}: " in out and "problem(s)" in out and "find_things" in out


def test_admin_without_a_command_prints_its_help(capsys, monkeypatch):
    assert admin.main([]) == 2 and admin.main(["drop-everything"]) == 2
    assert "python -m harness.admin migrate" in capsys.readouterr().out
    monkeypatch.delenv("HARNESS_ADMIN_DSN", raising=False)
    with pytest.raises(SystemExit, match="HARNESS_ADMIN_DSN"):
        admin.main(["migrate"])


@needs_db
def test_admin_setup_is_safe_to_repeat(lab, tmp_path, capsys, monkeypatch):
    monkeypatch.delenv("HARNESS_APP_PASSWORD", raising=False)       # leave the engine's login as it is
    monkeypatch.delenv("HARNESS_TENANT_ID", raising=False)
    assert admin.main(["migrate"]) == 0
    assert "schema already present" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="tenant id"):
        admin.main(["register", "examples/sales/agent.yaml"])
    # A tenant's own setting survives a new registration, clamped to the bounds of the rules.
    lab.set(max_rounds=2)
    assert admin.main(["register", "examples/sales/agent.yaml", lab.tenant_id]) == 0
    assert f"registered {lab.rules.version}" in capsys.readouterr().out
    assert lab.one("select value from settings where tenant_id = {t} and key = 'max_rounds'") == 2
    assert lab.one("select count(*) from rulesets where tenant_id = {t}") == 1
    seed = tmp_path / "seed.sql"
    name = f"seeded {lab.tenant_id[:8]}"
    seed.write_text(f"update harness.tenants set name = '{name}' where tenant_id = '{lab.tenant_id}';")
    monkeypatch.setenv("HARNESS_SEED", f"{seed}, {seed}")
    monkeypatch.setenv("HARNESS_RULES", "examples/sales/agent.yaml")
    monkeypatch.setenv("HARNESS_TENANT_ID", lab.tenant_id)
    assert admin.main(["init"]) == 0 and admin.main(["seed", str(seed)]) == 0
    assert capsys.readouterr().out.count("seeded") == 3
    assert lab.one("select name from tenants where tenant_id = {t}") == name
    assert os.environ["HARNESS_TENANT_ID"] == lab.tenant_id
