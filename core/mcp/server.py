"""MCP (Model Context Protocol) Server — direct JSON-RPC 2.0 implementation.

Provides JARVIS tools and capabilities via the MCP protocol,
allowing external clients to interact with the agent system.

Security model:
  - MCP clients are treated as UNTRUSTED sources
  - tools/list returns ONLY SHARED visibility tools (LOCAL_ONLY filtered out)
  - tools/call cannot execute LOCAL_ONLY tools
  - confirmed=True is ignored (UNTRUSTED source)
  - RED actions always require operator (REST) confirmation
"""

import json
from typing import Any, Dict, List, Optional

from core.contracts.tool import ToolMetadata
from core.contracts.enums import ToolVisibility
from tools.registry import ToolRegistry
from core.logger import get_logger

logger = get_logger("jarvis.mcp_server")


class MCPServer:
    """MCP Server implementing JSON-RPC 2.0 for tool discovery and execution.

    This is a direct implementation — no external MCP SDK dependency.

    Security: MCP is an UNTRUSTED source. Tools are filtered by visibility,
    and confirmed=True is silently ignored by PolicyEngine.
    """

    PROTOCOL_VERSION = "2024-11-05"
    SOURCE = "mcp"

    def __init__(self, tool_registry: Optional[ToolRegistry] = None):
        self._registry = tool_registry

    def _get_registry(self) -> ToolRegistry:
        if self._registry is None:
            from tools.registry import get_tool_registry
            self._registry = get_tool_registry()
        return self._registry

    async def handle_request(
        self,
        request: Dict[str, Any],
        execution_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Handle a JSON-RPC 2.0 request."""
        method = request.get("method", "")
        params = request.get("params", {})
        req_id = request.get("id")

        try:
            if method == "initialize":
                result = await self._handle_initialize(params)
            elif method == "tools/list":
                result = await self._handle_tools_list(params)
            elif method == "tools/call":
                result = await self._handle_tools_call(params, execution_context=execution_context)
            elif method == "ping":
                result = {}
            else:
                return self._error_response(req_id, -32601, f"Method not found: {method}")

            return self._success_response(req_id, result)

        except Exception as e:
            logger.error("MCP error handling %s: %s", method, str(e))
            return self._error_response(req_id, -32603, "Internal server error")

    async def _handle_initialize(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Handle initialize request."""
        return {
            "protocolVersion": self.PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": False},
            },
            "serverInfo": {
                "name": "jarvis-mcp",
                "version": "0.6.2",
            },
        }

    async def _handle_tools_list(self, params: Dict[str, Any]) -> Dict[str, Any]:
        """Handle tools/list request — return ONLY SHARED visibility tools.

        MCP clients are untrusted. LOCAL_ONLY tools (file operations, process
        management, system metrics) are never exposed to MCP.
        """
        registry = self._get_registry()
        tools = registry.list_tools()

        # Filter: only SHARED tools visible to MCP
        shared_tools = [
            tool for tool in tools
            if tool.visibility == ToolVisibility.SHARED
        ]

        return {
            "tools": [
                {
                    "name": tool.name,
                    "description": tool.description,
                    "inputSchema": self._tool_metadata_to_schema(tool),
                }
                for tool in shared_tools
            ]
        }

    async def _handle_tools_call(
        self,
        params: Dict[str, Any],
        execution_context: Optional[Any] = None,
    ) -> Dict[str, Any]:
        """Handle tools/call request — execute a tool with full security checks.

        Security chain:
        1. Tool must exist in registry
        2. Tool must be SHARED visibility (LOCAL_ONLY blocked for MCP)
        3. PolicyEngine evaluates with source="mcp" (confirmed=True ignored)
        4. YELLOW/RED always require confirmation (MCP cannot confirm)
        5. Execution through ToolRegistry single authorization boundary
        """
        tool_name = params.get("name", "")
        arguments = params.get("arguments", {})

        registry = self._get_registry()
        tool = registry.get(tool_name)
        if not tool:
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({"error": f"Tool '{tool_name}' not found"}),
                    }
                ],
                "isError": True,
            }

        # Check visibility: LOCAL_ONLY tools are blocked for MCP
        if tool.metadata.visibility == ToolVisibility.LOCAL_ONLY:
            logger.warning(
                "MCP client attempted to use LOCAL_ONLY tool '%s' — blocked",
                tool_name,
            )
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps({
                            "error": "access_denied",
                            "tool": tool_name,
                            "reason": f"Tool '{tool_name}' is LOCAL_ONLY and not accessible via MCP.",
                        }),
                    }
                ],
                "isError": True,
            }

        # Execute through single authorization boundary with source="mcp"
        # PolicyEngine will: ignore confirmed=True, block YELLOW/RED
        result = await registry.execute_tool(
            name=tool_name,
            parameters=arguments,
            confirmed=False,  # MCP can never confirm
            source=self.SOURCE,
            execution_context=execution_context,
        )

        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({
                        "success": result.success,
                        "data": result.data,
                        "error": result.error,
                    }),
                }
            ],
            "isError": not result.success,
        }

    def _tool_metadata_to_schema(self, tool: ToolMetadata) -> Dict[str, Any]:
        """Convert tool metadata to JSON Schema for MCP."""
        if tool.parameters_schema:
            return tool.parameters_schema
        return {"type": "object", "properties": {}, "required": []}

    def _success_response(self, req_id: Any, result: Any) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": result,
        }

    def _error_response(self, req_id: Any, code: int, message: str) -> Dict[str, Any]:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": code,
                "message": message,
            },
        }


# Global MCP server instance
_mcp_server: Optional[MCPServer] = None


def get_mcp_server() -> MCPServer:
    """Access the global MCP server."""
    global _mcp_server
    if _mcp_server is None:
        _mcp_server = MCPServer()
    return _mcp_server
