"""Exercise asynchronous close observation through the real window action path."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from winact_mcp.backends.win32 import PyWin32WindowBackend
from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
from winact_mcp.runtime import _action_engine_verify_fn
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools import windows
from winact_mcp.tools.context import ToolContext


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        assert 0 < seconds <= 0.05
        self.sleeps.append(seconds)
        self.now += seconds


class WindowGui:
    """Model a WM_CLOSE queue separately from native state observations."""

    def __init__(
        self,
        clock: Clock,
        *,
        close_delay: float | None = 0.1,
        unavailable: Callable[[float], bool] = lambda _elapsed: False,
    ) -> None:
        self.clock = clock
        self.close_delay = close_delay
        self.unavailable = unavailable
        self.posted_at: float | None = None
        self.posts: list[tuple[int, int, int, int]] = []
        self.sends: list[tuple[int, int, int, int]] = []
        self.activations: list[int] = []
        self.observations: list[float] = []

    def IsWindow(self, hwnd: int) -> bool:
        assert hwnd == 100
        self.observations.append(self.clock.now)
        if self.posted_at is None:
            return True
        elapsed = self.clock.now - self.posted_at
        if self.unavailable(elapsed):
            raise RuntimeError("state temporarily unavailable")
        return self.close_delay is None or elapsed < self.close_delay

    def IsWindowVisible(self, hwnd: int) -> bool:
        return True

    def IsIconic(self, hwnd: int) -> bool:
        return False

    def GetWindowPlacement(self, hwnd: int) -> tuple[Any, ...]:
        return (0, 1, (0, 0), (0, 0), (0, 0, 640, 480))

    def GetForegroundWindow(self) -> int:
        return 100

    def GetWindowText(self, hwnd: int) -> str:
        return "Synthetic window"

    def GetWindowRect(self, hwnd: int) -> tuple[int, int, int, int]:
        return (0, 0, 640, 480)

    def WindowFromPoint(self, point: tuple[int, int]) -> int:
        return 100

    def SetForegroundWindow(self, hwnd: int) -> None:
        self.activations.append(hwnd)

    def PostMessage(self, hwnd: int, message: int, wparam: int, lparam: int) -> None:
        self.posts.append((hwnd, message, wparam, lparam))
        self.posted_at = self.clock.now

    def SendMessage(self, hwnd: int, message: int, wparam: int, lparam: int) -> None:
        self.sends.append((hwnd, message, wparam, lparam))
        self.posted_at = self.clock.now
        self.close_delay = 0.0


def window_context(
    gui: WindowGui, *, api: Any = None, event: Any = None, process: Any = None,
) -> tuple[ToolContext, PyWin32WindowBackend]:
    modules = {
        "win32gui": gui,
        "win32process": process or SimpleNamespace(GetWindowThreadProcessId=lambda _hwnd: (1, 123)),
        "win32api": api,
        "win32event": event,
    }
    backend = PyWin32WindowBackend(module_loader=modules.__getitem__)
    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)),
        resolver=object(),
        target_guard=TargetGuard(active_window_fn=backend.active_window, hit_test_fn=backend.hit_test),
        registry=HeldInputRegistry(),
        verify_fn=_action_engine_verify_fn,
        clock=gui.clock.monotonic,
        sleep_fn=gui.clock.sleep,
    )
    return ToolContext(
        backends={"windows": backend, "action_engine": engine},
        policy=SimpleNamespace(allow_tool=lambda _tool, _arguments: True),
    ), backend


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    monkeypatch.setattr("winact_mcp.backends.win32._process_basename", lambda pid: "editor.exe")
    return Clock()


def assert_posted_once(gui: WindowGui) -> None:
    assert gui.posts == [(100, 0x0010, 0, 0)]
    assert gui.sends == []


def test_close_waits_for_posted_message_without_redelivering(clock: Clock) -> None:
    gui = WindowGui(clock)
    context, _backend = window_context(gui)

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "COMPLETED"
    assert result.data["evidence"]["after"] == {"hwnd": 100, "exists": False}
    assert result.data["evidence"]["verdict"]["matched"] is True
    assert 0.1 <= clock.now <= 0.5
    assert_posted_once(gui)


def test_close_timeout_preserves_a_still_existing_window(clock: Clock) -> None:
    gui = WindowGui(clock, close_delay=None)
    context, _backend = window_context(gui)

    result = windows.window_close(context, 100, force=True)

    assert result.status == "error"
    assert result.data["action_status"] == "VERIFICATION_FAILED"
    assert result.data["evidence"]["after"]["exists"] is True
    assert result.data["evidence"]["delivery_completed"] is True
    assert result.data["request_status"] == "delivered"
    assert result.data["window_state"] == "present"
    assert result.data["process_state"] == "unknown"
    assert clock.now == pytest.approx(0.5)
    assert_posted_once(gui)


def test_close_recovers_from_unavailable_observations(clock: Clock) -> None:
    gui = WindowGui(clock, unavailable=lambda elapsed: 0.025 <= elapsed < 0.1)
    context, _backend = window_context(gui)

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "COMPLETED"
    assert result.data["evidence"]["after"] == {"hwnd": 100, "exists": False}
    assert 0.1 <= clock.now <= 0.5
    assert_posted_once(gui)


def test_close_with_sustained_unavailable_evidence_stays_unverified(clock: Clock) -> None:
    gui = WindowGui(clock, unavailable=lambda _elapsed: True)
    context, _backend = window_context(gui)

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "UNVERIFIED"
    assert result.data["evidence"]["after"] == {"verification": "unavailable"}
    assert result.data["evidence"]["verdict"]["matched"] is None
    assert result.data["request_status"] == "delivered"
    assert result.data["window_state"] == "unknown"
    assert clock.now == pytest.approx(0.5)
    assert_posted_once(gui)


def test_close_that_is_already_observed_needs_no_wait(clock: Clock) -> None:
    gui = WindowGui(clock, close_delay=0.0)
    context, _backend = window_context(gui)

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "COMPLETED"
    assert clock.sleeps == []
    assert_posted_once(gui)


def test_close_preserves_valid_delivery_observation_without_a_provider(
    clock: Clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gui = WindowGui(clock, close_delay=0.0)
    context, backend = window_context(gui)
    native_state = backend.window_state

    def deliver(hwnd: int, **_kwargs: Any) -> dict[str, Any]:
        gui.PostMessage(hwnd, 0x0010, 0, 0)
        return {"window": native_state(hwnd)}

    monkeypatch.setattr(backend, "window_state", None)
    monkeypatch.setattr(backend, "window_op", deliver)

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "COMPLETED"
    assert result.data["evidence"]["after"] == {"hwnd": 100, "exists": False}
    assert result.data["window_state"] == "absent"
    assert clock.sleeps == []
    assert_posted_once(gui)


def test_unavailable_first_verification_does_not_reuse_delivery_state(clock: Clock) -> None:
    gui = WindowGui(clock, close_delay=0.0)
    context, backend = window_context(gui)
    native_state = backend.window_state
    reads = 0

    def observe(hwnd: int) -> dict[str, Any]:
        nonlocal reads
        reads += 1
        if reads > 2:
            raise RuntimeError("dedicated provider became unavailable")
        return native_state(hwnd)

    backend.window_state = observe  # type: ignore[method-assign]

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "UNVERIFIED"
    assert result.data["evidence"]["after"] == {"verification": "unavailable"}
    assert result.data["window_state"] == "unknown"
    assert clock.now == pytest.approx(0.5)
    assert_posted_once(gui)


def test_close_does_not_replace_last_unavailable_read_with_stale_success(clock: Clock) -> None:
    gui = WindowGui(clock, close_delay=None, unavailable=lambda elapsed: elapsed > 0)
    context, backend = window_context(gui)
    native_op = backend.window_op

    def deliver(hwnd: int, *, op: str, force: bool = False) -> dict[str, Any]:
        delivered = native_op(hwnd, op=op, force=force)
        delivered["after"] = {"hwnd": hwnd, "exists": False}
        return delivered

    backend.window_op = deliver  # type: ignore[method-assign]

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "UNVERIFIED"
    assert result.data["evidence"]["after"] == {"verification": "unavailable"}
    assert clock.now == pytest.approx(0.5)
    assert_posted_once(gui)


@pytest.mark.parametrize(
    ("wait_result", "expected"),
    [(0, "exited"), (258, "still_running"), (0xFFFFFFFF, "unknown"), (OSError("private"), "unknown")],
)
def test_close_tracks_original_process_independently_of_window(
    clock: Clock, wait_result: int | OSError, expected: str,
) -> None:
    gui = WindowGui(clock)
    original = Mock()

    def open_process(access: int, inherit: bool, pid: int) -> Any:
        assert not gui.posts
        assert (access, inherit, pid) == (0x00100000, False, 123)
        return original

    def wait(process: object, timeout: int) -> int:
        assert process is original
        assert gui.posts and clock.now == pytest.approx(0.1)
        assert timeout == 400
        if isinstance(wait_result, OSError):
            raise wait_result
        return wait_result

    api = SimpleNamespace(OpenProcess=Mock(side_effect=open_process))
    event = SimpleNamespace(WAIT_OBJECT_0=0, WAIT_TIMEOUT=258, WaitForSingleObject=Mock(side_effect=wait))
    context, _ = window_context(gui, api=api, event=event)

    result = windows.window_close(context, 100)

    assert result.data["status"] == "COMPLETED"
    assert result.data["request_status"] == "delivered"
    assert result.data["window_state"] == "absent"
    assert result.data["process_state"] == expected
    api.OpenProcess.assert_called_once()
    event.WaitForSingleObject.assert_called_once_with(original, 400)
    original.Close.assert_called_once_with()
    assert "private" not in result.text
    assert_posted_once(gui)


@pytest.mark.parametrize("hwnd", [0, -1, 0xFFFF])
def test_close_never_addresses_a_thread_queue_or_broadcast(clock: Clock, hwnd: int) -> None:
    gui = WindowGui(clock)
    context, _ = window_context(gui)

    result = windows.window_close(context, hwnd, force=True)

    assert result.error == "invalid_hwnd"
    assert gui.posts == gui.sends == []


def test_process_open_denied_cannot_imply_process_exit(clock: Clock) -> None:
    gui = WindowGui(clock)
    api = SimpleNamespace(OpenProcess=Mock(side_effect=PermissionError("private")))
    context, _ = window_context(gui, api=api)

    result = windows.window_close(context, 100, force=True)

    assert result.data["status"] == "COMPLETED"
    assert result.data["window_state"] == "absent"
    assert result.data["process_state"] == "unknown"
    api.OpenProcess.assert_called_once_with(0x00100000, False, 123)
    assert "private" not in result.text
    assert_posted_once(gui)


def test_close_process_wait_does_not_extend_window_deadline(clock: Clock) -> None:
    gui = WindowGui(clock, close_delay=None)
    original = Mock()
    event = SimpleNamespace(WAIT_OBJECT_0=0, WAIT_TIMEOUT=258, WaitForSingleObject=Mock(return_value=258))
    context, _ = window_context(gui, api=SimpleNamespace(OpenProcess=lambda *_: original), event=event)

    result = windows.window_close(context, 100, force=True)

    assert result.error == "verification_failed"
    assert result.data["window_state"] == "present"
    assert result.data["process_state"] == "still_running"
    event.WaitForSingleObject.assert_called_once_with(original, 0)
    original.Close.assert_called_once_with()
    assert_posted_once(gui)


def test_failed_close_request_can_coincide_with_window_and_process_exit(
    clock: Clock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    gui = WindowGui(clock, close_delay=0)
    original = Mock()
    event = SimpleNamespace(WAIT_OBJECT_0=0, WAIT_TIMEOUT=258, WaitForSingleObject=Mock(return_value=0))
    context, _ = window_context(gui, api=SimpleNamespace(OpenProcess=lambda *_: original), event=event)
    post = gui.PostMessage

    def failed_post(*args: int) -> None:
        post(*args)
        raise OSError("private")

    monkeypatch.setattr(gui, "PostMessage", failed_post)

    result = windows.window_close(context, 100, force=True)

    assert result.status == "unavailable"
    assert result.error == "action_delivery_failed"
    assert result.data["evidence"]["delivery_completed"] is False
    assert result.data["request_status"] == "failed"
    assert result.data["window_state"] == "absent"
    assert result.data["process_state"] == "exited"
    event.WaitForSingleObject.assert_called_once_with(original, 500)
    original.Close.assert_called_once_with()
    assert "private" not in result.text
    assert_posted_once(gui)


def test_changed_owner_during_process_open_refuses_close(clock: Clock) -> None:
    gui = WindowGui(clock)
    original = Mock()
    process = SimpleNamespace(GetWindowThreadProcessId=lambda _hwnd: (1, 123))

    def open_process(*_args: Any) -> Any:
        process.GetWindowThreadProcessId = lambda _hwnd: (2, 456)
        return original

    context, _ = window_context(gui, api=SimpleNamespace(OpenProcess=open_process), process=process)

    result = windows.window_close(context, 100, force=True)

    assert result.error == "target_mismatch"
    assert result.data["request_status"] == "not_attempted"
    assert result.data["process_state"] == "unknown"
    assert gui.posts == gui.sends == []
    original.Close.assert_called_once_with()


def test_already_satisfied_activation_needs_only_one_postcondition_observation(clock: Clock) -> None:
    gui = WindowGui(clock)
    context, _backend = window_context(gui)

    result = windows.window_activate(context, 100)

    assert result.data["status"] == "COMPLETED"
    assert gui.activations == [100]
    assert gui.observations == [0.0, 0.0]
    assert clock.sleeps == []
    assert gui.posts == []
