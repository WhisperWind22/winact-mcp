"""Portable regressions for child-window guards and private image paths."""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from winact_mcp.backends import win32
from winact_mcp.core.action_engine import evaluate_mismatch


@pytest.fixture
def backend(monkeypatch):
    class Gui:
        GetForegroundWindow = staticmethod(lambda: 100)
        GetWindowText = staticmethod(lambda hwnd: "WinAct deployment check" if hwnd == 100 else "")
        IsWindowVisible = staticmethod(lambda hwnd: True)
        GetWindowRect = staticmethod(lambda hwnd: (0, 0, 800, 600))
        GetClassName = staticmethod(lambda hwnd: "TkTopLevel" if hwnd == 100 else "Button")
        WindowFromPoint = staticmethod(lambda point: 101)
        GetAncestor = staticmethod(lambda hwnd, flag: 100 if hwnd == 101 and flag == 2 else hwnd)

        @staticmethod
        def EnumWindows(callback, _data):
            callback(100, None)

    process = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (1, 24696))
    monkeypatch.setattr(win32, "_process_basename", lambda pid: "pythonw.exe", raising=False)
    return win32.PyWin32WindowBackend(module_loader=lambda name: Gui() if name == "win32gui" else process)


def test_child_hit_guard_uses_actual_root_title_and_process(backend):
    hit = backend.hit_test(600, 420)
    assert hit["window"]["hwnd"] == 101
    assert hit["window"]["title"] == ""
    decision = evaluate_mismatch(hit=hit, expected_app="pythonw", expected_window="WinAct deployment check", fail_on_mismatch=True)
    assert decision["prevented"] is False
    assert hit["root_window"]["hwnd"] == 100
    assert hit["root_window"]["process"] == "pythonw.exe"
    other = evaluate_mismatch(hit=hit, expected_app="notepad", expected_window="WinAct deployment check", fail_on_mismatch=True)
    assert other["prevented"] is True


def test_active_window_and_app_filter_expose_process_basename(backend):
    row = backend.active_window()
    assert row["process"] == "pythonw.exe"
    assert backend.list_windows(app_name="pythonw")[0]["hwnd"] == 100
    assert backend.list_windows(app_name="notepad") == []
    decision = evaluate_mismatch(hit={"window": row}, expected_app="pythonw", expected_window="WinAct deployment check", fail_on_mismatch=True)
    assert decision["prevented"] is False


@pytest.mark.parametrize("outcome", ["ok", "denied", "exception"])
def test_process_image_query_returns_only_basename_and_always_closes(monkeypatch, outcome):
    import ctypes

    def query(handle, flags, buffer, size):
        assert handle == 123
        assert flags == 0
        if outcome == "exception":
            raise OSError("private path must not escape")
        if outcome == "denied":
            return False
        buffer.value = r"C:\Users\private-user\private-folder\pythonw.exe"
        return True

    kernel = SimpleNamespace(OpenProcess=Mock(return_value=123), QueryFullProcessImageNameW=Mock(side_effect=query), CloseHandle=Mock())
    loader = Mock(return_value=kernel)
    monkeypatch.setattr(ctypes, "WinDLL", loader, raising=False)
    assert win32._process_basename(24696) == ("pythonw.exe" if outcome == "ok" else None)
    kernel.OpenProcess.assert_called_once_with(0x1000, False, 24696)
    kernel.CloseHandle.assert_called_once_with(123)


def test_process_open_denied_does_not_close_invalid_handle(monkeypatch):
    import ctypes

    kernel = SimpleNamespace(OpenProcess=Mock(return_value=0), QueryFullProcessImageNameW=Mock(), CloseHandle=Mock())
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    assert win32._process_basename(24696) is None
    kernel.QueryFullProcessImageNameW.assert_not_called()
    kernel.CloseHandle.assert_not_called()


def test_unknown_process_does_not_authorize_expected_app(backend, monkeypatch):
    monkeypatch.setattr(win32, "_process_basename", lambda pid: None)
    hit = backend.hit_test(600, 420)
    decision = evaluate_mismatch(hit=hit, expected_app="pythonw", expected_window="WinAct deployment check", fail_on_mismatch=True)
    assert decision["prevented"] is True
    assert "process" not in hit["window"]


def test_root_lookup_failure_keeps_child_and_does_not_invent_title(backend, monkeypatch):
    monkeypatch.setattr(backend._gui, "GetAncestor", Mock(side_effect=OSError("unavailable")))
    hit = backend.hit_test(600, 420)
    assert hit["window"]["hwnd"] == 101
    assert "root_window" not in hit
    decision = evaluate_mismatch(hit=hit, expected_app="pythonw", expected_window="WinAct deployment check", fail_on_mismatch=True)
    assert decision["prevented"] is True
