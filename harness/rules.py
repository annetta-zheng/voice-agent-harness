"""The rules file: loaded once, checked twice (JSON Schema, then cross-references), and compiled
into what the engine reads on every tool call. A call is pinned to the version it started with."""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import string
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

from . import expr

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema" / "agent.schema.json"
EXPR_ROOTS = {"call", "subject", "args", "result", "settings", "env", "tool"}
ITEM_PLACEHOLDERS = {"ref", "price", "starts_at"}
RESERVED_ARGS = {"caller_confirmation"}
SETTINGS_THE_ENGINE_READS = {"duplicate_window_seconds", "read_back_min_seconds", "hold_sweep_after_seconds",
                             "code_max_attempts", "code_max_sends"}
_UNITS = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400}


class RulesError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


def seconds(duration: str) -> float:
    m = re.fullmatch(r"(\d+)(ms|s|m|h|d)", duration)
    if not m:
        raise ValueError(f"bad duration {duration!r}")
    return int(m.group(1)) * _UNITS[m.group(2)]


def placeholders(template: str) -> set[str]:
    return {name for _, name, _, _ in string.Formatter().parse(template) if name}


def cross_checks(doc: dict) -> list[str]:
    """What a JSON Schema cannot say: every name that is used must exist, and the gate must hold."""
    out: list[str] = []
    tools, stages = doc["tools"], doc["stages"]
    settings = set(doc["settings"])
    stage_names = list(stages)
    first = stage_names[0]

    def setting_ref(value, where):
        if isinstance(value, str) and value.split(".", 1)[1] not in settings:
            out.append(f"{where}: unknown setting {value}")

    def check_expr(text, where):
        try:
            unknown = expr.names(text) - EXPR_ROOTS
        except expr.ExprError as exc:
            out.append(f"{where}: {exc}")
            return
        if unknown:
            out.append(f"{where}: unknown name {sorted(unknown)} (roots are {sorted(EXPR_ROOTS)})")

    for missing in sorted(SETTINGS_THE_ENGINE_READS - settings):
        out.append(f"settings: the engine reads {missing}; declare it with its bounds")
    for name, s in doc["settings"].items():
        if not s["min"] <= s["default"] <= s["max"]:
            out.append(f"settings.{name}: default is outside its bounds")

    for name, stage in stages.items():
        for t in stage["tools"]:
            if t not in tools:
                out.append(f"stages.{name}: unknown tool {t}")
        if "next" in stage and stage["next"] not in stages:
            out.append(f"stages.{name}: unknown next stage {stage['next']}")
        if ("next" in stage) != ("exit_when" in stage):
            out.append(f"stages.{name}: exit_when and next come together")
        if "exit_when" in stage:
            check_expr(stage["exit_when"], f"stages.{name}.exit_when")
    if stages[first].get("exit_when", "").replace(" ", "") not in ("call.verified", "call.verified==true"):
        out.append(f"stages.{first}: the first stage is the gate; its exit_when must be `call.verified == true`")
    staged = {t for s in stages.values() for t in s["tools"]}
    for t in tools:
        if t not in staged:
            out.append(f"tools.{t}: not listed in any stage, so it can never be called")

    irreversible = [t for t, d in tools.items() if d["effect"] == "irreversible"]
    if len(irreversible) > 1:
        out.append(f"tools: more than one irreversible tool ({', '.join(irreversible)}); v0 runs one commit path")
    guards = {}
    for p in doc["policies"]:
        kind = next(k for k in p if k != "id")
        body = p[kind]
        where = f"policies.{p['id']}"
        for t in body.get("tools", []) + ([body["tool"]] if "tool" in body else []):
            if t not in tools:
                out.append(f"{where}: unknown tool {t}")
        for key in ("when", "dry_run_unless"):
            if key in body:
                check_expr(body[key], f"{where}.{key}")
        for key in ("max", "max_rounds", "daily_cap"):
            if key in body:
                setting_ref(body[key], f"{where}.{key}")
        if kind in ("commit_guard", "confirm_before", "bounded_rounds"):
            if kind in guards:
                out.append(f"{where}: a second {kind} policy; v0 takes one")
            guards[kind] = body
        if kind in ("commit_guard", "confirm_before") and body.get("tool") in tools and tools[body["tool"]]["effect"] != "irreversible":
            out.append(f"{where}: {body['tool']} is not the irreversible tool")
        if kind == "bounded_rounds" and tools.get(body["tool"], {}).get("handler", {}).get("builtin") != "rounds.evaluate":
            out.append(f"{where}: {body['tool']} must use the builtin rounds.evaluate")
    if irreversible:
        for kind in ("commit_guard", "confirm_before"):
            if kind not in guards:
                out.append(f"policies: {irreversible[0]} is irreversible and has no {kind} policy")
        if "http" not in tools[irreversible[0]]["handler"] and "python" not in tools[irreversible[0]]["handler"]:
            out.append(f"tools.{irreversible[0]}: an irreversible tool needs an http or python handler")

    gated = set(irreversible)
    for name, t in tools.items():
        handler = t["handler"]
        if t.get("returns") == "items" or handler.get("builtin") == "rounds.evaluate":
            gated.add(name)
        if t.get("early_fetch") and t["effect"] != "read":
            out.append(f"tools.{name}: early_fetch is for read tools only")
        if t.get("returns") == "items" and "builtin" in handler:
            out.append(f"tools.{name}: returns items needs an http or python handler")
        for arg in RESERVED_ARGS & set(t.get("input", {}).get("properties", {})):
            out.append(f"tools.{name}: argument {arg} is reserved by the engine")
        try:
            jsonschema.Draft202012Validator.check_schema(t.get("input", {"type": "object"}))
        except jsonschema.SchemaError as exc:
            out.append(f"tools.{name}.input: {exc.message}")
    for t in sorted(gated & set(stages[first]["tools"])):
        out.append(f"stages.{first}: {t} touches items and cannot be offered before the gate")

    for key, rule in doc["heard"]["fields"].items():
        tool, arg = key.split(".")
        if tool not in tools:
            out.append(f"heard.fields.{key}: unknown tool {tool}")
        elif arg not in tools[tool].get("input", {}).get("properties", {}):
            out.append(f"heard.fields.{key}: {tool} has no argument {arg}")
        if rule["kind"] == "amount":
            for unit in rule.get("units", []):
                if unit != "total" and unit not in doc["items"].get("quantities", {}):
                    out.append(f"heard.fields.{key}: unit {unit} has no entry in items.quantities")

    items = doc["items"]
    visible = set(items.get("visible", []))
    hidden = {f for p in doc["policies"] if "never_disclose" in p for f in p["never_disclose"]["fields"]}
    for f in sorted(visible & hidden):
        out.append(f"items.visible: {f} is also in a never_disclose policy")
    for key in ("pitch", "terms"):
        for name in sorted(placeholders(items[key]) - ITEM_PLACEHOLDERS - visible):
            out.append(f"items.{key}: {{{name}}} is not a visible attribute")
    for unit, attr in items.get("quantities", {}).items():
        if not unit.startswith("per_"):
            out.append(f"items.quantities: {unit} must be named per_<unit>")

    for name, ev in doc.get("events", {}).items():
        check_expr(ev["when"], f"events.{name}.when")
    return out


@dataclass
class Rules:
    doc: dict
    path: Path
    sha256: bytes
    version: str
    domain: str
    tools: dict
    stages: dict
    first_stage: str
    heard_fields: dict                    # tool -> [(arg, rule)]
    policies: dict                        # kind -> [body + id]
    commit_tool: str | None
    rounds_tool: str | None
    hidden_fields: frozenset
    _targets: dict = field(default_factory=dict)

    def policy(self, kind: str) -> dict | None:
        found = self.policies.get(kind)
        return found[0] if found else None

    def resolve(self, target: dict):
        """{python: "package.module:function"} -> the function."""
        name = target["python"]
        if name not in self._targets:
            module, _, attr = name.partition(":")
            self._targets[name] = getattr(importlib.import_module(module), attr)
        return self._targets[name]

    def number(self, value, settings: dict) -> float:
        """An integer, or `settings.<name>` read from the settings table."""
        if isinstance(value, str):
            return settings[value.split(".", 1)[1]]
        return value

    def text(self, relative: str | None) -> str | None:
        if not relative:
            return None
        p = self.path.parent / relative
        return p.read_text() if p.exists() else None

    def next_actions(self, stage: str) -> list[str]:
        return list(self.stages.get(stage, {}).get("tools", []))


def load_doc(path: str | Path) -> dict:
    return yaml.safe_load(Path(path).read_text())


def problems(doc: dict) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text())
    errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(doc), key=lambda e: list(e.absolute_path))
    if errors:
        return [f"{'.'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}" for e in errors]
    return cross_checks(doc)


def compile_rules(doc: dict, path: str | Path = "<memory>", raw: bytes | None = None) -> Rules:
    found = problems(doc)
    if found:
        raise RulesError(found)
    digest = hashlib.sha256(raw if raw is not None else json.dumps(doc, sort_keys=True).encode()).digest()
    heard_fields: dict = {}
    for key, rule in doc["heard"]["fields"].items():
        tool, arg = key.split(".")
        heard_fields.setdefault(tool, []).append((arg, rule))
    policies: dict = {}
    for p in doc["policies"]:
        kind = next(k for k in p if k != "id")
        policies.setdefault(kind, []).append({**p[kind], "id": p["id"]})
    tools = doc["tools"]
    commit = next((t for t, d in tools.items() if d["effect"] == "irreversible"), None)
    rounds = next((t for t, d in tools.items() if d["handler"].get("builtin") == "rounds.evaluate"), None)
    hidden = frozenset({"limit_price"} | {f for p in policies.get("never_disclose", []) for f in p["fields"]})
    return Rules(doc=doc, path=Path(path), sha256=digest, version=f"{doc['agent']['name']}@{digest.hex()[:12]}",
                 domain=doc["agent"]["domain"], tools=tools, stages=doc["stages"], first_stage=next(iter(doc["stages"])),
                 heard_fields=heard_fields, policies=policies, commit_tool=commit, rounds_tool=rounds, hidden_fields=hidden)


def load(path: str | Path) -> Rules:
    raw = Path(path).read_bytes()
    return compile_rules(yaml.safe_load(raw), path, raw)
