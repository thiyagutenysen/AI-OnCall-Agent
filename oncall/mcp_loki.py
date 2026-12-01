# read-only loki tools over mcp
# log queries, log metric queries and label lookups, nothing that writes or deletes
#   python -m oncall.mcp_loki      runs it on stdio, for this agent or any mcp client
import logging
import os
import re
import time
from datetime import UTC, datetime

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from oncall.mcp_common import READ_ONLY, age, answer, number, setup_logging, table

# constants
LOKI_URL = os.getenv("LOKI_URL", "http://localhost:3100").rstrip("/")
TIMEOUT_S = 20
MAX_LINES = 500
MAX_MESSAGES = 40
MAX_LINE_LENGTH = 300
LEVEL_LABELS = ("detected_level", "severity_text", "level")

logger = logging.getLogger("oncall.mcp_loki")

server = MCPServer(
    "loki",
    instructions=(
        "Read-only Loki: search logs with LogQL, count log lines with LogQL metric queries, "
        "and list log labels and their values."
    ),
    log_level="WARNING",
)


def get(path: str, params: dict | None = None):
    # loki answers errors in plain text, like "parse error at line 1, col 5: ...", and that text
    # goes back to the llm word for word so it can fix its logql
    try:
        response = httpx.get(f"{LOKI_URL}{path}", params=params, timeout=TIMEOUT_S)
    except httpx.HTTPError as error:
        raise ToolError(f"can't reach loki at {LOKI_URL}: {error}") from error
    if response.status_code != 200:
        raise ToolError(f"loki said {response.status_code}: {response.text[:300].strip()}")
    body = response.json()
    if body.get("status") != "success":
        raise ToolError(f"loki said: {body}")
    return body["data"]


def window(minutes: int) -> dict:
    end = time.time_ns()
    return {"start": end - minutes * 60 * 1_000_000_000, "end": end}


def shape(line: str) -> str:
    # the same message with other ids and numbers in it counts as one message
    return re.sub(r"\b[0-9a-f]{8,}\b|\d+", "#", line)


def level_of(labels: dict) -> str:
    for name in LEVEL_LABELS:
        if labels.get(name):
            return labels[name].lower()
    return "-"


def one_line(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_LINE_LENGTH else text[: MAX_LINE_LENGTH - 3] + "..."


@server.tool(annotations=READ_ONLY)
def query_logs(logql: str, minutes: int = 15, limit: int = 200) -> str:
    """Search logs with a LogQL query over the last `minutes`, newest first. Repeats of the same
    message (only ids and numbers differ) are counted once, so you see the distinct messages and
    how often each came. Examples:
    {service_name="payment"} |= "error"
    {k8s_namespace_name="otel-demo"} | detected_level=~"error|warn"
    Labels here come from OpenTelemetry: service_name, k8s_namespace_name, k8s_pod_name,
    k8s_deployment_name, plus detected_level."""
    minutes = max(1, min(minutes, 24 * 60))
    limit = max(1, min(limit, MAX_LINES))
    params = {"query": logql, "limit": limit, "direction": "backward", **window(minutes)}
    data = get("/loki/api/v1/query_range", params)
    if data["resultType"] != "streams":
        raise ToolError("that is a metric query, use log_metric_query for it")
    # every line with its stream's labels, then grouped by service and message shape
    groups: dict[tuple, dict] = {}
    total = 0
    for stream in data["result"]:
        labels = stream["stream"]
        service = labels.get("service_name") or labels.get("k8s_pod_name") or "-"
        for stamp, line, *_ in stream["values"]:
            total += 1
            key = (service, shape(line))
            group = groups.setdefault(
                key, {"count": 0, "newest": 0, "line": line, "service": service, "labels": labels}
            )
            group["count"] += 1
            if int(stamp) > group["newest"]:
                group["newest"] = int(stamp)
                group["line"] = line
                group["labels"] = labels
    ordered = sorted(groups.values(), key=lambda g: g["newest"], reverse=True)
    rows = []
    for group in ordered[:MAX_MESSAGES]:
        when = datetime.fromtimestamp(group["newest"] / 1e9, UTC)
        rows.append(
            [
                age(when),
                group["count"],
                group["service"],
                level_of(group["labels"]),
                one_line(group["line"]),
            ]
        )
    header = f"{total} lines in the last {minutes}m, {len(groups)} distinct messages"
    if total >= limit:
        header += f" (hit the limit of {limit} lines, older ones not read)"
    if len(groups) > len(rows):
        header += f", newest {len(rows)} shown"
    return answer(f"{header}\n{table(rows, ['LAST SEEN', 'COUNT', 'SERVICE', 'LEVEL', 'MESSAGE'])}")


@server.tool(annotations=READ_ONLY)
def log_metric_query(logql: str) -> str:
    """Run a LogQL metric query for right now, to count or rate log lines. Example, error lines
    per service in the last 10 minutes:
    sum by (service_name) (count_over_time({service_name=~".+"} | detected_level="error" [10m]))
    """
    data = get("/loki/api/v1/query", {"query": logql, "time": time.time_ns()})
    if data["resultType"] == "streams":
        raise ToolError("that is a log query, use query_logs for it")
    if data["resultType"] == "scalar":
        return answer(f"scalar: {data['result'][1]}")
    results = sorted(data["result"], key=lambda r: float(r["value"][1]), reverse=True)
    rows = [[number(float(r["value"][1])), r["metric"]] for r in results[:MAX_MESSAGES]]
    lines = [f"{len(results)} series"]
    for value, labels in rows:
        inner = ", ".join(f'{k}="{v}"' for k, v in sorted(labels.items()))
        lines.append(f"{value}  {{{inner}}}")
    return answer("\n".join(lines))


@server.tool(annotations=READ_ONLY)
def log_labels(minutes: int = 60) -> str:
    """The label names Loki has seen in the last `minutes`, to build stream selectors."""
    found = get("/loki/api/v1/labels", window(minutes))
    return answer(f"{len(found)} labels: " + ", ".join(sorted(found)))


@server.tool(annotations=READ_ONLY)
def log_label_values(label: str, minutes: int = 60) -> str:
    """Every value of one log label in the last `minutes`, like the services that sent logs
    (label service_name)."""
    found = get(f"/loki/api/v1/label/{label}/values", window(minutes))
    return answer(f"{len(found)} values of {label}: " + ", ".join(sorted(found)))


def main():
    setup_logging()
    logger.info("loki mcp server starting for %s", LOKI_URL)
    server.run()


if __name__ == "__main__":
    main()
