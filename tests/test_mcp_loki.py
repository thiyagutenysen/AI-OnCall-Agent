import httpx
import pytest
import respx
from mcp.server.mcpserver.exceptions import ToolError

from oncall import mcp_loki

LOKI = "http://loki.test"


def streams(*streams):
    return httpx.Response(
        200, json={"status": "success", "data": {"resultType": "streams", "result": list(streams)}}
    )


@respx.mock
def test_repeated_messages_are_counted_once_newest_first():
    now = 1_764_583_200_000_000_000
    payment = {
        "stream": {"service_name": "payment", "detected_level": "error"},
        "values": [
            [str(now - i * 10**9), f"Payment request failed. Invalid token. order {1000 + i}"]
            for i in range(5)
        ],
    }
    checkout = {
        "stream": {"service_name": "checkout", "detected_level": "warn"},
        "values": [[str(now - 30 * 10**9), "failed to charge card"]],
    }
    respx.get(f"{LOKI}/loki/api/v1/query_range").mock(return_value=streams(payment, checkout))
    text = mcp_loki.query_logs('{service_name=~"payment|checkout"}')
    lines = text.splitlines()
    assert lines[0].startswith("6 lines in the last 15m, 2 distinct messages")
    assert "payment" in lines[2] and " 5 " in lines[2] and "error" in lines[2]
    assert "order 1000" in lines[2]
    assert "checkout" in lines[3] and "warn" in lines[3]


@respx.mock
def test_loki_parse_errors_reach_the_llm():
    respx.get(f"{LOKI}/loki/api/v1/query_range").mock(
        return_value=httpx.Response(400, text="parse error at line 1, col 2: syntax error")
    )
    with pytest.raises(ToolError, match="parse error at line 1"):
        mcp_loki.query_logs("{bad")


@respx.mock
def test_metric_query_sorted_by_value():
    respx.get(f"{LOKI}/loki/api/v1/query").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "resultType": "vector",
                    "result": [
                        {"metric": {"service_name": "cart"}, "value": [1, "3"]},
                        {"metric": {"service_name": "payment"}, "value": [1, "120"]},
                    ],
                },
            },
        )
    )
    text = mcp_loki.log_metric_query('sum by (service_name) (count_over_time({a="b"}[5m]))')
    assert text.splitlines()[1] == '120  {service_name="payment"}'
