"""What a second, whole-repo review reproduced, each kept as the test that reproduces it:

    a one-time code was mailed and could never be used, when another tool call of the same call
        landed while it was being sent
    one record with a field of the wrong type stopped every worker pass, and broke a search
    a rules file could misname what a builtin reads and still load
    the stale-hold alarm fired on a healthy tenant that had raised its sweep age
    the exporter skipped a journal row whose transaction committed late
    the read cache never let go of an expired entry
    a booking answered with 201 was treated as no answer"""

import copy
import threading
import time
from pathlib import Path

import pytest

from chaos.lab import Lab
from chaos.run import live_lab, sales
from examples.clinic import tools as clinic
from examples.hotel import tools as hotel
from examples.sales import tools as sales_tools
from harness import commit, engine as engine_mod, envelope, faults, journal, rules as rules_mod, workers
from harness.db import admin as admin_conn
from harness.exporter import Exporter
from harness.flights import Flights

from conftest import needs_db

ROOT = Path(__file__).resolve().parent.parent
SALES = ROOT / "examples" / "sales" / "agent.yaml"
LOAD = "DEMO-1001"


def status(reply: dict) -> tuple:
    return reply["status"], reply["reason"]


def codes_mailed(lab) -> int:
    return len([m for m in lab.store.messages() if m["key"].startswith("code:")])


# -- a code that is mailed can be used --------------------------------------------------------------------

@needs_db
def test_a_code_is_usable_when_another_tool_call_lands_while_it_is_mailed(lab):
    """No engine code is touched: the mail provider is slow, and the platform asks for the state meanwhile."""
    call = lab.call()
    assert status(lab.tool(call, "verify_subject", {"identifier": "990001"}, turn=1)) == ("ok", "eligible")
    deliver = lab.engine.mailbox.deliver

    def slow(to, subject, text, key):
        time.sleep(0.5)
        return deliver(to, subject, text, key)
    lab.engine.mailbox.deliver = slow
    out = {}
    sending = threading.Thread(target=lambda: out.update(send=lab.tool(call, "send_code", {}, invocation_id="send-1")))
    sending.start()
    time.sleep(0.15)
    assert lab.tool(call, "get_state", {}, invocation_id="state-1")["status"] == "ok"
    sending.join()
    assert status(out["send"]) == ("ok", "code_sent")
    assert codes_mailed(lab) == 1 and lab.one("select count(*) from challenges where tenant_id = {t}") == 1
    assert status(lab.tool(call, "check_code", {"code": " ".join(lab.last_code())}, turn=9)) == ("ok", "verified")
    assert [e["type"] for e in lab.rows("select type from events where tenant_id = {t} and type = 'code_sent'")] == ["code_sent"]


@needs_db
def test_a_lost_write_race_after_the_mail_went_out_records_the_code_and_mails_nothing_twice(lab, monkeypatch):
    call = lab.call()
    lab.tool(call, "verify_subject", {"identifier": "990001"}, turn=1)
    cas, lost = lab.engine.cas, []

    def lose_once(conn, ctx):
        if not lost:
            lost.append(ctx.tool)
            raise engine_mod.Conflict()
        return cas(conn, ctx)
    monkeypatch.setattr(lab.engine, "cas", lose_once)
    assert status(lab.tool(call, "send_code", {}, invocation_id="send-1")) == ("ok", "code_sent")
    assert lost == ["send_code"] and codes_mailed(lab) == 1
    assert lab.rows("select status from tool_invocations where tenant_id = {t} and tool = 'send_code'") == [{"status": "done"}]
    # The platform delivers the same call again: the stored reply, and no second mail.
    assert status(lab.tool(call, "send_code", {}, invocation_id="send-1")) == ("ok", "code_sent")
    assert codes_mailed(lab) == 1


# -- a record the domain cannot read ------------------------------------------------------------------------

SALES_RECORD = {"load_id": "L1", "origin": "A", "destination": "B", "equipment": "dry_van", "pickup_at": "2030-03-04T09:00",
                "pickup_tz": "America/Chicago", "posted_rate": 1000, "max_rate": 1200, "miles": 100}
CLINIC_RECORD = {"slot_id": "S1", "provider": "p", "visit_type": "v", "starts_at": "2030-03-04T09:00", "tz": "America/Chicago"}
HOTEL_RECORD = {"offer_id": "O1", "room": "king", "check_in": "2030-03-04T15:00", "tz": "UTC", "nights": 2,
                "posted_total": 300, "floor_total": 200}


@pytest.mark.parametrize("read, record, wrong", [
    (sales_tools.read_load, SALES_RECORD, {"pickup_tz": 5}), (sales_tools.read_load, SALES_RECORD, {"pickup_at": 20300304}),
    (sales_tools.read_load, SALES_RECORD, {"miles": [1]}), (sales_tools.read_load, SALES_RECORD, {"posted_rate": [1000]}),
    (clinic.read_slot, CLINIC_RECORD, {"tz": 5}), (clinic.read_slot, CLINIC_RECORD, {"starts_at": 20300304}),
    (hotel.read_offer, HOTEL_RECORD, {"nights": [2]}), (hotel.read_offer, HOTEL_RECORD, {"tz": 5}),
])
def test_a_field_of_the_wrong_type_is_a_record_that_is_withheld(read, record, wrong):
    assert read(record) is not None
    assert read({**record, **wrong}) is None


@needs_db
def test_a_record_of_the_wrong_type_among_the_matches_is_withheld_and_the_next_one_is_pitched(lab):
    call = lab.verified_call()
    lab.store.update("loads", LOAD, pickup_tz=5)
    r = lab.tool(call, "find_items", {"origin": "Dallas"}, turn=5)
    assert status(r) == ("ok", "match") and r["data"]["withheld"] == 1 and r["data"]["item"]["ref"] != LOAD


def ref_origin(lab, ref: str) -> str:
    return lab.store.collections["loads"][ref]["origin"].split(",")[0]


def _raising_on(lab, ref: str):
    """The domain's own function has a bug: it raises on one record. Whatever the domain, the engine stands."""
    name = lab.rules.doc["items"]["validate"]["python"]
    real = rules_mod.load_target(name)

    def read(raw):
        if isinstance(raw, dict) and raw.get("load_id") == ref:
            raise RuntimeError("a bug in the domain's function")
        return real(raw)
    lab.rules._targets[name] = read


@needs_db
def test_a_domain_function_that_raises_withholds_the_record_and_the_journal_says_so(lab):
    call = lab.verified_call()
    _raising_on(lab, LOAD)
    r = lab.tool(call, "find_items", {"origin": "Dallas"}, turn=5)
    assert status(r) == ("ok", "match") and r["data"]["withheld"] == 1 and r["data"]["item"]["ref"] != LOAD
    noted = lab.rows("select result, reason from events where tenant_id = {t} and type = 'record_unreadable'")
    assert noted == [{"result": "error", "reason": "RuntimeError"}]
    assert lab.end(call)["had_system_failure"] is True


def _unknown_booking_and_a_waiting_notice() -> tuple:
    lab = live_lab()
    c = sales(lab, source="live")
    p = c.pitch()
    lab.store.inject("book", "lost_reply")
    assert status(c.book(LOAD, p["quote_version"])) == ("handoff", "commit_unconfirmed")
    other = sales(lab, "990002", "live")
    assert status(other.do("handoff", {"reason": "wants a person"})) == ("ok", "handoff_queued")
    with admin_conn(lab.admin_dsn) as conn:
        conn.execute("update harness.holds set dispatched_at = now() - interval '5 minutes', next_check_at = null where tenant_id = %s",
                     (lab.tenant_id,))
        conn.commit()
    return lab, c


@needs_db
def test_a_record_the_reconciler_cannot_read_does_not_stop_the_pass():
    lab, c = _unknown_booking_and_a_waiting_notice()
    try:
        _raising_on(lab, LOAD)
        out = workers.run_once(lab.engine)
        assert out["reconciled"] == {"committed": 0, "unknown": 1, "skipped": 0}
        assert out["outbox"]["sent"] == 1, "the notice of another call still went out"
        hold = lab.rows("select state, checks, next_check_at is not null as postponed from holds where tenant_id = {t}")[0]
        assert hold == {"state": "unknown", "checks": 1, "postponed": True}, "asked again later, not every five seconds"
        assert lab.one("select count(*) from events where tenant_id = {t} and type = 'record_unreadable' and call_id = %s", c.id) == 1
    finally:
        lab.close()


@needs_db
def test_a_hold_that_cannot_be_settled_does_not_cost_the_next_one_its_turn(monkeypatch):
    lab = live_lab()
    try:
        for key, ref in (("990001", LOAD), ("990002", "DEMO-1002")):
            c = sales(lab, key, "live")
            p = c.pitch(origin=ref_origin(lab, ref))
            assert p["data"]["item"]["ref"] == ref
            lab.store.inject("book", "lost_reply")
            assert status(c.book(ref, p["quote_version"])) == ("handoff", "commit_unconfirmed")
        settle, seen = commit.settle, []

        def breaks_on_the_first(engine, conn, j, hold_id, outcome, booking_ref=None):
            seen.append(hold_id)
            if len(seen) == 1:
                raise RuntimeError("a bug that one hold runs into")
            return settle(engine, conn, j, hold_id, outcome, booking_ref)
        monkeypatch.setattr(commit, "settle", breaks_on_the_first)
        with pytest.raises(RuntimeError):
            workers.reconcile(lab.engine, 0, 30)
        assert len(seen) == 2, "the second hold was still asked about"
        holds = {str(h["hold_id"]): h for h in lab.rows("select hold_id, state, checks, next_check_at is not null as postponed from holds where tenant_id = {t}")}
        assert holds[seen[1]]["state"] == "committed"
        assert (holds[seen[0]]["state"], holds[seen[0]]["checks"], holds[seen[0]]["postponed"]) == ("unknown", 1, True)
    finally:
        lab.close()


@needs_db
def test_one_pass_from_the_command_line_exits_nonzero_when_a_job_failed(lab, monkeypatch, capsys):
    from harness import runtime
    monkeypatch.setattr(runtime, "build_engine", lambda: lab.engine)
    assert workers.main(["--once"]) == 0
    assert "'reconciled': {'committed': 0, 'unknown': 0, 'skipped': 0}" in capsys.readouterr().out

    def broken(engine, *args, **kw):
        raise RuntimeError("the outbox has a bug")
    monkeypatch.setattr(workers, "deliver_outbox", broken)
    assert workers.main(["--once"]) == 1
    said = capsys.readouterr()
    assert "'outbox': {'error': 'RuntimeError'}" in said.out and "worker job outbox failed" in said.err and "Traceback" in said.err


@needs_db
def test_a_job_that_fails_is_reported_and_the_other_jobs_still_run(monkeypatch):
    lab, _ = _unknown_booking_and_a_waiting_notice()
    try:
        def broken(engine, *args, **kw):
            raise RuntimeError("the reconciler has a bug")
        monkeypatch.setattr(workers, "reconcile", broken)
        out = workers.run_once(lab.engine)
        assert out["reconciled"] == {"error": "RuntimeError"}
        assert out["outbox"]["sent"] == 1 and isinstance(out["orphans_closed"], int)
        assert workers.failed(out) == ["reconciled"]
    finally:
        lab.close()


# -- a rules file that misnames what the engine reads does not load -----------------------------------------

def _policy(doc: dict, kind: str) -> dict:
    return next(p for p in doc["policies"] if kind in p)[kind]


def _rename_code(doc):
    doc["tools"]["check_code"]["input"] = {"type": "object", "required": ["otp"], "properties": {"otp": {"type": "string"}}}
    doc["heard"]["fields"]["check_code.otp"] = doc["heard"]["fields"].pop("check_code.code")


def _rename_destination(doc):
    doc["tools"]["send_code"]["input"]["properties"] = {"email": {"type": "string"}}
    doc["heard"]["fields"]["send_code.email"] = doc["heard"]["fields"].pop("send_code.destination")


def _commit_without_the_item(doc):
    doc["tools"]["commit"]["input"] = {"type": "object", "properties": {"quote_version": {"type": "integer"}}}


MISTAKES = {
    "the code argument under another name": (_rename_code, "tools.check_code: identity.check_code reads the argument code"),
    "the destination under another name": (_rename_destination, "tools.send_code: identity.send_code reads no argument email"),
    "an argument a builtin never reads": (lambda d: d["tools"]["get_state"].update(input={"type": "object", "properties": {"verbose": {"type": "boolean"}}}),
                                          "tools.get_state: state.get reads no argument verbose"),
    "a rounds tool with no amount to hear": (lambda d: d["heard"]["fields"].pop("evaluate_offer.amount"),
                                            "tools.evaluate_offer: rounds.evaluate needs exactly one heard field of kind amount"),
    "a code with no length": (lambda d: d["identity"].update(code={"ttl": "10m"}), "'digits' is a required property"),
    "a code with no lifetime": (lambda d: d["identity"].update(code={"digits": 6}), "'ttl' is a required property"),
    "more rounds than the table holds": (lambda d: _policy(d, "bounded_rounds").update(max_rounds=7),
                                        "policies.three_rounds.max_rounds: 7 is outside 1 to 5"),
    "no rounds at all": (lambda d: _policy(d, "bounded_rounds").update(max_rounds=0), "policies.three_rounds.max_rounds: 0 is outside 1 to 5"),
    "a rounds setting that may go past the table": (lambda d: d["settings"]["max_rounds"].update(max=9),
                                                    "policies.three_rounds.max_rounds: settings.max_rounds may be set to 9, outside 1 to 5"),
    "a visible attribute the engine always hides": (lambda d: d["items"]["visible"].append("code"), "items.visible: code is never shown"),
    "an item argument no tool has": (lambda d: d["items"].update(arg="item_ref"), "tools.commit: must require the item argument item_ref"),
    "a commit tool without the item": (_commit_without_the_item, "tools.commit: must require the item argument load_id"),
    "a fresh read that names something else": (lambda d: _policy(d, "commit_guard")["fresh_read"].update(http="GET /loads/{id}"),
                                              "policies.booking_is_permanent.fresh_read: the path is filled with {ref} and nothing else, not {id}"),
    "a fresh read of no item": (lambda d: _policy(d, "commit_guard")["fresh_read"].update(http="GET /loads"),
                                "policies.booking_is_permanent.fresh_read: the path must name the item as {ref}"),
    "a booking of no item": (lambda d: d["tools"]["commit"]["handler"].update(http="POST /loads/book"),
                             "tools.commit.handler: the path must name the item as {ref}"),
    "a path filled from an argument the tool does not have": (lambda d: d["tools"]["find_items"]["handler"].update(http="POST /loads/{lane}/search"),
                                                             "tools.find_items.handler: {lane} is not an argument of this tool"),
    "a path filled from an argument the caller may leave out": (lambda d: d["tools"]["find_items"]["handler"].update(http="POST /loads/{origin}/search"),
                                                                "tools.find_items.handler: {origin} fills the path, so list it under required"),
    "more wrong codes than the table counts, as a number": (lambda d: _policy(d, "attempt_limit").update(max=10),
                                                            "policies.code_lockout.max: may be 10; the engine stops at 3"),
    "a rounds tool that does not require the amount": (lambda d: d["tools"]["evaluate_offer"]["input"].update(required=["load_id"]),
                                                       "tools.evaluate_offer: rounds.evaluate reads the argument amount; declare it and list it under required"),
    "stages that lead back to the gate": (lambda d: d["stages"]["sales"].update(next="verify", exit_when="call.verified == true"),
                                          "stages.sales: next leads back here (sales -> verify -> sales)"),
    "a code read by the wrong reader": (lambda d: d["heard"]["fields"]["check_code.code"].update(kind="name"),
                                        "heard.fields.check_code.code: the code is digits; kind must be digits"),
    "a code longer than the reader lets through": (lambda d: d["identity"]["code"].update(digits=8),
                                                   "heard.fields.check_code.code: a code has 8 digits, and this field reads 6 to 6"),
    "more wrong codes than the table counts": (lambda d: d["settings"]["code_max_attempts"].update(max=10),
                                               "settings.code_max_attempts: may be set to 10; the engine stops at 3"),
    "more sends than the table counts": (lambda d: d["settings"]["code_max_sends"].update(max=5),
                                         "settings.code_max_sends: may be set to 5; the engine stops at 3"),
    "an attempt limit on another tool": (lambda d: _policy(d, "attempt_limit").update(tool="find_items"),
                                         "policies.code_lockout: find_items must use the builtin identity.check_code"),
    "a notice to nobody": (lambda d: d["events"]["rep_wanted"]["notify"].update(to="the desk"),
                           "events.rep_wanted.notify.to: 'subject' or an address, not 'the desk'"),
    "calls closed as soon as they start": (lambda d: d["closeout"].update(orphan_after="0s"),
                                           "closeout.orphan_after: 0s would close a call while it is still going"),
}


@pytest.mark.parametrize("change, says", MISTAKES.values(), ids=MISTAKES.keys())
def test_a_rules_file_that_misnames_what_the_engine_reads_does_not_load(change, says):
    doc = copy.deepcopy(rules_mod.load_doc(SALES))
    change(doc)
    found = rules_mod.problems(doc)
    assert any(says in line for line in found), found


@pytest.mark.parametrize("change, says", [
    (lambda d: d["agent"].update(instructions="prompts/nope.md"), "agent.instructions: no file prompts/nope.md"),
    (lambda d: d["stages"]["sales"].update(instructions="prompts/nope.md"), "stages.sales.instructions: no file prompts/nope.md"),
])
def test_instructions_that_are_not_there_do_not_load(change, says):
    doc = copy.deepcopy(rules_mod.load_doc(SALES))
    change(doc)
    assert any(says in line for line in rules_mod.problems(doc, SALES.parent))
    with pytest.raises(rules_mod.RulesError):
        rules_mod.compile_rules(doc, SALES)


def _every_place(node, trail=()):
    children = node.items() if isinstance(node, dict) else enumerate(node) if isinstance(node, list) else ()
    for key, value in children:
        yield trail + (key,)
        yield from _every_place(value, trail + (key,))


def test_a_rules_file_broken_in_any_one_place_is_reported_and_never_crashes_the_loader():
    """Every key and list entry of a real rules file, removed or replaced by a value of the wrong kind,
    one at a time. The loader answers with a list of problems each time; it does not raise.
    (One example and two kinds of wrong value keep this to a few seconds. They are the two that crashed
    the loader before; the other two examples and four more kinds were run once by hand and found nothing further.)"""
    path = ROOT / "examples" / "sales" / "agent.yaml"
    whole = rules_mod.load_doc(path)
    assert rules_mod.problems(whole, path.parent) == []
    wrong = {"none": None, "number": 7}
    crashed, refused, tried = [], 0, 0
    for trail in list(_every_place(whole)):
        for how in ("removed", *wrong):
            doc = copy.deepcopy(whole)
            node = doc
            for key in trail[:-1]:
                node = node[key]
            if how == "removed":
                node.pop(trail[-1])
            else:
                node[trail[-1]] = wrong[how]
            tried += 1
            try:
                refused += bool(rules_mod.problems(doc, path.parent))
            except Exception as exc:
                crashed.append((trail, how, type(exc).__name__))
    assert crashed == [], crashed[:5]
    assert tried > 500 and refused > tried / 2           # the walk really ran, and most breaks are breaks


def test_the_copies_the_loader_checks_against_are_the_originals():
    assert rules_mod.RESERVED_KEYS == envelope.ALWAYS_HIDDEN
    doc = rules_mod.load_doc(SALES)
    builtins = {t["handler"]["builtin"] for t in doc["tools"].values() if "builtin" in t["handler"]}
    assert builtins <= set(rules_mod.BUILTIN_ARGS) == set(engine_mod.BUILTINS)


@needs_db
def test_the_caps_the_loader_checks_against_are_the_ones_the_tables_have(lab):
    def check(name: str) -> str:
        with admin_conn(lab.admin_dsn) as conn:
            return conn.execute("select pg_get_constraintdef(oid) as d from pg_constraint where conname = %s", (name,)).fetchone()["d"]
    rounds = check("negotiations_max_rounds_check")
    assert f"max_rounds >= {rules_mod.ROUNDS_MIN}" in rounds and f"max_rounds <= {rules_mod.ROUNDS_MAX}" in rounds, rounds
    for column in ("send_no", "attempts"):
        assert f"{column} <= {rules_mod.CODE_CAP}" in check(f"challenges_{column}_check")


def test_a_key_the_engine_always_hides_is_removed_at_any_depth():
    reply = {"data": {"code": "123456", "item": {"ref": "L1", "limit_price": 9, "parts": [{"code": 1, "ok": True}]}}, "say": "a code was sent"}
    assert envelope.strip(reply, frozenset({"limit_price"})) == {"data": {"item": {"ref": "L1", "parts": [{"ok": True}]}}, "say": "a code was sent"}


# -- the alarm for a hold nobody swept follows the tenant's own sweep age -----------------------------------

def _a_hold_left_by_a_crash(lab, point: str, column: str, age: str) -> None:
    """The process died at `point` of a booking, `age` ago: F1 is after the hold and before anything is sent,
    F2 is after the hold was marked sent."""
    c = sales(lab, source="live")
    args = {"load_id": LOAD, "quote_version": c.pitch()["quote_version"]}
    assert status(c.do("commit", args)) == ("needs_confirmation", "read_back")
    faults.arm(point)
    try:
        with pytest.raises(faults.SimulatedCrash):
            c.do("commit", {**args, "caller_confirmation": "yes, book it"})
    finally:
        faults.clear()
    with admin_conn(lab.admin_dsn) as conn:
        moved = conn.execute(f"update harness.holds set {column} = now() - interval '{age}' where tenant_id = %s and state = 'held'",
                             (lab.tenant_id,)).rowcount
        conn.commit()
    assert moved == 1


@needs_db
@pytest.mark.parametrize("sweep_after, age, stale", [(600, "3 minutes", 0), (600, "9 minutes", 0), (600, "12 minutes", 1),
                                                     (120, "150 seconds", 0), (120, "4 minutes", 1), (30, "100 seconds", 1)])
def test_a_hold_is_stale_only_once_the_sweeper_should_have_released_it(sweep_after, age, stale):
    lab = live_lab(settings={"hold_sweep_after_seconds": sweep_after})
    try:
        _a_hold_left_by_a_crash(lab, "F1", "created_at", age)
        assert lab.alarms()["stale_holds"] == stale
        if stale:          # what the alarm names is something the sweeper would release: the two read the same setting
            assert workers.sweep_holds(lab.engine) == 1 and lab.alarms()["stale_holds"] == 0
    finally:
        lab.close()


@needs_db
@pytest.mark.parametrize("age, stale", [("1 minute", 0), ("5 minutes", 1)])
def test_a_hold_that_was_sent_and_never_settled_is_stale_after_two_minutes_whatever_the_sweep_age(age, stale):
    lab = live_lab(settings={"hold_sweep_after_seconds": 600})
    try:
        _a_hold_left_by_a_crash(lab, "F2", "dispatched_at", age)
        assert lab.alarms()["stale_holds"] == stale
    finally:
        lab.close()


# -- the exporter does not skip a row that commits late -----------------------------------------------------

@needs_db
def test_a_row_whose_transaction_commits_late_is_still_exported(lab, tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    slow_call, fast_call = lab.call(), lab.call()
    exp = Exporter(lab.engine.db, lab.tenant_id, str(tmp_path / "cursor"))
    spans = InMemorySpanExporter()
    exp.tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    try:
        assert exp.cursor() == (0, 0)
        assert exp.run_once() == 2                      # the two call_started rows: nothing is in flight, so nothing waits
        written, release = threading.Event(), threading.Event()

        def slow():
            with lab.engine.db.tx() as conn:
                j = journal.Journal(lab.engine, conn, slow_call)
                j.add("heard", payload={"field": "slow"})
                j.flush()
                written.set()
                release.wait(10)                        # the row has its id; the transaction is still open
        t = threading.Thread(target=slow)
        t.start()
        assert written.wait(5)
        with lab.engine.db.tx() as conn:
            j = journal.Journal(lab.engine, conn, fast_call)
            j.add("heard", payload={"field": "fast"})
            j.flush()
        assert exp.run_once() == 0, "a later row is not exported past a transaction that may still write an earlier one"
        release.set()
        t.join()
        assert exp.run_once() == 2
        fields = [s.attributes.get("harness.field") for s in spans.get_finished_spans() if s.attributes["harness.event"] == "heard"]
        assert fields == ["slow", "fast"]
        assert exp.run_once() == 0
    finally:
        exp.tracer_provider.shutdown()
        exp.meter_provider.shutdown()


@needs_db
def test_the_export_follows_transactions_not_event_ids_so_a_small_batch_skips_nothing(lab, tmp_path, monkeypatch):
    """Transaction A is older and writes its row last, so its row has the higher event id. A walk by
    event id, cut off after one row, would move the cursor past A's transaction and never export A's row."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    call_a, call_b = lab.call(), lab.call()
    exp = Exporter(lab.engine.db, lab.tenant_id, str(tmp_path / "cursor"))
    spans = InMemorySpanExporter()
    exp.tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    try:
        assert exp.run_once() == 2
        has_id, b_done = threading.Event(), threading.Event()

        def older():
            with lab.engine.db.tx() as conn:
                conn.execute("select pg_current_xact_id()")          # A has its transaction id, and no row yet
                has_id.set()
                assert b_done.wait(10)
                j = journal.Journal(lab.engine, conn, call_a)
                j.add("heard", payload={"field": "older transaction, later row"})
                j.flush()
        t = threading.Thread(target=older)
        t.start()
        assert has_id.wait(5)
        with lab.engine.db.tx() as conn:
            j = journal.Journal(lab.engine, conn, call_b)
            j.add("heard", payload={"field": "newer transaction, earlier row"})
            j.flush()
        b_done.set()
        t.join()
        assert [exp.run_once(limit=1), exp.run_once(limit=1), exp.run_once(limit=1)] == [1, 1, 0]
        fields = [s.attributes.get("harness.field") for s in spans.get_finished_spans() if s.attributes["harness.event"] == "heard"]
        assert fields == ["older transaction, later row", "newer transaction, earlier row"]
    finally:
        exp.tracer_provider.shutdown()
        exp.meter_provider.shutdown()


# -- memory that is given back ------------------------------------------------------------------------------

def test_the_read_cache_lets_go_of_what_expired():
    flights = Flights()
    for i in range(300):
        assert flights.get(f"k{i}", lambda: (200, {"items": [1]}), ttl=0.01)[0] == "ready"
    time.sleep(0.05)
    flights.get("fresh", lambda: (200, {"items": [1]}), ttl=30)
    deadline = time.monotonic() + 2
    while flights.cached() != 1 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert flights.cached() == 1


def _early(doc):
    doc["heard"]["fields"]["find_items.pickup_date"]["require"] = "confirmed"
    doc["tools"]["find_items"]["early_fetch"] = True


@needs_db
def test_an_early_read_nobody_answered_is_forgotten_when_the_call_ends():
    lab = Lab(patch=_early)
    try:
        call = lab.verified_call()
        assert status(lab.tool(call, "find_items", {"origin": "Dallas", "pickup_date": "tomorrow"}, turn=5)) == ("needs_confirmation", "read_back")
        assert len(lab.engine.early) == 1
        lab.end(call)                                   # the caller hung up during the read-back
        assert lab.engine.early == {}
    finally:
        lab.close()


@needs_db
def test_an_early_read_of_a_call_that_was_never_ended_here_is_forgotten_with_time():
    lab = Lab(patch=_early)
    try:
        lab.engine.early[("a call the orphan sweep closed in another process", "find_items.pickup_date")] = ("k", time.monotonic() - 3 * 3600)
        call = lab.verified_call()
        lab.tool(call, "find_items", {"origin": "Dallas", "pickup_date": "tomorrow"}, turn=5)
        assert [k[0] for k in lab.engine.early] == [call]
    finally:
        lab.close()


# -- an answer is an answer -----------------------------------------------------------------------------------

@needs_db
@pytest.mark.parametrize("code", [200, 201])
def test_a_booking_the_record_confirms_with_any_success_code_is_a_booking(code):
    lab = live_lab()
    try:
        request = lab.engine.record.request

        def created(method, path, json=None, timeout=3.0, headers=None):
            answer, body = request(method, path, json=json, timeout=timeout, headers=headers)
            return (code if path.endswith("/book") and answer == 200 else answer), body
        lab.engine.record.request = created
        c = sales(lab, source="live")
        r = c.book(LOAD, c.pitch()["quote_version"])
        assert status(r) == ("ok", "booked") and r["data"]["booking_ref"].startswith("BK-")
        assert lab.rows("select state from holds where tenant_id = {t}") == [{"state": "committed"}]
    finally:
        lab.close()


@needs_db
def test_a_success_code_without_the_word_booked_is_still_no_answer():
    lab = live_lab()
    try:
        request = lab.engine.record.request

        def vague(method, path, json=None, timeout=3.0, headers=None):
            answer, body = request(method, path, json=json, timeout=timeout, headers=headers)
            return (202, {"status": "accepted"}) if path.endswith("/book") else (answer, body)
        lab.engine.record.request = vague
        c = sales(lab, source="live")
        assert status(c.book(LOAD, c.pitch()["quote_version"])) == ("handoff", "commit_unconfirmed")
        assert lab.rows("select state from holds where tenant_id = {t}") == [{"state": "unknown"}]
    finally:
        lab.close()
