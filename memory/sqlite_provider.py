"""Async SQLite Memory Provider implementation for persistent state and audit trails."""

import json
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional
from datetime import datetime, timezone
import aiosqlite

from core.contracts.enums import SecurityLevel
from core.contracts.memory import AuditEntry, BaseMemoryProvider, MemoryEntry
from core.config import get_settings
from core.logger import get_logger

logger = get_logger("jarvis.memory.sqlite")


class SQLiteMemoryProvider(BaseMemoryProvider):
    """SQLite-backed asynchronous storage engine for memory, key-value state and audit logs."""

    def __init__(self, db_path: Optional[str] = None):
        settings = get_settings()
        self.db_path = db_path or settings.db_path
        self._db: Optional[aiosqlite.Connection] = None

    async def _get_connection(self) -> aiosqlite.Connection:
        if self._db is None:
            # Ensure directory exists
            parent_dir = Path(self.db_path).parent
            parent_dir.mkdir(parents=True, exist_ok=True)
            self._db = await aiosqlite.connect(self.db_path)
        await self._db.execute("PRAGMA foreign_keys = ON")
        self._db.row_factory = aiosqlite.Row
        await self._initialize_schema()
        return self._db

    async def initialize(self) -> None:
        """Initialize connection and schema."""
        await self._get_connection()

    def _validate_owner_id(self, owner_id: Optional[str]) -> None:
        """Validate that owner_id is a non-empty string."""
        if owner_id is None:
            raise ValueError("owner_id must not be None")
        if not isinstance(owner_id, str):
            raise ValueError("owner_id must be a string")
        if not owner_id.strip():
            raise ValueError("owner_id must not be empty or whitespace-only")

    async def _initialize_schema(self) -> None:
        """Create tables with owner_id support if they don't exist."""
        if self._db is None:
            return

        # memory_store with owner_id support
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS memory_store (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id TEXT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                updated_at TEXT NOT NULL
            )
        """)

        # Partial unique indexes for owner-scoped and legacy keys
        await self._db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_owner_key
            ON memory_store(owner_id, key)
            WHERE owner_id IS NOT NULL
        """)
        await self._db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_legacy_key
            ON memory_store(key)
            WHERE owner_id IS NULL
        """)

        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                node_id TEXT NOT NULL,
                tool_name TEXT NOT NULL,
                security_level TEXT NOT NULL,
                parameters TEXT NOT NULL,
                success INTEGER NOT NULL,
                error TEXT,
                duration_ms REAL NOT NULL DEFAULT 0.0
            )
        """)

        # Conversations table with owner_id and anon_session_id
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                owner_id TEXT NULL,
                anon_session_id TEXT NULL,
                title TEXT,
                task_id TEXT,
                device_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                message_count INTEGER NOT NULL DEFAULT 0
            )
        """)
        
        # Create index for anon_session_id
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_anon_session_id
            ON conversations(anon_session_id)
        """)
        
        # Create index for owner_id
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_owner
            ON conversations(owner_id)
        """)
        
        # Create index for device_id
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_conversations_device
            ON conversations(device_id)
        """)

        # Conversation messages table (no owner_id, inherits via conversation)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS conversation_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                tool_calls_json TEXT,
                tool_call_id TEXT,
                name TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (conversation_id) REFERENCES conversations(id)
            )
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_conv_messages_conv_id
            ON conversation_messages(conversation_id)
        """)

        # Tasks table with owner_id
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS tasks (
                task_id TEXT PRIMARY KEY,
                owner_id TEXT NULL,
                objective TEXT NOT NULL,
                context TEXT NOT NULL DEFAULT '{}',
                priority TEXT NOT NULL DEFAULT 'normal',
                status TEXT NOT NULL DEFAULT 'PENDING',
                plan_id TEXT,
                conversation_id TEXT,
                device_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                started_at TEXT,
                completed_at TEXT,
                current_step TEXT,
                progress_pct REAL NOT NULL DEFAULT 0.0,
                total_steps INTEGER NOT NULL DEFAULT 0,
                completed_steps INTEGER NOT NULL DEFAULT 0,
                result TEXT,
                errors TEXT NOT NULL DEFAULT '[]',
                retry_count INTEGER NOT NULL DEFAULT 0,
                max_retries INTEGER NOT NULL DEFAULT 2,
                waiting_reason TEXT
            )
        """)

        # Task checkpoints table (no owner_id, inherits via task)
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS task_checkpoints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                step_description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                result_json TEXT,
                error TEXT,
                timestamp TEXT NOT NULL,
                FOREIGN KEY (task_id) REFERENCES tasks(task_id)
            )
        """)

        # Devices table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS devices (
                device_id TEXT PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                device_type TEXT NOT NULL DEFAULT 'UNKNOWN',
                status TEXT NOT NULL DEFAULT 'OFFLINE',
                capabilities TEXT NOT NULL DEFAULT '[]',
                version TEXT NOT NULL DEFAULT '0.1.0',
                ip_address TEXT,
                port INTEGER,
                last_seen TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}'
            )
        """)

        # Events table
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'system',
                data TEXT NOT NULL DEFAULT '{}',
                timestamp TEXT NOT NULL
            )
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_events_type
            ON events(event_type)
        """)

        # Central confirmation state (single-use, session-bound approvals).
        # Epoch timestamps keep expiry checks atomic inside SQL.
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS confirmations (
                confirmation_id TEXT PRIMARY KEY,
                tool_name TEXT NOT NULL,
                arguments_json TEXT NOT NULL DEFAULT '{}',
                security_level TEXT NOT NULL DEFAULT 'YELLOW',
                reason TEXT NOT NULL DEFAULT '',
                session_id TEXT NOT NULL DEFAULT '',
                call_id TEXT NOT NULL DEFAULT '',
                remaining_calls_json TEXT NOT NULL DEFAULT '[]',
                created_at REAL NOT NULL,
                timeout_seconds REAL NOT NULL DEFAULT 300.0,
                approved INTEGER,
                resolved_at REAL,
                consumed INTEGER NOT NULL DEFAULT 0,
                action_fingerprint TEXT NOT NULL DEFAULT ''
            )
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_confirmations_session
            ON confirmations(session_id)
        """)

        # Conversation compaction summaries (Phase 15.2).
        # Stores deterministic summaries of compacted message ranges.
        # The original messages are NEVER deleted — this is a representation.
        await self._db.execute("""
            CREATE TABLE IF NOT EXISTS conversation_summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                summary_text TEXT NOT NULL,
                compacted_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                FOREIGN KEY (conversation_id) REFERENCES conversations(id)
            )
        """)
        await self._db.execute("""
            CREATE INDEX IF NOT EXISTS idx_conv_summaries_conv_id
            ON conversation_summaries(conversation_id)
        """)

        await self._db.commit()

    # --- BaseMemoryProvider interface (owner-scoped) ---

    async def set(
        self, key: str, value: Any, *, owner_id: str, category: str = "general"
    ) -> None:
        """Store or update a key-value record for the given owner."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()
        serialized_val = json.dumps(value)

        await db.execute(
            """
            INSERT INTO memory_store (owner_id, key, value, category, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(owner_id, key) WHERE owner_id IS NOT NULL
            DO UPDATE SET
                value = excluded.value,
                category = excluded.category,
                updated_at = excluded.updated_at
            """,
            (owner_id, key, serialized_val, category, now_str),
        )
        await db.commit()

    async def get(self, key: str, *, owner_id: str) -> Optional[MemoryEntry]:
        """Retrieve a memory entry by key for the given owner."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        async with db.execute(
            "SELECT key, value, category, updated_at FROM memory_store WHERE owner_id = ? AND key = ?",
            (owner_id, key),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return None
            return MemoryEntry(
                key=row["key"],
                value=json.loads(row["value"]),
                category=row["category"],
                updated_at=datetime.fromisoformat(row["updated_at"]),
            )

    async def delete(self, key: str, *, owner_id: str) -> bool:
        """Delete a record by key for the given owner."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        cursor = await db.execute(
            "DELETE FROM memory_store WHERE owner_id = ? AND key = ?", (owner_id, key)
        )
        await db.commit()
        return cursor.rowcount > 0

    async def list_by_category(
        self, category: str, *, owner_id: str
    ) -> List[MemoryEntry]:
        """List all entries matching a category for the given owner."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        async with db.execute(
            "SELECT key, value, category, updated_at FROM memory_store WHERE owner_id = ? AND category = ?",
            (owner_id, category),
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                MemoryEntry(
                    key=row["key"],
                    value=json.loads(row["value"]),
                    category=row["category"],
                    updated_at=datetime.fromisoformat(row["updated_at"]),
                )
                for row in rows
            ]

    async def search_memory(
        self, query: str, *, owner_id: str, limit: int = 10
    ) -> List[MemoryEntry]:
        """Search memory entries by query string for the given owner."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        like_query = f"%{query}%"
        async with db.execute(
            "SELECT key, value, category, updated_at FROM memory_store WHERE owner_id = ? AND (key LIKE ? OR value LIKE ?) ORDER BY updated_at DESC LIMIT ?",
            (owner_id, like_query, like_query, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return [
                MemoryEntry(
                    key=row["key"],
                    value=json.loads(row["value"]),
                    category=row["category"],
                    updated_at=datetime.fromisoformat(row["updated_at"]),
                )
                for row in rows
            ]

    # --- Conversation methods (owner-scoped) ---

    async def create_conversation(
        self,
        conversation_id: str,
        title: Optional[str] = None,
        device_id: Optional[str] = None,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> None:
        """Create a new conversation. owner_id is optional for anonymous sessions.
        
        For anonymous sessions (owner_id=None), anon_session_id must be provided
        to ensure isolation between different anonymous sessions.
        """
        if owner_id is None and anon_session_id is None:
            anon_session_id = conversation_id
        
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()
        await db.execute(
            """
            INSERT INTO conversations (id, owner_id, anon_session_id, title, device_id, created_at, updated_at, message_count)
            VALUES (?, ?, ?, ?, ?, ?, ?, 0)
            """,
            (conversation_id, owner_id, anon_session_id, title, device_id, now_str, now_str),
        )
        await db.commit()

    async def append_conversation_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        tool_calls_json: Optional[str] = None,
        tool_call_id: Optional[str] = None,
        name: Optional[str] = None,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> None:
        """Append a message to a conversation. Verifies ownership if owner_id provided."""
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()

        # Verify conversation belongs to owner if owner_id provided
        if owner_id is not None:
            self._validate_owner_id(owner_id)
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND owner_id = ?",
                (conversation_id, owner_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    raise ValueError(f"Conversation {conversation_id} not found or access denied")
        else:
            # For anonymous sessions, verify ownership via anon_session_id
            if anon_session_id is None:
                anon_session_id = conversation_id
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND anon_session_id = ?",
                (conversation_id, anon_session_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    raise ValueError(f"Conversation {conversation_id} not found or access denied")

        await db.execute(
            """
            INSERT INTO conversation_messages (conversation_id, role, content, tool_calls_json, tool_call_id, name, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (conversation_id, role, content, tool_calls_json, tool_call_id, name, now_str),
        )
        await db.execute(
            "UPDATE conversations SET updated_at = ?, message_count = message_count + 1 WHERE id = ?",
            (now_str, conversation_id),
        )
        await db.commit()

    async def get_conversation_history(
        self, conversation_id: str, limit: int = 50, *, owner_id: Optional[str] = None, anon_session_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Retrieve conversation history. Filters by owner if owner_id provided."""
        db = await self._get_connection()
        # Verify ownership first if owner_id provided
        if owner_id is not None:
            self._validate_owner_id(owner_id)
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND owner_id = ?",
                (conversation_id, owner_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return []
        else:
            # For anonymous, verify ownership via anon_session_id
            if anon_session_id is None:
                anon_session_id = conversation_id
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND anon_session_id = ?",
                (conversation_id, anon_session_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return []

        async with db.execute(
            """
            SELECT id, conversation_id, role, content, tool_calls_json, tool_call_id, name, created_at
            FROM conversation_messages
            WHERE conversation_id = ?
            ORDER BY id DESC LIMIT ?
            """,
            (conversation_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            # Return in chronological order (oldest first)
            return [dict(row) for row in reversed(rows)]

    async def list_conversations(self, limit: int = 20, *, owner_id: Optional[str] = None, anon_session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        """List conversations. Filters by owner if owner_id provided."""
        db = await self._get_connection()
        if owner_id is not None:
            self._validate_owner_id(owner_id)
            async with db.execute(
                """
                SELECT id, owner_id, title, task_id, device_id, created_at, updated_at, message_count
                FROM conversations
                WHERE owner_id = ?
                ORDER BY updated_at DESC LIMIT ?
                """,
                (owner_id, limit),
            ) as cursor:
                rows = await cursor.fetchall()
        elif anon_session_id is not None:
            # For anonymous with specific session token
            async with db.execute(
                """
                SELECT id, owner_id, title, task_id, device_id, created_at, updated_at, message_count
                FROM conversations
                WHERE owner_id IS NULL AND anon_session_id = ?
                ORDER BY updated_at DESC LIMIT ?
                """,
                (anon_session_id, limit),
            ) as cursor:
                rows = await cursor.fetchall()
        else:
            # Fail-closed: never return conversations across all owners
            raise ValueError("Either owner_id or anon_session_id is required to list conversations")
        return [dict(row) for row in rows]

    # --- Task methods (owner-scoped) ---

    async def create_task(
        self,
        task_id: str,
        objective: str,
        context: str = "{}",
        priority: str = "normal",
        conversation_id: Optional[str] = None,
        device_id: Optional[str] = None,
        *,
        owner_id: str,
    ) -> None:
        """Create a new task for the given owner."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()
        await db.execute(
            """
            INSERT INTO tasks (task_id, owner_id, objective, context, priority, status, conversation_id, device_id, created_at, updated_at, errors)
            VALUES (?, ?, ?, ?, ?, 'PENDING', ?, ?, ?, ?, '[]')
            """,
            (task_id, owner_id, objective, context, priority, conversation_id, device_id, now_str, now_str),
        )
        await db.commit()

    async def update_task(self, task_id: str, *, owner_id: str, **fields) -> None:
        """Update task fields for the given owner."""
        self._validate_owner_id(owner_id)
        if not fields:
            return
        db = await self._get_connection()
        # Build dynamic update query
        set_clauses = []
        params = []
        for key, value in fields.items():
            set_clauses.append(f"{key} = ?")
            params.append(value)
        # Add updated_at to SET clause
        updated_at = datetime.now(timezone.utc).isoformat()
        set_clauses.append("updated_at = ?")
        params.append(updated_at)
        # Add WHERE clause parameters (task_id, owner_id)
        params.append(task_id)
        params.append(owner_id)

        query = f"UPDATE tasks SET {', '.join(set_clauses)} WHERE task_id = ? AND owner_id = ?"
        cursor = await db.execute(query, tuple(params))
        await db.commit()
        if cursor.rowcount == 0:
            raise ValueError(f"Task {task_id} not found or access denied")

    async def get_task(self, task_id: str, *, owner_id: str) -> Optional[Dict[str, Any]]:
        """Get a task by ID for the given owner."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        async with db.execute(
            "SELECT * FROM tasks WHERE task_id = ? AND owner_id = ?", (task_id, owner_id)
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_tasks(
        self, status: Optional[str] = None, limit: int = 50, *, owner_id: str
    ) -> List[Dict[str, Any]]:
        """List tasks for the given owner, optionally filtered by status."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        if status:
            async with db.execute(
                "SELECT * FROM tasks WHERE owner_id = ? AND status = ? ORDER BY updated_at DESC LIMIT ?",
                (owner_id, status, limit),
            ) as cursor:
                rows = await cursor.fetchall()
        else:
            async with db.execute(
                "SELECT * FROM tasks WHERE owner_id = ? ORDER BY updated_at DESC LIMIT ?",
                (owner_id, limit),
            ) as cursor:
                rows = await cursor.fetchall()
        return [dict(row) for row in rows]

    async def add_task_checkpoint(
        self,
        task_id: str,
        step_id: str,
        step_description: str,
        status: str,
        result_json: Optional[str] = None,
        error: Optional[str] = None,
        *,
        owner_id: str,
    ) -> None:
        """Add a checkpoint for a task step, verifying task ownership."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()

        # Verify task belongs to owner
        async with db.execute(
            "SELECT task_id FROM tasks WHERE task_id = ? AND owner_id = ?",
            (task_id, owner_id),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                raise ValueError(f"Task {task_id} not found or access denied")

        await db.execute(
            """
            INSERT INTO task_checkpoints (task_id, step_id, step_description, status, result_json, error, timestamp)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (task_id, step_id, step_description, status, result_json, error, now_str),
        )
        await db.commit()

    async def get_task_checkpoints(self, task_id: str, *, owner_id: str) -> List[Dict[str, Any]]:
        """Get all checkpoints for a task, verifying task ownership."""
        self._validate_owner_id(owner_id)
        db = await self._get_connection()
        # Verify task belongs to owner
        async with db.execute(
            "SELECT task_id FROM tasks WHERE task_id = ? AND owner_id = ?",
            (task_id, owner_id),
        ) as cursor:
            row = await cursor.fetchone()
            if not row:
                return []

        async with db.execute(
            """
            SELECT id, task_id, step_id, step_description, status, result_json, error, timestamp
            FROM task_checkpoints
            WHERE task_id = ?
            ORDER BY id
            """,
            (task_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # --- Device methods (unchanged, no owner scope) ---

    async def register_device(
        self,
        device_id: str,
        name: str = "",
        device_type: str = "UNKNOWN",
        status: str = "ONLINE",
        capabilities: Optional[List[str]] = None,
        version: str = "0.1.0",
        ip_address: Optional[str] = None,
        port: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        """Register or update a device."""
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()
        import json as _json
        await db.execute(
            """
            INSERT INTO devices (device_id, name, device_type, status, capabilities, version, ip_address, port, last_seen, metadata)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(device_id) DO UPDATE SET
                name = excluded.name,
                device_type = excluded.device_type,
                status = excluded.status,
                capabilities = excluded.capabilities,
                version = excluded.version,
                ip_address = excluded.ip_address,
                port = excluded.port,
                last_seen = excluded.last_seen,
                metadata = excluded.metadata
            """,
            (
                device_id,
                name,
                device_type,
                status,
                _json.dumps(capabilities or []),
                version,
                ip_address,
                port,
                now_str,
                _json.dumps(metadata or {}),
            ),
        )
        await db.commit()

    async def update_device_heartbeat(
        self, device_id: str, status: str = "ONLINE", metadata: Optional[Dict[str, Any]] = None
    ) -> None:
        """Update device last_seen and optionally status/metadata."""
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()
        import json as _json
        await db.execute(
            """
            UPDATE devices SET last_seen = ?, status = ?, metadata = ?
            WHERE device_id = ?
            """,
            (now_str, status, _json.dumps(metadata or {}), device_id),
        )
        await db.commit()

    async def get_device(self, device_id: str) -> Optional[Dict[str, Any]]:
        """Get device by ID."""
        db = await self._get_connection()
        async with db.execute("SELECT * FROM devices WHERE device_id = ?", (device_id,)) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def list_devices(self) -> List[Dict[str, Any]]:
        """List all devices."""
        db = await self._get_connection()
        async with db.execute("SELECT * FROM devices ORDER BY last_seen DESC") as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # --- Event methods (unchanged) ---

    async def log_event(self, event_type: str, source: str = "system", data: Optional[Dict[str, Any]] = None) -> None:
        """Log a system event."""
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()
        await db.execute(
            "INSERT INTO events (event_type, source, data, timestamp) VALUES (?, ?, ?, ?)",
            (event_type, source, json.dumps(data or {}), now_str),
        )
        await db.commit()

    async def get_recent_events(self, limit: int = 100) -> List[Dict[str, Any]]:
        """Get recent events."""
        db = await self._get_connection()
        async with db.execute(
            "SELECT * FROM events ORDER BY timestamp DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    # --- Confirmation methods (authoritative central state) ---

    async def create_confirmation(
        self,
        confirmation_id: str,
        tool_name: str,
        arguments_json: str = "{}",
        security_level: str = "YELLOW",
        reason: str = "",
        session_id: str = "",
        call_id: str = "",
        remaining_calls_json: str = "[]",
        timeout_seconds: float = 300.0,
        created_at: Optional[float] = None,
        action_fingerprint: str = "",
    ) -> None:
        """Create a pending confirmation (raises on duplicate id)."""
        db = await self._get_connection()
        import time as _time
        await db.execute(
            """INSERT INTO confirmations
               (confirmation_id, tool_name, arguments_json, security_level, reason,
                session_id, call_id, remaining_calls_json, created_at, timeout_seconds, action_fingerprint)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                confirmation_id, tool_name, arguments_json, security_level, reason,
                session_id, call_id, remaining_calls_json,
                created_at if created_at is not None else _time.time(),
                timeout_seconds,
                action_fingerprint,
            ),
        )
        await db.commit()

    async def get_confirmation(self, confirmation_id: str) -> Optional[Dict[str, Any]]:
        """Fetch a confirmation row by id."""
        db = await self._get_connection()
        async with db.execute(
            "SELECT * FROM confirmations WHERE confirmation_id = ?", (confirmation_id,),
        ) as cursor:
            row = await cursor.fetchone()
            return dict(row) if row else None

    async def resolve_confirmation(
        self, confirmation_id: str, approved: bool, session_id: str = "", now: Optional[float] = None,
    ) -> bool:
        """Approve/deny a confirmation only if unresolved, unconsumed and unexpired."""
        import time as _time
        if now is None:
            now = _time.time()
        db = await self._get_connection()
        cursor = await db.execute(
            """UPDATE confirmations SET approved = ?, resolved_at = ?
               WHERE confirmation_id = ? AND resolved_at IS NULL AND consumed = 0
               AND (created_at + timeout_seconds > ?)""",
            (1 if approved else 0, now, confirmation_id, now),
        )
        await db.commit()
        return cursor.rowcount > 0

    async def consume_confirmation(
        self, confirmation_id: str, session_id: str = "", now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Atomically claim a resolved confirmation (single-use).

        Succeeds only when the record is resolved, unexpired, unconsumed and
        session-bound correctly. Concurrent consumes: exactly one wins.
        """
        import time as _time
        if now is None:
            now = _time.time()
        db = await self._get_connection()
        row = await self.get_confirmation(confirmation_id)
        if row is None:
            return None
        if row.get("resolved_at") is None or row.get("consumed"):
            return None
        if row["created_at"] + row["timeout_seconds"] <= now:
            return None
        stored_session = row.get("session_id") or ""
        if session_id and stored_session and session_id != stored_session:
            return None
        cursor = await db.execute(
            "UPDATE confirmations SET consumed = 1 WHERE confirmation_id = ? AND consumed = 0",
            (confirmation_id,),
        )
        await db.commit()
        if cursor.rowcount == 0:
            return None  # lost a concurrent race
        return await self.get_confirmation(confirmation_id)

    async def list_pending_confirmations(self, session_id: str = "", now: Optional[float] = None) -> List[Dict[str, Any]]:
        """List unresolved, unexpired, unconsumed confirmations."""
        import time as _time
        if now is None:
            now = _time.time()
        db = await self._get_connection()
        if session_id:
            async with db.execute(
                """SELECT * FROM confirmations
                   WHERE session_id = ? AND consumed = 0 AND resolved_at IS NULL
                   AND (created_at + timeout_seconds > ?)
                   ORDER BY created_at ASC""",
                (session_id, now),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]
        else:
            async with db.execute(
                """SELECT * FROM confirmations
                   WHERE consumed = 0 AND resolved_at IS NULL
                   AND (created_at + timeout_seconds > ?)
                   ORDER BY created_at ASC""",
                (now,),
            ) as cursor:
                return [dict(row) for row in await cursor.fetchall()]

    async def cleanup_confirmations(self, now: Optional[float] = None, max_age_seconds: Optional[float] = None) -> int:
        """Delete consumed or expired confirmations. Returns rows removed."""
        import time as _time
        if now is None:
            now = _time.time()
        db = await self._get_connection()
        cursor = await db.execute(
            "DELETE FROM confirmations WHERE consumed = 1 OR (created_at + timeout_seconds <= ?)",
            (now,),
        )
        await db.commit()
        return cursor.rowcount
        await db.commit()
        return cursor.rowcount

    # --- Conversation summary methods (owner-scoped for private, optional for anonymous) ---

    async def save_conversation_summary(
        self,
        conversation_id: str,
        summary_text: str,
        compacted_count: int = 0,
        *,
        owner_id: Optional[str] = None,
        anon_session_id: Optional[str] = None,
    ) -> None:
        """Save a compaction summary for a conversation. Verifies ownership if owner_id provided."""
        if owner_id is None and anon_session_id is None:
            anon_session_id = conversation_id
            
        db = await self._get_connection()
        now_str = datetime.now(timezone.utc).isoformat()

        # Verify conversation belongs to owner if owner_id provided
        if owner_id is not None:
            self._validate_owner_id(owner_id)
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND owner_id = ?",
                (conversation_id, owner_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    raise ValueError(f"Conversation {conversation_id} not found or access denied")
        else:
            # For anonymous sessions, verify ownership via anon_session_id
            if anon_session_id is None:
                anon_session_id = conversation_id
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND owner_id IS NULL AND anon_session_id = ?",
                (conversation_id, anon_session_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    raise ValueError(f"Conversation {conversation_id} not found or access denied")

        cursor = await db.execute(
            """
            INSERT INTO conversation_summaries (conversation_id, summary_text, compacted_count, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (conversation_id, summary_text, compacted_count, now_str),
        )
        await db.commit()
        return cursor.lastrowid

    async def get_conversation_summaries(
        self, conversation_id: str, limit: int = 10, *, owner_id: Optional[str] = None, anon_session_id: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """Get compaction summaries for a conversation. Verifies ownership if owner_id provided."""
        db = await self._get_connection()
        
        # Verify ownership first
        if owner_id is not None:
            self._validate_owner_id(owner_id)
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND owner_id = ?",
                (conversation_id, owner_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return []
        else:
            # For anonymous sessions, verify conversation exists and is anonymous
            if anon_session_id is None:
                anon_session_id = conversation_id
            async with db.execute(
                "SELECT id FROM conversations WHERE id = ? AND owner_id IS NULL AND anon_session_id = ?",
                (conversation_id, anon_session_id),
            ) as cursor:
                row = await cursor.fetchone()
                if not row:
                    return []

        async with db.execute(
            """
            SELECT id, conversation_id, summary_text, compacted_count, created_at
            FROM conversation_summaries
            WHERE conversation_id = ?
            ORDER BY created_at DESC LIMIT ?
            """,
            (conversation_id, limit),
        ) as cursor:
            rows = await cursor.fetchall()
            return [dict(row) for row in rows]

    async def get_latest_conversation_summary(
        self, conversation_id: str, *, owner_id: Optional[str] = None, anon_session_id: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """Get the most recent compaction summary for a conversation."""
        summaries = await self.get_conversation_summaries(conversation_id, limit=1, owner_id=owner_id, anon_session_id=anon_session_id)
        return summaries[0] if summaries else None

    # --- Audit methods (unchanged) ---

    async def log_audit(self, entry: AuditEntry) -> None:
        """Log an audit entry."""
        db = await self._get_connection()
        await db.execute(
            """
            INSERT INTO audit_logs (timestamp, node_id, tool_name, security_level, parameters, success, error, duration_ms)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry.timestamp.isoformat() if hasattr(entry.timestamp, 'isoformat') else str(entry.timestamp),
                entry.node_id,
                entry.tool_name,
                entry.security_level.value if hasattr(entry.security_level, 'value') else str(entry.security_level),
                json.dumps(entry.parameters),
                1 if entry.success else 0,
                entry.error,
                entry.duration_ms,
            ),
        )
        await db.commit()

    async def get_recent_audits(self, limit: int = 100) -> List[AuditEntry]:
        """Get recent audit entries, most recent first."""
        db = await self._get_connection()
        async with db.execute(
            "SELECT * FROM audit_logs ORDER BY timestamp DESC, id DESC LIMIT ?", (limit,)
        ) as cursor:
            rows = await cursor.fetchall()
            result = []
            for row in rows:
                result.append(AuditEntry(
                    timestamp=datetime.fromisoformat(row["timestamp"]),
                    node_id=row["node_id"],
                    tool_name=row["tool_name"],
                    security_level=SecurityLevel(row["security_level"]),
                    parameters=json.loads(row["parameters"]),
                    success=bool(row["success"]),
                    error=row["error"],
                    duration_ms=row["duration_ms"],
                ))
            return result

    async def close(self) -> None:
        """Close the database connection."""
        if self._db is not None:
            await self._db.close()
            self._db = None

    @classmethod
    async def close_all(cls) -> None:
        """Close all connections (for test cleanup)."""
        pass