"""The rules file is checked when it is loaded, not when a caller reaches the broken part."""

import copy
import shutil
from pathlib import Path

import pytest
from conftest import needs_db

from harness import rules

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = sorted((ROOT / "examples").glob("*/agent.yaml"))


def broken(change):
    path = ROOT / "examples" / "sales" / "agent.yaml"
    doc = copy.deepcopy(rules.load_doc(path))
    change(doc)
    return lambda: rules.compile_rules(doc, path)


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.parent.name)
def test_examples_load(path):
    r = rules.load(path)
    assert r.version.startswith(r.doc["agent"]["name"] + "@")
    assert r.commit_tool in r.tools
    assert r.first_stage in r.doc["stages"]


def test_three_domains_one_engine():
    domains = {rules.load(p).domain for p in EXAMPLES}
    assert len(EXAMPLES) == 3 and len(domains) == 3


def test_the_version_is_the_content():
    """A call is pinned to name@hash. Any change to the file is a new version."""
    path = ROOT / "examples" / "sales" / "agent.yaml"
    doc = copy.deepcopy(rules.load_doc(path))
    before = rules.compile_rules(copy.deepcopy(doc), path).version
    assert rules.compile_rules(copy.deepcopy(doc), path).version == before
    doc["tools"]["find_items"]["filler"] = "Hold on."
    assert rules.compile_rules(doc, path).version != before


@pytest.mark.parametrize("change", [
    lambda d: d["tools"]["commit"].update(effect="maybe"),                                  # an effect that does not exist
    lambda d: d["tools"]["find_items"]["handler"].update(http="FETCH /loads"),               # not an HTTP method
    lambda d: d["policies"].append({"id": "x", "require": {"tools": ["no_such_tool"], "when": "call.verified == true", "reason": "x"}}),
    lambda d: d["policies"].append({"id": "y", "deny_when": {"tools": ["commit"], "when": "call.verified ==", "reason": "y"}}),
    lambda d: d["stages"].pop(next(iter(d["stages"]))),                                      # the first stage is gone
    lambda d: d.pop("identity"),
    lambda d: d["heard"]["fields"].update({"evaluate_offer.amount": {"kind": "telepathy"}}),
    lambda d: d.update(surprise=True),                                                       # unknown top-level key
], ids=["effect", "http_method", "unknown_tool", "bad_expression", "missing_stage", "no_identity", "heard_kind", "unknown_key"])
def test_a_broken_file_does_not_load(change):
    with pytest.raises(rules.RulesError):
        broken(change)()


# -- a name the engine would read as null is an error when the file is loaded, not a silent no-op ----------

def policy(doc, kind):
    return next(p[kind] for p in doc["policies"] if kind in p)


@pytest.mark.parametrize("change, says", [
    (lambda d: policy(d, "require").update(when="call.verifed == true"), "call.verifed"),              # a typo in a column
    (lambda d: policy(d, "deny_when").update(when="call.registry_results != 'eligible'"), "call.registry_results"),
    (lambda d: policy(d, "deny_when").update(when="settings.max_round > 2"), "settings.max_round"),      # not a declared setting
    (lambda d: policy(d, "deny_when").update(when="env.BOOKING_MOD == 'real'"), "env.BOOKING_MOD"),
    (lambda d: policy(d, "deny_when").update(when="args.no_such_argument == 'x'"), "args.no_such_argument"),
    (lambda d: policy(d, "deny_when").update(when="tool.name == 'commit'"), "tool.name"),                # tool is a name, it has no parts
    (lambda d: policy(d, "deny_when").update(when="result.status == 'ok'"), "result"),                   # there is no result before the tool ran
    (lambda d: d["events"]["booking_confirmed"].update(when="tool == 'commit' && result.reson == 'booked'"), "result.reson"),
    (lambda d: d["stages"]["verify"].update(exit_when="call.verified == true && args.code == '1'"), "args"),   # a stage exit sees no arguments
    (lambda d: policy(d, "commit_guard").update(dry_run_unless="env.BOOKING_MODE == 'real' && call.verified == true"), "call.verified"),
    (lambda d: policy(d, "commit_guard").update(dry_run_unless="settings.daily_live_cap > 0"), "settings"),
], ids=["call_column", "call_column_2", "setting", "env", "argument", "tool_part", "result_too_early", "result_key",
        "exit_sees_no_args", "guard_sees_only_source", "guard_sees_no_settings"])
def test_an_expression_that_reads_what_is_not_there_does_not_load(change, says):
    with pytest.raises(rules.RulesError) as caught:
        broken(change)()
    assert says in str(caught.value)


@pytest.mark.parametrize("text", [
    "call.verified == true && call.stage in ['verify', 'sales']",
    "subject.any_attribute_the_registry_gave == 'x' && subject.has_contact == true",      # a subject's attributes are the domain's
    "args.origin == 'Dallas' || args.amount > 100",                                        # an argument of one of the policy's tools
    "settings.max_rounds >= 1 && env.HARNESS_ENV != 'production'",
    "tool in ['find_items', 'commit']",
])
def test_an_expression_that_reads_what_is_there_loads(text):
    def change(d):
        d["policies"].append({"id": "extra", "deny_when": {"tools": ["find_items", "evaluate_offer"], "when": text, "reason": "extra"}})
    assert broken(change)().policy("deny_when")


def test_a_result_can_be_read_into_its_data():
    broken(lambda d: d["events"]["booking_confirmed"].update(when="tool == 'commit' && result.data.booking_ref != null"))()


def test_the_names_an_expression_may_read_are_the_ones_the_engine_gives_it():
    """The lists in rules.py are a copy of three other places. This is what keeps the copies honest."""
    from harness import config
    from harness.envelope import envelope
    assert rules.RESULT_FIELDS == set(envelope("ok"))
    assert rules.ENV_FIELDS == set(config.ENV_VISIBLE)
    schema = (ROOT / "db" / "schema.sql").read_text()
    table = schema.split("create table calls (", 1)[1].split("\n);", 1)[0]
    columns = set()
    for line in table.splitlines():
        m = __import__("re").match(r"  ([a-z_]+)\s+(uuid|text|boolean|timestamptz|integer|bigint)\b", line)
        if m:
            columns.add(m.group(1))
    assert rules.CALL_FIELDS == columns and "verified" in columns and len(columns) > 15


def test_a_read_back_with_no_lifetime_does_not_load():
    """Before this the file loaded and the first commit raised KeyError: a yes must have an age limit."""
    with pytest.raises(rules.RulesError) as caught:
        broken(lambda d: policy(d, "confirm_before").pop("expires"))()
    assert "expires" in str(caught.value)


@pytest.mark.parametrize("change, says", [
    (lambda d: policy(d, "bounded_rounds")["strategy"].update(python="examples.sales.tools:no_such_schedule"), "no_such_schedule"),
    (lambda d: policy(d, "bounded_rounds")["strategy"].update(python="examples.sales.no_such_module:concession_schedule"), "no_such_module"),
    (lambda d: d["identity"]["registry"].update(python="examples.sales.tools:REQUIRED"), "REQUIRED is not a function"),
    (lambda d: d["items"]["validate"].update(python="examples.sales.tools:read_lode"), "read_lode"),
    (lambda d: d["tools"]["find_items"].update(handler={"python": "examples.sales.tools:serch"}), "serch"),
], ids=["strategy_function", "strategy_module", "registry", "validate", "tool_handler"])
def test_a_function_that_is_not_there_does_not_load(change, says):
    with pytest.raises(rules.RulesError) as caught:
        broken(change)()
    assert says in str(caught.value)


def test_the_validator_names_every_problem_and_exits_nonzero(tmp_path, capsys):
    import yaml
    from harness import validate
    doc = copy.deepcopy(rules.load_doc(ROOT / "examples" / "sales" / "agent.yaml"))
    policy(doc, "require").update(when="call.verifed == true")
    policy(doc, "bounded_rounds")["strategy"].update(python="examples.sales.tools:no_such_schedule")
    bad = tmp_path / "agent.yaml"
    bad.write_text(yaml.safe_dump(doc, sort_keys=False))
    assert validate.main([str(bad)]) == 1
    out = capsys.readouterr().out
    # The file was copied without the instructions it names: those are problems too, each named with its place.
    assert "5 problem(s)" in out and "call.verifed" in out and "no_such_schedule" in out
    assert "agent.instructions: no file prompts/agent.md" in out and "stages.sales.instructions: no file prompts/sales.md" in out
    shutil.copytree(ROOT / "examples" / "sales" / "prompts", tmp_path / "prompts")
    assert validate.main([str(bad)]) == 1
    assert "2 problem(s)" in capsys.readouterr().out
    assert validate.main([str(ROOT / "examples" / "sales" / "agent.yaml")]) == 0


# -- a key in the file does something, or it is not in the format -------------------------------------

class _Spy:
    def __init__(self):
        self.timeouts = []

    def request(self, method, path, json=None, timeout=3.0, headers=None):
        self.timeouts.append(timeout)
        return 404, None


def test_a_function_is_handed_the_record_with_the_timeout_its_rules_line_gives():
    from harness import ports
    spy = _Spy()
    ports.timed(spy, {"python": "x:y", "timeout_ms": 1500}).request("GET", "/registry/1")
    ports.timed(spy, {"python": "x:y", "timeout_ms": 1500}).request("GET", "/registry/1", timeout=0.2)    # the function's own choice wins
    assert spy.timeouts == [1.5, 0.2]
    assert ports.timed(spy, {"python": "x:y"}) is spy                                                     # no line, no wrapper


@needs_db
def test_the_registry_lookup_runs_with_the_timeout_in_the_rules_file(lab):
    assert lab.rules.doc["identity"]["registry"]["timeout_ms"] == 3000
    lab.rules.doc["identity"]["registry"]["timeout_ms"] = 1234
    seen = []
    real = lab.engine.record.request
    lab.engine.record.request = lambda method, path, json=None, timeout=3.0, headers=None: (
        seen.append((path, timeout)), real(method, path, json=json, timeout=timeout, headers=headers))[1]
    call = lab.engine.start_call("test")["call_id"]
    lab.tool(call, "verify_subject", {"identifier": "990001"})
    assert [t for p, t in seen if p.startswith("/registry/")] == [1.234]


@pytest.mark.parametrize("change", [
    lambda d: d["items"]["validate"].update(timeout_ms=1000),
    lambda d: policy(d, "bounded_rounds")["strategy"].update(timeout_ms=1000),
], ids=["validate", "strategy"])
def test_a_timeout_on_a_function_that_calls_nothing_does_not_load(change):
    with pytest.raises(rules.RulesError) as caught:
        broken(change)()
    assert "timeout_ms" in str(caught.value)
