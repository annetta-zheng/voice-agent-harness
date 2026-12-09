"""The rules file is checked when it is loaded, not when a caller reaches the broken part."""

import copy
from pathlib import Path

import pytest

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
