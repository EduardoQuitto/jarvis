"""MCP API Router — /api/mcp endpoints for Model Context Protocol."""

from typing import Any, Dict
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from core.execution_context import TrustedExecutionContext
from core.mcp.server import get_mcp_server
from core.logger import get_logger
from security.auth import DeviceIdentity, require_device_identity, require_owned_device_identity

logger = get_logger("jarvis.api.mcp")

router = APIRouter(prefix="/api/mcp", tags=["mcp"])


class MCPRequest(BaseModel):
    jsonrpc: str = "2.0"
    method: str
    params: Dict[str, Any] = {}
    id: Any = None


@router.post("/", response_model=Dict[str, Any])
async def handle_mcp_request(
    request: MCPRequest,
    identity: DeviceIdentity = Depends(require_owned_device_identity),
) -> Dict[str, Any]:
    """Handle an MCP JSON-RPC 2.0 request with trusted owner context."""
    try:
        ctx = TrustedExecutionContext(
            device_id=identity.device_id,
            descriptor=identity.descriptor,
            owner_id=identity.owner_id,
        )
        server = get_mcp_server()
        result = await server.handle_request(
            {
                "jsonrpc": request.jsonrpc,
                "method": request.method,
                "params": request.params,
                "id": request.id,
            },
            execution_context=ctx,
        )
        return result
    except Exception as e:
        logger.error("MCP request error: %s", str(e))
        raise HTTPException(status_code=500, detail="Internal server error")


@router.get("/tools")
async def list_mcp_tools(
    _identity: DeviceIdentity = Depends(require_device_identity),
) -> Dict[str, Any]:
    """List all available MCP tools."""
    try:
        server = get_mcp_server()
        result = await server.handle_request({
            "jsonrpc": "2.0",
            "method": "tools/list",
            "params": {},
            "id": 1,
        })
        return result.get("result", {})
    except Exception as e:
        logger.error("MCP tools list error: %s", str(e))
        raise HTTPException(status_code=500, detail="Internal server error")
