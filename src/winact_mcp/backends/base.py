"""Typed availability states shared by optional runtime backends.

The module is deliberately stdlib-only.  Importing or probing a backend must
never initialize a GUI library; factories use these values to describe what an
operator can do before any optional dependency is loaded.
"""

from __future__ import annotations

import platform
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from importlib.machinery import ModuleSpec
from importlib.util import find_spec
from typing import Any


class AvailabilityState(str, Enum):
    """Stable states returned by backend and extension probes."""

    AVAILABLE = "available"
    DISABLED = "disabled"
    UNAVAILABLE = "unavailable"
    UNSUPPORTED_PLATFORM = "unsupported_platform"


@dataclass(frozen=True, slots=True)
class BackendStatus:
    """Serializable backend availability and capability metadata."""

    name: str
    state: AvailabilityState
    reason: str
    capabilities: tuple[str, ...] = ()

    @property
    def available(self) -> bool:
        """Return whether the backend may be instantiated now."""
        return self.state is AvailabilityState.AVAILABLE

    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-compatible public status object."""
        return {
            "name": self.name,
            "state": self.state.value,
            "available": self.available,
            "reason": self.reason,
            "capabilities": list(self.capabilities),
        }

    def require_available(self) -> None:
        """Raise the precise typed error represented by this status."""
        if self.available:
            return
        if self.state is AvailabilityState.DISABLED:
            raise BackendDisabledError(self)
        if self.state is AvailabilityState.UNSUPPORTED_PLATFORM:
            raise UnsupportedPlatformError(self)
        raise BackendUnavailableError(self)


class BackendError(RuntimeError):
    """Base class for expected backend selection/runtime failures."""

    def __init__(self, status: BackendStatus) -> None:
        self.status = status
        super().__init__(status.reason)


class BackendDisabledError(BackendError):
    """Raised when an explicitly optional backend remains disabled."""


class BackendUnavailableError(BackendError):
    """Raised when a dependency or executable is unavailable."""


class UnsupportedPlatformError(BackendError):
    """Raised when a runtime backend is requested off Windows."""


ModuleFinder = Callable[[str], ModuleSpec | None]


def platform_name(value: str | None = None) -> str:
    """Normalize an injected or current platform name."""
    return str(value or platform.system()).strip() or "Unknown"


def is_windows(value: str | None = None) -> bool:
    """Return whether the normalized platform is Windows."""
    return platform_name(value).casefold() == "windows"


def module_available(name: str, *, finder: ModuleFinder = find_spec) -> bool:
    """Check module metadata without importing the optional package."""
    try:
        return finder(name) is not None
    except (ImportError, ModuleNotFoundError, ValueError):
        return False


def unsupported_windows_status(
    name: str,
    *,
    value: str | None = None,
    capabilities: tuple[str, ...] = (),
) -> BackendStatus:
    """Build the common concise unsupported-Windows status."""
    current = platform_name(value)
    return BackendStatus(
        name=name,
        state=AvailabilityState.UNSUPPORTED_PLATFORM,
        reason=f"{name} requires Windows; current platform is {current}",
        capabilities=capabilities,
    )


__all__ = [
    "AvailabilityState",
    "BackendDisabledError",
    "BackendError",
    "BackendStatus",
    "BackendUnavailableError",
    "ModuleFinder",
    "UnsupportedPlatformError",
    "is_windows",
    "module_available",
    "platform_name",
    "unsupported_windows_status",
]
