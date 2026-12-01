# every incident the eval recorded, played again from its cassette: the same llm answers and
# tool answers, through today's graph, scoring and reports. no cluster, no key, no cost
import json

import pytest

from oncall import agent, evals, models, settings
from oncall.runbooks import RunbookIndex

CASSETTES = sorted(settings.CASSETTES_DIR.glob("*.json"))


@pytest.fixture(scope="module")
def index():
    return RunbookIndex(embeddings="none")


@pytest.mark.skipif(not CASSETTES, reason="nothing recorded yet")
@pytest.mark.parametrize("path", CASSETTES, ids=[p.stem for p in CASSETTES])
async def test_a_recorded_incident_replays_to_the_same_answer(path, index):
    cassette = models.Cassette.load(path)
    recorded = cassette.data
    if recorded.get("outcome") == "crashed":
        pytest.skip("this run crashed while it was recorded, there's nothing whole to replay")
    result = await agent.handle(
        recorded["alerts"], None, index, mode="replay", cassette=cassette, approval="dry_run"
    )
    assert result["outcome"] == recorded["outcome"]
    assert result["proposal"] == recorded["proposal"]
    assert evals.score(result["proposal"], recorded["expect"]) == recorded["score"]
    # every recorded llm call was asked for again, so the graph took the same path
    assert cassette.llm_position == len(recorded["llm_calls"])
    assert result["usage"]["tool_calls"] == len(recorded["tool_calls"])


@pytest.mark.skipif(not CASSETTES, reason="nothing recorded yet")
def test_the_committed_results_match_the_cassettes():
    results = json.loads((settings.RESULTS_DIR / "deepseek-flash.json").read_text())
    recorded = {}
    for record in results["scenarios"]:
        for run in record["runs"]:
            recorded[(record["scenario"], run["repeat"])] = run
    for path in CASSETTES:
        data = json.loads(path.read_text())
        run = recorded[(data["scenario"], data["repeat"])]
        assert run["score"] == data["score"]
