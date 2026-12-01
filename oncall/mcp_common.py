# bits the three mcp servers share: how long an answer can be, the eval's blindfold, and plain
# text tables (llms read kubectl style tables well, and they cost few tokens).
# the servers only read their own environment variables, not settings.py and its .env,
# so they never see the llm key
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path

from mcp.types import ToolAnnotations

# constants
MAX_TOOL_OUTPUT = int(os.getenv("MAX_TOOL_OUTPUT", "6000"))
HIDE = os.getenv("ONCALL_HIDE", "")
HIDDEN = "[hidden]"
LOG_FILE = Path(
    os.getenv("LOG_FILE", Path(__file__).resolve().parent.parent / "logs" / "history.log")
)

# every tool in this project only reads
READ_ONLY = ToolAnnotations(
    read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=True
)

_hide_pattern = re.compile(HIDE, re.IGNORECASE) if HIDE else None


def setup_logging():
    # stdout belongs to the mcp protocol, so the servers only log to the file.
    # force, because the mcp sdk already put its own handler on the root logger
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s:%(levelname)s:%(name)s:%(message)s",
        handlers=[logging.FileHandler(LOG_FILE)],
        force=True,
    )
    for name in ("httpx", "httpcore", "mcp", "kubernetes", "urllib3"):
        logging.getLogger(name).setLevel(logging.WARNING)


def hide(text: str) -> str:
    # the eval's blindfold. the demo's flag names would hand the agent the answer
    if _hide_pattern is None:
        return text
    return _hide_pattern.sub(HIDDEN, text)


def clip(text: str, limit: int = MAX_TOOL_OUTPUT) -> str:
    # long answers fill the llm's context and cost money, keep the start and say what was cut
    if len(text) <= limit:
        return text
    cut = len(text) - limit
    return text[:limit] + f"\n... ({cut} more characters cut, narrow the query to see them)"


def answer(text: str) -> str:
    # what every tool sends back
    return clip(hide(text))


def table(rows: list[list], headers: list[str]) -> str:
    # a kubectl style table
    if not rows:
        return "(nothing found)"
    cells = [[str(c) for c in headers]] + [[str(c) for c in row] for row in rows]
    widths = [max(len(row[i]) for row in cells) for i in range(len(headers))]
    lines = ["  ".join(c.ljust(w) for c, w in zip(row, widths, strict=True)) for row in cells]
    return "\n".join(line.rstrip() for line in lines)


def age(when: datetime | None, now: datetime | None = None) -> str:
    # 45s, 12m, 3h, 2d, the way kubectl shows ages
    if when is None:
        return "-"
    now = now or datetime.now(UTC)
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    seconds = max(0, int((now - when).total_seconds()))
    if seconds < 120:
        return f"{seconds}s"
    if seconds < 2 * 3600:
        return f"{seconds // 60}m"
    if seconds < 2 * 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


def number(value: float) -> str:
    # short and still exact enough to reason with
    if value != value:
        return "NaN"
    if value in (float("inf"), float("-inf")):
        return str(value)
    if value == int(value) and abs(value) < 1e15:
        return str(int(value))
    return f"{value:.4g}"
