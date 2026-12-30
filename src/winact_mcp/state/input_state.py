"""Pure held-input tracking and fail-open release safety helpers."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any, Protocol


class InputBackend(Protocol):
    """Small backend surface consumed by state release helpers."""

    def key_down(self, key: str) -> None: ...

    def key_up(self, key: str) -> None: ...

    def mouse_up(self, *, button: str) -> None: ...


def normalize_key(key: str) -> str:
    """Normalize a key name without importing a platform input backend."""
    return str(key).strip().lower()


def normalize_button(button: str | None) -> str:
    """Normalize a mouse button name, defaulting to ``left``."""
    value = "left" if button is None else str(button)
    return value.strip().lower() or "left"


class HeldInputRegistry:
    """Thread-safe registry of inputs believed to be held at the OS boundary."""

    def __init__(self, *, clock: Callable[[], float] = time.time) -> None:
        self._lock = threading.RLock()
        self._clock = clock
        self._keys: dict[tuple[str, str, str | None], dict[str, Any]] = {}
        self._buttons: dict[tuple[str, str, str | None], dict[str, Any]] = {}

    @staticmethod
    def _backend_name(backend: str | None) -> str:
        return str(backend or "unknown").strip().lower() or "unknown"

    def _mark_down(
        self,
        store: dict[tuple[str, str, str | None], dict[str, Any]],
        *,
        name: str,
        backend: str,
        owner: str | None = None,
    ) -> dict[str, Any]:
        now = self._clock()
        normalized_owner = str(owner) if owner is not None else None
        identity = (self._backend_name(backend), name, normalized_owner)
        with self._lock:
            entry = store.get(identity)
            if entry is None:
                entry = {
                    "name": name,
                    "backend": identity[0],
                    "count": 0,
                    "first_seen_at": now,
                    "last_seen_at": now,
                    "owner": normalized_owner,
                }
                store[identity] = entry
            entry["count"] = int(entry["count"]) + 1
            entry["last_seen_at"] = now
            return dict(entry)

    def _mark_up(
        self,
        store: dict[tuple[str, str, str | None], dict[str, Any]],
        *,
        name: str,
        backend: str,
        owner: str | None = None,
    ) -> bool:
        backend_name = self._backend_name(backend)
        normalized_owner = str(owner) if owner is not None else None
        with self._lock:
            exact = (backend_name, name, normalized_owner)
            if exact in store:
                del store[exact]
                return True
            stale = [
                identity
                for identity in store
                if identity[1] == name and identity[2] == normalized_owner
            ]
            for identity in stale:
                del store[identity]
            return bool(stale)

    def key_down(
        self, key: str, backend: str, *, owner: str | None = None
    ) -> dict[str, Any]:
        """Record a successful key-down operation."""
        return self._mark_down(
            self._keys, name=normalize_key(key), backend=backend, owner=owner
        )

    def key_up(self, key: str, backend: str, *, owner: str | None = None) -> bool:
        """Remove key state, including stale records from another backend."""
        return self._mark_up(
            self._keys, name=normalize_key(key), backend=backend, owner=owner
        )

    def mouse_down(
        self, button: str | None, backend: str, *, owner: str | None = None
    ) -> dict[str, Any]:
        """Record a successful mouse-down operation."""
        return self._mark_down(
            self._buttons, name=normalize_button(button), backend=backend, owner=owner
        )

    def mouse_up(
        self, button: str | None, backend: str, *, owner: str | None = None
    ) -> bool:
        """Remove button state, including stale records from another backend."""
        return self._mark_up(
            self._buttons, name=normalize_button(button), backend=backend, owner=owner
        )

    def clear(self) -> None:
        """Forget all tracked state after an authoritative external cleanup."""
        with self._lock:
            self._keys.clear()
            self._buttons.clear()

    def snapshot(self, *, owner: str | None = None) -> dict[str, Any]:
        """Return a stable copy of current held-input state."""
        normalized_owner = str(owner) if owner is not None else None
        with self._lock:
            keys = [
                _snapshot_entry(entry, name_key="key")
                for entry in self._keys.values()
                if owner is None or entry["owner"] == normalized_owner
            ]
            buttons = [
                _snapshot_entry(entry, name_key="button")
                for entry in self._buttons.values()
                if owner is None or entry["owner"] == normalized_owner
            ]
        keys.sort(key=lambda item: (item["backend"], item["key"]))
        buttons.sort(key=lambda item: (item["backend"], item["button"]))
        return {
            "keys": keys,
            "buttons": buttons,
            "counts": {"keys": len(keys), "buttons": len(buttons)},
        }

    def for_owner(self, owner: str) -> OwnerScopedHeldInputRegistry:
        """Bind all registrations to one opaque action owner."""
        return OwnerScopedHeldInputRegistry(self, owner=str(owner))


def _snapshot_entry(entry: dict[str, Any], *, name_key: str) -> dict[str, Any]:
    result: dict[str, Any] = {
        name_key: entry["name"],
        "backend": entry["backend"],
        "count": entry["count"],
        "first_seen_at": entry["first_seen_at"],
        "last_seen_at": entry["last_seen_at"],
    }
    if entry["owner"] is not None:
        result["owner"] = entry["owner"]
    return result


class OwnerScopedHeldInputRegistry:
    """Registry view which attaches one action owner to every mutation."""

    def __init__(self, registry: HeldInputRegistry, *, owner: str) -> None:
        self._registry = registry
        self._owner = owner

    def key_down(self, key: str, backend: str) -> dict[str, Any]:
        return self._registry.key_down(key, backend, owner=self._owner)

    def key_up(self, key: str, backend: str) -> bool:
        return self._registry.key_up(key, backend, owner=self._owner)

    def mouse_down(self, button: str | None, backend: str) -> dict[str, Any]:
        return self._registry.mouse_down(button, backend, owner=self._owner)

    def mouse_up(self, button: str | None, backend: str) -> bool:
        return self._registry.mouse_up(button, backend, owner=self._owner)

    def snapshot(self) -> dict[str, Any]:
        return self._registry.snapshot(owner=self._owner)


def release_key_unblocked(
    backend: InputBackend,
    registry: HeldInputRegistry,
    key: str,
    backend_name: str,
    *,
    target_warning: dict[str, Any] | None = None,
    owner: str | None = None,
) -> dict[str, Any]:
    """Release a key regardless of target mismatch state."""
    backend.key_up(key)
    was_tracked = registry.key_up(key, backend_name, owner=owner)
    result: dict[str, Any] = {
        "kind": "key",
        "key": normalize_key(key),
        "backend": str(backend_name),
        "released": True,
        "was_tracked": was_tracked,
    }
    if target_warning:
        result["target_warning"] = target_warning
    return result


def release_button_unblocked(
    backend: InputBackend,
    registry: HeldInputRegistry,
    button: str | None,
    backend_name: str,
    *,
    target_warning: dict[str, Any] | None = None,
    owner: str | None = None,
) -> dict[str, Any]:
    """Release a mouse button regardless of target mismatch state."""
    normalized = normalize_button(button)
    backend.mouse_up(button=normalized)
    was_tracked = registry.mouse_up(normalized, backend_name, owner=owner)
    result: dict[str, Any] = {
        "kind": "button",
        "button": normalized,
        "backend": str(backend_name),
        "released": True,
        "was_tracked": was_tracked,
    }
    if target_warning:
        result["target_warning"] = target_warning
    return result


def tap_key_tracked(
    backend: InputBackend,
    registry: HeldInputRegistry,
    key: str,
    backend_name: str,
    *,
    duration_ms: int = 0,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Perform key-down, optional delay, and unblocked key-up with tracking."""
    backend.key_down(key)
    registry.key_down(key, backend_name)
    if duration_ms:
        sleep_fn(max(0, int(duration_ms)) / 1000.0)
    return release_key_unblocked(backend, registry, key, backend_name)


def release_all_unblocked(
    registry: HeldInputRegistry,
    backend_resolver: Callable[[str], InputBackend],
) -> dict[str, Any]:
    """Best-effort release every tracked input while preserving failed entries."""
    return _release_snapshot_unblocked(
        registry, registry.snapshot(), backend_resolver
    )


def release_owner_unblocked(
    registry: HeldInputRegistry,
    owner: str,
    backend_resolver: Callable[[str], InputBackend],
) -> dict[str, Any]:
    """Best-effort release for one action owner without touching other inputs."""
    return _release_snapshot_unblocked(
        registry, registry.snapshot(owner=owner), backend_resolver, owner=owner
    )


def _release_snapshot_unblocked(
    registry: HeldInputRegistry,
    snapshot: dict[str, Any],
    backend_resolver: Callable[[str], InputBackend],
    *,
    owner: str | None = None,
) -> dict[str, Any]:
    released: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    # End any mouse gesture before lifting its keyboard modifiers.
    for entry in snapshot["buttons"]:
        try:
            backend = backend_resolver(entry["backend"])
            released.append(
                release_button_unblocked(
                    backend,
                    registry,
                    entry["button"],
                    entry["backend"],
                    owner=entry.get("owner"),
                )
            )
        except Exception as exc:
            errors.append(
                {"kind": "button", "name": entry["button"], "error": type(exc).__name__}
            )
    for entry in snapshot["keys"]:
        try:
            backend = backend_resolver(entry["backend"])
            released.append(
                release_key_unblocked(
                    backend,
                    registry,
                    entry["key"],
                    entry["backend"],
                    owner=entry.get("owner"),
                )
            )
        except Exception as exc:
            errors.append(
                {"kind": "key", "name": entry["key"], "error": type(exc).__name__}
            )
    return {
        "status": "ok" if not errors else "partial",
        "attempted": len(snapshot["keys"]) + len(snapshot["buttons"]),
        "released": released,
        "errors": errors,
        "remaining": registry.snapshot(owner=owner),
    }


__all__ = [
    "HeldInputRegistry",
    "InputBackend",
    "OwnerScopedHeldInputRegistry",
    "normalize_button",
    "normalize_key",
    "release_all_unblocked",
    "release_button_unblocked",
    "release_key_unblocked",
    "release_owner_unblocked",
    "tap_key_tracked",
]
