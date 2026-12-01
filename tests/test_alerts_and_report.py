import json

import httpx
import respx

from oncall import alerts, report


def test_alertmanager_webhook_file(tmp_path):
    body = {
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "KafkaConsumerLagHigh",
                    "severity": "page",
                    "group": "fraud-detection",
                },
                "annotations": {"summary": "fraud-detection is 900 messages behind"},
                "startsAt": "2026-12-01T10:00:00Z",
            }
        ]
    }
    path = tmp_path / "webhook.json"
    path.write_text(json.dumps(body))
    [alert] = alerts.from_file(path)
    assert alert["name"] == "KafkaConsumerLagHigh"
    assert alert["labels"] == {"group": "fraud-detection"}
    text = alerts.describe([alert])
    assert text.startswith("- KafkaConsumerLagHigh (firing, page) group=fraud-detection")
    assert "summary: fraud-detection is 900 messages behind" in text


@respx.mock
def test_only_firing_alerts_unless_asked():
    respx.get("http://prometheus.test/api/v1/alerts").mock(
        return_value=httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "alerts": [
                        {"labels": {"alertname": "A"}, "state": "firing", "annotations": {}},
                        {"labels": {"alertname": "B"}, "state": "pending", "annotations": {}},
                    ]
                },
            },
        )
    )
    assert [a["name"] for a in alerts.from_prometheus()] == ["A"]
    assert [a["name"] for a in alerts.from_prometheus(include_pending=True)] == ["A", "B"]


def test_incident_note(alert):
    result = {
        "alerts": [alert],
        "outcome": "approved",
        "proposal": {
            "root_cause_service": "payment",
            "fault": "errors",
            "summary": "payment fails charges.",
            "evidence": ["payment server spans fail 50%"],
            "fix": {
                "action": "rollout_restart",
                "namespace": "otel-demo",
                "deployment": "payment",
                "why": "stopgap",
            },
            "confidence": 0.7,
        },
        "decision": {"approved": True, "by": "chella"},
        "fix_result": {"dry_run": {"ok": True}, "applied": {"ok": True}},
        "seconds_to_proposal": 42.4,
        "usage": {
            "llm_calls": 6,
            "tool_calls": 9,
            "input_tokens": 30000,
            "output_tokens": 900,
            "cost_usd": 0.0031,
        },
        "trace_id": "abc",
    }
    note = report.incident_markdown(result)
    assert "**payment**, errors (confidence 70%)" in note
    assert "kubectl -n otel-demo rollout restart deployment/payment" in note
    assert "approved by chella" in note
    assert "42s to the proposal, 6 llm calls, 9 tool calls" in note
    assert "$0.0031" in note


def test_eval_report_table():
    results = {
        "model": "deepseek:deepseek-flash",
        "scenarios": [
            {
                "scenario": "payment_failure",
                "flag": "paymentFailure",
                "variant": "50%",
                "expect": {"service": "payment", "fault": "errors"},
                "alerts": [{"name": "HighErrorRate"}],
                "detect_seconds": 95.0,
                "runs": [
                    {
                        "score": {"correct": True},
                        "proposal": {"root_cause_service": "payment", "fault": "errors"},
                        "seconds_to_proposal": 50.0,
                        "usage": {"cost_usd": 0.002},
                    }
                ],
            }
        ],
        "summary": {
            "scenarios": 1,
            "detected": 1,
            "runs": 1,
            "correct": 1,
            "accuracy": 1.0,
            "service_accuracy": 1.0,
            "fault_accuracy": 1.0,
            "detect_seconds_p50": 95.0,
            "seconds_p50": 50.0,
            "seconds_p95": 50.0,
            "cost_usd_mean": 0.002,
            "llm_calls_mean": 5,
            "tool_calls_mean": 8,
            "fixes_proposed": 0,
            "fixes_dry_run_ok": 0,
            "gave_up": 0,
            "crashed": 0,
        },
    }
    text = report.eval_markdown(results)
    assert "| root cause right (service and kind of fault) | 100% (1/1) |" in text
    assert "| llm calls / tool calls per incident | 5.0 / 8.0 |" in text
    row = "| payment_failure | paymentFailure=50% | payment/errors | 95s | payment/errors | 1/1 |"
    assert row + " 50s | $0.0020 |" in text
    # more than one right kind of fault, without a | that would split the table's cell
    results["scenarios"][0]["expect"]["fault"] = ["errors", "unreachable"]
    text = report.eval_markdown(results)
    assert "| payment/errors, unreachable |" in text
