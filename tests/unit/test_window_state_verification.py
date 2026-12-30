"""Portable coverage for real window plans, observations, and verification."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from winact_mcp.backends.win32 import PyWin32WindowBackend
from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
from winact_mcp.core.verification import evaluate_condition
from winact_mcp.runtime import _action_engine_verify_fn
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools import windows
from winact_mcp.tools.context import ToolContext


@pytest.fixture(autouse=True)
def process_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("winact_mcp.backends.win32._process_basename", lambda pid: "editor.exe")


@pytest.mark.parametrize(
    ("operation", "state"),
    [
        ("foreground", {"exists": True, "visible": True, "minimized": False, "foreground": True}),
        ("minimize", {"exists": True, "minimized": True}),
        ("restore", {"exists": True, "visible": True, "minimized": False, "maximized": False}),
        ("restore", {"exists": True, "visible": True, "minimized": False, "maximized": True}),
        ("maximize", {"exists": True, "visible": True, "minimized": False, "maximized": True}),
        ("close", {"exists": False}),
    ],
)
def test_window_postcondition_matches_expected_state_even_when_already_satisfied(
    operation: str, state: dict[str, Any]
) -> None:
    observed = {"hwnd": 100, **state}
    result = evaluate_condition(
        "window_state", operation=operation, hwnd=100, before=observed, after=observed
    )
    assert result["matched"] is True


@pytest.mark.parametrize(
    ("operation", "state"),
    [
        ("foreground", {"exists": True, "visible": True, "minimized": False, "foreground": False}),
        ("restore", {"exists": True, "visible": True, "minimized": True, "maximized": False}),
        ("maximize", {"exists": True, "visible": True, "minimized": False, "maximized": False}),
        ("close", {"exists": True, "visible": False}),
    ],
)
def test_window_postcondition_rejects_wrong_state(
    operation: str, state: dict[str, Any]
) -> None:
    result = evaluate_condition(
        "window_state", operation=operation, hwnd=100, after={"hwnd": 100, **state}
    )
    assert result["matched"] is False


@pytest.mark.parametrize(
    "observed",
    [None, {}, {"verification": "unavailable"}, {"hwnd": 100, "visible": True},
     {"hwnd": 100, "exists": True, "visible": True, "minimized": False, "foreground": "yes"}],
)
def test_window_postcondition_does_not_turn_missing_or_invalid_evidence_into_success(
    observed: Any,
) -> None:
    result = evaluate_condition(
        "window_state", operation="foreground", hwnd=100, after=observed
    )
    assert result["matched"] is None


def test_window_postcondition_does_not_accept_another_window() -> None:
    result = evaluate_condition(
        "window_state", operation="foreground", hwnd=100,
        after={"hwnd": 200, "exists": True, "visible": True, "minimized": False, "foreground": True},
    )
    assert result["matched"] is False


def test_runtime_verifier_preserves_window_operation_and_target() -> None:
    verdict = _action_engine_verify_fn(
        None,
        {"hwnd": 100, "exists": True, "visible": True, "minimized": False, "foreground": True},
        {"kind": "window_state", "operation": "foreground", "hwnd": 100},
    )
    assert verdict["matched"] is True


class WindowGui:
    """pywin32 boundary without the unexported IsZoomed API."""

    def __init__(self, *, apply_activation: bool = True) -> None:
        self.states = {
            100: {"visible": True, "minimized": True, "maximized": False},
            200: {"visible": True, "minimized": False, "maximized": False},
        }
        self.foreground = 200
        self.calls: list[tuple[str, int]] = []
        self.apply_activation = apply_activation
        self.placement_flags = 0

    def IsWindow(self, hwnd: int) -> bool:
        return hwnd in self.states

    def IsWindowVisible(self, hwnd: int) -> bool:
        return self.states[hwnd]["visible"]

    def IsIconic(self, hwnd: int) -> bool:
        return self.states[hwnd]["minimized"]

    def GetWindowPlacement(self, hwnd: int) -> tuple[Any, ...]:
        state = self.states[hwnd]
        show_cmd = 2 if state["minimized"] else 3 if state["maximized"] else 1
        return self.placement_flags, show_cmd, (-1, -1), (-1, -1), (0, 0, 800, 600)

    def GetForegroundWindow(self) -> int:
        return self.foreground

    def GetWindowText(self, hwnd: int) -> str:
        if hwnd not in self.states:
            raise RuntimeError("destroyed window has no title")
        return "Synthetic window"

    def GetWindowRect(self, hwnd: int) -> tuple[int, int, int, int]:
        return (0, 0, 800, 600)

    def WindowFromPoint(self, point: tuple[int, int]) -> int:
        return self.foreground

    def SetForegroundWindow(self, hwnd: int) -> None:
        self.calls.append(("foreground", hwnd))
        if self.apply_activation:
            self.foreground = hwnd

    def ShowWindow(self, hwnd: int, command: int) -> None:
        self.calls.append(({6: "minimize", 9: "restore", 3: "maximize"}[command], hwnd))
        self.states[hwnd] = {
            "visible": True, "minimized": command == 6, "maximized": command == 3,
        }

    def PostMessage(self, hwnd: int, message: int, wparam: int, lparam: int) -> None:
        assert (message, wparam, lparam) == (0x0010, 0, 0)
        self.calls.append(("close", hwnd))
        del self.states[hwnd]


class ObservationClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert seconds > 0
        self.sleeps.append(seconds)
        self.now += seconds


class DeferredWindowGui(WindowGui):
    """Dispatch once, with native state becoming observable independently later."""

    def __init__(
        self,
        clock: ObservationClock,
        *,
        delay: float | None = 0.1,
        unavailable: Callable[[float], bool] = lambda _elapsed: False,
    ) -> None:
        super().__init__()
        self.clock = clock
        self.delay = delay
        self.unavailable = unavailable
        self.dispatched_at: float | None = None
        self.pending: tuple[str, int] | None = None

    def IsWindow(self, hwnd: int) -> bool:
        if self.dispatched_at is not None:
            elapsed = self.clock.now - self.dispatched_at
            if self.unavailable(elapsed):
                raise OSError("native observation unavailable")
            if self.pending is not None and self.delay is not None and elapsed >= self.delay:
                operation, target = self.pending
                if operation == "foreground":
                    self.foreground = target
                else:
                    self.states[target] = {
                        "visible": True,
                        "minimized": operation == "minimize",
                        "maximized": operation == "maximize",
                    }
                self.pending = None
        return super().IsWindow(hwnd)

    def _dispatch(self, operation: str, hwnd: int) -> None:
        self.calls.append((operation, hwnd))
        self.dispatched_at = self.clock.now
        self.pending = operation, hwnd

    def SetForegroundWindow(self, hwnd: int) -> None:
        self._dispatch("foreground", hwnd)

    def ShowWindow(self, hwnd: int, command: int) -> None:
        self._dispatch({6: "minimize", 9: "restore", 3: "maximize"}[command], hwnd)


def window_context(
    gui: WindowGui, *, clock: ObservationClock | None = None,
) -> tuple[ToolContext, PyWin32WindowBackend]:
    process = SimpleNamespace(GetWindowThreadProcessId=lambda _hwnd: (1, 123))
    backend = PyWin32WindowBackend(
        module_loader=lambda name: gui if name == "win32gui" else process,
    )
    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)),
        resolver=object(),
        target_guard=TargetGuard(active_window_fn=backend.active_window, hit_test_fn=backend.hit_test),
        registry=HeldInputRegistry(),
        verify_fn=_action_engine_verify_fn,
        **({"clock": clock.monotonic, "sleep_fn": clock.sleep} if clock is not None else {}),
    )
    return ToolContext(
        backends={"windows": backend, "action_engine": engine},
        policy=SimpleNamespace(allow_tool=lambda _tool, _arguments: True),
    ), backend


@pytest.mark.parametrize(
    ("handler", "operation"),
    [(windows.window_activate, "foreground"), (windows.window_restore, "restore"),
     (windows.window_minimize, "minimize"), (windows.window_maximize, "maximize"),
     (windows.window_close, "close")],
)
def test_real_window_plan_completes_when_observed_postcondition_matches(
    handler: Any, operation: str,
) -> None:
    gui = WindowGui()
    if operation == "foreground":
        gui.states[100]["minimized"] = False
    context, _backend = window_context(gui)

    result = handler(context, 100)

    assert result.status == "ok"
    assert result.data["status"] == "COMPLETED"
    assert result.data["evidence"]["verdict"]["matched"] is True
    assert gui.calls == [(operation, 100)]


def test_activation_that_does_not_reach_foreground_is_a_verification_failure() -> None:
    gui = WindowGui(apply_activation=False)
    gui.states[100]["minimized"] = False
    context, _backend = window_context(gui)

    result = windows.window_activate(context, 100)

    assert result.status == "error"
    assert result.error == "verification_failed"
    assert result.data["action_status"] == "VERIFICATION_FAILED"
    assert result.data["evidence"]["delivery_attempted"] is True
    assert result.data["evidence"]["delivery_completed"] is True
    assert result.data["evidence"]["after"]["foreground"] is False
    assert gui.calls == [("foreground", 100)]


@pytest.mark.parametrize(
    ("handler", "operation", "minimized", "maximized", "foreground"),
    [(windows.window_activate, "foreground", False, False, True),
     (windows.window_foreground, "foreground", False, False, True),
     (windows.window_restore, "restore", False, False, False),
     (windows.window_minimize, "minimize", True, False, False),
     (windows.window_maximize, "maximize", False, True, False)],
)
def test_window_actions_wait_for_delayed_state_without_redelivering(
    handler: Any, operation: str, minimized: bool, maximized: bool, foreground: bool,
) -> None:
    clock = ObservationClock()
    gui = DeferredWindowGui(clock)
    if operation in {"foreground", "minimize"}:
        gui.states[100]["minimized"] = False
    context, _backend = window_context(gui, clock=clock)

    result = handler(context, 100)

    assert result.status == "ok"
    assert result.data["status"] == "COMPLETED"
    assert result.data["evidence"]["verdict"]["matched"] is True
    assert result.data["evidence"]["after"] == {
        "hwnd": 100, "exists": True, "visible": True,
        "minimized": minimized, "maximized": maximized, "foreground": foreground,
    }
    assert 0.1 <= clock.now <= 0.5
    assert gui.calls == [(operation, 100)]


def test_activation_timeout_keeps_observed_failure_without_reactivation() -> None:
    clock = ObservationClock()
    gui = DeferredWindowGui(clock, delay=None)
    gui.states[100]["minimized"] = False
    context, _backend = window_context(gui, clock=clock)

    result = windows.window_activate(context, 100)

    assert result.status == "error"
    assert result.data["action_status"] == "VERIFICATION_FAILED"
    assert result.data["evidence"]["after"]["foreground"] is False
    assert result.data["evidence"]["delivery_completed"] is True
    assert clock.now == pytest.approx(0.5)
    assert gui.calls == [("foreground", 100)]


@pytest.mark.parametrize("winerror,expected", [(0, "foreground_request_refused"), (1400, "action_delivery_failed")])
def test_activation_reports_native_refusal_without_retry_or_input(winerror: int, expected: str) -> None:
    class WinError(Exception):
        funcname = "SetForegroundWindow"

    class RefusingGui(WindowGui):
        def SetForegroundWindow(self, hwnd: int) -> None:
            self.calls.append(("foreground", hwnd))
            failure = WinError()
            failure.winerror = winerror
            raise failure

    gui = RefusingGui()
    gui.states[100]["minimized"] = False
    context, _ = window_context(gui)
    result = windows.window_activate(context, 100)
    assert result.error == expected and result.status == "unavailable"
    if winerror == 0:
        assert result.data["target_state"]["foreground"] is False
        assert result.data["action_status"] == "FOREGROUND_REQUEST_REFUSED"
    assert gui.foreground == 200 and gui.calls == [("foreground", 100)]


def test_activation_recovers_from_temporarily_unavailable_native_state() -> None:
    clock = ObservationClock()
    gui = DeferredWindowGui(clock, unavailable=lambda elapsed: 0.025 <= elapsed < 0.1)
    gui.states[100]["minimized"] = False
    context, _backend = window_context(gui, clock=clock)

    result = windows.window_activate(context, 100)

    assert result.data["status"] == "COMPLETED"
    assert result.data["evidence"]["after"]["foreground"] is True
    assert 0.1 <= clock.now <= 0.5
    assert gui.calls == [("foreground", 100)]


def test_activation_does_not_reuse_stale_delivery_success_after_unavailable_read() -> None:
    clock = ObservationClock()
    gui = DeferredWindowGui(clock, delay=None, unavailable=lambda elapsed: elapsed > 0)
    gui.states[100]["minimized"] = False
    context, backend = window_context(gui, clock=clock)
    native_op = backend.window_op

    def deliver(hwnd: int, *, op: str, force: bool = False) -> dict[str, Any]:
        delivered = native_op(hwnd, op=op, force=force)
        delivered["after"] = {
            "hwnd": hwnd, "exists": True, "visible": True,
            "minimized": False, "foreground": True,
        }
        return delivered

    backend.window_op = deliver  # type: ignore[method-assign]

    result = windows.window_activate(context, 100)

    assert result.data["status"] == "UNVERIFIED"
    assert result.data["evidence"]["after"] == {"verification": "unavailable"}
    assert result.data["evidence"]["verdict"]["matched"] is None
    assert clock.now == pytest.approx(0.5)
    assert gui.calls == [("foreground", 100)]


def test_window_backend_observes_existence_and_foreground_without_reading_title() -> None:
    gui = WindowGui()
    _context, backend = window_context(gui)

    observed = backend.window_state(100)

    assert observed == {
        "hwnd": 100, "exists": True, "visible": True, "minimized": True,
        "maximized": False, "foreground": False,
    }
    del gui.states[100]
    assert backend.window_state(100) == {"hwnd": 100, "exists": False}


def test_window_tools_keep_the_observation_that_was_verified() -> None:
    gui = WindowGui()
    gui.states[100]["minimized"] = False
    context, backend = window_context(gui)
    observations: list[int] = []
    native_state = getattr(backend, "window_state", lambda hwnd: {"hwnd": hwnd})

    def observe(hwnd: int) -> dict[str, Any]:
        observations.append(hwnd)
        if len(observations) > 2:
            raise RuntimeError("later observation unavailable")
        return native_state(hwnd)

    backend.window_state = observe  # type: ignore[method-assign]
    result = windows.window_activate(context, 100)

    assert result.data["status"] == "COMPLETED"
    assert observations == [100, 100]


def test_window_observation_rejects_backend_state_for_a_different_target() -> None:
    gui = WindowGui()
    context, backend = window_context(gui)
    backend.window_state = lambda _hwnd: {  # type: ignore[method-assign]
        "hwnd": 200, "exists": True, "visible": True, "minimized": False,
        "foreground": True,
    }
    backend.window_op = lambda *_args, **_kwargs: {}  # type: ignore[method-assign]

    result = windows.window_activate(context, 100)

    assert result.data["status"] == "UNVERIFIED"
    assert result.data["evidence"]["verdict"]["matched"] is None


@pytest.mark.parametrize(
    ("minimized", "maximized", "flags", "expected_maximized"),
    [(False, False, 0, False), (False, True, 0, True),
     (True, False, 0, False), (True, True, 2, False)],
)
def test_window_state_uses_current_placement_not_restore_to_maximized_flag(
    minimized: bool, maximized: bool, flags: int, expected_maximized: bool,
) -> None:
    gui = WindowGui()
    gui.states[100].update(minimized=minimized, maximized=maximized)
    gui.placement_flags = flags
    _, backend = window_context(gui)

    observed = backend.window_state(100)

    assert observed["minimized"] is minimized
    assert observed["maximized"] is expected_maximized


def test_window_metadata_reports_maximized_using_supported_pywin32_api() -> None:
    gui = WindowGui()
    gui.states[200]["maximized"] = True
    _, backend = window_context(gui)

    assert backend.active_window()["maximized"] is True


def test_failed_placement_query_does_not_fabricate_normal_window_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gui = WindowGui()
    context, backend = window_context(gui)

    def fail_placement(_hwnd: int) -> None:
        raise OSError("window placement unavailable")

    monkeypatch.setattr(gui, "GetWindowPlacement", fail_placement)

    with pytest.raises(OSError, match="window placement unavailable"):
        backend.window_state(100)
    assert windows._window_observation(context, 100) is None
