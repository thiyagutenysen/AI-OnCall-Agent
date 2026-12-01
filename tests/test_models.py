import pytest
from langchain_core.messages import AIMessage, HumanMessage

from oncall import models


def test_cost_counts_cached_tokens_at_the_cached_price():
    prices = {"deepseek:deepseek-flash": {"input": 0.15, "cached_input": 0.003, "output": 0.6}}
    usage = {"input_tokens": 1_000_000, "cached_tokens": 800_000, "output_tokens": 100_000}
    assert models.cost_usd("deepseek:deepseek-flash", usage, prices) == pytest.approx(0.0924)
    assert models.cost_usd("someone:else", usage, prices) == 0.0


def test_the_request_hash_ignores_message_ids():
    one = [HumanMessage("what broke?", id="a")]
    two = [HumanMessage("what broke?", id="b")]
    assert models.request_hash(one) == models.request_hash(two)
    assert models.request_hash(one) != models.request_hash([HumanMessage("what else?")])


def test_a_cassette_plays_back_what_it_recorded(tmp_path):
    path = tmp_path / "c.json"
    asked = [HumanMessage("alert!")]
    answer = AIMessage(
        "",
        tool_calls=[
            {"name": "list_pods", "args": {"namespace": "x"}, "id": "1", "type": "tool_call"}
        ],
    )
    recording = models.Cassette(path)
    recording.add_llm(asked, answer, 1.25)
    recording.add_tool("list_pods", {"namespace": "x"}, "pod-1 Running", 0.1)
    recording.save({"model": "deepseek:deepseek-flash", "scenario": "s"})

    replay = models.Cassette.load(path)
    message, took = replay.next_llm(asked)
    assert message.tool_calls[0]["name"] == "list_pods"
    assert took == 1.25
    assert replay.drift == 0
    assert replay.find_tool("list_pods", {"namespace": "x"}) == ("pod-1 Running", 0.1)
    output, _ = replay.find_tool("list_pods", {"namespace": "x"})
    assert output.startswith("error: no recorded answer")
    assert replay.drift == 1
    with pytest.raises(models.CassetteRanOut):
        replay.next_llm(asked)


def test_the_meter_adds_up():
    meter = models.Meter("deepseek:deepseek-flash")
    meter.add_llm({"input_tokens": 100, "cached_tokens": 0, "output_tokens": 10}, 1.0)
    meter.add_tool("list_pods", 0.5, failed=False)
    meter.add_tool("list_pods", 0.5, failed=True)
    numbers = meter.as_dict()
    assert numbers["llm_calls"] == 1
    assert numbers["tool_calls"] == 2
    assert numbers["tool_errors"] == 1
    assert numbers["tools_used"] == {"list_pods": 2}
    assert numbers["cost_usd"] > 0
