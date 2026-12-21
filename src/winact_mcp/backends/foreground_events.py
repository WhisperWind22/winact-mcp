"""Dedicated out-of-context WinEvent pump for foreground continuity checks."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import logging
from threading import Condition, Thread
from typing import Any

_FOREGROUND = 0x0003  # EVENT_SYSTEM_FOREGROUND
_FENCE = 0x8000      # WM_APP; private thread queue, not a window message
_QUIT = 0x0012
_TIMEOUT = 0.5
_LOG = logging.getLogger(__name__)


class _Message(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD), ("pt", wintypes.POINT), ("lPrivate", wintypes.DWORD),
    ]


class ForegroundEvents:
    """Publish a generation only after synchronizing with the hook thread.

    The Windows callback counts events, not distinct sampled HWNDs. It does not
    acquire the input lock. Failure to install, pump, or synchronize yields no
    generation; the caller must not authorize input on that evidence.
    """

    def __init__(self) -> None:
        self._changed = Condition()
        self._thread: Thread | None = None
        self._post: Callable[[int, int], bool] | None = None
        self._closed = False
        self._stopped = False
        self._generation = 0
        self._requested = 0
        self._processed = 0

    def _event(self) -> None:
        with self._changed:
            self._generation += 1

    def _fence(self, request: int) -> None:
        with self._changed:
            self._processed = request
            self._changed.notify_all()

    def _ready(self, post: Callable[[int, int], bool]) -> bool:
        with self._changed:
            if self._closed:
                return False
            self._post = post
            self._changed.notify_all()
            return True

    def _pump(self) -> None:
        try:
            self._run_win32()
        except Exception as exc:
            _LOG.warning("Foreground event hook unavailable (%s)", type(exc).__name__)
        finally:
            with self._changed:
                self._stopped = True
                self._post = None
                self._changed.notify_all()

    def generation(self) -> int | None:
        with self._changed:
            if self._closed or self._stopped:
                return None
            if self._thread is None:
                self._thread = Thread(name="winact-foreground", target=self._pump, daemon=True)
                self._thread.start()
            if not self._changed.wait_for(lambda: self._post is not None or self._closed or self._stopped,
                                          timeout=_TIMEOUT) or self._post is None or self._closed:
                return None
            self._requested += 1
            request = self._requested
            if not self._post(_FENCE, request):
                self._generation += 1
                return None
            completed = self._changed.wait_for(
                lambda: self._processed >= request or self._closed or self._stopped, timeout=_TIMEOUT,
            )
            if not completed:
                self._generation += 1
            return self._generation if completed and not self._stopped and not self._closed else None

    def close(self) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
            if self._post is not None and not self._post(_QUIT, 0):
                _LOG.warning("Foreground event hook did not accept shutdown")
            thread = self._thread
        if thread is not None:
            thread.join(timeout=_TIMEOUT)
            if thread.is_alive():
                _LOG.warning("Foreground event hook has not stopped")

    def _run_win32(self) -> None:
        loader = getattr(ctypes, "WinDLL")
        user = loader("user32", use_last_error=True)
        kernel = loader("kernel32", use_last_error=True)
        callback_type = getattr(ctypes, "WINFUNCTYPE")(
            None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG,
            wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
        )
        kernel.GetCurrentThreadId.argtypes = []
        kernel.GetCurrentThreadId.restype = wintypes.DWORD
        user.SetWinEventHook.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE,
                                        callback_type, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD]
        user.SetWinEventHook.restype = wintypes.HANDLE
        user.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        user.UnhookWinEvent.restype = wintypes.BOOL
        user.PeekMessageW.argtypes = [ctypes.POINTER(_Message), wintypes.HWND,
                                     wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user.PeekMessageW.restype = wintypes.BOOL
        user.GetMessageW.argtypes = [ctypes.POINTER(_Message), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user.GetMessageW.restype = wintypes.BOOL  # includes -1 on failure
        user.DispatchMessageW.argtypes = [ctypes.POINTER(_Message)]
        user.DispatchMessageW.restype = ctypes.c_ssize_t
        user.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        user.PostThreadMessageW.restype = wintypes.BOOL

        def on_foreground(*_: Any) -> None:
            self._event()

        callback = callback_type(on_foreground)
        msg = _Message()
        ref = ctypes.byref(msg)
        user.PeekMessageW(ref, None, 0, 0, 0)  # create this thread's message queue
        tid = kernel.GetCurrentThreadId()
        hook = user.SetWinEventHook(_FOREGROUND, _FOREGROUND, None, callback, 0, 0, 0)
        if not hook:
            raise OSError("foreground_hook_install_failed")
        try:
            if not self._ready(lambda message, request: bool(user.PostThreadMessageW(tid, message, request, 0))):
                return
            while (status := user.GetMessageW(ref, None, 0, 0)) > 0:
                if msg.message != _FENCE:
                    user.DispatchMessageW(ref)
                    continue
                # A posted thread message is not WinEvent evidence itself.
                # Service already pending callbacks/messages before acknowledging
                # the barrier, even when Windows retrieves the fence first.
                request = int(msg.wParam)
                while user.PeekMessageW(ref, None, 0, 0, 1):  # PM_REMOVE
                    if msg.message == _QUIT:
                        return
                    if msg.message == _FENCE:
                        request = int(msg.wParam)
                    else:
                        user.DispatchMessageW(ref)
                self._fence(request)
            if status < 0:
                raise OSError("foreground_message_pump_failed")
        finally:
            if not user.UnhookWinEvent(hook):
                _LOG.warning("Foreground event hook could not be explicitly uninstalled")
