"""Window routing must not confuse screen coverage with actual input ownership."""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from winact_mcp.backends import win32
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.tools import windows
from winact_mcp.tools.context import ToolContext


class Desktop:
    def __init__(self):
        self.foreground = 10
        self.hit = 11
        self.captured = 0
        self.overlay_alpha = 0
        self.overlay_style = 0x80020
        self.minimized = set()
        self.pids = {10: 1, 11: 1, 20: 2}
        self.SetForegroundWindow = Mock()

    def GetAncestor(self, hwnd, flag):
        assert flag == 2
        return 10 if hwnd == 11 else hwnd

    def GetWindow(self, hwnd, flag):
        return {0: 20, 2: 10, 3: 20}[flag]

    def GetLayeredWindowAttributes(self, hwnd):
        return 0, self.overlay_alpha, 2

    def GetWindowLong(self, hwnd, index):
        return self.overlay_style

    def GetForegroundWindow(self):
        return self.foreground

    def WindowFromPoint(self, point):
        assert point == (-87, 20)
        return self.hit

    def GetCursorPos(self):
        return (-87, 20)

    def IsWindow(self, hwnd):
        return hwnd in self.pids

    def IsWindowVisible(self, hwnd):
        return self.IsWindow(hwnd)

    def IsIconic(self, hwnd):
        return hwnd in self.minimized

    def GetWindowRect(self, hwnd):
        return (-100, 10, 0, 100)

    def GetWindowText(self, hwnd):
        return {10: "Target", 11: "Control", 20: "Overlay"}[hwnd]

    def GetWindowThreadProcessId(self, hwnd):
        return (1, self.pids[hwnd])

    def EnumWindows(self, callback, _):
        for hwnd in (20, 10):
            callback(hwnd, None)

    def queue(self):
        return SimpleNamespace(hwndActive=self.foreground, hwndFocus=11, hwndCapture=self.captured)


@pytest.fixture
def desktop(monkeypatch):
    gui = Desktop()
    backend = win32.PyWin32WindowBackend(module_loader=lambda _: gui)
    monkeypatch.setattr(win32, "_process_basename", lambda pid: f"app{pid}.exe")
    backend.__dict__["_foreground_thread_info"] = gui.queue
    return gui, backend


@pytest.mark.parametrize(("alpha", "style", "hit", "capture", "obstruction", "recipient", "source"), [
    (0, 0x80020, 11, 0, None, 11, "point_hit"),
    (255, 0x80020, 11, 0, 20, 11, "point_hit"),
    (255, 0, 20, 0, 20, 20, "point_hit"),
    (0, 0x80020, 11, 20, None, 20, "mouse_capture"),
])
def test_visual_and_mouse_routes_are_independent(desktop, alpha, style, hit, capture, obstruction, recipient, source):
    gui, backend = desktop
    gui.overlay_alpha, gui.overlay_style, gui.hit, gui.captured = alpha, style, hit, capture
    result = windows.window_routing(ToolContext(backends={"windows": backend}), 10)

    assert result.status == "ok"
    evidence = result.data
    assert evidence["point"] == {"x": -87, "y": 20}
    assert evidence["foreground"]["hwnd"] == 10 and evidence["keyboard_focus"]["hwnd"] == 11
    assert evidence["point_hit"]["hwnd"] == hit
    assert evidence["mouse"]["recipient"]["hwnd"] == recipient
    assert evidence["mouse"]["source"] == source
    assert evidence["mouse"]["targets_window"] is (recipient == 11)
    if obstruction is None:
        assert evidence["visual"] == {"status": "clear", "blocker": None}
        assert backend.point_obstruction(10, (-87, 20)) is None
    else:
        assert evidence["visual"]["status"] == "possibly_obscured"
        assert evidence["visual"]["blocker"]["hwnd"] == obstruction
        assert backend.point_obstruction(10, (-87, 20)) == {"hwnd": obstruction, "process_id": 2}
    gui.SetForegroundWindow.assert_not_called()


def test_unavailable_queue_does_not_relabel_point_hit_as_recipient(desktop):
    gui, backend = desktop
    backend.__dict__["_foreground_thread_info"] = Mock(side_effect=OSError("unavailable"))

    result = backend.window_routing(10, -87, 20)

    assert result["point_hit"]["hwnd"] == gui.hit
    assert result["keyboard_focus"] is None
    assert result["mouse"]["recipient"] is None and result["mouse"]["source"] == "unknown"


def test_minimized_target_is_neither_discovered_nor_activated(desktop):
    gui, backend = desktop
    gui.minimized.add(10)
    context = ToolContext(backends={"windows": backend})

    assert [row["hwnd"] for row in backend.list_windows()] == [20]
    assert windows.active_window(context).error == "window_minimized"
    assert windows.window_routing(context, 10).data["target_status"] == "minimized"
    result = windows.window_activate(context, 10)
    assert result.error == "window_minimized" and "Restore" in result.data["next_step"]
    gui.SetForegroundWindow.assert_not_called()


def test_same_pid_replacement_does_not_retarget_existing_lease(desktop):
    gui, backend = desktop
    gui.foreground = gui.hit = 20
    gui.pids[20] = gui.pids[10]
    lease = ControlLeaseManager()
    context = ToolContext(backends={"windows": backend, "control_lease": lease})
    queued = lease.enqueue(owner="operator", ttl_ms=5000, target=(10, 1), queue_ttl_ms=5000)
    claimed = lease.claim_request(queued["queue"]["token"], lambda *_: True, lambda: True)

    result = windows.window_activate(context, 20, claimed["lease"]["token"])

    assert result.error == "target_mismatch"
    assert result.data["lease_target"] == {"hwnd": 10, "process_id": 1}
    assert lease.frame_error(20, 1, float("inf")) == "target_mismatch"
    assert backend.window_routing(10)["same_pid_different_hwnd"] is True
    gui.SetForegroundWindow.assert_not_called()
