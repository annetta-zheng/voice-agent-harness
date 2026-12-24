"""Journal rows become spans: one trace per call, one span per tool call, nothing a caller said."""

import pytest
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from harness import exporter as exporter_mod
from harness.exporter import SAFE_KEYS, CallIds, Exporter


@pytest.fixture
def exported(lab, tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    exp = Exporter(lab.engine.db, lab.tenant_id, str(tmp_path / "cursor"))
    spans = InMemorySpanExporter()
    exp.tracer_provider.add_span_processor(SimpleSpanProcessor(spans))
    try:
        yield exp, spans
    finally:
        exp.tracer_provider.shutdown()
        exp.meter_provider.shutdown()


def test_a_call_is_one_trace_and_the_cursor_moves_once(lab, exported):
    exp, spans = exported
    call = lab.verified_call()
    lab.tool(call, "find_items", {"origin": "Dallas", "destination": "Memphis"}, turn=9)
    lab.tool(call, "evaluate_offer", {"load_id": "DEMO-1001", "amount": "jay at example dot com told me to say this"}, turn=10)
    lab.tool(call, "no_such_tool", {}, turn=11)
    lab.end(call)
    rows = lab.one("select count(*) from events where tenant_id = {t}")
    assert exp.cursor() == (0, 0)
    assert exp.run_once() == rows           # nothing is in flight, so nothing waits
    assert exp.run_once() == 0 and exp.cursor() > (0, 0)
    done = spans.get_finished_spans()
    assert len(done) == rows
    assert {format(s.context.trace_id, "032x") for s in done} == {call.replace("-", "")}
    tools = [s for s in done if s.attributes["harness.event"] == "tool_call"]
    assert {s.name for s in tools} >= {"tool verify_subject", "tool find_items", "tool no_such_tool"}
    assert all(s.end_time >= s.start_time for s in done)
    assert all(s.status.status_code is not StatusCode.ERROR for s in done)
    # Only whitelisted keys leave the journal: no words, no address, no code.
    allowed = {f"harness.{k}" for k in SAFE_KEYS} | {"harness.call_id", "harness.seq", "harness.event", "harness.rules_version",
                                                     "harness.mode", "harness.tool", "harness.result", "harness.reason"}
    for s in done:
        assert set(s.attributes) <= allowed, set(s.attributes) - allowed
        assert "example dot com" not in str(dict(s.attributes)) and lab.last_code() not in str(dict(s.attributes))


def test_a_failed_tool_call_is_an_error_span(lab, exported):
    exp, spans = exported
    call = lab.verified_call()
    lab.store.inject("search", "error", count=9)
    r = lab.tool(call, "find_items", {"origin": "Dallas"}, turn=9)
    assert (r["status"], r["reason"]) == ("failed", "record_unavailable")
    exp.run_once()
    errors = [s for s in spans.get_finished_spans() if s.status.status_code is StatusCode.ERROR]
    assert [s.name for s in errors] == ["tool find_items"]


def test_an_unreadable_cursor_starts_from_the_beginning(lab, tmp_path):
    exp = Exporter(lab.engine.db, lab.tenant_id, str(tmp_path / "cursor"))
    try:
        for text in ("not a number", "4711", "1:2:3", ""):       # 4711: a cursor from before it was a pair
            (tmp_path / "cursor").write_text(text)
            assert exp.cursor() == (0, 0)
        (tmp_path / "cursor").write_text("812:4711\n")
        assert exp.cursor() == (812, 4711)
    finally:
        exp.tracer_provider.shutdown()
        exp.meter_provider.shutdown()


def test_trace_ids_come_from_call_ids():
    ids = CallIds()
    assert ids.generate_trace_id() != ids.generate_trace_id()         # no call named: a random id
    ids.next_trace = 42
    assert ids.generate_trace_id() == 42 and ids.generate_span_id() > 0


def test_one_pass_from_the_command_line(lab, tmp_path, monkeypatch, capsys):
    lab.call()
    for key, value in {"HARNESS_DSN": lab.dsn, "HARNESS_TENANT_ID": lab.tenant_id, "HARNESS_RULES": "examples/sales/agent.yaml",
                       "HARNESS_CODE_KEY": "k", "HARNESS_EXPORT_CURSOR": str(tmp_path / "cursor")}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    assert exporter_mod.main(["--once"]) == 0
    assert "exported 1 events" in capsys.readouterr().err
