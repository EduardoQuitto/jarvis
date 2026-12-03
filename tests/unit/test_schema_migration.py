"""Tests for schema migration — idempotency, backup, integrity, and legacy support.

All tests use temporary databases in /tmp.  No persistent databases are modified.
"""

import asyncio
import os
import tempfile
from pathlib import Path

import aiosqlite
import pytest

from memory.schema_migration import (
    SCHEMA_VERSION,
    SchemaMigrationError,
    backup_database,
    detect_schema_state,
    run_migration,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def tmp_db(tmp_path):
    """Return a path to a fresh temporary database file."""
    return str(tmp_path / "test.db")


@pytest.fixture
def tmp_backup(tmp_path):
    """Return a path for a backup file."""
    return str(tmp_path / "test.db.bak")


async def _create_legacy_db(db_path: str) -> None:
    """Create a legacy (v1-style) database without owner_id columns."""
    async with aiosqlite.connect(db_path) as db:
        await db.execute("""
            CREATE TABLE memory_store (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                category TEXT NOT NULL DEFAULT 'general',
                updated_at TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE conversations (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                device_id TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1
            )
        """)
        await db.execute("""
            CREATE TABLE conversation_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                timestamp TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}'
            )
        """)
        await db.execute("""
            CREATE TABLE tasks (
                task_id TEXT PRIMARY KEY,
                title TEXT NOT NULL DEFAULT '',
                description TEXT NOT NULL DEFAULT '',
                priority TEXT NOT NULL DEFAULT 'MEDIUM',
                status TEXT NOT NULL DEFAULT 'PENDING',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                metadata TEXT NOT NULL DEFAULT '{}'
            )
        """)
        await db.execute("""
            CREATE TABLE task_checkpoints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                task_id TEXT NOT NULL,
                step_id TEXT NOT NULL,
                step_description TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'PENDING',
                result_json TEXT,
                error TEXT,
                timestamp TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE devices (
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
        await db.execute("""
            CREATE TABLE events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_type TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'system',
                data TEXT NOT NULL DEFAULT '{}',
                timestamp TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE confirmations (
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
            CREATE TABLE conversation_summaries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id TEXT NOT NULL,
                summary_text TEXT NOT NULL,
                compacted_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            )
        """)
        await db.execute("""
            CREATE TABLE audit_logs (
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
        # Insert legacy data without owner_id
        await db.execute(
            "INSERT INTO memory_store (key, value, category, updated_at) "
            "VALUES ('legacy_key', 'legacy_value', 'general', '2024-01-01T00:00:00')"
        )
        await db.execute(
            "INSERT INTO conversations (id, title, device_id, created_at) "
            "VALUES ('conv-001', 'Legacy Conversation', 'dev-old', '2024-01-01T00:00:00')"
        )
        await db.execute(
            "INSERT INTO tasks (task_id, title, created_at, updated_at) "
            "VALUES ('task-001', 'Legacy Task', '2024-01-01', '2024-01-01')"
        )
        await db.commit()


# ---------------------------------------------------------------------------
# Detection tests
# ---------------------------------------------------------------------------

class TestDetectSchemaState:
    @pytest.mark.asyncio
    async def test_fresh_database(self, tmp_db):
        # Create empty DB by touching it
        async with aiosqlite.connect(tmp_db) as db:
            pass
        state = await detect_schema_state(tmp_db)
        assert state["state"] == "fresh"
        assert state["version"] is None

    @pytest.mark.asyncio
    async def test_legacy_database(self, tmp_db):
        await _create_legacy_db(tmp_db)
        state = await detect_schema_state(tmp_db)
        assert state["state"] == "legacy"
        assert state["version"] is None
        assert "conversations" in state["tables"]

    @pytest.mark.asyncio
    async def test_migrated_database(self, tmp_db):
        # Create fresh v3 and check
        await run_migration(tmp_db)
        state = await detect_schema_state(tmp_db)
        assert state["state"] == "migrated"
        assert state["version"] == SCHEMA_VERSION


# ---------------------------------------------------------------------------
# Fresh migration tests
# ---------------------------------------------------------------------------

class TestFreshMigration:
    @pytest.mark.asyncio
    async def test_creates_all_tables(self, tmp_db):
        await run_migration(tmp_db)
        async with aiosqlite.connect(tmp_db) as db:
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ) as cur:
                tables = {row[0] for row in await cur.fetchall()}

        expected = {
            "memory_store", "conversations", "conversation_messages",
            "tasks", "task_checkpoints", "devices", "events",
            "confirmations", "conversation_summaries", "audit_logs",
            "anon_sessions", "schema_version",
        }
        assert expected.issubset(tables)

    @pytest.mark.asyncio
    async def test_memory_store_has_owner_id(self, tmp_db):
        await run_migration(tmp_db)
        async with aiosqlite.connect(tmp_db) as db:
            async with db.execute("PRAGMA table_info(memory_store)") as cur:
                columns = {row[1] for row in await cur.fetchall()}
        assert "owner_id" in columns

    @pytest.mark.asyncio
    async def test_schema_version_is_set(self, tmp_db):
        await run_migration(tmp_db)
        async with aiosqlite.connect(tmp_db) as db:
            async with db.execute("SELECT version FROM schema_version") as cur:
                row = await cur.fetchone()
        assert row is not None
        assert row[0] == SCHEMA_VERSION


# ---------------------------------------------------------------------------
# Legacy migration tests
# ---------------------------------------------------------------------------

class TestLegacyMigration:
    @pytest.mark.asyncio
    async def test_legacy_to_v3(self, tmp_db, tmp_backup):
        await _create_legacy_db(tmp_db)
        await run_migration(tmp_db, backup_path=tmp_backup)

        state = await detect_schema_state(tmp_db)
        assert state["state"] == "migrated"
        assert state["version"] == SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_legacy_data_preserved(self, tmp_db):
        await _create_legacy_db(tmp_db)
        await run_migration(tmp_db)

        async with aiosqlite.connect(tmp_db) as db:
            # Legacy memory records should still exist with NULL owner_id
            async with db.execute("SELECT key, value, owner_id FROM memory_store") as cur:
                row = await cur.fetchone()
            assert row is not None
            assert row[0] == "legacy_key"
            assert row[1] == "legacy_value"
            assert row[2] is None  # Legacy record — no owner assigned

            # Legacy conversation preserved
            async with db.execute("SELECT id, title, owner_id FROM conversations") as cur:
                row = await cur.fetchone()
            assert row is not None
            assert row[0] == "conv-001"
            assert row[2] is None  # No owner assigned to legacy

            # Legacy task preserved
            async with db.execute("SELECT task_id, owner_id FROM tasks") as cur:
                row = await cur.fetchone()
            assert row is not None
            assert row[0] == "task-001"
            assert row[1] is None  # No owner assigned to legacy

    @pytest.mark.asyncio
    async def test_backup_created(self, tmp_db, tmp_backup):
        await _create_legacy_db(tmp_db)
        await run_migration(tmp_db, backup_path=tmp_backup)
        assert Path(tmp_backup).exists()
        assert Path(tmp_backup).stat().st_size > 0


# ---------------------------------------------------------------------------
# Idempotency tests
# ---------------------------------------------------------------------------

class TestIdempotency:
    @pytest.mark.asyncio
    async def test_migration_twice_is_noop(self, tmp_db):
        await run_migration(tmp_db)
        # Run again — should be a no-op
        await run_migration(tmp_db)
        state = await detect_schema_state(tmp_db)
        assert state["state"] == "migrated"
        assert state["version"] == SCHEMA_VERSION

    @pytest.mark.asyncio
    async def test_legacy_migration_twice_preserves_data(self, tmp_db):
        await _create_legacy_db(tmp_db)
        await run_migration(tmp_db)
        # Run again
        await run_migration(tmp_db)

        async with aiosqlite.connect(tmp_db) as db:
            async with db.execute("SELECT COUNT(*) FROM memory_store") as cur:
                count = (await cur.fetchone())[0]
        assert count == 1  # Data not duplicated

    @pytest.mark.asyncio
    async def test_no_duplicate_columns(self, tmp_db):
        await _create_legacy_db(tmp_db)
        await run_migration(tmp_db)
        # Run again — columns should not be duplicated
        await run_migration(tmp_db)

        async with aiosqlite.connect(tmp_db) as db:
            async with db.execute("PRAGMA table_info(conversations)") as cur:
                columns = [row[1] for row in await cur.fetchall()]
        # owner_id should appear exactly once
        assert columns.count("owner_id") == 1


# ---------------------------------------------------------------------------
# Foreign key tests
# ---------------------------------------------------------------------------

class TestForeignKeys:
    @pytest.mark.asyncio
    async def test_foreign_keys_enabled_after_migration(self, tmp_db):
        await run_migration(tmp_db)
        async with aiosqlite.connect(tmp_db) as db:
            await db.execute("PRAGMA foreign_keys = ON")
            async with db.execute("PRAGMA foreign_key_check") as cur:
                violations = await cur.fetchall()
            assert len(violations) == 0


class TestLegacyMemoryStoreWithoutId:
    @pytest.mark.asyncio
    async def test_migrates_memory_store_without_id_preserving_data_and_idempotent(self, tmp_db):
        await _create_legacy_db(tmp_db)
        async with aiosqlite.connect(tmp_db) as db:
            await db.execute("DROP TABLE memory_store")
            await db.execute("""
                CREATE TABLE memory_store (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    category TEXT NOT NULL DEFAULT 'general',
                    updated_at TEXT NOT NULL
                )
            """)
            await db.execute(
                "INSERT INTO memory_store (key, value, category, updated_at) "
                "VALUES ('pref_theme', 'dark', 'preferences', '2026-01-01T00:00:00Z')"
            )
            await db.execute(
                "INSERT INTO memory_store (key, value, category, updated_at) "
                "VALUES ('pref_lang', 'pt-BR', 'preferences', '2026-01-02T00:00:00Z')"
            )
            await db.commit()

        await run_migration(tmp_db)
        # Second run must be idempotent
        await run_migration(tmp_db)

        async with aiosqlite.connect(tmp_db) as db:
            async with db.execute("PRAGMA table_info(memory_store)") as cur:
                cols = {row[1] for row in await cur.fetchall()}
            assert {"id", "owner_id", "key", "value", "category", "updated_at"}.issubset(cols)

            async with db.execute("SELECT key, value, category, owner_id FROM memory_store ORDER BY key") as cur:
                rows = await cur.fetchall()
            assert rows == [
                ("pref_lang", "pt-BR", "preferences", None),
                ("pref_theme", "dark", "preferences", None),
            ]


class TestTransactionalDDLRollback:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "fail_target",
        [
            "_rebuild_memory_store_if_needed",
            "_ensure_anon_sessions_table",
            "_ensure_schema_version_table",
        ],
    )
    async def test_controlled_failure_leaves_no_residual_tables_and_recovers(
        self, tmp_db, monkeypatch, fail_target
    ):
        import memory.schema_migration as sm

        await _create_legacy_db(tmp_db)

        async def _boom(*args, **kwargs):
            raise RuntimeError(f"Simulated failure in {fail_target}")

        monkeypatch.setattr(sm, fail_target, _boom)

        with pytest.raises(SchemaMigrationError, match="Simulated failure"):
            await run_migration(tmp_db)

        async with aiosqlite.connect(tmp_db) as db:
            async with db.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ) as cur:
                tables = {r[0] for r in await cur.fetchall()}
            assert "memory_store_new" not in tables
            async with db.execute("PRAGMA integrity_check") as cur:
                assert (await cur.fetchone())[0] == "ok"
            async with db.execute("SELECT COUNT(*) FROM memory_store") as cur:
                assert (await cur.fetchone())[0] == 1

        # Restore original function and verify migration succeeds cleanly
        monkeypatch.undo()
        await run_migration(tmp_db)
        state = await detect_schema_state(tmp_db)
        assert state["state"] == "migrated"
        assert state["version"] == 3
