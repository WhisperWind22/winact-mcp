from __future__ import annotations

from importlib.machinery import ModuleSpec
from typing import Any, cast

import pytest

from winact_mcp.backends import (
    AvailabilityState,
    BackendUnavailableError,
    UnsupportedPlatformError,
)
from winact_mcp.backends.input import (
    InputBackendFactory,
    select_input_backend,
    tap_steps,
)
from winact_mcp.state import HeldInputRegistry


def available_spec(name: str) -> ModuleSpec:
    return ModuleSpec(name, loader=None)


def test_input_selection_and_tap_steps_preserve_source_behavior() -> None:
    assert select_input_backend("sendinput", "pyautogui", "win32") == "win32"
    assert select_input_backend("sendinput", None, None) == "sendinput"
    assert select_input_backend() == "pyautogui"
    assert tap_steps("a", -4) == [
        ("key_down", "a"),
        ("sleep", 0),
        ("key_up", "a"),
    ]


def test_input_probe_does_not_import_optional_module() -> None:
    imports: list[str] = []
    factory = InputBackendFactory(
        finder=available_spec,
        module_loader=lambda name: imports.append(name),
    )
    status = factory.probe("pyautogui", platform_name="Windows")
    assert status.state is AvailabilityState.AVAILABLE
    assert imports == []


def test_input_probe_reports_missing_and_unsupported_without_tracebacks() -> None:
    finder_calls: list[str] = []

    def finder(name: str) -> None:
        finder_calls.append(name)
        return None

    factory = InputBackendFactory(finder=finder)
    unsupported = factory.probe("pyautogui", platform_name="Darwin")
    assert unsupported.state is AvailabilityState.UNSUPPORTED_PLATFORM
    assert finder_calls == []
    missing = factory.probe("pyautogui", platform_name="Windows")
    assert missing.state is AvailabilityState.UNAVAILABLE
    assert missing.reason == "pyautogui is not installed"
    with pytest.raises(UnsupportedPlatformError, match="requires Windows"):
        factory.create("sendinput", platform_name="Linux")


def test_pyautogui_loads_only_on_create_and_delegates_release_calls() -> None:
    calls: list[tuple[Any, ...]] = []

    class FakePyAutoGui:
        @staticmethod
        def isValidKey(key: str) -> bool:
            return key == "a"

        def keyDown(self, key: str) -> None:
            calls.append(("keyDown", key))

        def keyUp(self, key: str) -> None:
            calls.append(("keyUp", key))

        def mouseUp(self, *args: Any, **kwargs: Any) -> None:
            calls.append(("mouseUp", args, kwargs))

    imports: list[str] = []

    def loader(name: str) -> FakePyAutoGui:
        imports.append(name)
        return FakePyAutoGui()

    factory = InputBackendFactory(finder=available_spec, module_loader=loader)
    assert imports == []
    backend = factory.create("pyautogui", platform_name="Windows")
    assert imports == ["pyautogui"]
    backend.key_down(" A ")
    backend.key_up(" A ")
    backend.mouse_up(button="left")
    assert calls == [
        ("keyDown", "a"),
        ("keyUp", "a"),
        ("mouseUp", (), {"button": "left"}),
    ]


def test_factory_release_all_keeps_g003_unblocked_release_invariant() -> None:
    registry = HeldInputRegistry(clock=lambda: 1.0)
    registry.key_down("a", "first")
    registry.mouse_down("left", "second")
    releases: list[tuple[str, str]] = []

    class ReleaseBackend:
        def __init__(self, name: str) -> None:
            self.name = name

        def key_down(self, key: str) -> None:
            del key

        def key_up(self, key: str) -> None:
            releases.append((self.name, key))

        def mouse_up(
            self,
            x: int | None = None,
            y: int | None = None,
            *,
            button: str = "left",
        ) -> None:
            del x, y
            releases.append((self.name, button))

    result = InputBackendFactory().release_all(
        registry,
        resolver=lambda name: cast(Any, ReleaseBackend(name)),
    )
    assert result["status"] == "ok"
    assert result["attempted"] == 2
    assert releases == [("first", "a"), ("second", "left")]
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}


def test_pyautogui_create_wraps_import_race_as_unavailable() -> None:
    def loader(name: str) -> Any:
        raise ModuleNotFoundError(f"synthetic import failure: {name}")

    factory = InputBackendFactory(finder=available_spec, module_loader=loader)
    with pytest.raises(BackendUnavailableError) as exc_info:
        factory.create("pyautogui", platform_name="Windows")
    assert (
        exc_info.value.status.reason
        == "pyautogui initialization failed (ModuleNotFoundError)"
    )
    assert "synthetic" not in str(exc_info.value)
