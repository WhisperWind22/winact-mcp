"""Import-safe input protocols, pure selection, and lazy runtime factories."""

from __future__ import annotations

import importlib
import time
from collections.abc import Callable, Iterable
from typing import Any, Protocol, cast, runtime_checkable

from winact_mcp.state.input_state import HeldInputRegistry, release_all_unblocked

from .base import (
    AvailabilityState,
    BackendStatus,
    BackendUnavailableError,
    ModuleFinder,
    module_available,
    unsupported_windows_status,
)

DEFAULT_INPUT_BACKEND = "pyautogui"
INPUT_CAPABILITIES = (
    "keyboard",
    "mouse",
    "key_release",
    "button_release",
    "release_all",
)


@runtime_checkable
class InputBackend(Protocol):
    """Runtime input surface consumed by later tool registration."""

    name: str

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None: ...

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None: ...

    def click(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        clicks: int = 1,
        interval: float = 0.0,
        button: str = "left",
    ) -> None: ...

    def mouse_down(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None: ...

    def mouse_up(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None: ...

    def scroll(
        self, amount: int, x: int | None = None, y: int | None = None
    ) -> None: ...

    def key_down(self, key: str) -> None: ...

    def key_up(self, key: str) -> None: ...

    def hotkey(self, *keys: str) -> None: ...

    def type_text(self, text: str) -> None: ...


@runtime_checkable
class CountAwareInputBackend(InputBackend, Protocol):
    """Optional delivery details exposed by backends with native event counts."""

    unicode_available: bool

    def compare_integrity(
        self, target_window: int | None = None
    ) -> dict[str, str]: ...


def normalize_key(key: str) -> str:
    """Normalize public key identifiers without loading an input backend."""
    return str(key).strip().casefold()


class InputValidationError(ValueError):
    """A request was rejected before any input could reach the OS boundary."""

    def __init__(self, reason: str) -> None:
        self.reason = reason
        super().__init__(reason)


def validate_input_sequence(
    backend: Any, *, keys: Iterable[str] = (), button: str | None = None
) -> None:
    """Run side-effect-free backend checks before tracking or delivering input.

    Injected adapters may expose these optional capabilities; native adapters
    validate against the same key/button tables used by their event builders.
    """
    normalized = tuple(normalize_key(key) for key in keys)
    if any(not key for key in normalized):
        raise InputValidationError("unsupported_key")
    validator = getattr(backend, "validate_keys", None)
    if normalized and callable(validator):
        try:
            validator(*normalized)
        except (KeyError, ValueError):
            raise InputValidationError("unsupported_key") from None
    validator = getattr(backend, "validate_button", None)
    if button is not None and callable(validator):
        try:
            validator(button)
        except (KeyError, ValueError):
            raise InputValidationError("unsupported_button") from None


def tap_steps(key: str, duration_ms: int) -> list[tuple[str, Any]]:
    """Return the deterministic down/sleep/up sequence for a key tap."""
    return [
        ("key_down", key),
        ("sleep", max(0, int(duration_ms))),
        ("key_up", key),
    ]


def select_input_backend(
    env_default: str | None = None,
    profile_value: str | None = None,
    explicit: str | None = None,
) -> str:
    """Resolve env < profile < explicit backend precedence."""
    for value in (explicit, profile_value, env_default):
        if value and str(value).strip():
            return str(value).strip().casefold()
    return DEFAULT_INPUT_BACKEND


class PyAutoGuiInputBackend:
    """Thin adapter that imports pyautogui only when explicitly constructed."""

    name = "pyautogui"

    def __init__(
        self, *, module_loader: Callable[[str], Any] = importlib.import_module
    ) -> None:
        self._module = module_loader("pyautogui")

    @staticmethod
    def _key_name(key: str) -> str:
        normalized = normalize_key(key)
        return {
            "lwin": "winleft", "rwin": "winright", "cmd": "win",
            "control": "ctrl",
        }.get(normalized, normalized)

    def validate_keys(self, *keys: str) -> None:
        """Reject invalid keys instead of PyAutoGUI's silent partial hotkey."""
        for key in keys:
            if not self._module.isValidKey(self._key_name(key)):
                raise ValueError("unsupported key for PyAutoGUI")

    @staticmethod
    def validate_button(button: str) -> None:
        if str(button).strip().casefold() not in {
            "left", "right", "middle", "primary", "secondary"
        }:
            raise ValueError("unsupported mouse button for PyAutoGUI")

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        self._module.moveTo(int(x), int(y), duration=float(duration))

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None:
        self._module.move(int(dx), int(dy), duration=float(duration))

    def click(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        clicks: int = 1,
        interval: float = 0.0,
        button: str = "left",
    ) -> None:
        self.validate_button(button)
        self._module.click(
            x,
            y,
            clicks=max(1, int(clicks)),
            interval=max(0.0, float(interval)),
            button=str(button).strip().casefold(),
        )

    def mouse_down(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        self.validate_button(button)
        button = str(button).strip().casefold()
        if x is None or y is None:
            self._module.mouseDown(button=button)
        else:
            self._module.mouseDown(int(x), int(y), button=button)

    def mouse_up(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        self.validate_button(button)
        button = str(button).strip().casefold()
        if x is None or y is None:
            self._module.mouseUp(button=button)
        else:
            self._module.mouseUp(int(x), int(y), button=button)

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None:
        self._module.scroll(int(amount), x=x, y=y)

    def key_down(self, key: str) -> None:
        self.validate_keys(key)
        self._module.keyDown(self._key_name(key))

    def key_up(self, key: str) -> None:
        self.validate_keys(key)
        self._module.keyUp(self._key_name(key))

    def hotkey(self, *keys: str) -> None:
        self.validate_keys(*keys)
        self._module.hotkey(*(self._key_name(key) for key in keys))

    def type_text(self, text: str) -> None:
        self._module.write(str(text))

    def tap(
        self,
        key: str,
        duration_ms: int = 0,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """Perform a tap while guaranteeing the release operation is last."""
        for operation, value in tap_steps(key, duration_ms):
            if operation == "key_down":
                self.key_down(cast(str, value))
            elif operation == "key_up":
                self.key_up(cast(str, value))
            elif value:
                sleep(cast(int, value) / 1000.0)


class InputBackendFactory:
    """Probe and construct input backends without import-time side effects."""

    aliases = {"win32": "sendinput"}

    def __init__(
        self,
        *,
        finder: ModuleFinder | None = None,
        module_loader: Callable[[str], Any] = importlib.import_module,
    ) -> None:
        self._finder = finder
        self._module_loader = module_loader

    @classmethod
    def normalize_name(cls, name: str | None) -> str:
        normalized = str(name or DEFAULT_INPUT_BACKEND).strip().casefold()
        return cls.aliases.get(normalized, normalized)

    def probe(
        self, name: str | None = None, *, platform_name: str | None = None
    ) -> BackendStatus:
        """Describe availability without importing or initializing a backend."""
        normalized = self.normalize_name(name)
        if normalized not in {"pyautogui", "sendinput"}:
            return BackendStatus(
                name=normalized,
                state=AvailabilityState.UNAVAILABLE,
                reason=f"unknown input backend: {normalized}",
                capabilities=INPUT_CAPABILITIES,
            )
        from .base import is_windows

        if not is_windows(platform_name):
            return unsupported_windows_status(
                normalized,
                value=platform_name,
                capabilities=INPUT_CAPABILITIES,
            )
        if normalized == "pyautogui":
            kwargs = {"finder": self._finder} if self._finder is not None else {}
            if not module_available("pyautogui", **kwargs):
                return BackendStatus(
                    name=normalized,
                    state=AvailabilityState.UNAVAILABLE,
                    reason="pyautogui is not installed",
                    capabilities=INPUT_CAPABILITIES,
                )
        return BackendStatus(
            name=normalized,
            state=AvailabilityState.AVAILABLE,
            reason="backend is available",
            capabilities=INPUT_CAPABILITIES,
        )

    def create(
        self, name: str | None = None, *, platform_name: str | None = None
    ) -> InputBackend:
        """Explicitly instantiate one validated backend."""
        status = self.probe(name, platform_name=platform_name)
        status.require_available()
        if status.name == "pyautogui":
            try:
                return PyAutoGuiInputBackend(module_loader=self._module_loader)
            except Exception as exc:
                raise BackendUnavailableError(
                    BackendStatus(
                        name=status.name,
                        state=AvailabilityState.UNAVAILABLE,
                        reason=f"pyautogui initialization failed ({type(exc).__name__})",
                        capabilities=status.capabilities,
                    )
                ) from None
        from .win32 import SendInputBackend

        try:
            return SendInputBackend(platform_name=platform_name)
        except Exception as exc:
            raise BackendUnavailableError(
                BackendStatus(
                    name=status.name,
                    state=AvailabilityState.UNAVAILABLE,
                    reason=f"sendinput initialization failed ({type(exc).__name__})",
                    capabilities=status.capabilities,
                )
            ) from None

    def release_all(
        self,
        registry: HeldInputRegistry,
        *,
        platform_name: str | None = None,
        resolver: Callable[[str], InputBackend] | None = None,
    ) -> dict[str, Any]:
        """Best-effort all-up path with no foreground/target authorization gate.

        This intentionally delegates to the G003 fail-open release helper.  A
        failed backend remains tracked and does not prevent later releases.
        """
        backend_resolver = resolver or (
            lambda backend_name: self.create(backend_name, platform_name=platform_name)
        )
        return release_all_unblocked(registry, backend_resolver)


__all__ = [
    "DEFAULT_INPUT_BACKEND",
    "INPUT_CAPABILITIES",
    "CountAwareInputBackend",
    "InputBackend",
    "InputBackendFactory",
    "InputValidationError",
    "PyAutoGuiInputBackend",
    "normalize_key",
    "select_input_backend",
    "tap_steps",
    "validate_input_sequence",
]
