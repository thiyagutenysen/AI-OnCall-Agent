# what people read: an incident note after every investigation, and the eval's report
import json
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from oncall import alerts, fixes, settings


def money(value: float | None) -> str:
    return "-" if value is None else f"${value:.4f}"


def number(value: float | None) -> str:
    return "-" if value is None else f"{value:.1f}"


def seconds(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}s"


def share(value: float | None) -> str:
    return "-" if value is None else f"{value:.0%}"


def proposal_text(proposal: dict) -> str:
    # the proposal the way the on-call engineer sees it before saying yes or no
    fix = proposal["fix"]
    lines = [
        f"root cause: {proposal['root_cause_service']} ({proposal['fault']}),"
        f" confidence {proposal['confidence']:.0%}",
        "",
        proposal["summary"],
        "",
        "evidence:",
        *[f"  - {item}" for item in proposal["evidence"]],
        "",
        f"fix: {fix['action']}"
        + (f" {fix['namespace']}/{fix['deployment']}" if fix["deployment"] else ""),
    ]
    command = fixes.command_for(fix)
    if command:
        lines.append(f"  same as: {command}")
    lines.append(f"  {fix['why']}")
    return "\n".join(lines)


def incident_markdown(result: dict) -> str:
    proposal = result.get("proposal") or {}
    usage = result.get("usage") or {}
    names = ", ".join(sorted({a["name"] for a in result["alerts"]})) or "incident"
    lines = [
        f"# {names}",
        "",
        f"{datetime.now(UTC):%Y-%m-%d %H:%M} UTC, outcome: **{result.get('outcome') or '-'}**",
        "",
        "## Alerts",
        "",
        alerts.describe(result["alerts"]),
        "",
    ]
    if proposal:
        fix = proposal["fix"]
        lines += [
            "## Root cause",
            "",
            f"**{proposal['root_cause_service']}**, {proposal['fault']}"
            f" (confidence {proposal['confidence']:.0%})",
            "",
            proposal["summary"],
            "",
            *[f"- {item}" for item in proposal["evidence"]],
            "",
            "## Fix",
            "",
            f"{fix['action']}"
            + (f" on {fix['namespace']}/{fix['deployment']}" if fix["deployment"] else ""),
            "",
            fix["why"],
            "",
        ]
        command = fixes.command_for(fix)
        if command:
            lines += ["```bash", command, "```", ""]
    else:
        lines += ["## Root cause", "", "The agent didn't get to a proposal.", ""]
    decision = result.get("decision") or {}
    if decision:
        verdict = "approved" if decision.get("approved") else "rejected"
        reason = f": {decision['reason']}" if decision.get("reason") else ""
        lines += ["## Decision", "", f"{verdict} by {decision.get('by', '?')}{reason}", ""]
    fix_result = result.get("fix_result") or {}
    if fix_result:
        checked = fix_result.get("dry_run") or {}
        applied = fix_result.get("applied") or {}
        lines.append(f"dry run: {'ok' if checked.get('ok') else checked.get('error', '-')}")
        if applied:
            lines.append(f"applied: {'ok' if applied.get('ok') else applied.get('error', '-')}")
        lines.append("")
    lines += [
        "## What it took",
        "",
        f"{seconds(result.get('seconds_to_proposal'))} to the proposal,"
        f" {usage.get('llm_calls', 0)} llm calls, {usage.get('tool_calls', 0)} tool calls,"
        f" {usage.get('input_tokens', 0)} tokens in, {usage.get('output_tokens', 0)} out,"
        f" {money(usage.get('cost_usd'))}",
        "",
        f"trace id: `{result.get('trace_id', '-')}`",
    ]
    return "\n".join(lines) + "\n"


def save_incident(result: dict) -> Path:
    settings.INCIDENTS_DIR.mkdir(parents=True, exist_ok=True)
    first = result["alerts"][0]["name"] if result["alerts"] else "incident"
    stem = f"{datetime.now(UTC):%Y%m%d-%H%M%S}-{first}"
    data = json.dumps(result, indent=1, default=str)
    (settings.INCIDENTS_DIR / f"{stem}.json").write_text(data + "\n")
    path = settings.INCIDENTS_DIR / f"{stem}.md"
    path.write_text(incident_markdown(result))
    return path


def answers(runs: list[dict]) -> str:
    # what the agent said in each run, like "payment/errors x3"
    said = Counter()
    for run in runs:
        proposal = run.get("proposal")
        said[
            (
                f"{proposal['root_cause_service']}/{proposal['fault']}"
                if proposal
                else run.get("outcome", "?")
            )
        ] += 1
    return ", ".join(
        f"{answer} x{count}" if count > 1 else answer for answer, count in said.most_common()
    )


def eval_markdown(results: dict) -> str:
    summary = results["summary"]
    right = f"{share(summary['accuracy'])} ({summary['correct']}/{summary['runs']})"
    took = f"{seconds(summary['seconds_p50'])} / {seconds(summary['seconds_p95'])}"
    calls = f"{number(summary['llm_calls_mean'])} / {number(summary['tool_calls_mean'])}"
    fixed = f"{summary['fixes_proposed']} / {summary['fixes_dry_run_ok']}"
    rows = [
        ("root cause right (service and kind of fault)", right),
        ("right service", share(summary["service_accuracy"])),
        ("right kind of fault", share(summary["fault_accuracy"])),
        ("faults that fired an alert", f"{summary['detected']}/{summary['scenarios']}"),
        ("fault to alert, p50", seconds(summary["detect_seconds_p50"])),
        ("alert to proposal, p50 / p95", took),
        ("cost per incident", money(summary["cost_usd_mean"])),
        ("llm calls / tool calls per incident", calls),
        ("fixes proposed / passed the dry run", fixed),
        ("gave up / crashed", f"{summary['gave_up']} / {summary['crashed']}"),
    ]
    lines = [
        f"## {results['model']}, {summary['runs']} runs of {summary['scenarios']} scenarios",
        "",
        "| | |",
        "|---|---|",
        *[f"| {label} | {value} |" for label, value in rows],
        "",
        "| scenario | flag | expected | alert after | agent said | right | time p50 | cost |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for record in results["scenarios"]:
        runs = record.get("runs", [])
        expect = record["expect"]
        right = sum(run["score"]["correct"] for run in runs)
        took = [run["seconds_to_proposal"] for run in runs if run.get("seconds_to_proposal")]
        costs = [run["usage"]["cost_usd"] for run in runs if "usage" in run]
        faults = expect["fault"] if isinstance(expect["fault"], list) else [expect["fault"]]
        lines.append(
            f"| {record['scenario']} | {record['flag']}={record['variant']}"
            f" | {expect['service']}/{', '.join(faults)}"
            f" | {seconds(record.get('detect_seconds')) if record.get('alerts') else 'no alert'}"
            f" | {answers(runs) or '-'} | {right}/{len(runs)}"
            f" | {seconds(sorted(took)[len(took) // 2] if took else None)}"
            f" | {money(sum(costs) / len(costs) if costs else None)} |"
        )
    return "\n".join(lines) + "\n"
