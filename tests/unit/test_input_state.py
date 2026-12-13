from __future__ import annotations

from typing import Any

import pytest

from winact_mcp.state.input_state import (
    HeldInputRegistry,
    release_all_unblocked,
    release_button_unblocked,
    release_key_unblocked,
    release_owner_unblocked,
    tap_key_tracked,
)


class RecordingBackend:
    def __init__(self, *, fail_key_up: bool = False) -> None:
        self.calls: list[tuple[str, str]] = []
        self.fail_key_up = fail_key_up

    def key_down(self, key: str) -> None:
        self.calls.append(("key_down", key))

    def key_up(self, key: str) -> None:
        self.calls.append(("key_up", key))
        if self.fail_key_up:
            raise RuntimeError("release failed")

    def mouse_up(self, *, button: str) -> None:
        self.calls.append(("mouse_up", button))


def test_registry_transitions_and_cross_backend_release() -> None:
    ticks = iter([1.0, 2.0, 3.0])
    registry = HeldInputRegistry(clock=lambda: next(ticks))
    first = registry.key_down(" CTRL ", "backend-a")
    second = registry.key_down("ctrl", "backend-a")
    registry.mouse_down(None, "backend-a")
    assert first["count"] == 1
    assert second["count"] == 2
    assert registry.snapshot()["counts"] == {"keys": 1, "buttons": 1}
    assert registry.key_up("ctrl", "backend-b") is True
    assert registry.snapshot()["counts"]["keys"] == 0


def test_release_helpers_never_consult_target_warning() -> None:
    registry = HeldInputRegistry()
    backend = RecordingBackend()
    registry.key_down("shift", "fake")
    registry.mouse_down("right", "fake")
    warning = {"status": "TARGET_MISMATCH"}
    key_result = release_key_unblocked(
        backend, registry, "shift", "fake", target_warning=warning
    )
    button_result = release_button_unblocked(
        backend, registry, "right", "fake", target_warning=warning
    )
    assert backend.calls == [("key_up", "shift"), ("mouse_up", "right")]
    assert key_result["target_warning"] == warning
    assert button_result["target_warning"] == warning
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


def test_failed_key_release_remains_tracked_for_later_cleanup() -> None:
    registry = HeldInputRegistry()
    backend = RecordingBackend(fail_key_up=True)
    with pytest.raises(RuntimeError, match="release failed"):
        tap_key_tracked(backend, registry, "a", "fake", duration_ms=0)
    assert registry.snapshot()["keys"][0]["key"] == "a"


def test_release_all_continues_after_backend_failure() -> None:
    registry = HeldInputRegistry()
    registry.key_down("a", "broken")
    registry.key_down("b", "good")
    registry.mouse_down("left", "good")
    broken = RecordingBackend(fail_key_up=True)
    good = RecordingBackend()
    result = release_all_unblocked(
        registry, lambda name: broken if name == "broken" else good
    )
    assert result["status"] == "partial"
    assert len(result["errors"]) == 1
    assert result["remaining"]["counts"] == {"keys": 1, "buttons": 0}
    assert result["remaining"]["buttons"] == []
    assert ("key_up", "b") in good.calls
    assert ("mouse_up", "left") in good.calls


def test_release_owner_unblocked_isolates_owners_and_retains_failed_entries() -> None:
    registry = HeldInputRegistry()
    registry.key_down("a", "broken", owner="owner-a")
    registry.mouse_down("left", "other", owner="owner-b")
    broken = RecordingBackend(fail_key_up=True)
    other = RecordingBackend()

    result = release_owner_unblocked(
        registry, "owner-a", lambda name: broken if name == "broken" else other
    )

    assert result["status"] == "partial"
    assert result["errors"] == [{"kind": "key", "name": "a", "error": "RuntimeError"}]
    assert result["remaining"]["counts"] == {"keys": 1, "buttons": 0}
    assert result["remaining"]["keys"][0] | {
        "first_seen_at": None,
        "last_seen_at": None,
    } == {
        "key": "a",
        "backend": "broken",
        "count": 1,
        "owner": "owner-a",
        "first_seen_at": None,
        "last_seen_at": None,
    }
    assert other.calls == []
    assert registry.snapshot(owner="owner-b")["counts"] == {"keys": 0, "buttons": 1}


def test_ownerless_registry_entries_keep_existing_snapshot_shape() -> None:
    registry = HeldInputRegistry()
    registry.key_down("a", "fake")
    entry = registry.snapshot()["keys"][0]
    assert {key: entry[key] for key in ("key", "backend", "count")} == {
        "key": "a",
        "backend": "fake",
        "count": 1,
    }
    assert "owner" not in entry


def test_owner_scoped_recovery_fixture_keeps_other_owner_and_failed_release() -> None:
    registry, resolver = owner_scoped_registry_fixture(fail_owner="owner-a")

    result = release_owner_scope(registry, owner="owner-a", backend_resolver=resolver)

    assert result["remaining_owners"] == ["owner-a", "owner-b"]
    assert result["released"] == []
    assert result["errors"] == [{"owner": "owner-a", "error": "RuntimeError"}]
    assert resolver("owner-a").calls == [("key_up", "a")]
    assert resolver("owner-b").calls == []
    assert registry.snapshot()["owner-b"]["counts"] == {"keys": 0, "buttons": 1}


class OwnerScopedRegistryFixture:
    """Test-only owner map for proving later recovery coordinator boundaries."""

    def __init__(self, owners: dict[str, HeldInputRegistry]) -> None:
        self._owners = owners

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {owner: item.snapshot() for owner, item in self._owners.items()}

    def registry_for(self, owner: str) -> HeldInputRegistry:
        return self._owners[owner]


def owner_scoped_registry_fixture(
    *, fail_owner: str
) -> tuple[OwnerScopedRegistryFixture, Any]:
    owner_a = HeldInputRegistry()
    owner_b = HeldInputRegistry()
    owner_a.key_down("a", "owner-a")
    owner_b.mouse_down("left", "owner-b")
    backends = {
        "owner-a": RecordingBackend(fail_key_up=fail_owner == "owner-a"),
        "owner-b": RecordingBackend(fail_key_up=fail_owner == "owner-b"),
    }
    return (
        OwnerScopedRegistryFixture({"owner-a": owner_a, "owner-b": owner_b}),
        backends.__getitem__,
    )


def release_owner_scope(
    registry: OwnerScopedRegistryFixture, *, owner: str, backend_resolver: Any
) -> dict[str, Any]:
    """Exercise owner-only cleanup while retaining a failed owner record."""
    result = release_all_unblocked(registry.registry_for(owner), backend_resolver)
    return {
        "released": result["released"],
        "errors": [
            {"owner": owner, "error": error["error"]} for error in result["errors"]
        ],
        "remaining_owners": sorted(registry.snapshot()),
    }
