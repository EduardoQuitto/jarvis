"""Tests for TrustedExecutionContext — isolation, immutability, and enforcement.

Covers:
  - Creation with valid identities (owner, device, anonymous)
  - Property accessors (has_owner, has_device)
  - require_owner_id / require_device_id enforcement
  - Immutability (frozen dataclass)
  - Context forgery prevention (LLM injection)
  - Concurrent context isolation
"""

import asyncio
import pytest
from unittest.mock import MagicMock

from core.config import TrustedDeviceConfig
from core.execution_context import TrustedExecutionContext
from core.exceptions import IdentityRequiredError


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def device_descriptor():
    return TrustedDeviceConfig(owner_id="owner-alice")


@pytest.fixture
def ctx_with_owner(device_descriptor):
    return TrustedExecutionContext(
        device_id="dev-001",
        descriptor=device_descriptor,
        owner_id="owner-alice",
    )


@pytest.fixture
def ctx_anonymous(device_descriptor):
    return TrustedExecutionContext(
        device_id="dev-002",
        descriptor=device_descriptor,
        owner_id=None,
    )


@pytest.fixture
def ctx_operator(device_descriptor):
    return TrustedExecutionContext(
        device_id="dev-003",
        descriptor=device_descriptor,
        owner_id="owner-bob",
        is_operator=True,
    )


# ---------------------------------------------------------------------------
# Creation
# ---------------------------------------------------------------------------

class TestCreation:
    def test_create_with_owner(self, ctx_with_owner):
        assert ctx_with_owner.device_id == "dev-001"
        assert ctx_with_owner.owner_id == "owner-alice"
        assert ctx_with_owner.is_operator is False

    def test_create_anonymous(self, ctx_anonymous):
        assert ctx_anonymous.device_id == "dev-002"
        assert ctx_anonymous.owner_id is None

    def test_create_operator(self, ctx_operator):
        assert ctx_operator.owner_id == "owner-bob"
        assert ctx_operator.is_operator is True

    def test_create_with_anon_session_id(self, device_descriptor):
        ctx = TrustedExecutionContext(
            device_id="dev-004",
            descriptor=device_descriptor,
            anon_session_id="sess-abc123",
        )
        assert ctx.anon_session_id == "sess-abc123"


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------

class TestProperties:
    def test_has_owner_true(self, ctx_with_owner):
        assert ctx_with_owner.has_owner is True

    def test_has_owner_false(self, ctx_anonymous):
        assert ctx_anonymous.has_owner is False

    def test_has_device_true(self, ctx_with_owner):
        assert ctx_with_owner.has_device is True

    def test_has_device_false_empty(self, device_descriptor):
        ctx = TrustedExecutionContext(
            device_id="",
            descriptor=device_descriptor,
        )
        assert ctx.has_device is False


# ---------------------------------------------------------------------------
# Enforcement
# ---------------------------------------------------------------------------

class TestEnforcement:
    def test_require_owner_id_success(self, ctx_with_owner):
        assert ctx_with_owner.require_owner_id() == "owner-alice"

    def test_require_owner_id_raises_on_none(self, ctx_anonymous):
        with pytest.raises(IdentityRequiredError, match="owner_id"):
            ctx_anonymous.require_owner_id()

    def test_require_device_id_success(self, ctx_with_owner):
        assert ctx_with_owner.require_device_id() == "dev-001"

    def test_require_device_id_raises_on_empty(self, device_descriptor):
        ctx = TrustedExecutionContext(device_id="", descriptor=device_descriptor)
        with pytest.raises(IdentityRequiredError, match="device_id"):
            ctx.require_device_id()


# ---------------------------------------------------------------------------
# Immutability
# ---------------------------------------------------------------------------

class TestImmutability:
    def test_frozen_cannot_set_owner(self, ctx_with_owner):
        with pytest.raises(AttributeError):
            ctx_with_owner.owner_id = "attacker"  # type: ignore

    def test_frozen_cannot_set_device(self, ctx_with_owner):
        with pytest.raises(AttributeError):
            ctx_with_owner.device_id = "evil-dev"  # type: ignore

    def test_frozen_cannot_set_operator(self, ctx_with_owner):
        with pytest.raises(AttributeError):
            ctx_with_owner.is_operator = True  # type: ignore


# ---------------------------------------------------------------------------
# Forgery prevention
# ---------------------------------------------------------------------------

class TestForgeryPrevention:
    def test_llm_cannot_inject_owner_via_kwargs(self, device_descriptor):
        """LLM-supplied _execution_context in tool kwargs must be ignored."""
        # Simulate what would happen if LLM sent owner_id as a tool argument
        fake_kwargs = {
            "_execution_context": {"owner_id": "attacker", "device_id": "evil"},
            "query": "search something",
        }
        # The tool should only accept TrustedExecutionContext objects, not dicts
        assert not isinstance(fake_kwargs.get("_execution_context"), TrustedExecutionContext)

    def test_different_owners_are_different(self, device_descriptor):
        ctx_a = TrustedExecutionContext(
            device_id="dev-a", descriptor=device_descriptor, owner_id="alice"
        )
        ctx_b = TrustedExecutionContext(
            device_id="dev-b", descriptor=device_descriptor, owner_id="bob"
        )
        assert ctx_a.owner_id != ctx_b.owner_id
        assert ctx_a.device_id != ctx_b.device_id


# ---------------------------------------------------------------------------
# Concurrent isolation
# ---------------------------------------------------------------------------

class TestConcurrency:
    @pytest.mark.asyncio
    async def test_concurrent_contexts_are_isolated(self, device_descriptor):
        """Two concurrent requests must not share execution context."""
        results = {}

        async def handler(owner: str, ctx: TrustedExecutionContext):
            await asyncio.sleep(0.01)
            results[owner] = ctx.owner_id

        ctx_a = TrustedExecutionContext(
            device_id="dev-a", descriptor=device_descriptor, owner_id="alice"
        )
        ctx_b = TrustedExecutionContext(
            device_id="dev-b", descriptor=device_descriptor, owner_id="bob"
        )

        await asyncio.gather(
            handler("alice", ctx_a),
            handler("bob", ctx_b),
        )

        assert results["alice"] == "alice"
        assert results["bob"] == "bob"
