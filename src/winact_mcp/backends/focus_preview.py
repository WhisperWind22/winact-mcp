"""Own a normal taskbar window with a DWM thumbnail of one pinned HWND."""
from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
from importlib import import_module
import os
from pathlib import Path
import secrets
import sys
from threading import Event, Thread
import time

from winact_mcp.backends.task_view import desktop_idle
from winact_mcp.core.operation_cancel import OperationCancellation, operation_cancelled
from winact_mcp.state.frames import FrameRefusal, Rectangle

Window = tuple[int, int, str, str]


@dataclass(slots=True)
class _Selection:
    deadline: float
    cancelled: OperationCancellation
    done: Event
    outcome: str = "focus_selection_uncertain"


class FocusPreview:
    """The worker HWND is known to WinAct, not inferred from a shell caption."""

    def __init__(self, target: Window, expires: float, live_lease: Callable[[], bool]) -> None:
        self.target = target
        self.expires = expires
        self.live_lease = live_lease
        self.title = "WinAct focus " + secrets.token_hex(16)
        self.window: Window | None = None
        self.region: Rectangle | None = None
        self.request: _Selection | None = None
        self.ready, self.stop = Event(), Event()
        self.thread = Thread(target=self._run, name="winact-focus-preview", daemon=True)
        self.thread.start()
        if not self.ready.wait(1.5) or self.window is None or self.region is None:
            self.close()
            raise FrameRefusal("focus_preview_unavailable")

    def close(self) -> None:
        self.stop.set()
        self.thread.join(0.25)

    def select(self, deadline: float) -> None:
        cancelled = operation_cancelled.get()
        if not isinstance(cancelled, OperationCancellation):
            raise FrameRefusal("focus_cancellation_unavailable")
        current = _Selection(deadline, cancelled, Event())
        self.request = current
        if not current.done.wait(max(0.0, min(0.7, deadline - time.monotonic()))):
            self.stop.set()
            raise FrameRefusal("focus_selection_uncertain")
        if current.outcome != "requested":
            raise FrameRefusal(current.outcome)

    def _run(self) -> None:
        if sys.platform != "win32":
            self.ready.set()
            return
        from winact_mcp.backends.win32 import ForegroundRequestRefused, PyWin32WindowBackend

        class Props(ctypes.Structure):
            _fields_ = [("flags", wintypes.DWORD), ("destination", wintypes.RECT), ("source", wintypes.RECT),
                        ("opacity", wintypes.BYTE), ("visible", wintypes.BOOL), ("source_client", wintypes.BOOL)]

        gui = import_module("win32gui")
        api = import_module("win32api")
        shell = PyWin32WindowBackend(module_loader=import_module)
        dwm = getattr(ctypes, "windll").dwmapi
        instance = api.GetModuleHandle(None)
        cls = gui.WNDCLASS()
        cls.hInstance = instance
        cls.lpszClassName = "WinActFocusPreview_" + self.title.split()[-1]
        cls.lpfnWndProc = gui.DefWindowProc
        cls.hbrBackground = gui.GetStockObject(4)  # BLACK_BRUSH
        atom = hwnd = 0
        thumbnail = wintypes.HANDLE()
        source = ctypes.c_void_p(self.target[0])

        def target_matches() -> bool:
            row = shell._row(self.target[0])
            return (row.get("hwnd"), row.get("process_id"), row.get("process", "").casefold(), row.get("title")) == self.target and bool(
                row.get("visible") and not row.get("minimized")
            )

        def request_foreground(request: _Selection) -> str:
            if self.stop.is_set() or not self.live_lease() or time.monotonic() >= request.deadline:
                return "focus_budget_expired"
            if not target_matches() or shell.active_window_handle() != hwnd:
                return "target_mismatch"
            assert self.region is not None
            from winact_mcp.backends.capture import CaptureRegion

            xy = gui.ClientToScreen(hwnd, (12, 12))
            if not shell.regions_unoccluded(hwnd, (CaptureRegion(*xy, self.region.width, self.region.height),)):
                return "occluded"
            if not target_matches() or shell.active_window_handle() != hwnd:
                return "target_mismatch"
            if not desktop_idle():
                return "desktop_busy"
            if self.stop.is_set() or not self.live_lease() or time.monotonic() >= request.deadline:
                return "focus_budget_expired"
            if request.cancelled.is_set():
                return "cancelled"
            try:
                shell.window_op(self.target[0], op="foreground")
            except ForegroundRequestRefused:
                return "foreground_request_refused"
            return "requested"

        try:
            if not target_matches():
                return
            atom = gui.RegisterClass(cls)
            hwnd = gui.CreateWindowEx(0x40000, atom, self.title, 0x00CA0000,
                                      -2147483648, -2147483648, 544, 366, 0, 0, instance, None)
            if dwm.DwmRegisterThumbnail(ctypes.c_void_p(hwnd), source, ctypes.byref(thumbnail)) != 0:
                return
            size = wintypes.SIZE()
            if dwm.DwmQueryThumbnailSourceSize(thumbnail, ctypes.byref(size)) != 0 or min(size.cx, size.cy) <= 0:
                return
            height = min(270, 480 * size.cy // size.cx)
            width = height * size.cx // size.cy
            if min(width, height) < 32:
                return
            props = Props(13, wintypes.RECT(12, 12, 12 + width, 12 + height), wintypes.RECT(), 255, True, False)
            if dwm.DwmUpdateThumbnailProperties(thumbnail, ctypes.byref(props)) != 0:
                return
            gui.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE: only the shell may select this window.
            gui.UpdateWindow(hwnd)
            x, y = gui.ClientToScreen(hwnd, (12, 12))
            left, top, _, _ = gui.GetWindowRect(hwnd)
            self.region = Rectangle(left=x - left, top=y - top, width=width, height=height)
            self.window = hwnd, os.getpid(), Path(sys.executable).name.casefold(), self.title
            self.ready.set()
            while (not self.stop.is_set() and self.live_lease() and time.monotonic() < self.expires
                   and gui.IsWindow(hwnd)):
                if gui.PumpWaitingMessages():
                    break
                if (request := self.request) is not None:
                    request.outcome = request_foreground(request)
                    break
                self.stop.wait(0.025)
        except Exception:
            pass  # No alternate delivery; the caller gets unavailable or uncertain.
        finally:
            if thumbnail:
                dwm.DwmUnregisterThumbnail(thumbnail)
            if hwnd and gui.IsWindow(hwnd):
                gui.DestroyWindow(hwnd)
            if atom:
                gui.UnregisterClass(atom, instance)
            self.ready.set()
            if self.request:
                self.request.done.set()
