"""MCP tool server exposing narrowly scoped compliance capabilities.

The authenticated API gateway must place a verified principal object in MCP request
context. Tenant IDs and permissions are deliberately not accepted as tool arguments.
"""
from __future__ import annotations
from app.tools.contracts import assert_tool_allowed
import structlog
import time

log = structlog.get_logger(__name__)

def build_mcp_server(policy_search_service=None, audit_service=None):
    try:
        from mcp.server.fastmcp import FastMCP, Context
    except ImportError as exc:
        raise RuntimeError("Install the agentic extra to run the MCP server") from exc

    mcp = FastMCP("financial-compliance-tools")

    @mcp.tool()
    async def search_policy(query: str, limit: int = 8, ctx: Context = None) -> dict:
        """Search policy evidence using the authenticated tenant/principal context."""
        if ctx is None:
            raise PermissionError("Authenticated MCP context is required")
        principal = await ctx.get_state("principal")
        if not isinstance(principal, dict):
            raise PermissionError("No verified principal in MCP context")
        tenant_id = principal.get("tenant_id")
        principal_id = principal.get("subject")
        permissions = set(principal.get("permissions", []))
        if not tenant_id or not principal_id:
            raise PermissionError("Incomplete authenticated principal")
        contract = assert_tool_allowed("policy_search", permissions)
        if not policy_search_service:
            raise RuntimeError("Policy search service is not configured")
        if not 1 <= limit <= 20:
            raise ValueError("limit must be between 1 and 20")
        started = time.perf_counter()
        query_hash = __import__("hashlib").sha256(query.encode()).hexdigest()
        log.info("mcp_tool_started", tool="search_policy", tenant_id=tenant_id,
                 principal_id=principal_id, query_sha256=query_hash[:16], limit=limit)
        try:
            result = await policy_search_service.search(
                tenant_id=tenant_id, query=query, limit=limit, principal_id=principal_id
            )
            log.info("mcp_tool_completed", tool="search_policy", tenant_id=tenant_id,
                     result_count=len(result),
                     duration_ms=round((time.perf_counter()-started)*1000, 2))
        except Exception:
            log.exception("mcp_tool_failed", tool="search_policy", tenant_id=tenant_id,
                          duration_ms=round((time.perf_counter()-started)*1000, 2))
            raise
        if audit_service:
            import hashlib
            await audit_service.record(
                tenant_id=tenant_id, actor_id=principal_id,
                event_type=contract.audit_action,
                details={"query_sha256": hashlib.sha256(query.encode()).hexdigest(),
                         "result_count": len(result)},
            )
        return {"results": result}

    return mcp

if __name__ == "__main__":
    build_mcp_server().run()
