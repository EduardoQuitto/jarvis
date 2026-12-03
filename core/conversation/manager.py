"""Conversation Manager — session lifecycle, message persistence, context window management."""

import json
import uuid
from typing import Dict, List, Optional

from core.config import get_settings
from core.contracts.llm import LLMMessage, LLMToolCall
from core.contracts.conversation import ConversationMessage, ConversationSession
from core.network.central_state_client import CentralStateClient, CentralStateError
from memory.sqlite_provider import SQLiteMemoryProvider
from core.logger import get_logger

logger = get_logger("jarvis.conversation")


class ConversationManager:
    """Manages conversation sessions, persists messages, and provides context windows.

    Accepts an optional central-state backend (CentralStateClient or any object
    with the same conversation methods). When omitted, central mode is resolved
    from settings: JARVIS_CENTRAL_STATE_ENABLED routes persistence through the
    SERVER, otherwise local SQLite is used exactly as before.
    """

    def __init__(
        self,
        memory: Optional[SQLiteMemoryProvider] = None,
        max_context_messages: int = 40,
        central_state=None,
    ):
        self._memory = memory
        self._max_context = max_context_messages
        self._local_sessions: Dict[str, List[ConversationMessage]] = {}
        self._central_state = central_state
        self._central_resolved = False

    def _get_memory(self) -> SQLiteMemoryProvider:
        if self._memory is None:
            self._memory = SQLiteMemoryProvider()
        return self._memory

    def _get_central(self):
        """Resolve the central backend once (None = local mode)."""
        if not self._central_resolved:
            self._central_resolved = True
            if self._central_state is False:
                self._central_state = None
            elif self._central_state is None:
                self._central_state = CentralStateClient.from_settings()
        return self._central_state

    def _central_required(self) -> bool:
        return get_settings().central_state_required

    def _central_or_raise(self, operation: str, error: CentralStateError):
        """Required mode: explicit failure. Otherwise: warn and fall back local."""
        if self._central_required():
            raise CentralStateError(
                f"Central state required but unavailable during {operation} "
                f"({error.kind}): {error.message}",
                kind=error.kind,
                status_code=error.status_code,
            ) from error
        logger.warning(
            "Central state failed during %s (%s); falling back to local SQLite",
            operation, error.kind,
        )

    async def create_session(
        self,
        title: Optional[str] = None,
        device_id: Optional[str] = None,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> str:
        """Create a new conversation session and return its ID."""
        session_id = f"sess-{uuid.uuid4().hex[:12]}"
        # For anonymous sessions, anon_session_id defaults to session_id if not provided
        if owner_id is None and anon_session_id is None:
            anon_session_id = session_id
        central = self._get_central()
        if central is not None:
            try:
                try:
                    await central.create_conversation(
                        session_id, title=title, device_id=device_id, owner_id=owner_id, anon_session_id=anon_session_id
                    )
                except TypeError:
                    await central.create_conversation(session_id, title=title, device_id=device_id)
                logger.info("Created central conversation session: %s", session_id)
                return session_id
            except CentralStateError as e:
                self._central_or_raise("create_session", e)
        try:
            mem = self._get_memory()
            try:
                await mem.create_conversation(
                    session_id, title=title, device_id=device_id, owner_id=owner_id, anon_session_id=anon_session_id
                )
            except TypeError:
                await mem.create_conversation(session_id, title=title, device_id=device_id)
        except Exception as e:
            logger.warning("Failed to persist conversation: %s — using local fallback", e)
            self._local_sessions[session_id] = []
        logger.info("Created conversation session: %s", session_id)
        return session_id

    async def append_message(
        self,
        session_id: str,
        role: str,
        content: str,
        tool_calls_json: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        name: Optional[str] = None,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> None:
        """Append a message to a conversation session."""
        # For anonymous sessions, anon_session_id defaults to session_id if not provided
        if owner_id is None and anon_session_id is None:
            anon_session_id = session_id
        msg = ConversationMessage(
            conversation_id=session_id,
            role=role,
            content=content,
            tool_calls_json=tool_calls_json,
            tool_call_id=tool_call_id,
            name=name,
        )
        central = self._get_central()
        if central is not None:
            try:
                await central.append_message(
                    session_id, role, content,
                    tool_calls_json=tool_calls_json,
                    tool_call_id=tool_call_id,
                    name=name,
                    owner_id=owner_id,
                    anon_session_id=anon_session_id,
                )
                return
            except CentralStateError as e:
                self._central_or_raise("append_message", e)
        try:
            mem = self._get_memory()
            await mem.append_conversation_message(
                session_id, role, content,
                tool_calls_json=tool_calls_json,
                tool_call_id=tool_call_id,
                name=name,
                owner_id=owner_id,
                anon_session_id=anon_session_id,
            )
        except Exception as e:
            logger.warning("Failed to persist message: %s", e)
            if session_id not in self._local_sessions:
                self._local_sessions[session_id] = []
            self._local_sessions[session_id].append(msg)

    async def get_history(
        self, session_id: str, limit: int = 50, *, owner_id: Optional[str] = None, anon_session_id: Optional[str] = None
    ) -> List[ConversationMessage]:
        """Retrieve the most recent conversation history as ConversationMessage objects.

        The sliding window can split an assistant(tool_calls) -> tool(result)
        sequence; leading orphan `tool` messages (whose assistant call was cut
        off) are dropped so the context never starts mid-sequence.
        OpenAI-compatible providers reject payloads starting with an orphan
        tool message.
        """
        # For anonymous sessions, anon_session_id defaults to session_id if not provided
        if owner_id is None and anon_session_id is None:
            anon_session_id = session_id
        central = self._get_central()
        if central is not None:
            try:
                rows = await central.get_messages(session_id, limit=limit, owner_id=owner_id, anon_session_id=anon_session_id)
                messages = [
                    ConversationMessage(
                        id=row.get("id"),
                        conversation_id=session_id,
                        role=row["role"],
                        content=row.get("content") or "",
                        tool_calls_json=row.get("tool_calls_json"),
                        tool_call_id=row.get("tool_call_id"),
                        name=row.get("name"),
                    )
                    for row in rows
                ]
                while messages and messages[0].role == "tool":
                    messages.pop(0)
                return messages
            except CentralStateError as e:
                self._central_or_raise("get_history", e)
        try:
            mem = self._get_memory()
            rows = await mem.get_conversation_history(session_id, limit=limit, owner_id=owner_id, anon_session_id=anon_session_id)
            messages = [
                ConversationMessage(
                    id=row["id"],
                    conversation_id=row["conversation_id"],
                    role=row["role"],
                    content=row["content"],
                    tool_calls_json=row["tool_calls_json"],
                    tool_call_id=row["tool_call_id"],
                    name=row["name"],
                )
                for row in rows
            ]
        except Exception:
            messages = self._local_sessions.get(session_id, [])[-limit:]
        while messages and messages[0].role == "tool":
            messages.pop(0)
        return messages

    async def get_context_window(
        self,
        session_id: str,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> List[LLMMessage]:
        """Get the conversation as LLMMessage objects for the context window.

        Applies the sliding window: keeps the most recent messages within max_context.
        """
        history = await self.get_history(
            session_id, limit=self._max_context, owner_id=owner_id, anon_session_id=anon_session_id,
        )
        llm_messages = []
        for msg in history:
            tool_calls = None
            if msg.tool_calls_json:
                try:
                    parsed = json.loads(msg.tool_calls_json)
                    tool_calls = [LLMToolCall.model_validate(tc) for tc in parsed]
                except (json.JSONDecodeError, Exception):
                    tool_calls = None
            llm_messages.append(
                LLMMessage(
                    role=msg.role,
                    content=msg.content or "",
                    tool_calls=tool_calls,
                    tool_call_id=msg.tool_call_id,
                    name=msg.name,
                )
            )
        return llm_messages

    async def list_sessions(
        self, limit: int = 20, *, owner_id: Optional[str] = None, anon_session_id: Optional[str] = None
    ) -> List[ConversationSession]:
        """List recent conversation sessions."""
        central = self._get_central()
        if central is not None:
            try:
                rows = await central.list_conversations(limit=limit, owner_id=owner_id, anon_session_id=anon_session_id)
                return [
                    ConversationSession(
                        id=row["id"],
                        title=row.get("title"),
                        device_id=row.get("device_id"),
                        message_count=int(row.get("message_count") or 0),
                    )
                    for row in rows
                ]
            except CentralStateError as e:
                self._central_or_raise("list_sessions", e)
        try:
            mem = self._get_memory()
            rows = await mem.list_conversations(limit=limit, owner_id=owner_id, anon_session_id=anon_session_id)
            return [
                ConversationSession(
                    id=row["id"],
                    title=row["title"],
                    task_id=row["task_id"],
                    device_id=row["device_id"],
                    message_count=row["message_count"],
                )
                for row in rows
            ]
        except Exception:
            return []

    async def get_session_info(
        self, session_id: str, *, owner_id: Optional[str] = None, anon_session_id: Optional[str] = None
    ) -> Optional[ConversationSession]:
        """Get info about a specific session."""
        central = self._get_central()
        if central is not None:
            try:
                row = await central.get_conversation(session_id, owner_id=owner_id, anon_session_id=anon_session_id)
                if row is None:
                    return None
                return ConversationSession(
                    id=row["id"],
                    title=row.get("title"),
                    device_id=row.get("device_id"),
                    message_count=int(row.get("message_count") or 0),
                )
            except CentralStateError as e:
                self._central_or_raise("get_session_info", e)
        try:
            mem = self._get_memory()
            async with mem._get_connection() as conn:
                if owner_id is not None:
                    async with conn.execute(
                        "SELECT id, title, task_id, device_id, created_at, updated_at, message_count FROM conversations WHERE id = ? AND owner_id = ?",
                        (session_id, owner_id),
                    ) as cursor:
                        row = await cursor.fetchone()
                elif anon_session_id is not None:
                    async with conn.execute(
                        "SELECT id, title, task_id, device_id, created_at, updated_at, message_count FROM conversations WHERE id = ? AND owner_id IS NULL AND anon_session_id = ?",
                        (session_id, anon_session_id),
                    ) as cursor:
                        row = await cursor.fetchone()
                else:
                    return None
                if row:
                    return ConversationSession(
                        id=row["id"],
                        title=row["title"],
                        task_id=row["task_id"],
                        device_id=row["device_id"],
                        message_count=row["message_count"],
                    )
        except Exception:
            pass
        return None

    # --- Compaction summary methods (Phase 15.2) ---

    async def save_compaction_summary(
        self,
        session_id: str,
        summary_text: str,
        compacted_count: int = 0,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> None:
        """Persist a compaction summary for a session.

        The original messages are never deleted — this is an additional
        representation for context reconstruction after restart.
        """
        try:
            mem = self._get_memory()
            await mem.save_conversation_summary(
                session_id, summary_text, compacted_count=compacted_count,
                owner_id=owner_id, anon_session_id=anon_session_id,
            )
        except Exception as e:
            logger.warning("Failed to save compaction summary: %s", e)

    async def get_compaction_summaries(
        self,
        session_id: str,
        limit: int = 10,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> List[dict]:
        """Get compaction summaries for a session, newest first."""
        try:
            mem = self._get_memory()
            return await mem.get_conversation_summaries(session_id, limit=limit, owner_id=owner_id, anon_session_id=anon_session_id)
        except Exception:
            return []

    async def get_latest_compaction_summary(
        self,
        session_id: str,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> Optional[dict]:
        """Get the most recent compaction summary for a session."""
        summaries = await self.get_compaction_summaries(session_id, limit=1, owner_id=owner_id, anon_session_id=anon_session_id)
        return summaries[0] if summaries else None
