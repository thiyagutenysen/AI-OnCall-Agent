# opentelemetry tracing. every investigation is one trace, with a span for each llm call (model,
# tokens, cost) and each tool call (which tool, its arguments, how much came back).
# spans always go to a jsonl file in traces/, and also to OTEL_EXPORTER_OTLP_ENDPOINT when it is
# set. in the kind setup that's the demo's own collector, so the agent's traces land in the same
# jaeger as the shop it is investigating
import json
import logging
import os
from datetime import UTC, datetime
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
    SpanExportResult,
)

from oncall import settings

logger = logging.getLogger(__name__)

tracer = trace.get_tracer("oncall")

_provider: TracerProvider | None = None


class JsonlExporter(SpanExporter):
    # one json line per span, so the traces can be read without any tracing backend
    def __init__(self, path: Path):
        self.path = path

    def export(self, spans) -> SpanExportResult:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a") as f:
            for span in spans:
                f.write(json.dumps(span_dict(span), default=str) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self):
        return None


def span_dict(span) -> dict:
    return {
        "trace_id": format(span.context.trace_id, "032x"),
        "span_id": format(span.context.span_id, "016x"),
        "parent_id": format(span.parent.span_id, "016x") if span.parent else None,
        "name": span.name,
        "start": datetime.fromtimestamp(span.start_time / 1e9, UTC).isoformat(),
        "duration_ms": round((span.end_time - span.start_time) / 1e6, 1),
        "status": span.status.status_code.name,
        "attributes": dict(span.attributes or {}),
    }


def setup_tracing(service_name: str = "oncall-agent", extra_exporter=None) -> TracerProvider:
    # the global tracer provider can only be set once per process, so the first caller wins
    global _provider
    if _provider is not None:
        if extra_exporter is not None:
            _provider.add_span_processor(SimpleSpanProcessor(extra_exporter))
        return _provider

    name = os.getenv("OTEL_SERVICE_NAME", service_name)
    _provider = TracerProvider(resource=Resource.create({"service.name": name}))
    path = settings.TRACES_DIR / f"{datetime.now(UTC):%Y-%m-%d}.jsonl"
    _provider.add_span_processor(BatchSpanProcessor(JsonlExporter(path)))
    if os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        _provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        logger.info("sending traces to %s too", os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"))
    if extra_exporter is not None:
        _provider.add_span_processor(SimpleSpanProcessor(extra_exporter))
    trace.set_tracer_provider(_provider)
    return _provider


def flush():
    if _provider is not None:
        _provider.force_flush()


def trace_id(span) -> str:
    return format(span.get_span_context().trace_id, "032x")


def short(value, limit: int = 500) -> str:
    # attributes stay small, a tool's whole answer doesn't belong in a span
    text = value if isinstance(value, str) else json.dumps(value, default=str, sort_keys=True)
    return text if len(text) <= limit else text[:limit] + "..."
