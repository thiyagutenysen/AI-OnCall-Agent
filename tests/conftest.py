# every test run gets its own folders and fake addresses, so nothing lands in the repo's traces,
# logs or index, and nothing can reach a real cluster or llm by accident.
# this has to happen before oncall.settings is imported
import os
import tempfile

_scratch = tempfile.mkdtemp(prefix="oncall-tests-")
os.environ.update(
    {
        "TRACES_DIR": f"{_scratch}/traces",
        "LOG_FILE": f"{_scratch}/history.log",
        "INDEX_DIR": f"{_scratch}/index",
        "INCIDENTS_DIR": f"{_scratch}/incidents",
        "ONCALL_EMBEDDINGS": "none",
        "ONCALL_MODEL": "deepseek:deepseek-flash",
        "ONCALL_HIDE": "",
        "PROMETHEUS_URL": "http://prometheus.test",
        "LOKI_URL": "http://loki.test",
        "DEMO_URL": "http://demo.test",
        "AGENT_KUBECONFIG": "",
        "FIX_KUBECONFIG": "",
        "FIX_NAMESPACES": "otel-demo",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "",
    }
)

import pytest  # noqa: E402
from opentelemetry.sdk.trace.export import in_memory_span_exporter  # noqa: E402

from oncall import tracing  # noqa: E402

_spans = in_memory_span_exporter.InMemorySpanExporter()
tracing.setup_tracing("oncall-tests", extra_exporter=_spans)


@pytest.fixture
def spans():
    _spans.clear()
    return _spans


@pytest.fixture
def alert():
    return {
        "name": "HighErrorRate",
        "state": "firing",
        "severity": "page",
        "labels": {"service_name": "checkout"},
        "summary": "checkout fails 31% of the requests it serves",
        "description": "",
        "since": "2026-12-01T10:00:00Z",
    }
