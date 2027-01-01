from __future__ import annotations

import os
from dataclasses import dataclass
from importlib.machinery import ModuleSpec
from typing import Any

import pytest

from winact_mcp.backends import AvailabilityState, BackendUnavailableError
from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.backends.win32 import (
    PyWin32WindowBackend,
    Win32MonitorEnumerator,
    configure_dpi_awareness,
    create_window_backend,
    enumerate_monitors,
    probe_win32_backend,
    scancode_for,
    supported_scancode_keys,
    unicode_code_units,
)
from winact_mcp.core.action_engine import ActionDeliveryError, _delivery_status


def available_spec(name: str) -> ModuleSpec:
    return ModuleSpec(name, loader=None)


def test_win32_probe_short_circuits_before_optional_lookup_off_windows() -> None:
    calls: list[str] = []

    def finder(name: str) -> None:
        calls.append(name)
        return None

    status = probe_win32_backend("pywin32", platform_name="Linux", finder=finder)
    assert status.state is AvailabilityState.UNSUPPORTED_PLATFORM
    assert calls == []
    assert configure_dpi_awareness(platform_name="Linux") is False


def test_win32_probe_reports_optional_dependency_without_importing() -> None:
    status = probe_win32_backend(
        "pywinauto", platform_name="Windows", finder=lambda name: None
    )
    assert status.state is AvailabilityState.UNAVAILABLE
    assert status.reason.endswith("pywinauto")


def test_pywin32_window_adapter_imports_only_when_created() -> None:
    imports: list[str] = []

    class Gui:
        @staticmethod
        def GetForegroundWindow() -> int:
            return 42

        @staticmethod
        def GetWindowText(handle: int) -> str:
            return f"Window {handle}"

    def loader(name: str) -> Any:
        imports.append(name)
        return Gui() if name == "win32gui" else object()

    status = probe_win32_backend(
        "pywin32", platform_name="Windows", finder=available_spec
    )
    assert status.available is True
    assert imports == []
    backend = create_window_backend(
        "pywin32",
        platform_name="Windows",
        finder=available_spec,
        module_loader=loader,
    )
    assert imports == ["win32gui", "win32process"]
    assert backend.active_window_handle() == 42  # type: ignore[union-attr]
    assert backend.window_title(42) == "Window 42"  # type: ignore[union-attr]


@pytest.mark.parametrize(("order", "overlay", "expected"), [
    ((20, 10), (-115, 148, -114, 149), False),
    ((20, 10), (-200, 148, -199, 149), True),
    ((10, 20), (-115, 148, -114, 149), True),
])
def test_paired_crop_ownership_uses_native_z_order_and_screen_coordinates(order, overlay, expected):
    class Gui:
        def GetWindow(self, handle, relation):
            if relation == 0:
                return order[0]
            index = order.index(handle) + (1 if relation == 2 else -1)
            return order[index] if 0 <= index < len(order) else 0

        def IsWindow(self, handle):
            return handle in order

        def IsWindowVisible(self, handle):
            return True

        def IsIconic(self, handle):
            return False

        def GetWindowRect(self, handle):
            assert handle == 20 and order[0] == 20
            return overlay

    backend = PyWin32WindowBackend(module_loader=lambda name: Gui())
    assert backend.regions_unoccluded(10, (CaptureRegion(-117, 147, 8, 6),)) is expected


def test_paired_crop_ownership_requires_a_consistent_z_order():
    class Gui:
        def GetWindow(self, handle, relation):
            return {0: 20, 2: 10, 3: 30}[relation]

        def IsWindow(self, handle):
            return True

        def IsWindowVisible(self, handle):
            return False

    backend = PyWin32WindowBackend(module_loader=lambda name: Gui())
    with pytest.raises(RuntimeError, match="window_order_unavailable"):
        backend.regions_unoccluded(10, (CaptureRegion(-117, 147, 8, 6),))


def test_pywin32_uia_snapshot_delegates_to_worker_not_window_list() -> None:
    factory_calls: list[str] = []

    class Worker:
        def snapshot(self, *, target_handle: int, depth: int) -> Any:
            assert target_handle == 42
            assert depth == 3
            return type("Result", (), {"available": True, "code": None, "trees": ({"children": []},)})()

    class Gui:
        @staticmethod
        def GetForegroundWindow() -> int:
            return 42

    backend = PyWin32WindowBackend(
        module_loader=lambda name: Gui() if name == "win32gui" else object(),
        uia_worker_factory=lambda: (factory_calls.append("worker") or Worker()),
    )
    assert factory_calls == []
    backend.list_windows = lambda **_kwargs: (_ for _ in ()).throw(AssertionError("window list substitute"))  # type: ignore[method-assign]

    assert backend.uia_snapshot() == [{"children": []}]
    assert factory_calls == ["worker"]


def test_scancode_helpers_are_pure_and_stable() -> None:
    assert scancode_for(" A ") == 0x1E
    assert scancode_for("right") == 0x4D
    assert "f12" in supported_scancode_keys()


def test_integrity_proof_fixture_only_labels_denial_when_independently_proven() -> None:
    unknown = FakeIntegrityProof.unknown(injector="medium", target="high")
    denied = FakeIntegrityProof.proven_target_higher(injector="medium", target="high")

    assert unknown.verdict == "unknown"
    assert denied.verdict == "proven"
    assert denied.bands == {"injector": "medium", "target": "high"}


@dataclass(frozen=True, slots=True)
class FakeIntegrityProof:
    """Sanitized integrity result independent from a SendInput count fake."""

    injector: str
    target: str
    verdict: str

    def __post_init__(self) -> None:
        allowed_bands = {
            "low",
            "medium",
            "high",
            "system",
            "unknown",
            "unavailable",
        }
        if self.injector not in allowed_bands or self.target not in allowed_bands:
            raise ValueError("integrity fixture requires sanitized bands")
        if self.verdict not in {"proven", "unknown", "unavailable"}:
            raise ValueError("integrity fixture requires a sanitized verdict")

    @property
    def bands(self) -> dict[str, str]:
        return {"injector": self.injector, "target": self.target}

    @classmethod
    def proven_target_higher(cls, *, injector: str, target: str) -> FakeIntegrityProof:
        return cls(injector=injector, target=target, verdict="proven")

    @classmethod
    def unknown(cls, *, injector: str, target: str) -> FakeIntegrityProof:
        return cls(injector=injector, target=target, verdict="unknown")

    @classmethod
    def unavailable(cls) -> FakeIntegrityProof:
        return cls(injector="unavailable", target="unavailable", verdict="unavailable")


def test_pywin32_create_wraps_import_race_as_unavailable() -> None:
    def loader(name: str) -> Any:
        raise ModuleNotFoundError(f"synthetic import failure: {name}")

    with pytest.raises(BackendUnavailableError) as exc_info:
        create_window_backend(
            "pywin32",
            platform_name="Windows",
            finder=available_spec,
            module_loader=loader,
        )
    assert (
        exc_info.value.status.reason
        == "pywin32 initialization failed (ModuleNotFoundError)"
    )
    assert "synthetic" not in str(exc_info.value)


def test_pywinauto_create_wraps_import_race_as_unavailable() -> None:
    def loader(name: str) -> Any:
        raise RuntimeError(f"synthetic initialization failure: {name}")

    with pytest.raises(BackendUnavailableError) as exc_info:
        create_window_backend(
            "pywinauto",
            platform_name="Windows",
            finder=available_spec,
            module_loader=loader,
        )
    assert (
        exc_info.value.status.reason == "pywinauto initialization failed (RuntimeError)"
    )
    assert "synthetic" not in str(exc_info.value)


def test_win32_display_topology_probe_short_circuits_off_windows() -> None:
    calls: list[str] = []

    def finder(name: str) -> None:
        calls.append(name)
        return None

    status = probe_win32_backend(
        "win32_display_topology", platform_name="Linux", finder=finder
    )
    assert status.state is AvailabilityState.UNSUPPORTED_PLATFORM
    assert calls == []
    with pytest.raises(BackendUnavailableError):
        enumerate_monitors(platform_name="Linux")
    with pytest.raises(BackendUnavailableError):
        Win32MonitorEnumerator(platform_name="Linux")


@pytest.mark.skipif(os.name != "nt", reason="requires Windows monitor enumeration")
def test_win32_monitor_enumerator_returns_raw_topology_contract() -> None:
    topology = Win32MonitorEnumerator().enumerate()
    assert set(topology) == {"virtual", "monitors"}
    virtual = topology["virtual"]
    for key in ("left", "top", "width", "height"):
        assert isinstance(virtual[key], int)
    assert topology["monitors"], "expected at least one monitor entry"
    for monitor in topology["monitors"]:
        assert "bounds" in monitor
        assert "dpi_x" in monitor
        assert "dpi_y" in monitor
        assert "primary" in monitor
        assert "device" in monitor
def test_unicode_code_units_preserve_bmp_and_supplementary_values() -> None:
    """Unicode SendInput delivery must retain UTF-16 code units, not code points."""

    assert unicode_code_units("A") == (0x0041,)
    assert unicode_code_units("😀") == (0xD83D, 0xDE00)


class _FakeInputType:
    def __call__(self, kind: int, values: Any) -> Any:
        return kind, values

    def __mul__(self, _count: int) -> Any:
        return lambda *inputs: list(inputs)


class _FakeCtypes:
    @staticmethod
    def byref(value: Any) -> Any:
        return value

    @staticmethod
    def sizeof(_value: Any) -> int:
        return 1


class _FakeSendInput:
    def __init__(self, sent: int) -> None:
        self.sent = sent
        self.calls: list[tuple[int, list[Any], int]] = []

    def SendInput(self, count: int, inputs: list[Any], size: int) -> int:
        self.calls.append((count, inputs, size))
        return self.sent


def _portable_sendinput_backend(
    *, sent: int, integrity: dict[str, str] | None = None
) -> Any:
    from winact_mcp.backends.win32 import SendInputBackend

    backend = object.__new__(SendInputBackend)
    backend._input_type = _FakeInputType()
    backend._keyboard_input_type = lambda *values: values
    backend._mouse_input_type = lambda *values: values
    backend._input_union_type = lambda **values: values
    backend._ctypes = _FakeCtypes()
    backend._user32 = _FakeSendInput(sent)
    backend._integrity_probe = lambda _window: integrity or {
        "injector": "unavailable",
        "target": "unavailable",
        "verdict": "unavailable",
    }
    return backend


def test_separate_alt_edges_use_left_alt_scan_code() -> None:
    backend = _portable_sendinput_backend(sent=1)
    backend.key_down("alt")
    backend.mouse_down(button="left")
    backend.mouse_up(button="left")
    backend.key_up("alt")
    down, press, release, up = (calls[1][0] for calls in backend._user32.calls)
    from winact_mcp.backends.foreground_events import INPUT_STAMP

    assert down == (1, {"ki": (0, 0x38, 0x08, 0, INPUT_STAMP)})
    assert press[0] == release[0] == 0
    assert (press[1]["mi"][3], release[1]["mi"][3]) == (2, 4)
    assert press[1]["mi"][5] == release[1]["mi"][5] == INPUT_STAMP
    assert up == (1, {"ki": (0, 0x38, 0x0A, 0, INPUT_STAMP)})


@pytest.mark.parametrize(("button", "flags"), [("left", (2, 4)), ("right", (8, 16)), ("middle", (32, 64))])
def test_modified_click_is_one_balanced_batch(button: str, flags: tuple[int, int]) -> None:
    backend = _portable_sendinput_backend(sent=8)
    backend.modified_click(button, ("ctrl", "shift", "alt"))
    [(count, events, _)] = backend._user32.calls
    assert count == 8
    assert [payload["ki"][1:3] for kind, payload in events if kind == 1] == [
        (0x1D, 8), (0x2A, 8), (0x38, 8), (0x38, 10), (0x2A, 10), (0x1D, 10),
    ]
    assert (events[3][1]["mi"][3], events[4][1]["mi"][3]) == flags


@pytest.mark.parametrize(("direction", "flags", "delta"), [
    ("up", 0x0800, 120), ("down", 0x0800, -120),
    ("left", 0x1000, -120), ("right", 0x1000, 120),
])
def test_wheel_step_is_one_signed_notch_inside_modifiers(direction: str, flags: int, delta: int) -> None:
    backend = _portable_sendinput_backend(sent=5)
    backend.wheel_step(direction, ("shift", "alt"))
    [(count, events, _)] = backend._user32.calls
    assert count == 5
    assert events[2][1]["mi"][2:4] == (delta & 0xFFFFFFFF, flags)
    assert [payload["ki"][1:3] for kind, payload in events if kind == 1] == [
        (0x2A, 8), (0x38, 8), (0x38, 10), (0x2A, 10),
    ]


@pytest.mark.parametrize(("stage", "requested"), [("modified_click", 6), ("wheel", 5)])
def test_partial_chord_reports_native_counts_without_retry(stage: str, requested: int) -> None:
    for inserted in range(requested):
        backend = _portable_sendinput_backend(sent=inserted)
        with pytest.raises(ActionDeliveryError) as caught:
            if stage == "wheel":
                backend.wheel_step("right", ("ctrl", "shift"))
            else:
                backend.modified_click("right", ("ctrl", "shift"))
        error = caught.value
        assert (error.stage, error.requested, error.inserted) == (stage, requested, inserted)
        assert len(backend._user32.calls) == 1


@pytest.mark.parametrize("sent", [3])
def test_sendinput_full_count_is_a_success(sent: int) -> None:
    backend = _portable_sendinput_backend(sent=sent)

    backend._send(["one", "two", "three"], stage="key")

    assert backend._user32.calls == [(3, ["one", "two", "three"], 1)]


def test_sendinput_short_count_carries_typed_stage_and_counts() -> None:
    backend = _portable_sendinput_backend(sent=1)

    with pytest.raises(ActionDeliveryError) as exc_info:
        backend._send(["one", "two", "three"], stage="wheel")

    error = exc_info.value
    assert (error.requested, error.inserted, error.stage) == (3, 1, "wheel")
    assert _delivery_status(error)[0] == "INPUT_PARTIAL"


@pytest.mark.parametrize(
    ("integrity", "expected_status"),
    [
        (
            {"injector": "medium", "target": "high", "verdict": "proven"},
            "UIPI_DENIED",
        ),
        (
            {"injector": "medium", "target": "medium", "verdict": "proven"},
            "INPUT_BLOCKED_OR_UIPI",
        ),
        (
            {"injector": "high", "target": "medium", "verdict": "proven"},
            "INPUT_BLOCKED_OR_UIPI",
        ),
        (
            {"injector": "medium", "target": "high", "verdict": "unknown"},
            "INPUT_BLOCKED_OR_UIPI",
        ),
        (
            {"injector": "unavailable", "target": "unavailable", "verdict": "unavailable"},
            "INPUT_BLOCKED_OR_UIPI",
        ),
    ],
)
def test_zero_sendinput_classification_requires_proven_target_higher_integrity(
    integrity: dict[str, str], expected_status: str
) -> None:
    backend = _portable_sendinput_backend(sent=0, integrity=integrity)

    with pytest.raises(ActionDeliveryError) as exc_info:
        backend._send(["event"], stage="mouse")

    error = exc_info.value
    status, evidence = _delivery_status(error)
    assert (error.requested, error.inserted, error.stage) == (1, 0, "mouse")
    assert error.integrity == integrity
    assert evidence["integrity"] == integrity
    assert status == expected_status


def test_integrity_probe_failure_is_explicitly_unavailable_and_sanitized() -> None:
    backend = _portable_sendinput_backend(sent=0)

    def unavailable(_window: int | None) -> dict[str, str]:
        raise OSError("private token failure")

    backend._integrity_probe = unavailable

    with pytest.raises(ActionDeliveryError) as exc_info:
        backend._send(["event"], stage="mouse")

    assert exc_info.value.integrity == {
        "injector": "unavailable",
        "target": "unavailable",
        "verdict": "unavailable",
    }
    assert "private token failure" not in repr(exc_info.value)


def test_unicode_events_emit_documented_down_up_pairs_for_each_utf16_unit() -> None:
    from winact_mcp.backends.win32 import SendInputBackend

    backend = object.__new__(SendInputBackend)
    backend.unicode_available = True
    backend._keyboard_input_type = lambda *values: values
    backend._input_union_type = lambda **values: values
    backend._input_type = lambda input_type, values: (input_type, values)
    captured: list[tuple[list[Any], str]] = []
    backend._send = lambda inputs, *, stage: captured.append((inputs, stage))

    backend.type_text("A😀")

    inputs, stage = captured[0]
    assert stage == "unicode"
    assert [event[1]["ki"][1] for event in inputs] == [
        0x0041,
        0x0041,
        0xD83D,
        0xD83D,
        0xDE00,
        0xDE00,
    ]
    assert [event[1]["ki"][2] for event in inputs] == [
        0x0004,
        0x0006,
        0x0004,
        0x0006,
        0x0004,
        0x0006,
    ]
    assert all(event[1]["ki"][0] == 0 for event in inputs)


def test_unicode_unavailable_raises_typed_unavailable_without_fallback() -> None:
    from winact_mcp.backends.win32 import SendInputBackend

    backend = object.__new__(SendInputBackend)
    backend.unicode_available = False

    with pytest.raises(ActionDeliveryError) as exc_info:
        backend.type_text("sensitive text")

    assert (exc_info.value.status, exc_info.value.stage) == (
        "BACKEND_UNAVAILABLE",
        "unicode",
    )
    assert "sensitive text" not in repr(exc_info.value)


@pytest.mark.parametrize(("style", "attributes", "clear"), [
    (0x80020, (0, 0, 2), True),
    (0x80020, (0, 1, 2), False),
    (0x80020, (0, 0, 1), False),
    (0x80000, (0, 0, 2), False),
    (0x20, (0, 0, 2), False),
    (0x80020, None, False),
])
def test_overlay_requires_both_click_through_and_proven_invisibility(style, attributes, clear):
    class Gui:
        def GetWindowLong(self, hwnd, index):
            assert index == -20
            return style

        def GetLayeredWindowAttributes(self, hwnd):
            if attributes is None:
                raise OSError("per-pixel alpha unavailable")
            return attributes

    backend = PyWin32WindowBackend(module_loader=lambda name: Gui())
    assert backend._transparent_overlay(20) is clear


@pytest.mark.parametrize("active,foreground,owner", [(10, 10, None), (10, 10, 99), (20, 10, None), (10, 20, None)])
def test_capture_query_binds_foreground_queue_to_observed_window(active, foreground, owner):
    from types import SimpleNamespace

    gui = SimpleNamespace(GetForegroundWindow=lambda: foreground)
    backend = PyWin32WindowBackend(module_loader=lambda name: gui)
    backend.__dict__["_foreground_thread_info"] = lambda: SimpleNamespace(hwndActive=active, hwndCapture=owner)
    if active != 10 or foreground != 10:
        with pytest.raises(RuntimeError, match="foreground_changed"):
            backend.mouse_capture_window(10)
    else:
        assert backend.mouse_capture_window(10) == (owner or 0)
