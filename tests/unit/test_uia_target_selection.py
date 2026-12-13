"""Portable window-selection regressions using pywin32 enumeration semantics."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from winact_mcp.backends import win32
from winact_mcp.backends.uia_worker import (
    UiaSnapshotResult,
    UiaSnapshotUnavailableError,
)


class WindowGui:
    """Model EnumWindows with a nonzero native last error on callback stop.

    Pywin32 can raise when a callback returns False, including after a normal
    match. Native metadata reads in the callback need not clear last error.
    """

    def __init__(self) -> None:
        self.windows = {
            10: ("Sample Chrome background", "Chrome_WidgetWin_1", False),
            20: ("Sample editor", "Notepad", True),
            30: ("Sample page - Google Chrome", "Chrome_WidgetWin_1", True),
            40: ("Another page - Google Chrome", "Chrome_WidgetWin_1", True),
        }
        self.read_handles: list[int] = []
        self.enumeration_failure = False

    def EnumWindows(self, callback: Callable[[int, Any], bool], data: Any) -> None:
        for handle in self.windows:
            if not callback(handle, data):
                raise OSError(5, "EnumWindows")
        if self.enumeration_failure:
            raise OSError(5, "EnumWindows")

    def GetForegroundWindow(self) -> int:
        return 20

    def GetWindowText(self, handle: int) -> str:
        self.read_handles.append(handle)
        return self.windows[handle][0]

    def GetClassName(self, handle: int) -> str:
        return self.windows[handle][1]

    def IsWindowVisible(self, handle: int) -> bool:
        return self.windows[handle][2]

    def GetWindowRect(self, handle: int) -> tuple[int, int, int, int]:
        return (0, 0, 800, 600)

    def IsIconic(self, handle: int) -> bool:
        return False

    def GetWindowPlacement(self, handle: int) -> tuple[Any, ...]:
        return (0, 1, (-1, -1), (-1, -1), (0, 0, 800, 600))


class SnapshotWorker:
    def __init__(self) -> None:
        self.requested: list[tuple[int, int]] = []

    def snapshot(self, *, target_handle: int, depth: int) -> UiaSnapshotResult:
        self.requested.append((target_handle, depth))
        return UiaSnapshotResult(
            True, None, ({"native_window_handle": target_handle, "children": []},)
        )


@pytest.fixture
def boundary(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, WindowGui, SnapshotWorker]:
    gui = WindowGui()
    worker = SnapshotWorker()
    process = SimpleNamespace(GetWindowThreadProcessId=lambda handle: (1, handle + 100))
    monkeypatch.setattr(
        win32, "_process_basename", lambda pid: "notepad.exe" if pid == 120 else "chrome.exe"
    )
    backend = win32.PyWin32WindowBackend(
        module_loader=lambda name: gui if name == "win32gui" else process,
        uia_worker_factory=lambda: worker,
    )
    return backend, gui, worker


@pytest.mark.parametrize(
    "selector",
    [
        {"app_name": "chrome"},
        {"window_title": "Sample page"},
        {"app_name": "CHROME.EXE", "window_title": "Sample page"},
    ],
)
def test_uia_snapshot_keeps_first_visible_match_despite_native_last_error(
    boundary: tuple[Any, WindowGui, SnapshotWorker], selector: dict[str, str]
) -> None:
    backend, gui, worker = boundary

    trees = backend.uia_snapshot(**selector, depth=2)

    assert trees == [{"native_window_handle": 30, "children": []}]
    assert worker.requested == [(30, 2)]
    assert gui.read_handles == [10, 20, 30]


def test_bounded_window_list_returns_requested_rows_despite_native_last_error(
    boundary: tuple[Any, WindowGui, SnapshotWorker],
) -> None:
    backend, gui, _worker = boundary

    rows = backend.list_windows(app_name="chrome", visible_only=False, limit=1)

    assert [row["hwnd"] for row in rows] == [10]
    assert gui.read_handles == [10]


def test_uia_lookup_does_not_fall_back_to_foreground_when_target_is_absent(
    boundary: tuple[Any, WindowGui, SnapshotWorker],
) -> None:
    backend, _gui, worker = boundary

    with pytest.raises(UiaSnapshotUnavailableError) as error:
        backend.uia_snapshot(app_name="missing")

    assert error.value.public_code == "uia_target_unavailable"
    assert worker.requested == []


def test_uia_lookup_does_not_use_partial_match_after_real_enumeration_failure(
    boundary: tuple[Any, WindowGui, SnapshotWorker],
) -> None:
    backend, gui, worker = boundary
    gui.enumeration_failure = True

    with pytest.raises(UiaSnapshotUnavailableError):
        backend.uia_snapshot(app_name="chrome")

    assert worker.requested == []


def test_bounded_window_list_preserves_real_enumeration_failure(
    boundary: tuple[Any, WindowGui, SnapshotWorker],
) -> None:
    backend, gui, _worker = boundary
    gui.enumeration_failure = True

    with pytest.raises(OSError):
        backend.list_windows(app_name="chrome", visible_only=False, limit=1)
