"""MCP client adapter: connect only to configured, trusted MCP servers."""
from __future__ import annotations

async def load_mcp_tools(server_config: dict):
    try:
        from langchain_mcp_adapters.client import MultiServerMCPClient
    except ImportError as exc:
        raise RuntimeError("Install the agentic extra to load MCP tools") from exc
    if not server_config:
        return []
    client = MultiServerMCPClient(server_config)
    # Returned tools are subsequently filtered by the explicit capability registry.
    return await client.get_tools()
