"""The agents' only door to data: an MCP client connected to the VeriKYB tool server, in process.

Nodes call tools by `Tool` name and get typed results back; a tool that could not answer raises
`ToolUnavailableError`, which nodes record as an unavailable source instead of crashing the run.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from mcp import Client
from mcp.types import TextContent
from pydantic import TypeAdapter

from verikyb.mcp_server.schemas import Tool
from verikyb.mcp_server.server import create_server
from verikyb.observability.activity import tell
from verikyb.observability.costs import RUN_USAGE
from verikyb.observability.tracing import span
from verikyb.services import Services


class ToolUnavailableError(Exception):
    """A tool could not answer, usually because its source is unavailable."""


class Toolbox:
    def __init__(self, client: Client) -> None:
        self._client = client

    async def call[T](self, tool: Tool, arguments: dict[str, Any], returns: TypeAdapter[T]) -> T:
        """The tool's result, validated into the type the caller expects."""
        return returns.validate_python(await self.call_raw(tool, arguments))

    async def call_raw(self, tool: Tool, arguments: dict[str, Any]) -> Any:
        """The tool's structured result as JSON-like data. Inside a run, the call is charged to the
        run's budget, and refused once it is spent, as if the source were unavailable."""
        if run := RUN_USAGE.get():
            if refusal := run.tool_refusal():
                raise ToolUnavailableError(f"{tool} not called: {refusal}")
            run.tools.append(str(tool))
        tell(_doing(tool, arguments))
        with span(f"tool {tool}", "tool"):
            result = await self._client.call_tool(tool, arguments)
        if result.is_error:
            text = " ".join(part.text for part in result.content if isinstance(part, TextContent))
            raise ToolUnavailableError(text or f"{tool} failed")  # the SDK's text names the tool
        data = result.structured_content or {}
        return data["result"] if set(data) == {"result"} else data  # lists and None come wrapped

    async def llm_tools(self, tools: list[Tool]) -> list[dict[str, Any]]:
        """MCP tool definitions in the function-calling format language models expect, so a model
        sees the same schemas as any MCP client."""
        listed = {tool.name: tool for tool in (await self._client.list_tools()).tools}
        return [{"type": "function", "function": {"name": name, "description": listed[name].description or "", "parameters": listed[name].input_schema}} for name in map(str, tools)]


# What a call does, for whoever watches the run; {placeholders} are its arguments.
DOING = {
    Tool.LOOKUP_COMPANY: "Searching the company register for {query}",
    Tool.GET_OFFICERS: "Reading the officers of {company_number}, and where else they serve",
    Tool.GET_PSC: "Reading who controls {company_number}",
    Tool.OWNERSHIP_PATHS: "Following the owners of {company_number}, and their owners",
    Tool.SEARCH_FCA_FIRM: "Searching the FCA register for {name}",
    Tool.GET_FCA_FIRM: "Reading FCA record {frn} and its permissions",
    Tool.GLEIF_PARENTS: "Looking up the legal entity identifier and parent companies",
    Tool.GET_FINANCIALS: "Reading the accounts filed by {entity_id}",
    Tool.SCREEN_NAME: "Checking {name} against the sanctions and PEP lists",
    Tool.SEARCH_POLICY: "Finding the policy on {query}",
}


def _doing(tool: Tool, arguments: dict[str, Any]) -> str:
    try:
        return DOING[tool].format(**arguments)[:160]
    except KeyError:  # an argument the text names was not given
        return str(tool).replace("_", " ").capitalize()


@asynccontextmanager
async def open_toolbox(services: Services) -> AsyncIterator[Toolbox]:
    """A toolbox connected to a tool server running in this process, over memory, not stdio."""
    async with Client(create_server(services)) as client:
        yield Toolbox(client)


def as_json(data: Any) -> str:
    """JSON for a prompt or a tool result: dates and decimals as text, real Unicode."""
    return json.dumps(data, default=str, ensure_ascii=False)
