# the agent's side of mcp: start the three servers over stdio, list their tools, and wrap each
# one as a langchain tool the llm can call. it's small, so i wrote it instead of pulling in an
# adapter (the langchain one doesn't work with the mcp 2 sdk yet)
import asyncio
import logging
import os
import sys
from contextlib import AsyncExitStack

from langchain_core.tools import StructuredTool
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from oncall import settings

# each server is a python module started as its own process
SERVERS = {
    "kubernetes": "oncall.mcp_kubernetes",
    "prometheus": "oncall.mcp_prometheus",
    "loki": "oncall.mcp_loki",
}

# what a server gets from our environment. not the llm key, it doesn't need it
PASS_ENV = [
    "PATH",
    "HOME",
    "PYTHONPATH",
    "KUBECONFIG",
    "LOG_LEVEL",
    "LOG_FILE",
]

logger = logging.getLogger(__name__)


def server_env() -> dict:
    env = {name: os.environ[name] for name in PASS_ENV if name in os.environ}
    env.update(
        {
            "PROMETHEUS_URL": settings.PROMETHEUS_URL,
            "LOKI_URL": settings.LOKI_URL,
            "AGENT_KUBECONFIG": settings.AGENT_KUBECONFIG,
            "ONCALL_HIDE": settings.HIDE,
            "MAX_TOOL_OUTPUT": str(settings.MAX_TOOL_OUTPUT),
            "LOG_FILE": str(settings.LOG_FILE),
        }
    )
    return env


class McpTools:
    # use it as `async with McpTools() as mcp:` and hand mcp.tools to the agent.
    # the servers stay up for the whole block, so a tool call doesn't start a new process
    def __init__(self, servers: dict | None = None):
        self.servers = servers or SERVERS
        self.stack = AsyncExitStack()
        self.tools: list[StructuredTool] = []
        self.server_of: dict[str, str] = {}
        self.listed: dict = {}

    async def __aenter__(self):
        env = server_env()
        for name, module in self.servers.items():
            params = StdioServerParameters(
                command=sys.executable, args=["-m", module], env=env, cwd=str(settings.ROOT)
            )
            read, write = await self.stack.enter_async_context(stdio_client(params))
            session = await self.stack.enter_async_context(ClientSession(read, write))
            await session.initialize()
            listed = await session.list_tools()
            for tool in listed.tools:
                self.tools.append(wrap(session, tool))
                self.server_of[tool.name] = name
                self.listed[tool.name] = tool
            logger.info("mcp server %s is up with %d tools", name, len(listed.tools))
        return self

    async def __aexit__(self, *exc_info):
        await self.stack.aclose()


def wrap(session: ClientSession, tool) -> StructuredTool:
    # the tool's json schema goes to the llm as it is, the call goes back over the session
    async def call(**arguments) -> str:
        result = await asyncio.wait_for(
            session.call_tool(tool.name, arguments), settings.TOOL_TIMEOUT_S
        )
        text = "\n".join(block.text for block in result.content if getattr(block, "text", None))
        if result.is_error:
            return "error: " + text.removeprefix(f"Error executing tool {tool.name}: ")
        return text

    return StructuredTool(
        name=tool.name,
        description=tool.description or "",
        args_schema=tool.input_schema,
        coroutine=call,
    )
