"""Runs the MCP server over stdio, for MCP clients such as Claude Desktop: see docs/mcp.md."""

from verikyb.mcp_server.server import create_server
from verikyb.services import Services
from verikyb.settings import get_settings

create_server(Services.from_settings(get_settings())).run("stdio")
