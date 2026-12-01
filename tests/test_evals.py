import json
import re

import httpx
import pytest
import respx

from oncall import evals, flags

DEMO = "http://demo.test"


def test_service_names_are_compared_loosely():
    same = [
        "payment",
        "PaymentService",
        "payment-service",
        "the payment service",
        "oteldemo.PaymentService",
    ]
    assert {evals.service_key(name) for name in same} == {"payment"}
    assert evals.service_key("product-catalog") == evals.service_key("ProductCatalogService")
    assert evals.service_key("cart") != evals.service_key("checkout")


def test_score():
    expect = {"service": "checkout", "also": ["payment"], "fault": "unreachable"}
    proposal = {
        "root_cause_service": "payment",
        "fault": "unreachable",
        "fix": {"action": "rollback", "deployment": "checkout"},
    }
    assert evals.score(proposal, expect) == {
        "service_ok": True,
        "fault_ok": True,
        "correct": True,
        "fix_on_root_cause": True,
    }
    wrong = {**proposal, "fault": "errors", "fix": {"action": "none"}}
    scored = evals.score(wrong, expect)
    assert scored["service_ok"] and not scored["fault_ok"] and not scored["correct"]
    assert not scored["fix_on_root_cause"]
    assert evals.score(None, expect)["correct"] is False
    assert evals.score(
        {**proposal, "fault": "latency"}, {**expect, "fault": ["errors", "latency"]}
    )["correct"]


def test_the_scenarios_file_is_valid_and_the_blindfold_covers_every_flag():
    data = evals.load_scenarios()
    assert len(data["scenarios"]) >= 10
    hide = re.compile(data["hide"], re.IGNORECASE)
    for scenario in data["scenarios"]:
        assert hide.search(scenario["flag"]), f"{scenario['flag']} isn't hidden"
    assert hide.search("Feature Flag adManualGc enabled")
    assert hide.search("feature_flag_key")
    assert not hide.search("payment service fails")


def test_flags_the_demo_doesnt_have_are_caught_before_anything_runs():
    available = {"paymentFailure": {"variants": {"off": 0, "50%": 0.5}}}
    chosen = [
        {"id": "a", "flag": "paymentFailure", "variant": "50%"},
        {"id": "b", "flag": "paymentFailure", "variant": "3sec"},
        {"id": "c", "flag": "kafkaConsumerDead", "variant": "on"},
    ]
    assert evals.missing_flags(chosen, available) == [
        "b (paymentFailure=3sec)",
        "c (kafkaConsumerDead=on)",
    ]


def test_pick_and_shards():
    scenarios = [{"id": f"s{i}"} for i in range(1, 8)]
    assert [s["id"] for s in evals.pick(scenarios, shard="1/3")] == ["s1", "s4", "s7"]
    assert [s["id"] for s in evals.pick(scenarios, shard="3/3")] == ["s3", "s6"]
    assert [s["id"] for s in evals.pick(scenarios, ["s2"])] == ["s2"]
    with pytest.raises(ValueError, match="no scenario called nope"):
        evals.pick(scenarios, ["nope"])


def run(correct, seconds=60.0, cost=0.01, action="none", dry_run_ok=False, outcome="approved"):
    return {
        "outcome": outcome,
        "score": {
            "correct": correct,
            "service_ok": correct,
            "fault_ok": True,
            "fix_on_root_cause": False,
        },
        "seconds_to_proposal": seconds,
        "usage": {
            "cost_usd": cost,
            "input_tokens": 1000,
            "output_tokens": 100,
            "llm_calls": 5,
            "tool_calls": 8,
        },
        "proposal": {"root_cause_service": "x", "fault": "errors", "fix": {"action": action}},
        "fix_result": {"dry_run": {"ok": dry_run_ok}},
    }


def test_summarise():
    records = [
        {
            "scenario": "a",
            "alerts": [{}],
            "detect_seconds": 100,
            "runs": [run(True), run(True, 120)],
        },
        {
            "scenario": "b",
            "alerts": [{}],
            "detect_seconds": 200,
            "runs": [run(False, 30, action="rollback", dry_run_ok=True)],
        },
        {"scenario": "c", "alerts": [], "detect_seconds": None, "runs": []},
    ]
    summary = evals.summarise(records)
    assert summary["runs"] == 3 and summary["correct"] == 2
    assert summary["accuracy"] == pytest.approx(0.667)
    assert summary["detected"] == 2 and summary["scenarios"] == 3
    assert summary["seconds_p50"] == 60
    assert summary["fixes_proposed"] == 1 and summary["fixes_dry_run_ok"] == 1
    assert summary["cost_usd_total"] == pytest.approx(0.03)


def test_merge_keeps_the_scenarios_order(tmp_path):
    first_id, second_id = (s["id"] for s in evals.load_scenarios()["scenarios"][:2])
    part = {"model": "m", "started_at": "2026-12-01T10:00:00+00:00", "repeats": 1}
    one = tmp_path / "one.json"
    two = tmp_path / "two.json"
    one.write_text(
        json.dumps(
            {
                **part,
                "scenarios": [
                    {
                        "scenario": second_id,
                        "runs": [run(True)],
                        "alerts": [{}],
                        "detect_seconds": 5,
                    }
                ],
            }
        )
    )
    two.write_text(
        json.dumps(
            {
                **part,
                "scenarios": [
                    {
                        "scenario": first_id,
                        "runs": [run(False)],
                        "alerts": [{}],
                        "detect_seconds": 5,
                    }
                ],
            }
        )
    )
    merged = evals.merge([one, two], tmp_path / "all.json")
    assert [r["scenario"] for r in merged["scenarios"]] == [first_id, second_id]
    assert merged["summary"]["runs"] == 2


async def test_waiting_for_alerts_ignores_old_ones(monkeypatch):
    monkeypatch.setattr(evals, "POLL_S", 0)
    monkeypatch.setattr(evals, "GROUP_WAIT_S", 0)
    old = {"name": "Old", "labels": {}}
    new = {"name": "HighErrorRate", "labels": {"service_name": "payment"}}
    answers = [[old], [old], [old, new]]

    async def firing(include_pending=False):
        return answers.pop(0) if len(answers) > 1 else answers[0]

    monkeypatch.setattr(evals, "firing", firing)
    found, detected = await evals.wait_for_alerts(5, ignore={evals.alerts.fingerprint(old)})
    assert found == [new] and detected is not None


async def test_no_alert_in_time(monkeypatch):
    monkeypatch.setattr(evals, "POLL_S", 0)

    async def firing(include_pending=False):
        return []

    monkeypatch.setattr(evals, "firing", firing)
    assert await evals.wait_for_alerts(0.05, ignore=set()) == ([], None)


async def test_a_young_demo_gets_time_to_build_history(monkeypatch):
    monkeypatch.setattr(evals, "demo_age", lambda: 0.0)
    assert await evals.wait_for_history(needed=0.05) == pytest.approx(0.05)
    monkeypatch.setattr(evals, "demo_age", lambda: 3600.0)
    assert await evals.wait_for_history(needed=1800) == 0
    monkeypatch.setattr(evals, "demo_age", lambda: None)
    assert await evals.wait_for_history(needed=1800) == 0


async def test_an_alert_pending_before_the_flag_is_not_the_incident(monkeypatch):
    monkeypatch.setattr(evals, "POLL_S", 0)
    monkeypatch.setattr(evals, "GROUP_WAIT_S", 0)
    noisy = {"name": "ContainerMemoryHigh", "state": "pending", "labels": {"container": "ad"}}
    real = {"name": "HighErrorRate", "state": "firing", "labels": {"service_name": "payment"}}
    flag_calls = []

    async def not_calm():
        return False

    async def firing(include_pending=False):
        # the noisy one is pending before the flag goes on and fires after, next to the real one
        if not flag_calls:
            return [noisy] if include_pending else []
        return [{**noisy, "state": "firing"}, real]

    async def investigate(scenario, found, repeat, mcp, index):
        return {"repeat": repeat, "alerts": found}

    monkeypatch.setattr(evals, "wait_until_quiet", not_calm)
    monkeypatch.setattr(evals, "firing", firing)
    monkeypatch.setattr(evals.flags, "set_flag", lambda flag, variant: flag_calls.append(variant))
    monkeypatch.setattr(evals.doctor, "signals", lambda: {"requests a second": []})
    monkeypatch.setattr(evals, "investigate_once", investigate)
    scenario = {
        "id": "payment_failure",
        "flag": "paymentFailure",
        "variant": "50%",
        "expect": {"service": "payment", "fault": "errors"},
    }
    record = await evals.run_scenario(scenario, 2, mcp=None, index=None)
    assert record["calm_before"] is False
    assert record["active_before"] == [noisy]
    assert record["alerts"] == [real]
    assert [run["alerts"] for run in record["runs"]] == [[real], [real]]
    assert record["signals"] == {"requests a second": []}
    assert flag_calls == ["50%", "off"]


@respx.mock
def test_set_flag_changes_only_that_flag():
    current = {
        "paymentFailure": {
            "defaultVariant": "off",
            "variants": {"off": 0, "50%": 0.5},
            "state": "ENABLED",
        },
        "adFailure": {
            "defaultVariant": "off",
            "variants": {"off": False, "on": True},
            "state": "ENABLED",
        },
    }
    respx.get(f"{DEMO}/feature/api/read").mock(
        return_value=httpx.Response(200, json={"flags": current})
    )
    write = respx.post(f"{DEMO}/feature/api/write").mock(return_value=httpx.Response(200, json={}))
    flags.set_flag("paymentFailure", "50%")
    sent = json.loads(write.calls[0].request.content)["data"]
    assert sent["flags"]["paymentFailure"]["defaultVariant"] == "50%"
    assert sent["flags"]["adFailure"]["defaultVariant"] == "off"
    assert sent["$schema"] == flags.SCHEMA
    with pytest.raises(KeyError, match="no variant"):
        flags.set_flag("paymentFailure", "99%")


@respx.mock
def test_a_flag_with_a_targeting_rule_is_set_in_the_rule():
    # productCatalogFailure answers from its rule, "off" for every product until it's turned on
    rule = {"if": [{"==": [{"var": "product_id"}, "OLJCESPC7Z"]}, "off", "off"]}
    current = {
        "productCatalogFailure": {
            "defaultVariant": "off",
            "variants": {"off": False, "on": True},
            "state": "ENABLED",
            "targeting": rule,
        }
    }
    respx.get(f"{DEMO}/feature/api/read").mock(
        side_effect=lambda request: httpx.Response(200, json={"flags": current})
    )
    write = respx.post(f"{DEMO}/feature/api/write").mock(return_value=httpx.Response(200, json={}))
    flags.set_flag("productCatalogFailure", "on", DEMO)
    sent = json.loads(write.calls[0].request.content)["data"]["flags"]["productCatalogFailure"]
    assert sent["targeting"]["if"][1:] == ["on", "off"]
    assert flags.variant_of(sent) == "on"
    current["productCatalogFailure"] = sent
    assert flags.turned_on(DEMO) == {"productCatalogFailure": "on"}
    assert flags.all_off(DEMO) == ["productCatalogFailure"]
    sent = json.loads(write.calls[1].request.content)["data"]["flags"]["productCatalogFailure"]
    assert sent["targeting"]["if"][1:] == ["off", "off"]
    assert sent["defaultVariant"] == "off"
