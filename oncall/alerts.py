# alerts in: the firing ones straight from prometheus, or alertmanager's webhook json saved to a
# file. either way they end up as small dicts the prompt and the incident note use
import json
from pathlib import Path

import httpx

from oncall import settings


def normalise(labels: dict, annotations: dict, state: str, since: str) -> dict:
    return {
        "name": labels.get("alertname", "unknown"),
        "state": state,
        "severity": labels.get("severity", ""),
        "labels": {k: v for k, v in labels.items() if k not in ("alertname", "severity")},
        "summary": annotations.get("summary", ""),
        "description": annotations.get("description", ""),
        "since": since,
    }


def from_prometheus(url: str | None = None, include_pending: bool = False) -> list[dict]:
    response = httpx.get(f"{url or settings.PROMETHEUS_URL}/api/v1/alerts", timeout=10)
    response.raise_for_status()
    found = []
    for alert in response.json()["data"]["alerts"]:
        if alert["state"] == "firing" or include_pending:
            found.append(
                normalise(
                    alert["labels"],
                    alert.get("annotations", {}),
                    alert["state"],
                    alert.get("activeAt", ""),
                )
            )
    return sorted(found, key=fingerprint)


def from_file(path: Path) -> list[dict]:
    # an alertmanager webhook body ({"alerts": [...]}) or a plain list of alerts
    data = json.loads(Path(path).read_text())
    items = data["alerts"] if isinstance(data, dict) else data
    return [
        normalise(
            item.get("labels", {}),
            item.get("annotations", {}),
            item.get("status", item.get("state", "firing")),
            item.get("startsAt", item.get("activeAt", "")),
        )
        for item in items
    ]


def fingerprint(alert: dict) -> str:
    # the same alert on the same thing, used to not investigate it twice
    return alert["name"] + json.dumps(alert["labels"], sort_keys=True)


def describe(alerts: list[dict]) -> str:
    # how the alerts look in the prompt and in the incident note
    lines = []
    for alert in alerts:
        labels = ", ".join(f"{k}={v}" for k, v in sorted(alert["labels"].items()))
        severity = f", {alert['severity']}" if alert["severity"] else ""
        lines.append(f"- {alert['name']} ({alert['state']}{severity}) {labels}".rstrip())
        for key in ("summary", "description", "since"):
            if alert.get(key):
                lines.append(f"  {key}: {alert[key]}")
    return "\n".join(lines)
