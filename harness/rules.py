"""The rules file: loaded once, checked twice (JSON Schema, then cross-references), and compiled
into what the engine reads on every tool call. A call is pinned to the version it started with.

The cross-references include every name an expression reads and every function the file points
at. An expression evaluates a missing name as null, so without this check a typo in a policy
would load and quietly never match; a function that is not there would load and fail on the
first caller who reached it."""

from __future__ import annotations

import functools
import hashlib
import importlib
import json
import re
import string
from dataclasses import dataclass, field
from pathlib import Path

import jsonschema
import yaml

from . import config, expr

SCHEMA_PATH = Path(__file__).resolve().parent.parent / "schema" / "agent.schema.json"
EXPR_ROOTS = {"call", "subject", "args", "result", "settings", "env", "tool"}
# What the engine hands an expression in each place one can stand. A root that is not handed over
# reads as null there, so naming it is an error. (engine.py: _checks, _advance, _events, start_call.)
EXPR_PLACES = {
    "a policy": {"call", "subject", "args", "settings", "env", "tool"},      # before the tool ran: no result yet
    "an event": EXPR_ROOTS,
    "a stage exit": {"call", "settings", "env"},
    "the commit guard": {"call", "env"},                                     # decided when the call starts
}
# The parts of each root. Copies of the calls table, the envelope and config.ENV_VISIBLE; a test
# compares them with the originals. A subject's attributes belong to the domain and are not listed.
CALL_FIELDS = frozenset({
    "call_id", "tenant_id", "channel", "source", "mode", "rules_version", "subject_id", "stage", "past_gate",
    "registry_result", "registry_checked_at", "verified_at", "verified_challenge_id", "verified_challenge_status",
    "verified", "first_disclosed_at", "version", "seq", "outcome", "exit_reason", "had_system_failure",
    "started_at", "ended_at"})
RESULT_FIELDS = frozenset({"status", "reason", "say", "ask", "data", "next_actions", "stage", "quote_version"})
ENV_FIELDS = frozenset(config.ENV_VISIBLE)
ITEM_PLACEHOLDERS = {"ref", "price", "starts_at"}
RESERVED_ARGS = {"caller_confirmation"}
SETTINGS_THE_ENGINE_READS = {"duplicate_window_seconds", "read_back_min_seconds", "hold_sweep_after_seconds",
                             "code_max_attempts", "code_max_sends"}
# What the engine reads by name. A rules file that calls one of these something else would load, and
# fail on the first caller who got that far, so `engine_contract` checks each at load. The copies
# of facts that live elsewhere (the builtins, two table checks, the envelope's reserved keys) are
# compared with the originals by a test.
#   builtin -> (arguments it needs, arguments it may be given). None: the arguments are the domain's
#   own (identity.verify hands them to the registry function) or depend on the file (rounds.evaluate).
BUILTIN_ARGS = {
    "identity.verify": None,
    "identity.send_code": ((), ("destination",)),
    "identity.check_code": (("code",), ()),
    "rounds.evaluate": None,
    "handoff.enqueue": ((), ("reason",)),
    "handoff.callback": ((), ("reason",)),
    "state.get": ((), ()),
}
ROUNDS_MIN, ROUNDS_MAX = 1, 5         # negotiations.max_rounds (db/schema.sql)
CODE_CAP = 3                          # challenges.send_no and challenges.attempts (db/schema.sql)
RESERVED_KEYS = frozenset({"code"})   # envelope.ALWAYS_HIDDEN: no reply ever carries a key of this name
ORPHAN_MIN_SECONDS = 60
_ADDRESS = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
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


def load_target(name: str):
    """"package.module:function" -> the function. Raises ValueError with what is wrong."""
    module, _, attr = name.partition(":")
    try:
        found = getattr(importlib.import_module(module), attr)
    except ImportError as exc:
        raise ValueError(f"cannot import {module} ({exc})") from None
    except AttributeError:
        raise ValueError(f"{module} has no {attr}") from None
    if not callable(found):
        raise ValueError(f"{name} is not a function")
    return found


def python_targets(node, where: str = ""):
    """Every {python: "module:function"} in the file, with where it stands."""
    if isinstance(node, dict):
        if isinstance(node.get("python"), str):
            yield where, node
        for key, value in node.items():
            yield from python_targets(value, f"{where}.{key}" if where else str(key))
    elif isinstance(node, list):
        for i, value in enumerate(node):
            label = value.get("id", i) if isinstance(value, dict) else i
            yield from python_targets(value, f"{where}.{label}")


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

    def check_expr(text, where, place, of_tools=None):
        """Every name the expression reads must be one the engine gives it in this place."""
        try:
            read = sorted(expr.paths(text))
        except expr.ExprError as exc:
            out.append(f"{where}: {exc}")
            return
        arguments = {a for t in (tools if of_tools is None else of_tools) if t in tools
                     for a in tools[t].get("input", {}).get("properties", {})} | RESERVED_ARGS
        for root, *parts in read:
            name = ".".join([root, *parts])
            if root not in EXPR_ROOTS:
                out.append(f"{where}: unknown name {name} (roots are {sorted(EXPR_ROOTS)})")
            elif root not in EXPR_PLACES[place]:
                out.append(f"{where}: {name} is read, but {place} is not given {root} (it has {sorted(EXPR_PLACES[place])})")
            elif not parts:
                continue
            elif root == "tool":
                out.append(f"{where}: {name}: tool is the tool's name and has no parts")
            elif root == "call" and place == "the commit guard" and parts != ["source"]:
                out.append(f"{where}: {name}: the commit guard is decided when a call starts and sees only call.source")
            elif root == "call" and (parts[0] not in CALL_FIELDS or len(parts) > 1):
                out.append(f"{where}: unknown name {name} (a call has {sorted(CALL_FIELDS)})")
            elif root == "settings" and (parts[0] not in settings or len(parts) > 1):
                out.append(f"{where}: unknown setting {name}")
            elif root == "env" and (parts[0] not in ENV_FIELDS or len(parts) > 1):
                out.append(f"{where}: unknown name {name} (env has {sorted(ENV_FIELDS)})")
            elif root == "result" and parts[0] not in RESULT_FIELDS:
                out.append(f"{where}: unknown name {name} (a result has {sorted(RESULT_FIELDS)})")
            elif root == "args" and parts[0] not in arguments:
                out.append(f"{where}: unknown name {name} (no tool this applies to has that argument)")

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
            check_expr(stage["exit_when"], f"stages.{name}.exit_when", "a stage exit")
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
        if "when" in body:
            check_expr(body["when"], f"{where}.when", "a policy", body.get("tools"))
        if "dry_run_unless" in body:
            check_expr(body["dry_run_unless"], f"{where}.dry_run_unless", "the commit guard")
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
        check_expr(ev["when"], f"events.{name}.when", "an event")

    for where, node in python_targets(doc):
        try:
            load_target(node["python"])
        except ValueError as exc:
            out.append(f"{where}: {exc}")
        if "timeout_ms" in node and (where == "items.validate" or where.endswith(".strategy")):
            out.append(f"{where}: timeout_ms is for a function that is handed the record; this one is not")
    return out


def engine_contract(doc: dict, base: Path | None = None) -> list[str]:
    """What the engine reads by name must be there under that name, and inside what the tables hold.
    `base` is the folder of the rules file; without it the instruction files are not looked for."""
    out: list[str] = []
    tools, settings, item_arg = doc["tools"], doc["settings"], doc["items"]["arg"]
    heard: dict = {}
    for key, rule in doc["heard"]["fields"].items():
        tool, arg = key.split(".")
        heard.setdefault(tool, {})[arg] = rule

    def declared(tool: str) -> set:
        return set(tools[tool].get("input", {}).get("properties", {}))

    def required(tool: str) -> set:
        return set(tools[tool].get("input", {}).get("required", []))

    def bounds(value) -> tuple:
        """The least and the most a number in the file can be: itself, or the bounds of the setting it names."""
        if isinstance(value, str):
            s = settings.get(value.split(".", 1)[1])
            return (s["min"], s["max"]) if s else (None, None)          # an unknown setting is reported by cross_checks
        return value, value

    def path_names(text: str) -> set:
        return placeholders(text.partition(" ")[2])

    def item_path(where: str, text: str) -> None:
        names = path_names(text)
        if "ref" not in names:
            out.append(f"{where}: the path must name the item as {{ref}}")
        for name in sorted(names - {"ref"}):
            out.append(f"{where}: the path is filled with {{ref}} and nothing else, not {{{name}}}")

    # -- tools: the arguments a builtin reads, the item argument, what fills a path
    for name, t in tools.items():
        handler = t["handler"]
        builtin = handler.get("builtin")
        if builtin == "rounds.evaluate":
            amounts = sorted(a for a, r in heard.get(name, {}).items() if r["kind"] == "amount")
            if len(amounts) != 1:
                out.append(f"tools.{name}: rounds.evaluate needs exactly one heard field of kind amount (found {len(amounts)})")
            needs, may = (item_arg, *amounts[:1]), ()
        elif BUILTIN_ARGS.get(builtin) is not None:
            needs, may = BUILTIN_ARGS[builtin]
        else:
            needs = may = None
        if needs is not None:
            for arg in needs:
                if arg not in declared(name) or arg not in required(name):
                    out.append(f"tools.{name}: {builtin} reads the argument {arg}; declare it and list it under required")
            for arg in sorted(declared(name) - set(needs) - set(may)):
                out.append(f"tools.{name}: {builtin} reads no argument {arg}")
        if t["effect"] == "irreversible":
            if item_arg not in declared(name) or item_arg not in required(name):
                out.append(f"tools.{name}: must require the item argument {item_arg}")
            if "http" in handler:
                item_path(f"tools.{name}.handler", handler["http"])
        elif "http" in handler:
            for arg in sorted(path_names(handler["http"])):
                if arg not in declared(name):
                    out.append(f"tools.{name}.handler: {{{arg}}} is not an argument of this tool")
                elif arg not in required(name):
                    out.append(f"tools.{name}.handler: {{{arg}}} fills the path, so list it under required")

    # -- identity: the code that is sent is the code that can be read back
    digits = doc["identity"]["code"]["digits"]
    for name, t in tools.items():
        rule = heard.get(name, {}).get("code") if t["handler"].get("builtin") == "identity.check_code" else None
        if rule is None:
            continue
        low, high = rule.get("min_length"), rule.get("max_length")
        if rule["kind"] != "digits":
            out.append(f"heard.fields.{name}.code: the code is digits; kind must be digits, not {rule['kind']}")
        elif (low is not None and digits < low) or (high is not None and digits > high):
            out.append(f"heard.fields.{name}.code: a code has {digits} digits, and this field reads "
                       f"{'any' if low is None else low} to {'any' if high is None else high}")
    for key in ("code_max_attempts", "code_max_sends"):
        if key in settings and settings[key]["max"] > CODE_CAP:
            out.append(f"settings.{key}: may be set to {settings[key]['max']}; the engine stops at {CODE_CAP}")

    # -- policies: numbers inside what the tables hold, paths that name the item
    for p in doc["policies"]:
        kind = next(k for k in p if k != "id")
        body, where = p[kind], f"policies.{p['id']}"
        if kind == "bounded_rounds":
            low, high = bounds(body["max_rounds"])
            worst = next((n for n in (low, high) if n is not None and not ROUNDS_MIN <= n <= ROUNDS_MAX), None)
            if worst is not None and isinstance(body["max_rounds"], str):
                out.append(f"{where}.max_rounds: {body['max_rounds']} may be set to {worst}, outside {ROUNDS_MIN} to {ROUNDS_MAX}")
            elif worst is not None:
                out.append(f"{where}.max_rounds: {worst} is outside {ROUNDS_MIN} to {ROUNDS_MAX}")
        if kind == "attempt_limit":
            if tools.get(body["tool"], {}).get("handler", {}).get("builtin") != "identity.check_code":
                out.append(f"{where}: {body['tool']} must use the builtin identity.check_code")
            most = bounds(body["max"])[1]
            if most is not None and most > CODE_CAP and body["max"] != "settings.code_max_attempts":      # that one is reported above
                out.append(f"{where}.max: may be {most}; the engine stops at {CODE_CAP}")
        if kind == "commit_guard":
            item_path(f"{where}.fresh_read", body["fresh_read"]["http"])

    # -- the rest
    for name in doc["stages"]:
        seen, at = [name], doc["stages"][name].get("next")
        while at in doc["stages"] and at not in seen:
            seen.append(at)
            at = doc["stages"][at].get("next")
        if at == name:          # reported once, at each stage of the circle
            out.append(f"stages.{name}: next leads back here ({' -> '.join([*seen, name])}); a call would go round and never settle in a stage")
    for f in sorted(set(doc["items"].get("visible", [])) & RESERVED_KEYS):
        out.append(f"items.visible: {f} is never shown: the engine removes a key of that name from every reply")
    for name, ev in doc.get("events", {}).items():
        to = ev["notify"]["to"]
        if to != "subject" and not _ADDRESS.fullmatch(to):
            out.append(f"events.{name}.notify.to: 'subject' or an address, not {to!r}")
    orphan_after = doc.get("closeout", {}).get("orphan_after")
    if orphan_after is not None and seconds(orphan_after) < ORPHAN_MIN_SECONDS:
        out.append(f"closeout.orphan_after: {orphan_after} would close a call while it is still going; give it at least a minute")
    if base is not None:
        named = [("agent.instructions", doc["agent"].get("instructions"))]
        named += [(f"stages.{name}.instructions", stage.get("instructions")) for name, stage in doc["stages"].items()]
        for where, relative in named:
            if relative and not (base / relative).is_file():
                out.append(f"{where}: no file {relative}")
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
            self._targets[name] = load_target(name)
        return self._targets[name]

    def number(self, value, settings: dict) -> float:
        """An integer, or `settings.<name>` read from the settings table."""
        if isinstance(value, str):
            return settings[value.split(".", 1)[1]]
        return value

    def text(self, relative: str | None) -> str | None:
        """The instructions a rules file names. The file was there at load (engine_contract); one that
        has gone since raises here, so an agent is never handed empty instructions as if none were written."""
        return (self.path.parent / relative).read_text() if relative else None

    def next_actions(self, stage: str) -> list[str]:
        return list(self.stages.get(stage, {}).get("tools", []))


def load_doc(path: str | Path) -> dict:
    return yaml.safe_load(Path(path).read_text())


IN_MEMORY = "<memory>"


@functools.cache
def _format() -> jsonschema.Draft202012Validator:
    return jsonschema.Draft202012Validator(json.loads(SCHEMA_PATH.read_text()))


def problems(doc: dict, base: str | Path | None = None) -> list[str]:
    """Everything wrong with a rules file. `base` is its folder: with it, the files it names must exist."""
    errors = sorted(_format().iter_errors(doc), key=lambda e: list(e.absolute_path))
    if errors:
        return [f"{'.'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}" for e in errors]
    return cross_checks(doc) + engine_contract(doc, Path(base) if base is not None else None)


def compile_rules(doc: dict, path: str | Path = IN_MEMORY, raw: bytes | None = None) -> Rules:
    found = problems(doc, None if str(path) == IN_MEMORY else Path(path).parent)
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
