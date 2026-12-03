"""Tools execution and introspection API routes."""

from typing import List
from fastapi import APIRouter, Depends, HTTPException, status
from core.contracts.enums import SecurityLevel
from core.contracts.tool import ToolMetadata
from security.auth import require_node_auth, require_operator_auth
from server.schemas import ToolExecutionRequest, ToolExecutionResponse
from tools.registry import get_tool_registry

router = APIRouter(prefix="/tools", tags=["Tools Engine"])


@router.get("", response_model=List[ToolMetadata])
async def list_available_tools(_token: str = Depends(require_node_auth)):
    """List all registered tools, their schemas, and security levels."""
    registry = get_tool_registry()
    return registry.list_tools()


@router.post("/execute", response_model=ToolExecutionResponse)
async def execute_tool(
    request: ToolExecutionRequest,
    _operator_token: str = Depends(require_operator_auth),
):
    """Execute a registered tool subject to security policy checks.

    Security: requires operator authentication (require_operator_auth), which
    uses a dedicated credential separate from the node API key. The origin
    source="operator" is assigned server-side only after operator authentication
    succeeds; it is never accepted from the client.

    O `confirmed` enviado pelo cliente e tratado com cuidado: para ferramentas
    RED e forçado como False, de modo que o cliente nao possa auto-aprovar
    acoes RED via HTTP. A aprovacao explicita de RED vem do fluxo de
    confirmacao (ConfirmationManager) e e aplicada pelo orquestrador
    servidor-side, nao pelo cliente.
    """
    registry = get_tool_registry()

    confirmed = request.confirmed
    tool = registry.get(request.tool_name)
    if tool is not None and tool.metadata.security_level == SecurityLevel.RED:
        # Cliente nao pode auto-aprovar RED via HTTP; força confirmed=False.
        confirmed = False

    result = await registry.execute_tool(
        name=request.tool_name,
        parameters=request.parameters,
        confirmed=confirmed,
        source="operator",
    )

    return ToolExecutionResponse(
        success=result.success,
        data=result.data,
        error=result.error,
        execution_time_ms=result.execution_time_ms,
        security_level=result.security_level,
    )
