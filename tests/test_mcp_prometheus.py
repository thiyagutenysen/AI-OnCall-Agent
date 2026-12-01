import re

import httpx
import pytest
import respx
from mcp.server.mcpserver.exceptions import ToolError

from oncall import mcp_common, mcp_prometheus

PROM = "http://prometheus.test"


def ok(data):
    return httpx.Response(200, json={"status": "success", "data": data})


@respx.mock
def test_instant_query_sorts_by_value_and_says_shared_labels_once():
    respx.get(f"{PROM}/api/v1/query").mock(
        return_value=ok(
            {
                "resultType": "vector",
                "result": [
                    {
                        "metric": {"service_name": "cart", "k8s_namespace_name": "otel-demo"},
                        "value": [1, "0.01"],
                    },
                    {
                        "metric": {"service_name": "payment", "k8s_namespace_name": "otel-demo"},
                        "value": [1, "0.5"],
                    },
                ],
            }
        )
    )
    text = mcp_prometheus.instant_query("some_query")
    lines = text.splitlines()
    assert lines[0] == "2 series"
    assert lines[1] == 'same on all of them: {k8s_namespace_name="otel-demo"}'
    assert lines[2] == '0.5  {service_name="payment"}'
    assert lines[3] == '0.01  {service_name="cart"}'


@respx.mock
def test_range_query_gives_a_trend_oldest_first():
    values = [[1000 + 60 * i, "0" if i < 20 else "0.5"] for i in range(31)]
    respx.get(f"{PROM}/api/v1/query_range").mock(
        return_value=ok(
            {
                "resultType": "matrix",
                "result": [{"metric": {"service_name": "payment"}, "values": values}],
            }
        )
    )
    text = mcp_prometheus.range_query("errors", minutes=30)
    assert "min 0  avg" in text
    assert "max 0.5  last 0.5" in text
    trend = text.splitlines()[-1]
    assert trend.strip().startswith("-")
    assert trend.count("|") == mcp_prometheus.TREND_POINTS - 1
    assert trend.split("|")[0].strip().endswith(" 0")
    assert trend.split("|")[-1].strip().endswith(" 0.5")


@respx.mock
def test_prometheus_errors_reach_the_llm_word_for_word():
    respx.get(f"{PROM}/api/v1/query").mock(
        return_value=httpx.Response(
            400, json={"status": "error", "error": "parse error: unexpected right parenthesis ')'"}
        )
    )
    with pytest.raises(ToolError, match="unexpected right parenthesis"):
        mcp_prometheus.instant_query("sum(rate(x[5m])))")


@respx.mock
def test_firing_alerts_table():
    respx.get(f"{PROM}/api/v1/alerts").mock(
        return_value=ok(
            {
                "alerts": [
                    {
                        "labels": {
                            "alertname": "HighErrorRate",
                            "severity": "page",
                            "service_name": "checkout",
                        },
                        "annotations": {"summary": "checkout fails 30% of the requests it serves"},
                        "state": "firing",
                        "activeAt": "2026-12-01T10:00:00Z",
                    }
                ]
            }
        )
    )
    text = mcp_prometheus.firing_alerts()
    assert "HighErrorRate" in text
    assert 'service_name="checkout"' in text
    assert "checkout fails 30%" in text


@respx.mock
def test_find_metrics_needs_every_word():
    respx.get(f"{PROM}/api/v1/label/__name__/values").mock(
        return_value=ok(["traces_span_metrics_calls_total", "kafka_consumer_group_lag", "up"])
    )
    respx.get(f"{PROM}/api/v1/metadata").mock(
        return_value=ok(
            {"kafka_consumer_group_lag": [{"type": "gauge", "help": "Current approximate lag"}]}
        )
    )
    text = mcp_prometheus.find_metrics("consumer lag")
    assert "kafka_consumer_group_lag (gauge): Current approximate lag" in text
    assert "traces_span" not in text


@respx.mock
def test_metric_labels_counts_values():
    respx.get(f"{PROM}/api/v1/series").mock(
        return_value=ok(
            [
                {"__name__": "m", "service_name": "cart", "span_kind": "SPAN_KIND_SERVER"},
                {"__name__": "m", "service_name": "payment", "span_kind": "SPAN_KIND_SERVER"},
            ]
        )
    )
    text = mcp_prometheus.metric_labels("m")
    assert "service_name (2 values): cart, payment" in text
    assert "span_kind (1 values): SPAN_KIND_SERVER" in text


@respx.mock
def test_the_blindfold_hides_flag_names(monkeypatch):
    monkeypatch.setattr(
        mcp_common, "_hide_pattern", re.compile("paymentFailure|feature.?flag", re.I)
    )
    respx.get(f"{PROM}/api/v1/label/feature_flag_key/values").mock(
        return_value=ok(["paymentFailure", "cartFailure"])
    )
    text = mcp_prometheus.label_values("feature_flag_key")
    assert "paymentFailure" not in text
    assert "feature_flag" not in text
    assert "[hidden]" in text
    assert "cartFailure" in text


def test_long_answers_are_clipped():
    text = mcp_common.clip("x" * 7000, 6000)
    assert len(text) < 6100
    assert "1000 more characters cut" in text


def test_cadvisor_noise_is_cut():
    labels = {
        "__name__": "container_memory_working_set_bytes",
        "container": "email",
        "id": "/kubelet.slice/kubelet-kubepods.slice/cri-containerd-dbfa.scope",
        "name": "dbfa97446b205003cc0971f463ade3fdb2969075ed060d0ffcb03e7e87e9152c",
    }
    text = mcp_prometheus.labels_text(labels)
    assert "kubelet.slice" not in text
    assert 'name="dbfa97446b205003cc0971f463ade3fdb2969..."' in text
    assert 'container="email"' in text
