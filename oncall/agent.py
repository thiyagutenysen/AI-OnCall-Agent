# the on-call agent, a langgraph graph:
#   runbooks     look up the runbooks that fit the alerts (the rag part)
#   investigate  the llm works out what broke, with read-only tools
#   tools        runs its tool calls: kubernetes, prometheus and loki over mcp, and runbook search
#   review       a person approves or rejects the proposed fix. rejecting it with a reason sends
#                the agent back to look again
#   fix          an approved fix runs if it is on the allow-list, server side dry run first
import asyncio
import logging
import time
import uuid
from datetime import UTC, datetime
from typing import Annotated, Literal, TypedDict

from langchain_core.messages import AIMessage, AnyMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.types import Command, interrupt
from pydantic import BaseModel, Field, ValidationError

from oncall import alerts as alert_text
from oncall import fixes, mcp_common, models, runbooks, settings, tracing

# constants
PROPOSAL_TOOL = "submit_proposal"
APPROVALS = ("human", "dry_run", "reject")
FAULTS = {
    "errors": "requests fail",
    "latency": "requests are slow",
    "high_cpu": "a service burns cpu",
    "memory_leak": "memory keeps growing",
    "crash_loop": "containers keep restarting or get OOMKilled",
    "not_ready": "pods fail their readiness probe and get no traffic",
    "unreachable": "a service can't reach something it calls (dns, connection refused, timeouts)",
    "queue_lag": "a consumer falls behind on a queue",
    "traffic_spike": "far more requests than usual",
    "other": "none of these",
}

logger = logging.getLogger(__name__)


class Fix(BaseModel):
    action: Literal["rollout_restart", "rollback", "scale", "none"] = Field(
        description=(
            "rollout_restart, rollback or scale a deployment, or none when the fix needs a person"
            " (a config or code change, a feature flag, another team)"
        )
    )
    namespace: str = Field(default="", description="namespace of the deployment")
    deployment: str = Field(default="", description="the deployment to act on")
    replicas: int | None = Field(default=None, description="only for scale")
    why: str = Field(description="why this fix helps, and what a person should do next")


class Proposal(BaseModel):
    root_cause_service: str = Field(
        description=(
            "the service where the problem starts, named as in the cluster (like payment)."
            " not a service that only passes on errors from something it calls"
        )
    )
    fault: Literal[
        "errors",
        "latency",
        "high_cpu",
        "memory_leak",
        "crash_loop",
        "not_ready",
        "unreachable",
        "queue_lag",
        "traffic_spike",
        "other",
    ] = Field(
        description="the kind of problem, by what it does to the service, whatever caused it: "
        + "; ".join(f"{k}: {v}" for k, v in FAULTS.items())
    )
    summary: str = Field(
        description="what broke and how it led to the alert, two or three sentences"
    )
    evidence: list[str] = Field(description="the facts that show it, each one from a tool answer")
    fix: Fix
    confidence: float = Field(ge=0, le=1, description="how sure you are, from 0 to 1")


class Incident(TypedDict, total=False):
    alerts: list[dict]
    messages: Annotated[list[AnyMessage], add_messages]
    runbooks: list[str]
    llm_calls: int
    budget: int
    rejections: int
    proposal: dict
    decision: dict
    fix_result: dict
    outcome: str


def proposal_tool() -> StructuredTool:
    # the agent hands in its answer by calling this. the graph catches the call, it never runs
    async def submit_proposal(**proposal) -> str:
        return "sent to the on-call engineer"

    return StructuredTool(
        name=PROPOSAL_TOOL,
        description=(
            "Hand in the root cause and the fix you propose. Call it once you know, it goes to"
            " the on-call engineer to approve."
        ),
        args_schema=Proposal,
        coroutine=submit_proposal,
    )


def runbook_tool(index) -> StructuredTool:
    async def search_runbooks(query: str) -> str:
        found = await asyncio.to_thread(index.search, query)
        return runbooks.as_text(found)

    return StructuredTool.from_function(
        coroutine=search_runbooks,
        name="search_runbooks",
        description=(
            "Search the team's runbooks for how to check or fix something, like 'kafka consumer"
            " lag' or 'container OOMKilled'. Returns the best matching runbook sections."
        ),
    )


class Toolbox:
    # every tool the agent can call, and the one place their calls get traced, metered,
    # recorded and replayed
    def __init__(self, mcp_tools: list, index, meter, mode: str = "live", cassette=None):
        self.mode = mode
        self.meter = meter
        self.cassette = cassette
        self.tools = {tool.name: tool for tool in mcp_tools}
        self.tools["search_runbooks"] = runbook_tool(index)
        self.tools[PROPOSAL_TOOL] = proposal_tool()

    def for_llm(self) -> list[StructuredTool]:
        return list(self.tools.values())

    async def call(self, call: dict) -> str:
        name, arguments = call["name"], call.get("args") or {}
        with tracing.tracer.start_as_current_span(f"tool {name}") as span:
            started = time.perf_counter()
            if self.mode == "replay":
                output, took = self.cassette.find_tool(name, arguments)
            else:
                output = await self.run(name, arguments)
                took = time.perf_counter() - started
                if self.mode == "record":
                    self.cassette.add_tool(name, arguments, output, took)
            failed = output.startswith("error")
            self.meter.add_tool(name, took, failed)
            span.set_attribute("oncall.tool", name)
            span.set_attribute("oncall.tool.args", tracing.short(arguments))
            span.set_attribute("oncall.tool.output_chars", len(output))
            span.set_attribute("oncall.tool.failed", failed)
        return output

    async def run(self, name: str, arguments: dict) -> str:
        tool = self.tools.get(name)
        if tool is None or name == PROPOSAL_TOOL:
            return f"error: there is no tool called {name}"
        try:
            output = await asyncio.wait_for(tool.coroutine(**arguments), settings.TOOL_TIMEOUT_S)
        except TimeoutError:
            return f"error: {name} took longer than {settings.TOOL_TIMEOUT_S:.0f}s"
        # whatever goes wrong inside a tool becomes an answer the llm can read,
        # not a crashed investigation
        except Exception as error:
            return f"error: {type(error).__name__}: {error}"
        return mcp_common.clip(str(output), settings.MAX_TOOL_OUTPUT)


def system_prompt(now: str) -> str:
    template = (settings.PROMPTS_DIR / "investigate.md").read_text()
    return template.format(
        namespace=settings.DEMO_NAMESPACE,
        max_steps=settings.MAX_STEPS,
        max_replicas=settings.MAX_REPLICAS,
        now=now,
    )


def build_agent(
    model,
    toolbox: Toolbox,
    approval: str = "human",
    index=None,
    checkpointer=None,
    now: str | None = None,
):
    if approval not in APPROVALS:
        raise ValueError(f"approval must be one of {APPROVALS}")
    now = now or datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    system = SystemMessage(system_prompt(now))
    cassette = toolbox.cassette
    if toolbox.mode == "record":
        cassette.data["now"] = now

    async def find_runbooks(state: Incident) -> dict:
        query = " ".join(f"{a['name']} {a['summary']} {a['description']}" for a in state["alerts"])
        with tracing.tracer.start_as_current_span("runbook search") as span:
            if toolbox.mode == "replay" and cassette.data.get("runbooks"):
                # the same runbook sections as in the recording, so the llm is asked the same thing
                found = index.by_id(cassette.data["runbooks"]) if index is not None else []
            else:
                found = await asyncio.to_thread(index.search, query) if index is not None else []
            if toolbox.mode == "record":
                cassette.data["runbooks"] = [hit["id"] for hit in found]
            span.set_attribute("oncall.runbooks", [hit["id"] for hit in found])
        text = (
            f"These alerts are firing:\n{alert_text.describe(state['alerts'])}\n\n"
            "Runbook sections that look relevant (found by a search, so check they fit):\n\n"
            f"{runbooks.as_text(found)}"
        )
        return {
            "messages": [HumanMessage(text)],
            "runbooks": [hit["id"] for hit in found],
            "llm_calls": 0,
            "budget": settings.MAX_STEPS,
            "rejections": 0,
        }

    async def investigate(state: Incident) -> dict:
        messages = state["messages"]
        nudges = []
        if isinstance(messages[-1], AIMessage) and not messages[-1].tool_calls:
            nudges.append(
                HumanMessage(
                    f"Keep going with the tools, or call {PROPOSAL_TOOL} with your answer."
                )
            )
        must_answer = state["llm_calls"] >= state["budget"] - 1
        if must_answer:
            nudges.append(
                HumanMessage(
                    f"You're out of steps. Call {PROPOSAL_TOOL} now with your best answer,"
                    " and a lower confidence if you're not sure."
                )
            )
        response = await model.ainvoke([system, *messages, *nudges], must_answer=must_answer)
        return {"messages": [*nudges, response], "llm_calls": state["llm_calls"] + 1}

    def next_step(state: Incident) -> str:
        last = state["messages"][-1]
        calls = last.tool_calls if isinstance(last, AIMessage) else []
        if any(call["name"] == PROPOSAL_TOOL for call in calls):
            return "review"
        if calls:
            return "tools"
        if state["llm_calls"] >= state["budget"]:
            return "give_up"
        return "investigate"

    async def run_tools(state: Incident) -> dict:
        calls = state["messages"][-1].tool_calls
        # calls in the same step don't depend on each other, so they run at the same time
        outputs = await asyncio.gather(*(toolbox.call(call) for call in calls))
        return {
            "messages": [
                ToolMessage(output, tool_call_id=call["id"], name=call["name"])
                for call, output in zip(calls, outputs, strict=True)
            ]
        }

    async def review(state: Incident) -> Command:
        last = state["messages"][-1]
        call = next(c for c in last.tool_calls if c["name"] == PROPOSAL_TOOL)
        # the llm api wants an answer for every tool call in a message, the others didn't run
        skipped = [
            ToolMessage("not run, a proposal was sent in the same step", tool_call_id=c["id"])
            for c in last.tool_calls
            if c["id"] != call["id"]
        ]
        try:
            proposal = Proposal.model_validate(call["args"]).model_dump()
        except ValidationError as error:
            if state["llm_calls"] >= state["budget"] + 2:
                return Command(goto="give_up", update={"messages": skipped})
            reply = ToolMessage(
                f"error: that proposal doesn't fit the schema, fix it and send it again:\n{error}",
                tool_call_id=call["id"],
            )
            return Command(goto="investigate", update={"messages": [*skipped, reply]})

        if approval == "human":
            decision = interrupt({"proposal": proposal, "alerts": state["alerts"]})
        elif approval == "dry_run":
            decision = {"approved": True, "dry_run_only": True, "by": "eval"}
        else:
            decision = {"approved": False, "reason": "", "by": "auto"}

        update = {"proposal": proposal, "decision": decision}
        if decision.get("approved"):
            reply = ToolMessage("approved by the on-call engineer", tool_call_id=call["id"])
            update.update({"messages": [*skipped, reply], "outcome": "approved"})
            return Command(goto="fix", update=update)

        reason = (decision.get("reason") or "").strip()
        rejections = state["rejections"] + 1
        if reason and rejections <= settings.MAX_REJECTIONS:
            # back to work with what the person said, and some more steps to do it in
            reply = ToolMessage(
                f"rejected by the on-call engineer: {reason}\n"
                "Look again with that in mind, then send a new proposal.",
                tool_call_id=call["id"],
            )
            budget = state["llm_calls"] + max(4, settings.MAX_STEPS // 2)
            update.update(
                {"messages": [*skipped, reply], "rejections": rejections, "budget": budget}
            )
            return Command(goto="investigate", update=update)
        reply = ToolMessage(
            "rejected by the on-call engineer, nothing will run", tool_call_id=call["id"]
        )
        update.update(
            {"messages": [*skipped, reply], "rejections": rejections, "outcome": "rejected"}
        )
        return Command(goto=END, update=update)

    async def run_fix(state: Incident) -> dict:
        plan = state["proposal"]["fix"]
        with tracing.tracer.start_as_current_span("fix") as span:
            if toolbox.mode == "replay":
                result = toolbox.cassette.data.get("fix_result")
            else:
                checked = await asyncio.to_thread(fixes.run, plan, True)
                applied = None
                if (
                    checked["ok"]
                    and plan["action"] != "none"
                    and not state["decision"].get("dry_run_only")
                ):
                    applied = await asyncio.to_thread(fixes.run, plan, False)
                result = {"dry_run": checked, "applied": applied}
                if toolbox.mode == "record":
                    toolbox.cassette.data["fix_result"] = result
            span.set_attribute("oncall.fix.action", plan["action"])
            span.set_attribute("oncall.fix.dry_run_ok", bool(result and result["dry_run"]["ok"]))
            span.set_attribute(
                "oncall.fix.applied", bool(result and (result["applied"] or {}).get("ok"))
            )
        return {"fix_result": result}

    async def give_up(state: Incident) -> dict:
        return {"outcome": "gave_up"}

    graph = StateGraph(Incident)
    graph.add_node("runbooks", find_runbooks)
    graph.add_node("investigate", investigate)
    graph.add_node("tools", run_tools)
    graph.add_node("review", review, destinations=("fix", "investigate", "give_up", END))
    graph.add_node("fix", run_fix)
    graph.add_node("give_up", give_up)
    graph.add_edge(START, "runbooks")
    graph.add_edge("runbooks", "investigate")
    graph.add_conditional_edges(
        "investigate", next_step, ["review", "tools", "investigate", "give_up"]
    )
    graph.add_edge("tools", "investigate")
    graph.add_edge("fix", END)
    graph.add_edge("give_up", END)
    return graph.compile(checkpointer=checkpointer)


def transcript(messages: list) -> list[dict]:
    # a short record of what the agent did, step by step, for the incident note
    steps = []
    for message in messages:
        if isinstance(message, AIMessage):
            if message.content:
                steps.append({"llm": str(message.content)[:1000]})
            for call in message.tool_calls:
                steps.append({"call": call["name"], "args": call["args"]})
        elif isinstance(message, ToolMessage):
            steps.append({"answer": str(message.content)[:400], "chars": len(str(message.content))})
    return steps


async def handle(
    alerts: list[dict],
    mcp_tools: list | None = None,
    index=None,
    mode: str = "live",
    cassette=None,
    approval: str = "human",
    decide=None,
    labels: dict | None = None,
) -> dict:
    # one incident, from the alerts to an approved, rejected or abandoned proposal
    model_name = cassette.model if mode == "replay" else settings.MODEL
    meter = models.Meter(model_name)
    toolbox = Toolbox(mcp_tools or [], index, meter, mode, cassette)
    model = models.ChatModel(mode, toolbox.for_llm(), meter, cassette)
    checkpointer = InMemorySaver() if approval == "human" else None
    now = cassette.data.get("now") if mode == "replay" else None
    graph = build_agent(model, toolbox, approval, index, checkpointer, now)
    config = {
        "configurable": {"thread_id": uuid.uuid4().hex},
        "recursion_limit": 6 * settings.MAX_STEPS + 20,
    }
    with tracing.tracer.start_as_current_span("incident") as span:
        for key, value in (labels or {}).items():
            span.set_attribute(f"oncall.{key}", value)
        span.set_attribute("oncall.alerts", [a["name"] for a in alerts])
        started = time.perf_counter()
        state = await graph.ainvoke({"alerts": alerts}, config)
        seconds = time.perf_counter() - started
        # a person decides, as many times as the agent comes back with a new proposal
        while "__interrupt__" in state:
            decision = await decide(state["__interrupt__"][0].value)
            state = await graph.ainvoke(Command(resume=decision), config)
        proposal = state.get("proposal") or {}
        span.set_attribute("oncall.outcome", state.get("outcome", ""))
        span.set_attribute("oncall.root_cause_service", proposal.get("root_cause_service", ""))
        span.set_attribute("oncall.fault", proposal.get("fault", ""))
        span.set_attribute("oncall.cost_usd", round(meter.cost_usd, 6))
        span.set_attribute("oncall.llm_calls", meter.llm_calls)
        span.set_attribute("oncall.tool_calls", meter.tool_calls)
        trace = tracing.trace_id(span)
    return {
        "alerts": alerts,
        "outcome": state.get("outcome", ""),
        "proposal": state.get("proposal"),
        "decision": state.get("decision"),
        "fix_result": state.get("fix_result"),
        "runbooks": state.get("runbooks", []),
        "seconds_to_proposal": round(seconds, 2),
        "usage": meter.as_dict(),
        "trace_id": trace,
        "drift": cassette.drift if cassette is not None else 0,
        "transcript": transcript(state.get("messages", [])),
    }
