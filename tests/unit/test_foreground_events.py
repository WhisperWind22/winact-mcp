"""Drive the hook's Win32 adapter and synchronization with a synthetic queue."""

from queue import Empty, Queue
from threading import get_ident
from types import SimpleNamespace

import pytest

from winact_mcp.backends import foreground_events as events


class DesktopAPI:
    def __init__(self, monkeypatch, *, install=True):
        self.messages = Queue()
        self.install = install
        self.activity = []
        self.post_available = True
        self.events_after_fence = []
        self.callback = None
        self.user = SimpleNamespace(
            SetWinEventHook=lambda *args: self.set_hook(*args),
            UnhookWinEvent=lambda hook: self.unhook(hook),
            PeekMessageW=lambda *args: self.peek_message(*args),
            GetMessageW=lambda *args: self.get_message(*args),
            DispatchMessageW=lambda *_: 0,
            PostThreadMessageW=lambda *args: self.post(*args),
        )
        kernel = SimpleNamespace(GetCurrentThreadId=lambda: get_ident())
        monkeypatch.setattr(events.ctypes, "WinDLL", lambda name, **_: self.user if name == "user32" else kernel,
                            raising=False)
        monkeypatch.setattr(events.ctypes, "WINFUNCTYPE", lambda *_: (lambda callback: callback), raising=False)

    def set_hook(self, first, last, module, callback, pid, thread, flags):
        assert first == last == 3 and (module, pid, thread, flags) == (None, 0, 0, 0)
        self.activity.append(("set", get_ident()))
        self.callback = callback
        return 42 if self.install else 0

    def unhook(self, hook):
        assert hook == 42
        self.activity.append(("unhook", get_ident()))
        return 1

    def pump_foreground(self, message, value):
        if message != 3:
            return False
        self.callback(42, 3, value, 0, 0, 0, 0)
        return True

    def get_message(self, ref, *_):
        while True:
            message, value = self.messages.get(timeout=2)
            if self.pump_foreground(message, value):
                continue
            if message in (-1, events._QUIT):
                return -1 if message == -1 else 0
            ref._obj.message, ref._obj.wParam = message, value
            return 1

    def peek_message(self, ref, _hwnd, _low, _high, remove):
        if not remove:
            return 0
        for hwnd in self.events_after_fence:
            self.pump_foreground(3, hwnd)
        self.events_after_fence.clear()
        while True:
            try:
                message, value = self.messages.get_nowait()
            except Empty:
                return 0
            if not self.pump_foreground(message, value):
                ref._obj.message, ref._obj.wParam = message, value
                return 1

    def post(self, tid, code, value, zero):
        assert tid == self.activity[0][1] and zero == 0
        if not self.post_available:
            return 0
        self.messages.put((code, value))
        return 1


def test_foreground_fence_counts_round_trip_and_disposes_on_install_thread(monkeypatch):
    api = DesktopAPI(monkeypatch)
    monitor = events.ForegroundEvents()
    try:
        assert monitor.generation() == 0
        api.events_after_fence.extend((20, 10))
        assert monitor.generation() == 2
        api.post_available = False
        assert monitor.generation() is None
        api.post_available = True
        assert monitor.generation() != 2
    finally:
        monitor.close()
    assert monitor.generation() is None
    assert api.activity == [("set", api.activity[0][1]), ("unhook", api.activity[0][1])]
    assert api.activity[0][1] != get_ident()


@pytest.mark.parametrize("install", [False, True])
def test_focus_hook_failure_returns_no_generation(monkeypatch, install):
    api = DesktopAPI(monkeypatch, install=install)
    if install:
        api.messages.put((-1, 0))
    monitor = events.ForegroundEvents()
    try:
        assert monitor.generation() is None
    finally:
        monitor.close()
    assert [action for action, _ in api.activity] == (["set", "unhook"] if install else ["set"])
