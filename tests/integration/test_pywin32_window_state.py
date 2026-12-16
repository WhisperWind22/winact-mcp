"""Exercise window-state observation against the installed pywin32 bindings."""

from __future__ import annotations

import importlib
import sys

import pytest

from winact_mcp.backends.win32 import PyWin32WindowBackend


@pytest.mark.skipif(sys.platform != "win32", reason="requires native Windows window APIs")
def test_real_pywin32_observes_hidden_and_destroyed_window() -> None:
    gui = importlib.import_module("win32gui")
    con = importlib.import_module("win32con")
    backend = PyWin32WindowBackend(module_loader=importlib.import_module)

    # No WS_VISIBLE: query only our own hidden window, without taking focus.
    hwnd = gui.CreateWindowEx(
        con.WS_EX_NOACTIVATE,
        "STATIC",
        "winact-mcp window-state regression",
        con.WS_OVERLAPPED,
        0, 0, 100, 100,
        0, 0, 0, None,
    )
    try:
        observed = backend.window_state(hwnd)

        assert observed["hwnd"] == hwnd
        assert observed["exists"] is True
        assert observed["visible"] is False
        assert observed["minimized"] is False
        assert observed["maximized"] is False
        with backend.watch_window_process(hwnd) as wait:
            assert wait is not None
            gui.DestroyWindow(hwnd)
            assert wait(0) == "still_running"
    finally:
        if gui.IsWindow(hwnd):
            gui.DestroyWindow(hwnd)

    assert backend.window_state(hwnd) == {"hwnd": hwnd, "exists": False}
