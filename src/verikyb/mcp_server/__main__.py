"""Runs the MCP server over stdio, for MCP clients such as Claude Desktop: `uv run python -m verikyb.mcp_server`."""

from verikyb.ingestion.pii import mask_logs
from verikyb.mcp_server.server import create_server
from verikyb.observability.tracing import configure_tracing
from verikyb.services import Services
from verikyb.settings import get_settings

settings = get_settings()
services = Services.from_settings(settings)
configure_tracing(settings)
mask_logs(services.pii)  # its log lines go to stderr, where the client may keep them
create_server(services).run("stdio")
