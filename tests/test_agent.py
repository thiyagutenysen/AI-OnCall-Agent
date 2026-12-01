import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, message_to_dict
from langchain_core.tools import StructuredTool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from oncall import agent, fixes, models, settings
from oncall.runbooks import RunbookIndex

GOOD = {
    "root_cause_service": "payment",
    "fault": "errors",
    "summary": "payment fails half of its charges with Invalid token, checkout passes it on",
    "evidence": ["payment's server spans fail 50%", "payment logs: Payment request failed"],
    "fix": {
        "action": "rollout_restart",
        "namespace": "otel-demo",
        "deployment": "payment",
        "why": "buys time, the token check needs a person",
    },
    "confidence": 0.8,
}


def call(name, args, call_id):
    return {"name": name, "args": args, "id": call_id, "type": "tool_call"}


class ScriptedModel:
    # plays the llm's side from a list, and keeps what it was asked
    def __init__(self, *responses):
        self.responses = list(responses)
        self.asked = []

    async def ainvoke(self, messages, must_answer=False):
        self.asked.append({"messages": messages, "must_answer": must_answer})
        return self.responses.pop(0)


def fake_tools():
    async def list_pods(namespace: str) -> str:
        return "payment-1  1/1  Running  0"

    async def query_logs(logql: str) -> str:
        return "5 lines, Payment request failed. Invalid token"

    return [
        StructuredTool.from_function(coroutine=list_pods, name="list_pods", description="pods"),
        StructuredTool.from_function(coroutine=query_logs, name="query_logs", description="logs"),
    ]


@pytest.fixture
def index():
    return RunbookIndex(embeddings="none")


@pytest.fixture
def no_cluster(monkeypatch):
    ran = []

    def run(fix, dry_run):
        ran.append((fix["action"], dry_run))
        return {"ok": True, "dry_run": dry_run, "command": fixes.command_for(fix)}

    monkeypatch.setattr(fixes, "run", run)
    return ran


def build(model, index, approval="dry_run", checkpointer=None):
    toolbox = agent.Toolbox(fake_tools(), index, models.Meter(settings.MODEL))
    return agent.build_agent(model, toolbox, approval, index, checkpointer), toolbox


async def test_tools_then_a_proposal(index, alert, no_cluster):
    model = ScriptedModel(
        AIMessage(
            "",
            tool_calls=[
                call("list_pods", {"namespace": "otel-demo"}, "1"),
                call("query_logs", {"logql": '{service_name="payment"}'}, "2"),
            ],
        ),
        AIMessage("", tool_calls=[call("submit_proposal", GOOD, "3")]),
    )
    graph, toolbox = build(model, index)
    state = await graph.ainvoke({"alerts": [alert]})
    assert state["outcome"] == "approved"
    assert state["proposal"]["root_cause_service"] == "payment"
    assert state["fix_result"]["dry_run"]["ok"]
    assert state["fix_result"]["applied"] is None
    assert no_cluster == [("rollout_restart", True)]
    # the alert and the runbooks found for it are the first thing the llm reads
    first = model.asked[0]["messages"][1]
    assert isinstance(first, HumanMessage)
    assert "HighErrorRate" in first.content and "[high-error-rate#" in first.content
    # both tools ran in the same step and their answers keep the order of the calls
    answers = [m for m in model.asked[1]["messages"] if isinstance(m, ToolMessage)]
    assert [m.tool_call_id for m in answers] == ["1", "2"]
    assert "Invalid token" in answers[1].content
    assert toolbox.meter.tool_calls == 2


async def test_a_plain_answer_gets_a_nudge(index, alert, no_cluster):
    model = ScriptedModel(
        AIMessage("I think it's payment."),
        AIMessage("", tool_calls=[call("submit_proposal", GOOD, "1")]),
    )
    graph, _ = build(model, index)
    state = await graph.ainvoke({"alerts": [alert]})
    assert state["outcome"] == "approved"
    nudge = model.asked[1]["messages"][-1]
    assert isinstance(nudge, HumanMessage) and "submit_proposal" in nudge.content


async def test_out_of_steps_forces_an_answer(index, alert, no_cluster, monkeypatch):
    monkeypatch.setattr(settings, "MAX_STEPS", 3)
    model = ScriptedModel(
        AIMessage("", tool_calls=[call("list_pods", {"namespace": "otel-demo"}, "1")]),
        AIMessage("", tool_calls=[call("list_pods", {"namespace": "otel-demo"}, "2")]),
        AIMessage("", tool_calls=[call("submit_proposal", GOOD, "3")]),
    )
    graph, _ = build(model, index)
    state = await graph.ainvoke({"alerts": [alert]})
    assert [asked["must_answer"] for asked in model.asked] == [False, False, True]
    assert state["outcome"] == "approved"


async def test_it_gives_up_when_it_never_answers(index, alert, no_cluster, monkeypatch):
    monkeypatch.setattr(settings, "MAX_STEPS", 2)
    graph, _ = build(ScriptedModel(AIMessage("hmm"), AIMessage("still thinking")), index)
    state = await graph.ainvoke({"alerts": [alert]})
    assert state["outcome"] == "gave_up"
    assert no_cluster == []


async def test_a_broken_proposal_goes_back_to_the_llm(index, alert, no_cluster):
    model = ScriptedModel(
        AIMessage("", tool_calls=[call("submit_proposal", {**GOOD, "fault": "gremlins"}, "1")]),
        AIMessage("", tool_calls=[call("submit_proposal", GOOD, "2")]),
    )
    graph, _ = build(model, index)
    state = await graph.ainvoke({"alerts": [alert]})
    assert state["outcome"] == "approved"
    reply = model.asked[1]["messages"][-1]
    assert isinstance(reply, ToolMessage) and reply.tool_call_id == "1"
    assert "doesn't fit the schema" in reply.content


async def test_rejected_with_a_reason_then_approved(index, alert, no_cluster):
    second = {**GOOD, "summary": "checked the database too, it's still payment"}
    model = ScriptedModel(
        AIMessage("", tool_calls=[call("submit_proposal", GOOD, "1")]),
        AIMessage("", tool_calls=[call("submit_proposal", second, "2")]),
    )
    graph, _ = build(model, index, approval="human", checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "rejected-then-approved"}}
    state = await graph.ainvoke({"alerts": [alert]}, config)
    assert state["__interrupt__"][0].value["proposal"]["root_cause_service"] == "payment"
    assert no_cluster == []

    rejection = {"approved": False, "reason": "check the database first", "by": "chella"}
    state = await graph.ainvoke(Command(resume=rejection), config)
    assert "check the database first" in model.asked[1]["messages"][-1].content
    assert "__interrupt__" in state

    state = await graph.ainvoke(Command(resume={"approved": True, "by": "chella"}), config)
    assert state["outcome"] == "approved"
    assert state["proposal"]["summary"].startswith("checked the database")
    assert no_cluster == [("rollout_restart", True), ("rollout_restart", False)]


async def test_rejected_without_a_reason_runs_nothing(index, alert, no_cluster):
    model = ScriptedModel(AIMessage("", tool_calls=[call("submit_proposal", GOOD, "1")]))
    graph, _ = build(model, index, approval="human", checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "rejected"}}
    await graph.ainvoke({"alerts": [alert]}, config)
    state = await graph.ainvoke(Command(resume={"approved": False, "reason": ""}), config)
    assert state["outcome"] == "rejected"
    assert no_cluster == []


async def test_calls_next_to_a_proposal_still_get_an_answer(index, alert, no_cluster):
    model = ScriptedModel(
        AIMessage(
            "",
            tool_calls=[
                call("list_pods", {"namespace": "otel-demo"}, "1"),
                call("submit_proposal", GOOD, "2"),
            ],
        )
    )
    graph, _ = build(model, index, approval="reject")
    state = await graph.ainvoke({"alerts": [alert]})
    answered = [m.tool_call_id for m in state["messages"] if isinstance(m, ToolMessage)]
    assert sorted(answered) == ["1", "2"]


async def test_unknown_tools_and_failing_tools_answer_with_an_error(index):
    async def broken(namespace: str) -> str:
        raise RuntimeError("the api server went away")

    tools = [StructuredTool.from_function(coroutine=broken, name="list_pods", description="x")]
    toolbox = agent.Toolbox(tools, index, models.Meter(settings.MODEL))
    assert (await toolbox.call(call("nope", {}, "1"))).startswith("error: there is no tool")
    failed = await toolbox.call(call("list_pods", {"namespace": "a"}, "2"))
    assert failed == "error: RuntimeError: the api server went away"
    assert toolbox.meter.tool_errors == 2


def test_the_fault_kinds_match_the_proposal_schema():
    from typing import get_args

    assert get_args(agent.Proposal.model_fields["fault"].annotation) == tuple(agent.FAULTS)


def usage(tokens_in, cached, tokens_out):
    return {
        "input_tokens": tokens_in,
        "output_tokens": tokens_out,
        "total_tokens": tokens_in + tokens_out,
        "input_token_details": {"cache_read": cached},
    }


async def test_handle_replays_a_cassette_and_traces_every_step(index, alert, spans, tmp_path):
    first = AIMessage(
        "",
        tool_calls=[call("list_pods", {"namespace": "otel-demo"}, "1")],
        usage_metadata=usage(1000, 0, 50),
    )
    second = AIMessage(
        "", tool_calls=[call("submit_proposal", GOOD, "2")], usage_metadata=usage(1500, 1000, 200)
    )
    cassette = models.Cassette(
        tmp_path / "payment_failure#0.json",
        {
            "model": "deepseek:deepseek-flash",
            "llm_calls": [
                {"request_hash": "a", "took_s": 1.5, "message": message_to_dict(first)},
                {"request_hash": "b", "took_s": 2.5, "message": message_to_dict(second)},
            ],
            "tool_calls": [
                {
                    "name": "list_pods",
                    "args": {"namespace": "otel-demo"},
                    "output": "payment-1  1/1  Running",
                    "took_s": 0.2,
                }
            ],
            "fix_result": {"dry_run": {"ok": True}, "applied": None},
        },
    )
    result = await agent.handle(
        [alert], None, index, "replay", cassette, approval="dry_run", labels={"scenario": "t"}
    )
    assert result["outcome"] == "approved"
    assert result["proposal"]["root_cause_service"] == "payment"
    assert result["usage"]["llm_calls"] == 2
    assert result["usage"]["input_tokens"] == 2500
    assert result["usage"]["cached_tokens"] == 1000
    # deepseek-flash: 1500 fresh at 0.15, 1000 cached at 0.003, 250 out at 0.6, per million
    assert result["usage"]["cost_usd"] == pytest.approx(
        (1500 * 0.15 + 1000 * 0.003 + 250 * 0.6) / 1e6
    )
    assert result["drift"] == 2
    finished = spans.get_finished_spans()
    incident = next(s for s in finished if s.name == "incident")
    steps = [
        s for s in finished if s.name in ("llm call", "tool list_pods", "runbook search", "fix")
    ]
    assert len(steps) == 5
    assert all(s.context.trace_id == incident.context.trace_id for s in steps)
    assert incident.attributes["oncall.root_cause_service"] == "payment"
    assert incident.attributes["oncall.scenario"] == "t"
    assert result["trace_id"] == format(incident.context.trace_id, "032x")
