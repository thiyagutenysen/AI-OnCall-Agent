# the llm behind the agent, what it costs, and record/replay
# live   -> a real model through langchain (deepseek-flash by default, any provider works)
# record -> live, and every llm answer and every tool answer is saved to a cassette file
# replay -> both come back from the cassette, so the tests can run real incidents again with
#           no cluster, no api key and no cost
import hashlib
import json
import logging
import time
from datetime import UTC, datetime
from pathlib import Path

import yaml
from langchain_core.messages import AIMessage, BaseMessage, message_to_dict, messages_from_dict

from oncall import settings, tracing

logger = logging.getLogger(__name__)

MODES = ("live", "record", "replay")


class CassetteRanOut(Exception):
    # the agent asked the llm more often than in the recording, so the code changed its path
    pass


def request_hash(messages: list[BaseMessage]) -> str:
    # what the model was asked, without the random ids langchain puts on messages
    parts = []
    for m in messages:
        tool_calls = [(c["name"], c["args"]) for c in getattr(m, "tool_calls", []) or []]
        parts.append([m.type, m.content, tool_calls, getattr(m, "tool_call_id", None)])
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str).encode()).hexdigest()[:16]


def usage_of(message) -> dict:
    usage = getattr(message, "usage_metadata", None) or {}
    details = usage.get("input_token_details") or {}
    return {
        "input_tokens": usage.get("input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
        "cached_tokens": details.get("cache_read", 0) or 0,
    }


def load_prices() -> dict:
    if not settings.PRICES_FILE.exists():
        return {}
    return yaml.safe_load(settings.PRICES_FILE.read_text()) or {}


def cost_usd(model: str, usage: dict, prices: dict) -> float:
    # prices.yaml is in usd per million tokens
    price = prices.get(model)
    if price is None:
        return 0.0
    cached = usage["cached_tokens"]
    fresh = usage["input_tokens"] - cached
    cached_price = price.get("cached_input", price["input"])
    total = (
        fresh * price["input"] + cached * cached_price + usage["output_tokens"] * price["output"]
    )
    return total / 1_000_000


class Meter:
    # what one investigation used: llm calls, tokens, money, and tool calls
    def __init__(self, model_name: str):
        self.model_name = model_name
        self.prices = load_prices()
        self.llm_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0
        self.cached_tokens = 0
        self.cost_usd = 0.0
        self.llm_seconds = 0.0
        self.tool_calls = 0
        self.tool_errors = 0
        self.tool_seconds = 0.0
        self.tools_used: dict[str, int] = {}

    def add_llm(self, usage: dict, took: float) -> float:
        cost = cost_usd(self.model_name, usage, self.prices)
        self.llm_calls += 1
        self.input_tokens += usage["input_tokens"]
        self.output_tokens += usage["output_tokens"]
        self.cached_tokens += usage["cached_tokens"]
        self.cost_usd += cost
        self.llm_seconds += took
        return cost

    def add_tool(self, name: str, took: float, failed: bool):
        self.tool_calls += 1
        self.tool_errors += int(failed)
        self.tool_seconds += took
        self.tools_used[name] = self.tools_used.get(name, 0) + 1

    def as_dict(self) -> dict:
        return {
            "model": self.model_name,
            "llm_calls": self.llm_calls,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cached_tokens": self.cached_tokens,
            "cost_usd": round(self.cost_usd, 6),
            "llm_seconds": round(self.llm_seconds, 2),
            "tool_calls": self.tool_calls,
            "tool_errors": self.tool_errors,
            "tool_seconds": round(self.tool_seconds, 2),
            "tools_used": dict(sorted(self.tools_used.items())),
        }


class Cassette:
    # one recorded investigation: the llm's answers and the tools' answers, in order
    def __init__(self, path: Path, data: dict | None = None):
        self.path = path
        self.data = data or {"llm_calls": [], "tool_calls": []}
        self.llm_position = 0
        self.used_tools: set[int] = set()
        self.drift = 0

    @classmethod
    def load(cls, path: Path) -> "Cassette":
        return cls(path, json.loads(path.read_text()))

    @property
    def model(self) -> str:
        return self.data.get("model", settings.MODEL)

    def save(self, meta: dict):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.data.update(meta)
        self.data["recorded_at"] = datetime.now(UTC).isoformat(timespec="seconds")
        self.path.write_text(json.dumps(self.data, indent=1, default=str) + "\n")
        logger.info("saved cassette %s", self.path)

    def add_llm(self, messages: list[BaseMessage], response: AIMessage, took: float):
        self.data["llm_calls"].append(
            {
                "request_hash": request_hash(messages),
                "took_s": round(took, 3),
                "message": message_to_dict(response),
            }
        )

    def next_llm(self, messages: list[BaseMessage]) -> tuple[AIMessage, float]:
        recorded = self.data["llm_calls"]
        if self.llm_position >= len(recorded):
            raise CassetteRanOut(
                f"the agent asked the llm more times than in {self.path.name}, record it again"
            )
        record = recorded[self.llm_position]
        self.llm_position += 1
        # a different question means the code changed what the llm sees. the replay goes on,
        # but the drift is counted
        if record["request_hash"] != request_hash(messages):
            self.drift += 1
        return messages_from_dict([record["message"]])[0], record["took_s"]

    def add_tool(self, name: str, arguments: dict, output: str, took: float):
        self.data["tool_calls"].append(
            {"name": name, "args": arguments, "output": output, "took_s": round(took, 3)}
        )

    def find_tool(self, name: str, arguments: dict) -> tuple[str, float]:
        # the first unused recording with the same tool and arguments
        recorded = self.data["tool_calls"]
        for index, record in enumerate(recorded):
            if index in self.used_tools:
                continue
            if record["name"] == name and record["args"] == arguments:
                self.used_tools.add(index)
                return record["output"], record["took_s"]
        self.drift += 1
        return f"error: no recorded answer for {name} {json.dumps(arguments)}", 0.0


class ChatModel:
    # the llm the agent talks to, in any of the three modes
    def __init__(self, mode: str, tools: list, meter: Meter, cassette: Cassette | None = None):
        if mode not in MODES:
            raise ValueError(f"mode must be one of {MODES}")
        self.mode = mode
        self.meter = meter
        self.cassette = cassette
        self.model_name = meter.model_name
        if mode != "replay":
            from langchain.chat_models import init_chat_model

            llm = init_chat_model(self.model_name, temperature=settings.TEMPERATURE)
            self.with_tools = llm.bind_tools(tools)
            # out of steps: only the proposal tool, and the model has to call it
            proposal_tools = [t for t in tools if t.name == "submit_proposal"]
            self.must_answer = llm.bind_tools(proposal_tools, tool_choice="any")

    async def ainvoke(self, messages: list[BaseMessage], must_answer: bool = False) -> AIMessage:
        with tracing.tracer.start_as_current_span("llm call") as span:
            started = time.perf_counter()
            if self.mode == "replay":
                response, took = self.cassette.next_llm(messages)
            else:
                llm = self.must_answer if must_answer else self.with_tools
                response = await llm.ainvoke(messages)
                took = time.perf_counter() - started
                if self.mode == "record":
                    self.cassette.add_llm(messages, response, took)
            usage = usage_of(response)
            cost = self.meter.add_llm(usage, took)
            span.set_attribute("gen_ai.request.model", self.model_name)
            span.set_attribute("gen_ai.usage.input_tokens", usage["input_tokens"])
            span.set_attribute("gen_ai.usage.output_tokens", usage["output_tokens"])
            span.set_attribute("gen_ai.usage.cached_tokens", usage["cached_tokens"])
            span.set_attribute("oncall.cost_usd", round(cost, 6))
            span.set_attribute("oncall.messages", len(messages))
            span.set_attribute("oncall.tool_calls", [c["name"] for c in response.tool_calls])
        return response
