# read-only prometheus tools over mcp
# it only calls the query apis (alerts, rules, query, query_range, series, labels, metadata),
# never the admin or write ones
#   python -m oncall.mcp_prometheus      runs it on stdio, for this agent or any mcp client
import logging
import os
import time
from datetime import datetime

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from oncall.mcp_common import READ_ONLY, age, answer, number, setup_logging, table

# constants
PROMETHEUS_URL = os.getenv("PROMETHEUS_URL", "http://localhost:9090").rstrip("/")
TIMEOUT_S = 20
MAX_SERIES = 20
MAX_METRICS = 80
MAX_LABEL_VALUES = 15
MAX_LABEL_LENGTH = 40
TREND_POINTS = 8

logger = logging.getLogger("oncall.mcp_prometheus")

server = MCPServer(
    "prometheus",
    instructions=(
        "Read-only Prometheus: firing alerts, alert rules, PromQL instant and range queries, "
        "and finding metric names and their labels."
    ),
    log_level="WARNING",
)


def get(path: str, params: dict | list | None = None) -> dict | list:
    # one call to the prometheus http api. prometheus' own error (like a promql parse error)
    # goes back to the llm word for word, so it can fix its query
    try:
        response = httpx.get(f"{PROMETHEUS_URL}{path}", params=params, timeout=TIMEOUT_S)
    except httpx.HTTPError as error:
        raise ToolError(f"can't reach prometheus at {PROMETHEUS_URL}: {error}") from error
    try:
        body = response.json()
    except ValueError:
        body = {}
    if response.status_code != 200 or body.get("status") != "success":
        message = body.get("error") or response.text[:300]
        raise ToolError(f"prometheus said {response.status_code}: {message}")
    return body["data"]


def label_value(key: str, value: str) -> str | None:
    # cadvisor's cgroup paths say nothing the pod and container labels don't, and cost a lot of
    # tokens. other long values (container ids) are cut, the start is enough to tell them apart
    if key == "id" and value.startswith("/"):
        return None
    if len(value) > MAX_LABEL_LENGTH:
        return value[: MAX_LABEL_LENGTH - 3] + "..."
    return value


def labels_text(labels: dict) -> str:
    name = labels.get("__name__", "")
    shown = [(k, label_value(k, v)) for k, v in sorted(labels.items()) if k != "__name__"]
    inner = ", ".join(f'{k}="{v}"' for k, v in shown if v is not None)
    return f"{name}{{{inner}}}"


def split_labels(metrics: list[dict]) -> tuple[dict, list[dict]]:
    # labels with the same value on every series are said once at the top, which saves a lot of
    # tokens with the long resource labels otlp metrics carry
    if len(metrics) < 2:
        return {}, metrics
    shared = {k: v for k, v in metrics[0].items() if all(m.get(k) == v for m in metrics[1:])}
    return shared, [{k: v for k, v in m.items() if k not in shared} for m in metrics]


def vector_text(results: list[dict]) -> str:
    rows = sorted(results, key=lambda r: float(r["value"][1]), reverse=True)
    shown = rows[:MAX_SERIES]
    shared, labels = split_labels([r["metric"] for r in shown])
    lines = [
        f"{len(rows)} series" + (f", top {len(shown)} by value" if len(rows) > len(shown) else "")
    ]
    if shared:
        lines.append(f"same on all of them: {labels_text(shared)}")
    for result, own in zip(shown, labels, strict=True):
        lines.append(f"{number(float(result['value'][1]))}  {labels_text(own)}")
    return "\n".join(lines)


def trend(values: list[list], end: float) -> str:
    # a few evenly spaced points, oldest first, with how long ago each one was
    if len(values) <= TREND_POINTS:
        picked = values
    else:
        step = (len(values) - 1) / (TREND_POINTS - 1)
        picked = [values[round(i * step)] for i in range(TREND_POINTS)]
    parts = []
    for stamp, value in picked:
        minutes_ago = round((end - float(stamp)) / 60)
        parts.append(f"-{minutes_ago}m {number(float(value))}")
    return " | ".join(parts)


def matrix_text(results: list[dict], end: float) -> str:
    summaries = []
    for result in results:
        numbers = [float(v) for _, v in result["values"]]
        numbers = [n for n in numbers if n == n] or [float("nan")]
        summaries.append((max(numbers), result, numbers))
    summaries.sort(key=lambda s: s[0] if s[0] == s[0] else float("-inf"), reverse=True)
    shown = summaries[:MAX_SERIES]
    shared, labels = split_labels([s[1]["metric"] for s in shown])
    lines = [
        f"{len(results)} series"
        + (f", top {len(shown)} by their highest value" if len(results) > len(shown) else "")
    ]
    if shared:
        lines.append(f"same on all of them: {labels_text(shared)}")
    for (highest, result, numbers), own in zip(shown, labels, strict=True):
        average = sum(numbers) / len(numbers)
        lines.append(
            f"{labels_text(own)}  min {number(min(numbers))}  avg {number(average)}"
            f"  max {number(highest)}  last {number(numbers[-1])}"
        )
        lines.append(f"  {trend(result['values'], end)}")
    return "\n".join(lines)


@server.tool(annotations=READ_ONLY)
def firing_alerts() -> str:
    """Alerts that are firing or pending right now, with their labels, summary and how long they
    have been active."""
    alerts = get("/api/v1/alerts")["alerts"]
    rows = []
    for alert in sorted(alerts, key=lambda a: (a["state"], a["labels"].get("alertname", ""))):
        labels = {k: v for k, v in alert["labels"].items() if k not in ("alertname", "severity")}
        active = alert.get("activeAt", "")
        since = age(datetime.fromisoformat(active.replace("Z", "+00:00"))) if active else "-"
        rows.append(
            [
                alert["labels"].get("alertname", "?"),
                alert["state"],
                alert["labels"].get("severity", "-"),
                since,
                labels_text(labels),
                alert.get("annotations", {}).get("summary", ""),
            ]
        )
    headers = ["ALERT", "STATE", "SEVERITY", "ACTIVE FOR", "LABELS", "SUMMARY"]
    return answer(table(rows, headers))


@server.tool(annotations=READ_ONLY)
def alert_rules(name_contains: str = "") -> str:
    """The alerting rules Prometheus has: name, PromQL expression, how long it must hold (for),
    its state now, and its summary. name_contains narrows it down. Read a rule to know exactly
    what an alert measures."""
    groups = get("/api/v1/rules", {"type": "alert"})["groups"]
    lines = []
    for group in groups:
        for rule in group.get("rules", []):
            if name_contains.lower() not in rule["name"].lower():
                continue
            summary = rule.get("annotations", {}).get("summary", "")
            lines.append(
                f"{rule['name']} (group {group['name']}, state {rule.get('state', '?')},"
                f" for {rule.get('duration', 0)}s)"
            )
            lines.append(f"  expr: {' '.join(rule['query'].split())}")
            if summary:
                lines.append(f"  summary: {summary}")
    return answer("\n".join(lines) or "no alerting rules match")


@server.tool(annotations=READ_ONLY)
def instant_query(promql: str) -> str:
    """Run a PromQL query for right now (like the Prometheus graph page's table view).
    Results are sorted by value, labels shared by every series are shown once at the top.
    Example: sum by (service_name) (rate(traces_span_metrics_calls_total[5m]))"""
    data = get("/api/v1/query", {"query": promql})
    kind = data["resultType"]
    if kind == "vector":
        return answer(vector_text(data["result"]))
    if kind == "matrix":
        return answer(matrix_text(data["result"], time.time()))
    stamp, value = data["result"]
    return answer(f"{kind}: {value}")


@server.tool(annotations=READ_ONLY)
def range_query(promql: str, minutes: int = 30, step_seconds: int = 60) -> str:
    """Run a PromQL query over the last `minutes` to see how something changed: for every series
    its min, average, max and last value, and a short trend oldest first ("-30m 0 | -26m 0 | ...
    | -0m 0.5"), which shows when a problem started."""
    minutes = max(1, min(minutes, 24 * 60))
    step_seconds = max(15, step_seconds)
    end = time.time()
    params = {
        "query": promql,
        "start": end - minutes * 60,
        "end": end,
        "step": step_seconds,
    }
    data = get("/api/v1/query_range", params)
    return answer(matrix_text(data["result"], end))


@server.tool(annotations=READ_ONLY)
def find_metrics(search: str) -> str:
    """Find metric names that contain every word of `search` (case doesn't matter), with their
    type and help text when Prometheus has it. Use it before writing a query, metric names in
    this setup come from OpenTelemetry, like traces_span_metrics_calls_total."""
    words = search.lower().replace("_", " ").split()
    names = get("/api/v1/label/__name__/values")
    found = [n for n in names if all(w in n.lower().replace("_", " ") for w in words)]
    try:
        metadata = get("/api/v1/metadata")
    except ToolError:
        metadata = {}
    lines = [
        f"{len(found)} metrics match {search!r}"
        + (f", first {MAX_METRICS}" if len(found) > MAX_METRICS else "")
    ]
    for name in found[:MAX_METRICS]:
        info = (metadata.get(name) or metadata.get(base_name(name)) or [{}])[0]
        kind = info.get("type", "")
        help_text = " ".join(info.get("help", "").split())[:120]
        lines.append(
            f"{name}" + (f" ({kind})" if kind else "") + (f": {help_text}" if help_text else "")
        )
    return answer("\n".join(lines))


def base_name(name: str) -> str:
    # histogram and counter series names carry a suffix their metadata doesn't
    for suffix in ("_bucket", "_count", "_sum", "_total"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


@server.tool(annotations=READ_ONLY)
def metric_labels(metric: str, minutes: int = 10) -> str:
    """Which labels a metric has and some of their values, from the series seen in the last
    `minutes`. Use it to know how to filter or group a metric before querying it."""
    end = time.time()
    params = {"match[]": metric, "start": end - minutes * 60, "end": end, "limit": 2000}
    series = get("/api/v1/series", params)
    values: dict[str, set] = {}
    for labels in series:
        for key, value in labels.items():
            values.setdefault(key, set()).add(value)
    lines = [f"{metric}: {len(series)} series in the last {minutes}m"]
    for key in sorted(values):
        if key == "__name__":
            continue
        some = sorted(values[key])
        shown = ", ".join(some[:MAX_LABEL_VALUES]) + (
            " ..." if len(some) > MAX_LABEL_VALUES else ""
        )
        lines.append(f"  {key} ({len(some)} values): {shown}")
    return answer("\n".join(lines))


@server.tool(annotations=READ_ONLY)
def label_values(label: str, metric: str = "") -> str:
    """Every value a label has, optionally only on one metric. Example: label service_name on
    metric traces_span_metrics_calls_total lists the services that report traces."""
    params = {"match[]": metric} if metric else None
    found = get(f"/api/v1/label/{label}/values", params)
    return answer(f"{len(found)} values of {label}: " + ", ".join(found))


def main():
    setup_logging()
    logger.info("prometheus mcp server starting for %s", PROMETHEUS_URL)
    server.run()


if __name__ == "__main__":
    main()
