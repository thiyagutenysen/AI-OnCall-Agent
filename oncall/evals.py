# the eval harness. for every scenario in scenarios.yaml:
#   1. wait till no alert is firing, so every incident starts from a calm cluster
#   2. turn one of the demo's feature flags on, that's the known root cause
#   3. wait for prometheus to fire a new alert, then a bit longer so related alerts join in
#   4. let the agent investigate, a few times side by side on the same live incident
#   5. score every answer against the flag: the right service, the right kind of fault
#   6. turn the flag off, restart what a leak left behind, and wait for calm again
# results are saved after every scenario, so a crash halfway keeps what was done
import asyncio
import json
import logging
import re
import statistics
import time
from datetime import UTC, datetime
from pathlib import Path

import httpx
import yaml

from oncall import agent, alerts, doctor, fixes, flags, models, settings
from oncall.mcp_client import McpTools
from oncall.runbooks import RunbookIndex

# constants
HISTORY_S = 30 * 60
QUIET_SETTLE_S = 60
QUIET_TIMEOUT_S = 600
ALERT_TIMEOUT_S = 480
GROUP_WAIT_S = 45
POLL_S = 10

logger = logging.getLogger(__name__)


def load_scenarios(path: Path | None = None) -> dict:
    data = yaml.safe_load((path or settings.SCENARIOS_FILE).read_text())
    seen = set()
    for scenario in data["scenarios"]:
        for key in ("id", "flag", "variant", "expect"):
            if key not in scenario:
                raise ValueError(f"scenario {scenario.get('id', '?')} has no {key}")
        if scenario["id"] in seen:
            raise ValueError(f"two scenarios are called {scenario['id']}")
        seen.add(scenario["id"])
        faults = scenario["expect"]["fault"]
        for fault in faults if isinstance(faults, list) else [faults]:
            if fault not in agent.FAULTS:
                raise ValueError(f"scenario {scenario['id']} expects an unknown fault {fault!r}")
    return data


def pick(scenarios: list[dict], ids: list[str] | None = None, shard: str | None = None) -> list:
    chosen = [s for s in scenarios if not ids or s["id"] in ids]
    if ids and len(chosen) != len(set(ids)):
        missing = set(ids) - {s["id"] for s in chosen}
        raise ValueError(f"no scenario called {', '.join(sorted(missing))}")
    if shard:
        # "2/4" is the second of four slices, so ci can run the slices on separate machines
        number, total = (int(x) for x in shard.split("/"))
        chosen = chosen[number - 1 :: total]
    return chosen


def missing_flags(chosen: list[dict], available: dict) -> list[str]:
    # scenarios whose flag or variant the running demo doesn't have, newer demos add and rename
    missing = []
    for scenario in chosen:
        variants = available.get(scenario["flag"], {}).get("variants", {})
        if scenario["variant"] not in variants:
            missing.append(f"{scenario['id']} ({scenario['flag']}={scenario['variant']})")
    return missing


def service_key(name: str) -> str:
    # payment, PaymentService, payment-service and "the payment service" are all the same one
    key = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    key = key.removeprefix("the").removeprefix("opentelemetrydemo").removeprefix("oteldemo")
    return key.removesuffix("service") or key


def score(proposal: dict | None, expect: dict) -> dict:
    if not proposal:
        return {
            "service_ok": False,
            "fault_ok": False,
            "correct": False,
            "fix_on_root_cause": False,
        }
    services = {service_key(s) for s in [expect["service"], *expect.get("also", [])]}
    faults = expect["fault"] if isinstance(expect["fault"], list) else [expect["fault"]]
    service_ok = service_key(proposal["root_cause_service"]) in services
    fault_ok = proposal["fault"] in faults
    fix = proposal.get("fix") or {}
    acts = fix.get("action", "none") != "none"
    return {
        "service_ok": service_ok,
        "fault_ok": fault_ok,
        "correct": service_ok and fault_ok,
        "fix_on_root_cause": acts and service_key(fix.get("deployment", "")) in services,
    }


async def firing(include_pending: bool = False) -> list[dict]:
    return await asyncio.to_thread(alerts.from_prometheus, None, include_pending)


async def wait_until_quiet(
    timeout: float = QUIET_TIMEOUT_S, settle: float = QUIET_SETTLE_S
) -> bool:
    # calm means nothing firing or pending for `settle` seconds in a row
    started = time.monotonic()
    quiet_since = None
    while time.monotonic() - started < timeout:
        if await firing(include_pending=True):
            quiet_since = None
        else:
            quiet_since = quiet_since or time.monotonic()
            if time.monotonic() - quiet_since >= settle:
                return True
        await asyncio.sleep(POLL_S)
    names = sorted({a["name"] for a in await firing(include_pending=True)})
    logger.warning("not calm after %ds, still active: %s", timeout, ", ".join(names))
    return False


def demo_age() -> float | None:
    # seconds since the youngest container in the demo started, from cadvisor
    promql = (
        "time() - max(container_start_time_seconds"
        f'{{namespace="{settings.DEMO_NAMESPACE}", container!="", container!="POD"}})'
    )
    try:
        response = httpx.get(
            f"{settings.PROMETHEUS_URL}/api/v1/query", params={"query": promql}, timeout=20
        )
        result = response.json()["data"]["result"]
    except (httpx.HTTPError, KeyError, ValueError):
        return None
    return float(result[0]["value"][1]) if result else None


async def wait_for_history(needed: float = HISTORY_S) -> float:
    # LatencyJump and TrafficSpike compare the last minutes with 15 to 25 minutes ago. on a younger
    # demo that's its start, when there was hardly any traffic yet, and the second eval run got
    # TrafficSpike on a steady frontend in half its scenarios. so the first fault waits for history
    age = await asyncio.to_thread(demo_age)
    if age is None:
        logger.warning("can't tell how old the demo is, starting anyway")
        return 0.0
    wait = max(0.0, needed - age)
    if wait:
        logger.info("the demo is %d minutes old, waiting %d more", age // 60, wait // 60 + 1)
        await asyncio.sleep(wait)
    return wait


async def wait_for_alerts(timeout: float, ignore: set[str]) -> tuple[list[dict], float | None]:
    # the first new firing alert starts the incident, then GROUP_WAIT_S more for the rest
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        new = [a for a in await firing() if alerts.fingerprint(a) not in ignore]
        if new:
            detected = time.monotonic() - started
            await asyncio.sleep(GROUP_WAIT_S)
            grouped = [a for a in await firing() if alerts.fingerprint(a) not in ignore]
            return grouped or new, round(detected, 1)
        await asyncio.sleep(POLL_S)
    return [], None


async def investigate_once(scenario: dict, found: list[dict], repeat: int, mcp, index) -> dict:
    cassette = models.Cassette(settings.CASSETTES_DIR / f"{scenario['id']}#{repeat}.json")
    try:
        result = await agent.handle(
            found,
            mcp.tools,
            index,
            mode="record",
            cassette=cassette,
            approval="dry_run",
            labels={"scenario": scenario["id"], "repeat": repeat},
        )
    # one crashed run is a result too, the eval goes on with the others
    except Exception as error:
        logger.exception("run %d of %s crashed", repeat, scenario["id"])
        result = {"outcome": "crashed", "error": f"{type(error).__name__}: {error}"}
    result["repeat"] = repeat
    result["score"] = score(result.get("proposal"), scenario["expect"])
    cassette.save(
        {
            "scenario": scenario["id"],
            "repeat": repeat,
            "model": settings.MODEL,
            "alerts": found,
            "expect": scenario["expect"],
            "proposal": result.get("proposal"),
            "outcome": result.get("outcome"),
            "score": result["score"],
            "seconds_to_proposal": result.get("seconds_to_proposal"),
        }
    )
    return result


async def run_scenario(scenario: dict, repeats: int, mcp, index) -> dict:
    record = {
        "scenario": scenario["id"],
        "flag": scenario["flag"],
        "variant": scenario["variant"],
        "expect": scenario["expect"],
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    logger.info("scenario %s: waiting for a calm cluster", scenario["id"])
    record["calm_before"] = await wait_until_quiet()
    # what was already firing or pending before the flag isn't the incident, even if it fires later
    record["active_before"] = await firing(include_pending=True)
    ignore = {alerts.fingerprint(a) for a in record["active_before"]}
    await asyncio.to_thread(flags.set_flag, scenario["flag"], scenario["variant"])
    try:
        logger.info(
            "scenario %s: %s is %s, waiting for an alert",
            scenario["id"],
            scenario["flag"],
            scenario["variant"],
        )
        found, detect_seconds = await wait_for_alerts(scenario.get("wait", ALERT_TIMEOUT_S), ignore)
        record["detect_seconds"] = detect_seconds
        record["alerts"] = found
        # how the cluster looked when the alert fired, or when the wait ran out without one.
        # that's what tells you which threshold a missed fault didn't reach
        record["signals"] = await asyncio.to_thread(doctor.signals)
        record["runs"] = []
        if found:
            names = ", ".join(sorted({a["name"] for a in found}))
            logger.info(
                "scenario %s: %s fired after %ss, investigating",
                scenario["id"],
                names,
                detect_seconds,
            )
            jobs = [investigate_once(scenario, found, r, mcp, index) for r in range(repeats)]
            record["runs"] = list(await asyncio.gather(*jobs))
        else:
            logger.warning("scenario %s: no alert fired", scenario["id"])
    finally:
        await asyncio.to_thread(flags.set_flag, scenario["flag"], "off")
        for deployment in scenario.get("restart", []):
            plan = {
                "action": "rollout_restart",
                "namespace": settings.DEMO_NAMESPACE,
                "deployment": deployment,
            }
            await asyncio.to_thread(fixes.run, plan, False)
    return record


def percentile(values: list[float], share: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, round(share * (len(ordered) - 1)))]


def summarise(records: list[dict]) -> dict:
    runs = [run for record in records for run in record.get("runs", [])]
    detected = [r for r in records if r.get("alerts")]
    count = len(runs)

    def share(key: str) -> float | None:
        return round(sum(run["score"][key] for run in runs) / count, 3) if count else None

    def mean(values: list) -> float | None:
        return round(statistics.mean(values), 6) if values else None

    seconds = [run["seconds_to_proposal"] for run in runs if run.get("seconds_to_proposal")]
    usage = [run["usage"] for run in runs if "usage" in run]
    acted = [
        run
        for run in runs
        if ((run.get("proposal") or {}).get("fix") or {}).get("action", "none") != "none"
    ]
    dry_run_ok = [
        run for run in acted if ((run.get("fix_result") or {}).get("dry_run") or {}).get("ok")
    ]
    return {
        "scenarios": len(records),
        "detected": len(detected),
        "runs": count,
        "correct": sum(run["score"]["correct"] for run in runs),
        "accuracy": share("correct"),
        "service_accuracy": share("service_ok"),
        "fault_accuracy": share("fault_ok"),
        "detect_seconds_p50": percentile(
            [r["detect_seconds"] for r in detected if r.get("detect_seconds") is not None], 0.5
        ),
        "seconds_p50": percentile(seconds, 0.5),
        "seconds_p95": percentile(seconds, 0.95),
        "cost_usd_mean": mean([u["cost_usd"] for u in usage]),
        "cost_usd_total": round(sum(u["cost_usd"] for u in usage), 4),
        "input_tokens_mean": mean([u["input_tokens"] for u in usage]),
        "output_tokens_mean": mean([u["output_tokens"] for u in usage]),
        "llm_calls_mean": mean([u["llm_calls"] for u in usage]),
        "tool_calls_mean": mean([u["tool_calls"] for u in usage]),
        "fixes_proposed": len(acted),
        "fixes_dry_run_ok": len(dry_run_ok),
        "gave_up": sum(run.get("outcome") == "gave_up" for run in runs),
        "crashed": sum(run.get("outcome") == "crashed" for run in runs),
    }


def save(results: dict, path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(results, indent=1, default=str) + "\n")


async def run_eval(
    ids: list[str] | None = None,
    repeats: int = 3,
    shard: str | None = None,
    out: Path | None = None,
) -> dict:
    data = load_scenarios()
    chosen = pick(data["scenarios"], ids, shard)
    # the blindfold, set before the mcp servers start so they get it
    settings.HIDE = data.get("hide", "")
    out = out or settings.RESULTS_DIR / f"{settings.MODEL.split(':')[-1]}.json"
    results = {
        "model": settings.MODEL,
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "repeats": repeats,
        "shard": shard,
        "scenarios": [],
    }
    missing = missing_flags(chosen, await asyncio.to_thread(flags.read_flags))
    if missing:
        raise ValueError(f"the demo has no such flag or variant for: {', '.join(missing)}")
    index = RunbookIndex()
    async with McpTools() as mcp:
        logger.info("turned off before starting: %s", await asyncio.to_thread(flags.all_off))
        await wait_for_history()
        for scenario in chosen:
            record = await run_scenario(scenario, repeats, mcp, index)
            results["scenarios"].append(record)
            results["summary"] = summarise(results["scenarios"])
            save(results, out)
    results["finished_at"] = datetime.now(UTC).isoformat(timespec="seconds")
    save(results, out)
    return results


def merge(paths: list[Path], out: Path) -> dict:
    # the shards' results back into one file
    parts = [json.loads(p.read_text()) for p in paths]
    order = [s["id"] for s in load_scenarios()["scenarios"]]
    records = [r for part in parts for r in part["scenarios"]]
    records.sort(key=lambda r: order.index(r["scenario"]) if r["scenario"] in order else len(order))
    results = {
        "model": parts[0]["model"],
        "started_at": min(p["started_at"] for p in parts),
        "finished_at": max(p.get("finished_at", p["started_at"]) for p in parts),
        "repeats": parts[0]["repeats"],
        "scenarios": records,
        "summary": summarise(records),
    }
    save(results, out)
    return results


async def replay_all(index=None) -> list[dict]:
    # every recorded run again, from its cassette. no cluster, no key, no cost
    index = index or RunbookIndex(embeddings="none")
    replayed = []
    for path in sorted(settings.CASSETTES_DIR.glob("*.json")):
        cassette = models.Cassette.load(path)
        result = await agent.handle(
            cassette.data["alerts"],
            None,
            index,
            mode="replay",
            cassette=cassette,
            approval="dry_run",
        )
        result["score"] = score(result.get("proposal"), cassette.data["expect"])
        # how long it took when it was recorded, a replay takes no time at all
        result["seconds_to_proposal"] = cassette.data.get("seconds_to_proposal")
        result["scenario"] = cassette.data["scenario"]
        result["repeat"] = cassette.data["repeat"]
        result["recorded_score"] = cassette.data.get("score")
        replayed.append(result)
    return replayed
