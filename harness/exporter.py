"""Traces and metrics from the journal. The journal is the source: every span here is a row that was
committed with the state change it describes, so a trace cannot show something that did not happen,
and a crashed process loses no telemetry.

    one call        -> one trace (the trace id is the call id)
    one tool call   -> one span, with its duration, result and reason
    everything else -> zero-length spans in order: heard, round, hold_taken, commit_outcome, ...

Runs beside the engine with the same unprivileged login:

    python -m harness.exporter            loop
    python -m harness.exporter --once     one pass

Sends OTLP over HTTP when OTEL_EXPORTER_OTLP_ENDPOINT is set (any OpenTelemetry backend: Datadog,
Grafana, Honeycomb, a collector); prints to the console otherwise. Payloads are attached only by
whitelisted keys: nothing a caller said, no addresses, no codes."""

from __future__ import annotations

import os
import sys
import time
import uuid
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import ConsoleMetricExporter, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.sdk.trace.id_generator import IdGenerator
from opentelemetry.trace import SpanKind, Status, StatusCode

from .config import Config
from .db import Database

SAFE_KEYS = ("status", "field", "kind", "why", "unit", "decision", "state", "round_no", "quote_version", "mode", "source",
             "result", "outcome", "orphan", "used", "started", "recovered", "role", "send_no", "ok", "locked", "dry_run", "engine_ms")


class CallIds(IdGenerator):
    """The trace id of a span is the id of its call, so a trace can be opened from a call id and back."""

    def __init__(self):
        self.next_trace = 0

    def generate_trace_id(self) -> int:
        return self.next_trace or uuid.uuid4().int

    def generate_span_id(self) -> int:
        return uuid.uuid4().int >> 64 or 1


def providers(service: str, tenant_id: str):
    resource = Resource.create({"service.name": service, "harness.tenant_id": tenant_id})
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        spans, metrics = OTLPSpanExporter(), OTLPMetricExporter()
    else:
        spans, metrics = ConsoleSpanExporter(), ConsoleMetricExporter()
    ids = CallIds()
    tracer_provider = TracerProvider(resource=resource, id_generator=ids)
    tracer_provider.add_span_processor(BatchSpanProcessor(spans))
    meter_provider = MeterProvider(resource=resource, metric_readers=[PeriodicExportingMetricReader(metrics, export_interval_millis=15000)])
    return tracer_provider, meter_provider, ids


class Exporter:
    def __init__(self, db: Database, tenant_id: str, cursor_path: str, service: str = "voice-agent-harness"):
        self.db, self.tenant_id, self.cursor_path = db, tenant_id, Path(cursor_path)
        self.tracer_provider, self.meter_provider, self.ids = providers(service, tenant_id)
        self.tracer = self.tracer_provider.get_tracer("harness.journal")
        meter = self.meter_provider.get_meter("harness.journal")
        self.events = meter.create_counter("harness.events", description="Journal events by type and result")
        self.latency = meter.create_histogram("harness.tool.duration", unit="ms", description="Tool call duration as the caller waited for it")

    def cursor(self) -> tuple[int, int]:
        """(txid, event_id) of the last row handed over. A file that is missing or unreadable (one
        written before the cursor was a pair, too) starts over: rows repeat, none is skipped."""
        try:
            txid, event_id = self.cursor_path.read_text().strip().split(":")
            return int(txid), int(event_id)
        except (OSError, ValueError):
            return 0, 0

    def run_once(self, limit: int = 500) -> int:
        """Export journal rows after the cursor, in the order (transaction, event_id), and only rows of
        transactions older than the oldest one still open. Below that line nothing can appear any more,
        so the cursor never passes a row that commits late. A transaction left open holds the export
        back; it cannot make it skip. The cursor moves after the spans are handed over, so a crash
        repeats a batch (the backend sees duplicates) and never skips one."""
        after_txid, after_event = self.cursor()
        with self.db.tx() as conn:
            rows = conn.execute(
                """select e.event_id, e.txid::text as txid, e.call_id, e.seq, e.type, e.tool, e.result, e.reason, e.duration_ms,
                          e.payload, e.at, c.rules_version, c.mode, c.stage
                     from events e join calls c using (tenant_id, call_id)
                    where e.tenant_id = %s
                      and e.txid < pg_snapshot_xmin(pg_current_snapshot())
                      and (e.txid, e.event_id) > (%s::xid8, %s)
                    order by e.txid, e.event_id limit %s""", (self.tenant_id, str(after_txid), after_event, limit)).fetchall()
        for r in rows:
            end = int(r["at"].timestamp() * 1e9)
            start = end - int((r["duration_ms"] or 0) * 1e6)
            self.ids.next_trace = r["call_id"].int
            name = f"tool {r['tool']}" if r["type"] == "tool_call" else r["type"]
            attrs = {"harness.call_id": str(r["call_id"]), "harness.seq": r["seq"], "harness.event": r["type"],
                     "harness.rules_version": r["rules_version"], "harness.mode": r["mode"]}
            if r["tool"]:
                attrs["harness.tool"] = r["tool"]
            if r["result"]:
                attrs["harness.result"] = r["result"]
            if r["reason"]:
                attrs["harness.reason"] = r["reason"]
            for k in SAFE_KEYS:
                v = (r["payload"] or {}).get(k)
                if isinstance(v, (str, int, float, bool)):
                    attrs[f"harness.{k}"] = v
            span = self.tracer.start_span(name, kind=SpanKind.SERVER if r["type"] == "tool_call" else SpanKind.INTERNAL,
                                          attributes=attrs, start_time=start, context=trace.set_span_in_context(trace.INVALID_SPAN))
            if r["result"] == "error":
                span.set_status(Status(StatusCode.ERROR, r["reason"] or r["type"]))
            span.end(end_time=end)
            self.ids.next_trace = 0
            labels = {"type": r["type"], "result": r["result"] or "none", **({"tool": r["tool"]} if r["tool"] else {})}
            self.events.add(1, labels)
            if r["type"] == "tool_call" and r["duration_ms"] is not None:
                self.latency.record(r["duration_ms"], {"tool": r["tool"], "status": str((r["payload"] or {}).get("status"))})
        if rows:
            self.tracer_provider.force_flush()
            self.cursor_path.write_text(f"{rows[-1]['txid']}:{rows[-1]['event_id']}")
        return len(rows)

    def close(self) -> None:
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()
        self.db.close()


def main(argv: list[str]) -> int:
    cfg = Config.from_env()
    exporter = Exporter(Database(cfg.dsn, cfg.tenant_id, max_size=2), cfg.tenant_id,
                        os.environ.get("HARNESS_EXPORT_CURSOR", ".export-cursor"))
    try:
        if "--once" in argv:
            print(f"exported {exporter.run_once()} events", file=sys.stderr)
            return 0
        while True:
            if exporter.run_once() == 0:
                time.sleep(2)
    finally:
        exporter.close()


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
