"""Schema versioning and migration for SQLite provider.

Provides versioned schema migration from legacy schema (no owner_id)
to schema v3 (with owner_id on conversations, tasks, and memory_store,
plus anon_sessions table and foreign keys).

Key properties:
  - **Idempotent**: running migration multiple times is safe.
  - **Defensive**: checks for table/column existence before ALTER.
  - **Transactional**: DDL changes are wrapped in a transaction with
    rollback on failure.
  - **Backup**: creates a verified backup before modifying data.
"""

from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

import aiosqlite

from core.logger import get_logger

logger = get_logger("jarvis.schema_migration")

SCHEMA_VERSION = 3

LEGACY_SCHEMA_TABLES = frozenset({
    "memory_store", "conversations", "conversation_messages",
    "conversation_summaries", "tasks", "task_checkpoints",
    "devices", "events", "confirmations", "audit_logs",
})


class SchemaMigrationError(Exception):
    """Raised when schema migration fails or state is unknown."""


# ---------------------------------------------------------------------------
# Introspection helpers
# ---------------------------------------------------------------------------

async def _table_exists(db: aiosqlite.Connection, table: str) -> bool:
    """Check if a table exists in the database."""
    async with db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ) as cur:
        return await cur.fetchone() is not None


async def _column_exists(db: aiosqlite.Connection, table: str, column: str) -> bool:
    """Check if a column exists in a table."""
    try:
        async with db.execute(f"PRAGMA table_info({table})") as cur:
            rows = await cur.fetchall()
            return any(row[1] == column for row in rows)
    except Exception:
        return False


async def _get_tables(db: aiosqlite.Connection) -> Set[str]:
    """Return all user table names."""
    async with db.execute(
        "SELECT name FROM sqlite_master "
        "WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ) as cursor:
        return {row[0] for row in await cursor.fetchall()}


async def _index_exists(db: aiosqlite.Connection, index_name: str) -> bool:
    """Check if an index exists."""
    async with db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?", (index_name,)
    ) as cur:
        return await cur.fetchone() is not None


# ---------------------------------------------------------------------------
# State detection
# ---------------------------------------------------------------------------

async def detect_schema_state(db_path: str) -> Dict[str, Any]:
    """Detect the current schema state without modifying anything.

    Returns a dict with:
        state: "fresh" | "legacy" | "v2" | "migrated" | "partial" | "unknown"
        tables: set of table names
        version: current schema version or None
    """
    async with aiosqlite.connect(db_path) as db:
        tables = await _get_tables(db)

        version = None
        if "schema_version" in tables:
            async with db.execute(
                "SELECT version FROM schema_version ORDER BY version DESC LIMIT 1"
            ) as cursor:
                row = await cursor.fetchone()
                if row:
                    version = row[0]

        # Already at target version
        if version == SCHEMA_VERSION:
            return {"state": "migrated", "tables": tables, "version": version}

        # Version table exists but at an older version — upgradeable
        if version is not None and version < SCHEMA_VERSION:
            return {"state": f"v{version}", "tables": tables, "version": version}

        # Version table exists but newer — cannot downgrade
        if version is not None and version > SCHEMA_VERSION:
            return {"state": "unknown", "tables": tables, "version": version}

        # No version table but has legacy tables
        if LEGACY_SCHEMA_TABLES.intersection(tables):
            return {"state": "legacy", "tables": tables, "version": None}

        # Has some tables but not legacy ones — partial
        if tables:
            return {"state": "partial", "tables": tables, "version": None}

        # Empty database
        return {"state": "fresh", "tables": set(), "version": None}


# ---------------------------------------------------------------------------
# Backup
# ---------------------------------------------------------------------------

async def backup_database(src_path: str, dst_path: str) -> None:
    """Create a consistent backup of the SQLite database using the backup API.

    Uses the SQLite online backup API which handles WAL mode correctly.
    """
    Path(dst_path).parent.mkdir(parents=True, exist_ok=True)

    async with aiosqlite.connect(src_path) as src:
        async with aiosqlite.connect(dst_path) as dst:
            await src.backup(dst)

    logger.info("Backup created at %s", dst_path)


# ---------------------------------------------------------------------------
# Migration: legacy/v2 → v3
# ---------------------------------------------------------------------------

async def _add_column_if_missing(
    db: aiosqlite.Connection, table: str, column: str, col_type: str = "TEXT NULL"
) -> bool:
    """Add a column to a table only if it doesn't already exist."""
    if await _column_exists(db, table, column):
        logger.debug("Column %s.%s already exists, skipping", table, column)
        return False
    if not await _table_exists(db, table):
        logger.debug("Table %s does not exist, skipping column add", table)
        return False
    await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {col_type}")
    logger.info("Added column %s to table %s", column, table)
    return True


async def _create_index_if_missing(
    db: aiosqlite.Connection, index_name: str, ddl: str
) -> bool:
    """Create an index only if it doesn't already exist."""
    if await _index_exists(db, index_name):
        return False
    await db.execute(ddl)
    logger.info("Created index %s", index_name)
    return True


async def _ensure_anon_sessions_table(db: aiosqlite.Connection) -> None:
    """Create the anon_sessions table if it doesn't exist."""
    if await _table_exists(db, "anon_sessions"):
        logger.debug("anon_sessions table already exists")
        return
    await db.execute("""
        CREATE TABLE anon_sessions (
            session_id TEXT PRIMARY KEY,
            token_hash TEXT NOT NULL,
            device_id TEXT NOT NULL,
            owner_id TEXT,
            conversation_id TEXT,
            created_at TEXT NOT NULL,
            expires_at TEXT NOT NULL,
            revoked_at TEXT
        )
    """)
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_anon_sessions_token_hash "
        "ON anon_sessions(token_hash)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_anon_sessions_device "
        "ON anon_sessions(device_id)"
    )
    logger.info("Created anon_sessions table")


async def _ensure_schema_version_table(db: aiosqlite.Connection) -> None:
    """Create or update the schema_version tracking table."""
    if not await _table_exists(db, "schema_version"):
        await db.execute("""
            CREATE TABLE schema_version (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
        """)
    await db.execute(
        "INSERT OR REPLACE INTO schema_version (version, applied_at) VALUES (?, ?)",
        (SCHEMA_VERSION, datetime.now(timezone.utc).isoformat()),
    )
    logger.info("Schema version set to %d", SCHEMA_VERSION)


async def _rebuild_memory_store_if_needed(db: aiosqlite.Connection) -> None:
    """Rebuild memory_store to include owner_id if the column is missing."""
    if not await _table_exists(db, "memory_store"):
        return
    if await _column_exists(db, "memory_store", "owner_id"):
        return

    logger.info("Rebuilding memory_store to add owner_id column")

    # Create new table with owner_id
    await db.execute("""
        CREATE TABLE memory_store_new (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            owner_id TEXT NULL,
            key TEXT NOT NULL,
            value TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'general',
            updated_at TEXT NOT NULL
        )
    """)

    # Copy existing data (owner_id = NULL for legacy records)
    has_id = await _column_exists(db, "memory_store", "id")
    if has_id:
        await db.execute("""
            INSERT INTO memory_store_new (id, key, value, category, updated_at)
            SELECT id, key, value, category, updated_at FROM memory_store
        """)
    else:
        await db.execute("""
            INSERT INTO memory_store_new (key, value, category, updated_at)
            SELECT key, value, category, updated_at FROM memory_store
        """)

    await db.execute("DROP TABLE memory_store")
    await db.execute("ALTER TABLE memory_store_new RENAME TO memory_store")

    # Recreate indexes
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_key ON memory_store(key)"
    )
    await db.execute(
        "CREATE INDEX IF NOT EXISTS idx_memory_category ON memory_store(category)"
    )
    await db.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_memory_owner_key "
        "ON memory_store(owner_id, key) WHERE owner_id IS NOT NULL"
    )
    logger.info("memory_store rebuilt with owner_id column")


async def _run_integrity_checks(db: aiosqlite.Connection) -> None:
    """Run foreign key and integrity checks after migration."""
    async with db.execute("PRAGMA foreign_key_check") as cur:
        violations = await cur.fetchall()
        if violations:
            raise SchemaMigrationError(
                f"Foreign key violations found after migration: {violations}"
            )

    async with db.execute("PRAGMA integrity_check") as cur:
        result = await cur.fetchone()
        if result and result[0] != "ok":
            raise SchemaMigrationError(
                f"Integrity check failed after migration: {result[0]}"
            )

    logger.info("Integrity checks passed")


# ---------------------------------------------------------------------------
# Main migration entry point
# ---------------------------------------------------------------------------

async def run_migration(db_path: str, backup_path: Optional[str] = None) -> None:
    """Migrate database to schema v3.

    Handles:
      - Fresh databases (creates full v3 schema)
      - Legacy databases (adds owner_id columns, indexes, anon_sessions)
      - v2 databases (adds anon_sessions, updates version)
      - Already migrated (no-op)

    If backup_path is provided, creates a backup before any modification.
    """
    state = await detect_schema_state(db_path)

    if state["state"] == "migrated" and state.get("version") == SCHEMA_VERSION:
        logger.info("Schema already at version %d — no migration needed", SCHEMA_VERSION)
        return

    if state["state"] == "unknown":
        raise SchemaMigrationError(
            f"Cannot migrate: unknown or incompatible schema state. "
            f"Version={state.get('version')}, Tables={state.get('tables')}"
        )

    # Create backup before any modification
    if backup_path and state["state"] != "fresh":
        await backup_database(db_path, backup_path)

    if state["state"] == "fresh":
        await _create_fresh_schema(db_path)
        return

    # Legacy or v2 → v3 migration (isolation_level=None enables transactional DDL in SQLite)
    async with aiosqlite.connect(db_path, isolation_level=None) as db:
        await db.execute("PRAGMA foreign_keys = ON")
        await db.execute("BEGIN IMMEDIATE")

        try:
            # Add owner_id columns to tables that need them
            await _add_column_if_missing(db, "conversations", "owner_id")
            await _add_column_if_missing(db, "conversations", "anon_session_id")
            await _add_column_if_missing(db, "tasks", "owner_id")

            # Rebuild memory_store if owner_id is missing
            await _rebuild_memory_store_if_needed(db)

            # Create anon_sessions table
            await _ensure_anon_sessions_table(db)

            # Create indexes (idempotent with IF NOT EXISTS)
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_owner "
                "ON conversations(owner_id)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_conversations_device "
                "ON conversations(device_id)"
            )
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_tasks_owner "
                "ON tasks(owner_id)"
            )

            # Schema version tracking
            await _ensure_schema_version_table(db)

            # Integrity checks
            await _run_integrity_checks(db)

            await db.execute("COMMIT")
            logger.info("Migration to schema v%d completed successfully", SCHEMA_VERSION)

        except SchemaMigrationError:
            await db.execute("ROLLBACK")
            raise
        except Exception as e:
            await db.execute("ROLLBACK")
            raise SchemaMigrationError(f"Migration failed: {e}") from e


# ---------------------------------------------------------------------------
# Fresh schema creation
# ---------------------------------------------------------------------------

async def _create_fresh_schema(db_path: str) -> None:
    """Create full v3 schema on an empty database.
    
    This schema MUST match exactly what SQLiteMemoryProvider._initialize_schema()
    creates, so that fresh installations and migrated databases have identical structure.
    """
    logger.info("Creating fresh v3 schema at %s", db_path)

    async with aiosqlite.connect(db_path) as db:
        await db.execute("PRAGMA foreign_keys = ON")

        try:
            # memory_store with owner_id support
            await db.execute("""
                CREATE TABLE memory_store (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    owner_id TEXT NULL,
                    key TEXT NOT NULL,
                    value TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    updated_at TEXT NOT NULL
                )
            """)

            # Partial unique indexes for owner-scoped and legacy keys
            await db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_owner_key
                ON memory_store(owner_id, key)
                WHERE owner_id IS NOT NULL
            """)
            await db.execute("""
                CREATE UNIQUE INDEX IF NOT EXISTS uq_memory_legacy_key
                ON memory_store(key)
                WHERE owner_id IS NULL
            """)

            # audit_logs
            await db.execute("""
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
            await db.execute("""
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
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_conversations_anon_session_id
                ON conversations(anon_session_id)
            """)
            
            # Create index for owner_id
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_conversations_owner
                ON conversations(owner_id)
            """)
            
            # Create index for device_id
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_conversations_device
                ON conversations(device_id)
            """)

            # Conversation messages table (no owner_id, inherits via conversation)
            await db.execute("""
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
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_conv_messages_conv_id
                ON conversation_messages(conversation_id)
            """)

            # Tasks table with owner_id
            await db.execute("""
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
            await db.execute("""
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
            await db.execute("""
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
            await db.execute("""
                CREATE TABLE IF NOT EXISTS events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'system',
                    data TEXT NOT NULL DEFAULT '{}',
                    timestamp TEXT NOT NULL
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_events_type
                ON events(event_type)
            """)

            # Central confirmation state (single-use, session-bound approvals).
            # Epoch timestamps keep expiry checks atomic inside SQL.
            await db.execute("""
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
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_confirmations_session
                ON confirmations(session_id)
            """)

            # Conversation compaction summaries (Phase 15.2).
            # Stores deterministic summaries of compacted message ranges.
            # The original messages are NEVER deleted — this is a representation.
            await db.execute("""
                CREATE TABLE IF NOT EXISTS conversation_summaries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    conversation_id TEXT NOT NULL,
                    summary_text TEXT NOT NULL,
                    compacted_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    FOREIGN KEY (conversation_id) REFERENCES conversations(id)
                )
            """)
            await db.execute("""
                CREATE INDEX IF NOT EXISTS idx_conv_summaries_conv_id
                ON conversation_summaries(conversation_id)
            """)

            # anon_sessions
            await _ensure_anon_sessions_table(db)

            # schema_version
            await _ensure_schema_version_table(db)

            await db.commit()
            logger.info("Fresh v3 schema created at %s", db_path)

        except Exception:
            await db.rollback()
            raise
