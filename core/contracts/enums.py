"""Core enumerations and status definitions for JARVIS."""

from enum import Enum


class NodeRole(str, Enum):
    """Hardware node roles within the distributed JARVIS network."""
    SERVER = "SERVER"       # JARVIS Server: Always-on Linux host, HA, Central State
    CORE = "CORE"           # JARVIS Core: Dedicated compute node, LLM, Vision, Heavy Tasks
    NODE2 = "NODE2"         # Aux Node: Development/Lab/Tasks
    MOBILE = "MOBILE"       # Mobile Node: Android sensor/voice node
    PANEL = "PANEL"         # Panel Node: Lightweight telemetry dashboard


class SecurityLevel(str, Enum):
    """Security classification levels as defined in AGENTS.md."""
    GREEN = "GREEN"         # Automatically allowed: telemetry, read metrics, authorized apps
    YELLOW = "YELLOW"       # Requires confirmation: restart, shutdown, modify settings, kill apps
    RED = "RED"             # Requires explicit authorization: delete data, arbitrary code, firewall


class TaskStatus(str, Enum):
    """Execution status for tasks and planner steps."""
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    REQUIRE_APPROVAL = "REQUIRE_APPROVAL"
    CANCELLED = "CANCELLED"


class ToolVisibility(str, Enum):
    """Controls which LLM providers can see a tool's schema.

    LOCAL_ONLY — only providers flagged as local (Ollama, Mock) receive this tool.
    SHARED     — visible to all providers, including external/cloud.
    """
    LOCAL_ONLY = "LOCAL_ONLY"
    SHARED = "SHARED"


class ParamKind(str, Enum):
    """Declares how a single tool parameter must be validated by PolicyEngine.

    FREE_TEXT  — free-form text (echo, queries, file content). No shell
                 sanitization: the value never reaches a shell.
    PATH       — filesystem path. Sandbox containment only (no shell rules,
                 so names like "Program Files (x86)" keep working).
    URL        — URL syntax (http/https + host). Full SSRF checks stay in
                 net_guard at the fetching tool, not here.
    SHELL_ARG  — may flow toward process execution. Strict shell-metachar
                 sanitization. Default for undeclared string parameters.
    IDENT      — restrictive identifier (aliases, sort keys, tool names).
    """
    FREE_TEXT = "FREE_TEXT"
    PATH = "PATH"
    URL = "URL"
    SHELL_ARG = "SHELL_ARG"
    IDENT = "IDENT"


class GoalStatus(str, Enum):
    """Lifecycle status for goals in the Goal Engine."""
    PENDING = "pending"
    PLANNING = "planning"
    RUNNING = "running"
    WAITING_CONFIRMATION = "waiting_confirmation"
    BLOCKED = "blocked"
    FAILED = "failed"
    REPLANNING = "replanning"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class AgentStatus(str, Enum):
    """Lifecycle status for agents."""
    PENDING = "pending"
    RUNNING = "running"
    WAITING_CONFIRMATION = "waiting_confirmation"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class ReplanAction(str, Enum):
    """Actions the GoalEngine can take when a step fails."""
    RETRY_SAME = "retry_same"
    SKIP_STEP = "skip_step"
    ALTERNATIVE_STEP = "alternative_step"
    ABORT = "abort"
    ASK_USER = "ask_user"
