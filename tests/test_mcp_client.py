# the mcp bridge against the real servers, started as their own processes like the agent does
from oncall import settings
from oncall.mcp_client import McpTools, server_env


async def test_the_three_servers_start_and_every_tool_says_it_only_reads():
    async with McpTools() as mcp:
        names = {tool.name for tool in mcp.tools}
        assert len(names) == 19
        assert {"list_pods", "pod_logs", "instant_query", "range_query", "query_logs"} <= names
        assert mcp.server_of["query_logs"] == "loki"
        assert all(tool.annotations.read_only_hint for tool in mcp.listed.values())
        assert not any(tool.annotations.destructive_hint for tool in mcp.listed.values())
        # nothing listens at loki.test, so the error comes back as text the llm can read
        loki = next(tool for tool in mcp.tools if tool.name == "query_logs")
        answer = await loki.coroutine(logql='{service_name="payment"}')
        assert answer.startswith("error:")
        assert "can't reach loki at http://loki.test" in answer


def test_the_servers_get_the_blindfold_but_not_the_llm_key(monkeypatch):
    monkeypatch.setattr(settings, "HIDE", "paymentFailure")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-not-for-the-servers")
    env = server_env()
    assert env["ONCALL_HIDE"] == "paymentFailure"
    assert env["PROMETHEUS_URL"] == "http://prometheus.test"
    assert "DEEPSEEK_API_KEY" not in env
