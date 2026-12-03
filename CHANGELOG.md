# Changelog

All notable changes to the J.A.R.V.I.S. project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [0.7.5] - 2026-11-30

### Added
- **Security & Isolation Hardening:**
  - `TrustedExecutionContext` (`core/execution_context.py`) enforcing `owner_id` and `anon_session_id` propagation and cross-owner/cross-session isolation across tasks, goals, memory, conversations, notifications, and confirmations.
  - Anonymous session router (`server/routers/anon.py`) and confirmation integrity helpers (`core/confirmation_integrity.py`).
  - Operator authentication (`require_operator_auth` via `JARVIS_OPERATOR_TOKEN`) for confirmation resolution and cleanup endpoints.
  - Multi-backend keyring (`security/keyring.py`), sliding-window rate limiter (`security/rate_limiter.py`), `SecretRedactionFilter` (`core/logger.py`), and centralized exception hierarchy (`core/exceptions.py`).
  - SQLite Schema v3 migration (`memory/schema_migration.py`) and indexes `idx_conversations_owner` and `idx_conversations_device` (`memory/sqlite_provider.py`).
- **TLS / Production Hardening (`security/tls.py`, `core/cli.py`):**
  - Production mode (`JARVIS_ENV=production`) requires `JARVIS_TLS_CERT` and `JARVIS_TLS_KEY` (fail-closed `RuntimeError`, ignoring `JARVIS_TLS_OPTIONAL=true`).
  - `core/cli.py`: `run_server()` uses Uvicorn's `ssl_context_factory` (`_build_uvicorn_ssl_context`) instead of invalid `ssl=` kwarg.

### Fixed
- **R-01 — Gateway without CORE (`server/compute.py`):** Explicit 10s gateway/HTTP timeouts, 5s node selection timeout, and fail-closed `503` without local fallback or hang.
- **R-02 / Pre-release Stabilization:** Updated central state client (`core/network/central_state_client.py` handling HTTP `409` on `confirmation_consume`), restored `core/config.py` defaults (`google_model`, `google_base_url`, `allowed_paths`, `tool_selection_enabled`), and updated unit/integration test fixtures for `owner_id`, `X-Device-Token`, operator auth, and confirmation pre-approval contracts.

### Changed
- Project version `0.7.0` → `0.7.5` (`pyproject.toml`, `server/app.py`, `README.md`, `CHANGELOG.md`).

---

## [0.7.0] - 2026-10-26

### Added
- **Patch 1A — Device Identity & Trusted Gateway (authorized):**
  - Server-side trusted descriptors (`core/config.py`: `TrustedDeviceConfig`, endpoint validation including control-character rejection, duplicate-token validation).
  - Individual device token (`security/auth.py`: `DeviceIdentity`, `resolve_trusted_device` with constant-time comparison, `require_device_identity`).
  - Device routes (`server/routers/devices.py`): `X-Device-Token` required; descriptor authoritative; `device_id` mismatch rejected (`403`); no dynamic enrollment.
  - Gateway (`server/compute.py`): compute endpoint from trusted descriptor; `ComputeUnavailable` (`503`) without trusted CORE; no SQLite endpoint authority; no local fallback.
  - Network presence (`core/network/node_client.py`, `core/network/node_presence.py`): token propagated to registration/heartbeat; fail-closed (`RemoteNodeError`) when missing.
  - Tests (`tests/unit/test_device_identity.py`, updates to gateway/presence tests): identity isolation, endpoint validation, exception message, gateway selection.
  - Documentation (`docs/ARCHITECTURE.md`, `docs/DEPLOYMENT.md`, `docs/NETWORK.md`, `docs/ROADMAP.md`, `docs/SECURITY.md`): rollout order, descriptor authority, fail-closed semantics.
  - `.env.example`: placeholders (`JARVIS_TRUSTED_DEVICES`, `JARVIS_DEVICE_TOKEN`) with no real secrets.

### Changed
- Project version `0.6.2` → `0.7.0` (`pyproject.toml`).

### Security
- Trusted descriptor is the authoritative source for device type, capabilities and endpoint (`core/config.py` / `security/auth.py` / `server/compute.py`).
- Endpoint validation rejects schemes other than `http`/`https`, embedded credentials, paths, queries, fragments, out-of-range ports (`1`–`65535`), and control characters (`< 32`).
- Gateway does not fall back to SQLite addresses; `is_compute_eligible` requires descriptor presence (`core/compute.py`).
- `register_device` returns a generic `detail` (`Internal server error during device registration.`) instead of raw exception strings (`server/routers/devices.py`).
- No dynamic trust enrollment; client-supplied identity fields ignored (`device_id`, `type`, `capabilities`, `ip_address`, `port`).

### Validation
- Targeted identity tests: `22 passed` (`test_device_identity.py`).
- Gateway/auth/presence integration: `63 passed` (`test_central_gateway.py` + `test_node_presence.py` + `test_device_identity.py`).
- Full suite: `759 passed, 4 skipped` (`pytest`); `git diff --check`: clean (`0` whitespace errors); BOM scan clean; secret scan clean (`.env` protected by `.gitignore`).
- No real `SERVER↔CORE` integration performed; no `JARVIS_TRUSTED_DEVICES` or `JARVIS_DEVICE_TOKEN` provisioned locally (`.env` unchanged).
- TLS (`1B`), token rotation/revocation and session binding remain future work.

---

## [0.6.2] - 2026-10-01

### Added
- **Phase 15.2 — Context Architecture (concluded):**
  - Provider/model-aware context budget (`core/context/budget.py`): named sections (system prompt, task context, memory, history, tool definitions, response reserve) with safety margin; profiles for Ollama models and Gemini (qwen3.5:4b stays at 4096 total, never inflated).
  - Deterministic tool selection (`core/context/tool_selector.py`): metadata/keyword scoring with safe fallback; active by default via `JARVIS_TOOL_SELECTION_ENABLED`; never authorizes execution (PolicyEngine remains the sole authority).
  - Deterministic history compaction (`core/context/compaction.py`): threshold-triggered summaries persisted in `conversation_summaries`; original history never deleted.
  - Context rebuild before every LLM call (`Orchestrator._prepare_llm_call`): first turn, post-tool-call iterations and streaming all re-enter budget enforcement; pair-aware history trim preserves valid assistant(tool_calls) → tool sequences and never drops the current user message.
  - Tool definitions and tool calls counted in the budget via centralized estimators (`estimate_messages_tokens`, `estimate_tools_tokens`).
  - `max_tokens` derived from the provider profile response reserve and transmitted on every LLM call (sync + streaming).
  - New settings: `JARVIS_CONTEXT_BUDGET_ENABLED/MAX_TOKENS/RESPONSE_RESERVE/COMPACT_THRESHOLD/COMPACT_KEEP_RECENT`, `JARVIS_TOOL_SELECTION_ENABLED/MIN_TOOLS/MAX_TOOLS` (legacy pass-through when disabled).
  - Regression fixed: qwen3.5:4b `finish_reason="length"` with 28 tool definitions — second LLM call now provably fits the budget (`tests/unit/test_context_rebuild.py`).
  - Distributed validation: real CORE → SERVER → CORE/Ollama run preserved context integrity across the central state path.

### Changed
- Project version 0.6.1 → 0.6.2 (`pyproject.toml`, FastAPI app, MCP `serverInfo`); installed package metadata reinstalled to match.
- `docs/ROADMAP.md`: Fase 15.2 recorded as concluded (15 = Home Assistant, 15.1 = Utility Tools, 15.2 = Context Architecture, 16 = Local Voice Pipeline next; Fase 14 stays skipped).
- `README.md`, `docs/ARCHITECTURE.md`: current status and context architecture section.

### Validation
- 603 tests collected, 603 passed, 0 failed, 4 skipped (pre-existing Windows symlink skips); `compileall` clean; `git diff --check` clean.

## [0.6.1] - 2026-09-28

### Added
- **Phase 15.1 — Utility Tools (13 tools, all GREEN):**
  - Network: `ping_host` (TCP handshakes, no shell/ICMP privileges), `dns_lookup` (stdlib only), `get_network_interfaces` (normalized psutil).
  - Notifications: `send_notification` / `check_pending_notifications` over a small provider abstraction (`core/notifications/`); push/desktop persist as pending with explicit reasons (no fake delivery), webhook posts only to the configured `JARVIS_NOTIFICATION_WEBHOOK_URL`.
  - Filesystem: `find_duplicates` (size pre-grouping + chunked SHA-256, sandbox-contained) and `disk_usage_analysis` (bounded depth/entries/top-N).
  - Security: `generate_password` (`secrets`, guaranteed character classes), `hash_file` (explicit algorithm allowlist, chunked), `verify_checksum` (explicit algorithm or documented auto-infer, constant-time compare).
  - Utility: `calculate_math` (strict AST whitelist, no `eval()`).
  - System diagnostics: `get_system_info` (truthful facts, explicit field allowlist, no secrets) and `get_system_uptime` (psutil, no shell).
  - `JARVIS_NOTIFICATION_WEBHOOK_URL` setting (empty by default); `docs/UTILITY_TOOLS.md` and provider/channel documentation.
- File sandbox test isolation fix in `test_param_kinds.py` (registry built inside the settings patch).

### Changed
- Project version 0.6.0 → 0.6.1 (`pyproject.toml`, FastAPI app, MCP `serverInfo`); installed package metadata reinstalled to match.
- `docs/ROADMAP.md`: historic Fase 14 (telephony) explicitly marked as intentionally skipped; Home Assistant is Fase 15 (concluded); Local Voice Pipeline is Fase 16 (next); later phases renumbered accordingly.
- `README.md`, `docs/TESTING.md`, `docs/DEPLOYMENT.md`: current test counts.

### Security
- No `shell=True`, no `eval()`, no new dependencies; shell protection stays on SHELL_ARG/IDENT params while FREE_TEXT/PATH/URL kinds keep legitimate content working.

### Validation
- 528 tests collected, 524 passed, 0 failed, 4 skipped; `compileall` clean; `git diff --check` clean.

## [0.6.0] - 2026-09-27

### Added
- **Phase 15 — Home Assistant integration (concluded and operationally validated):**
  - `HomeAssistantClient` (`core/home_assistant/`, httpx, Bearer token) with standardized errors (timeout/connection/401/404/429/5xx/invalid JSON); token never in errors, logs or payloads.
  - Tools `home_assistant_get_state(s)` (GREEN/SHARED), `home_assistant_call_service` (YELLOW/SHARED, same confirmation path), `home_assistant_wake_on_lan` (GREEN/SHARED via `wake_on_lan.send_magic_packet`); registered only on SERVER role with HA enabled — CORE reaches them via `remote_server_tool`.
  - `JARVIS_HOME_ASSISTANT_ENABLED/URL/TOKEN/TIMEOUT` settings (disabled by default); placeholders only in `.env.example`.
  - `docs/HOME_ASSISTANT.md` (architecture, token setup, scenes/scripts/automations, WoL, Docker, Google Home, troubleshooting) and `scripts/check_home_assistant.py` manual diagnostic (never prints the token).
  - Docker persistence: `homeassistant-test` (`ghcr.io/home-assistant/home-assistant:2026.6.4`, restart `unless-stopped`, config in `/opt/homeassistant-test`) survives container restarts with auth and states intact.
  - Google Home integration: Developer Console project `jarvis-home-assistant-0b396` with OAuth + Cloud Fulfillment via Tailscale Funnel (`https://jarvisserver.tail5523ce.ts.net/api/google_assistant`; HTTP 405 on plain GET is expected); helper `JARVIS Teste` (`input_boolean`) voice-controlled end to end; Service Account key only on the SERVER (`/opt/homeassistant-test/SERVICE_ACCOUNT.json`, `root:root`, `600`).
  - Tailscale Funnel as the public HTTPS path to Home Assistant (no router port-forward; JARVIS `:8000` never exposed).
- **Phase 12 — Central Server & Central State Authority:**
  - `CentralStateClient` over `RemoteNodeClient` (conversations, memory, confirmations; explicit `CentralStateError`, nothing invented); `JARVIS_CENTRAL_STATE_ENABLED` (default off, local mode preserved) and `JARVIS_CENTRAL_STATE_REQUIRED` (explicit failure, no silent local fallback).
  - Central conversations API (`POST/GET /api/conversations[/{id}[/messages]]`) on the existing SQLite schema; `ConversationManager` accepts a central backend with identical tool-call sequence semantics.
  - Central memory: `CentralMemoryProvider` (same `BaseMemoryProvider` interface + `search_memory`); `search_memory` tool uses the runtime backend. No vectors/embeddings.
  - Central confirmations: `confirmations` table + `/api/confirmations/*` (create/resolve/atomic single-use consume/pending/cleanup, `require_node_auth`); single-use, session binding, expiry, approved/denied and `remaining_calls` preserved.
  - SERVER gateway: `node_role=SERVER` forwards `POST /api/chat/send|/stream` to an eligible compute CORE (type CORE + LLM capability + ONLINE/READY + ip/port via `DeviceRegistry`); explicit HTTP 503 without a CORE, never faked answers; `/api/devices/` now exposes ip/port/capabilities.
  - CORE compute endpoints `POST /internal/chat/send|/stream` (node auth required, refused on SERVER role) reusing exactly the Orchestrator; byte-identical SSE proxy with clean disconnect handling.
  - Gemini via SERVER relay (`POST /api/llm/chat/completions` + `GET /api/llm/models`, streaming included, `require_node_auth`, explicit 503 without a SERVER-side key): the CORE cloud slot points at the relay, so the CORE never receives or stores the Gemini key; key never appears in responses, logs or errors.
  - `search_memory` falls back to local SQLite with a warning when central memory is unreachable in non-required mode, and fails explicitly (`ToolResult.fail`) when required.
  - Manual deploy checklist in `docs/DEPLOYMENT.md` (SERVER vs CORE `.env`, verification scripts); external access explicitly deferred to a future VPN phase, never public internet.
- **Phase 11 — real-time streaming (SSE):**
  - `Orchestrator.stream_message()` emitting `OrchestratorStreamEvent` (`START`, `THINKING`, `TEXT_DELTA`, `TOOL_CALL`, `TOOL_RESULT`, `WAITING_CONFIRMATION`, `ERROR`, `DONE`).
  - `POST /api/chat/stream` serving `text/event-stream` with the same auth, policy gates, persistence and confirmation flow as `/api/chat/send` (unchanged).
  - Tool calls stream buffered and merged by id (never partial); text flows delta-by-delta; client disconnect cancels cleanly with no orphan tasks.
- **CORE ↔ SERVER bridge (`core/network/`):**
  - `RemoteNodeClient` — async HTTP transport (health, devices, tools, `POST /tools/execute` with `confirmed=False`), all failures normalized to `RemoteNodeError`.
  - `remote_server_tool` — controlled Core proxy: only SERVER-advertised SHARED tools, `LOCAL_ONLY` always rejected, `ToolResult` standardized.
  - `NodePresenceManager` — auto-registration (`POST /api/devices/`) + heartbeat (`POST /api/devices/heartbeat`) every 30s via FastAPI lifespan; offline SERVER only logs a warning, Core keeps working locally.
  - `DistributedTaskClient` — remote task lifecycle (create/get/list/progress/complete/fail/cancel/pause/resume) against `/api/tasks/*`; SERVER SQLite stays the source of truth. No worker/scheduler/queue.
  - Manual smoke scripts (excluded from pytest): `check_remote_server.py`, `check_remote_tasks.py`.
- **Google AI Studio (Gemini) cloud fallback:**
  - `JARVIS_GOOGLE_API_KEY/MODEL/BASE_URL` settings; `create_llm_provider("google")` and router slot `google` (priority 7, `local=False`) reusing `ExternalProvider` — Ollama stays primary (10), mock stays last (1).
  - Manual checks (excluded from pytest): `check_google_provider.py`, `check_llm_fallback.py` (real fallback Ollama → Google validated).
- **ExternalProvider resilience:** limited retry with exponential backoff (3 attempts, ~1s/~2s via `asyncio.sleep`) for transient HTTP 408/429/500/502/503/504 in `generate()`; permanent 4xx never retry; `LLMResponse(error_msg=...)`
contract preserved; streaming failures propagate (no fake success chunks) so `route_stream()` falls back before any
content and re-raises after content was emitted instead of mixing providers.
- Tests: 465 collected, 463 passing, 0 failed, 2 skipped (Windows symlink privilege) covering bridge, presence, lifespan, task lifecycle, Google slot, retry/backoff, confirmation flow and Home Assistant.

### Changed
- `server/routers/tasks.py`: `PATCH .../tasks/{id}` with `error` now appends to the `errors` history (previously wrote a nonexistent `error` column → HTTP 500); create accepts optional `conversation_id`.
- `server/app.py`: FastAPI lifespan wired into `create_app()` (previously defined but unused).
- `tests/conftest.py`: pins node identity + disables bridge/Google slots by default so the suite never depends on the developer's real `.env`.
- `README.md`: status and test counts updated.

### Fixed
- **Confirmation flow:** approved YELLOW/RED tools were denied again on resume (`operator_direct` never propagated) and failures were masked as "Action completed.". Resume now propagates the consumed approval and reports failures honestly. Covered by `test_orchestrator_confirmation.py`.
- Symlink sandbox tests skip conditionally on Windows without privilege (WinError 1314) instead of failing.
- File sandbox test isolation in `test_param_kinds.py`: `ToolRegistry()` and tool registrations now happen inside the `get_settings` patch context so the mocked `allowed_paths` apply regardless of the pytest temp directory.

### Security
- No new routes, no remote shell, no arbitrary execution; cloud providers only ever see SHARED tools; API keys never logged/printed/committed.

### Validation
- 465 tests collected, 463 passed, 0 failed, 2 skipped; `compileall` clean; `git diff --check` clean.
- Home Assistant operational on the SERVER (Docker persistent, 20 entities via health check, Jarvis re-authenticates after container restart).
- Google Home controlling the `JARVIS Teste` helper by voice (OnOff command observed in Home Assistant).

## [0.5.0] - 2026-08-25

### Added
- **Security & Execution Boundary Hardening (Phase 10):**
  - `source` parameter propagated through PolicyEngine → ToolRegistry → ToolExecutor.
  - `UNTRUSTED_SOURCES`, `YELLOW_CAPABLE_SOURCES`, `OPERATOR_SOURCES` constants.
  - MCP Hardening: `tools/list` returns only SHARED tools; `tools/call` blocks LOCAL_ONLY.
  - PlanExecutor/StepExecutor: `confirmed_steps` removed, `source` propagated.
  - `AgentToolExecutor` — per-call permission validation for agents.
  - NetGuard: cloud metadata IP ranges (`169.254.169.254`, `169.254.169.253`) blocked.
  - NetGuard: `metadata.google.internal` hostname blocked.
  - CORS: `JARVIS_CORS_ORIGINS` env var for configurable origins.
  - ConfirmationManager: timestamps, expiry cleanup, reuse blocking, stats.
  - 28 adversarial security tests covering MCP bypass, confirmed=True bypass, SSRF, path traversal, visibility, confirmation reuse, and more.

### Changed
- `PolicyEngine.evaluate()` requires `source` parameter (default: `"orchestrator"`).
- `ToolRegistry.execute_tool()` requires `source` parameter.
- `ToolExecutor.execute_tool_call()` requires `source` parameter.
- `PlanExecutor.execute_plan()` no longer accepts `confirmed_steps` parameter.
- Orchestrator never passes `confirmed=True` from LLM path.
- CORS middleware restricted: production same-origin only, dev defaults to `localhost:3000`.
- Version bumped to 0.5.0.

### Security
- Untrusted sources (MCP, planner, step_executor, agent) have `confirmed=True` silently ignored.
- RED actions require `source="operator"` only — orchestrator and all other sources cannot confirm RED.
- YELLOW actions from untrusted sources always require confirmation.
- LOCAL_ONLY tools blocked from MCP and agent sources.

## [0.4.0] - 2026-08-24

### Added
- **Goal Engine:**
  - `GoalEngine` — manages high-level objectives with lifecycle (create/start/complete/fail/cancel).
  - `Goal`, `GoalResult`, `GoalStatus` contracts (`core/contracts/goal.py`).
  - `ReplanDecision` — decides retry/skip/abort/ask_user when steps fail.
  - Integration with `TaskManager` for persistence and `EventBus` for events.
- **Agent System:**
  - `Agent` — specialized executor with identity, permissions, and isolated context.
  - `AgentSpec`, `AgentState`, `AgentResult`, `AgentPermission` contracts (`core/contracts/agent.py`).
  - `AgentRegistry` — tracks active and completed agents.
  - `AgentFactory` — creates agents dynamically with security validation.
  - `AgentSecurityValidator` — enforces permission constraints and prevents privilege escalation.
  - Predefined agent types: `ResearchAgent`, `DeveloperAgent`, `AnalystAgent`, `CriticAgent`.
  - Agents are task-scoped (temporary) and cannot grant themselves permissions.
- **Planner Evolution:**
  - `PlanExecutor` now supports `ReplanCallback` for step failure handling.
  - Replan actions: `RETRY_SAME`, `SKIP_STEP`, `ALTERNATIVE_STEP`, `ABORT`, `ASK_USER`.
  - Step-level retry with `max_retries`.
- **Orchestrator Goal Integration:**
  - `GoalOrchestrator` — routes complex requests to GoalEngine, simple requests to normal Orchestrator.
  - Complexity detection via heuristic (action verbs, message length, multi-step indicators).
- **New Enums:**
  - `GoalStatus`: pending, planning, running, waiting_confirmation, blocked, failed, replanning, completed, cancelled.
  - `AgentStatus`: pending, running, waiting_confirmation, completed, failed, cancelled.
  - `ReplanAction`: retry_same, skip_step, alternative_step, abort, ask_user.
- **New Events:**
  - `GOAL_CREATED`, `GOAL_STARTED`, `GOAL_COMPLETED`, `GOAL_FAILED`, `GOAL_CANCELLED`.
  - `PLAN_CREATED`, `PLAN_STEP_STARTED`, `PLAN_STEP_COMPLETED`, `PLAN_STEP_FAILED`.
  - `AGENT_CREATED`, `AGENT_STARTED`, `AGENT_COMPLETED`, `AGENT_FAILED`.
  - `REPLANNING_STARTED`, `REPLANNING_COMPLETED`.
- **Testing:**
  - 37 new unit and integration tests (190 total, 0 failures, 0 warnings).

### Changed
- `core/contracts/planner.py`: `ExecutionPlan` now has `goal_id` and `agent_id` fields.
- `core/contracts/planner.py`: `TaskStep` now has `retry_count`, `max_retries`, `replan_action`.
- `core/contracts/planner.py`: `PlanResult` now has `failed_step_id` and `replan_action`.
- `core/planner/engine.py`: evolved with replanning support and event publishing.

---

## [0.3.0] - 2026-08-24

### Added
- **Security Hardening Pass (P0 + A1 + A2):**
  - `ConfirmationManager` rewrite: `session_id`/`call_id` binding, `consume(cid, session_id)` single-use, `list_pending()`, `wait_for_confirmation()` preserved.
  - Orchestrator: `confirmed` removed → `approved` param; approve→consume→execute→LLM summary flow; never sets `confirmed=True` internally.
  - MCP: YELLOW/RED return `requires_confirmation` error; GREEN execute normally; `confirmed=False` enforced.
  - StepExecutor and ToolExecutor: `confirmed=True` removed; `operator_direct` replaces `confirmed` param.
  - Chat API: `confirmed` field removed → `approved` field added.
  - `ToolVisibility` enum: `LOCAL_ONLY` (default), `SHARED`.
  - Tools marked SHARED: `echo`, `get_current_time`, `web_search`, `fetch_url`.
  - `ProviderRegistry`: `local: bool` field on `ProviderEntry`; external provider registered `local=False`.
  - `IntelligenceRouter.is_next_provider_local()`: checks top candidate's locality.
  - `ContextBuilder.build_tools_list(shared_only)`: filters tools by visibility for external providers.
  - `security/net_guard.py`: SSRF protection — URL validation, DNS resolution, private IP blocking, redirect hop-by-hop validation, opt-in CIDR via `JARVIS_NET_ALLOW_PRIVATE_NETWORKS`.
  - `FetchUrlTool`: uses net_guard, `follow_redirects=False` with manual redirect loop.
  - `FileTool`: uses `AllowlistValidator.validate_file_path()` with symlink resolution and `relative_to()` containment.
  - Config: `net_allow_private_networks: List[str]` for opt-in LAN access.
- **Test Infrastructure:**
  - `tests/conftest.py`: autouse fixture isolates DB via `tmp_path`, resets all singletons, forces `gc.collect()`.
  - `server/app.py`: lifespan shutdown resets singletons + gc.collect(); hang-at-exit fixed.
- **Testing:**
  - 43 new unit and integration tests (153 total, 0 failures, 0 warnings).

### Changed
- `core/contracts/orchestrator.py`: `OrchestratorRequest.confirmed` removed → `approved: Optional[bool]`.
- `core/orchestrator/tool_executor.py`: `confirmed` param replaced by `operator_direct: bool`.
- `core/contracts/enums.py`: `ToolVisibility` enum added.
- `core/contracts/tool.py`: `visibility` field added to `ToolMetadata` and `BaseTool`.
- `tools/base.py`: `FunctionalTool` accepts `visibility` param.

---

## [0.2.0] - 2026-08-20

### Added
- **Intelligence Router & Multi-Provider Fallback:**
  - `ExternalProvider` — OpenAI-compatible LLM provider via HTTP (`core/llm/external_provider.py`).
  - `ProviderRegistry` — provider registration, health caching with TTL, candidate selection (`core/llm/registry.py`).
  - `IntelligenceRouter` — priority-based routing with automatic fallback (`core/llm/router.py`).
  - `CircuitBreaker` — protects against repeated calls to failed providers.
  - `create_router()` factory function builds IntelligenceRouter from config.
  - Config fields: `external_llm_api_key`, `external_llm_base_url`, `external_llm_model`, `external_llm_provider`.
  - EventBus events: `PROVIDER_SELECTED`, `PROVIDER_FAILED`, `PROVIDER_ONLINE`, `PROVIDER_OFFLINE`, `ROUTING_STARTED`.
  - Orchestrator accepts `router` parameter for backward-compatible routing.
- **Testing:**
  - 41 new unit and integration tests (110 total, 0 failures, 0 warnings).

---

## [0.1.0] - 2026-08-17

### Added
- **Core Architecture & Contracts:**
  - Strict Pydantic v2 data transfer objects (`enums.py`, `telemetry.py`, `tool.py`, `memory.py`, `planner.py`).
  - Centralized settings management with `pydantic-settings` (`core/config.py`).
- **Security & Policy Engine:**
  - Three-tier security model (Green, Yellow, Red) conforming to `AGENTS.md`.
  - Application allowlist validator and dangerous shell metacharacter sanitization (`security/allowlist.py`).
  - Intercepting `PolicyEngine` preventing unauthorized execution or injection attacks.
  - Node authentication via Bearer API keys (`security/auth.py`).
- **Tool System:**
  - Typed and extensible `BaseTool` and `ToolRegistry` (`tools/registry.py`).
  - Built-in tools: `get_system_metrics`, `list_processes`, `launch_application`, `close_application`, `echo`.
- **Windows Agent:**
  - Truthful real-time hardware telemetry collector with NVIDIA GPU discovery (`windows_agent/system.py`).
  - Safe application and process lifecycle manager (`windows_agent/manager.py`).
  - Node agent lifecycle coordinator (`windows_agent/agent.py`).
- **Memory & Storage:**
  - Asynchronous SQLite storage provider (`memory/sqlite_provider.py`).
  - Key-value state persistence with category namespaces.
  - Persistent execution audit trail logging.
- **Planner & State Machine:**
  - Fluent plan definition utility (`core/planner/builder.py`).
  - Task step orchestration engine with dependency management and approval pausing (`core/planner/engine.py`).
- **API Server:**
  - FastAPI server with authenticated routes (`/health`, `/telemetry`, `/tools`, `/tools/execute`).
- **Testing & Documentation:**
  - Automated test suite with 26 comprehensive unit tests.
  - Documentation baseline across `docs/` (`ARCHITECTURE.md`, `SECURITY.md`, `TOOLS.md`, `API.md`, `MEMORY.md`, `ROADMAP.md`).
