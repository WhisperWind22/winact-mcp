"""Dedicated out-of-context WinEvent pump for foreground continuity checks."""

from __future__ import annotations

from collections.abc import Callable
import ctypes
from ctypes import wintypes
import logging
import secrets
from threading import Condition, Thread
from typing import Any

from winact_mcp.diagnostics.foreground import ForegroundJournal

_FOREGROUND = 0x0003  # EVENT_SYSTEM_FOREGROUND
_FENCE = 0x8000      # WM_APP; private thread queue, not a window message
_QUIT = 0x0012
_TIMEOUT = 0.5
_LOG = logging.getLogger(__name__)
# Correlate this process's injected events with the local hook. This tag is
# not an authorization credential or protection from a hostile local process.
# Windows can expose only the low 32 bits of dwExtraInfo to the hook, even
# with a pointer-sized SendInput struct. Avoid sign extension as well.
INPUT_STAMP = secrets.randbits(31) or 1


class _Message(ctypes.Structure):
    _fields_ = [
        ("hwnd", wintypes.HWND), ("message", wintypes.UINT),
        ("wParam", wintypes.WPARAM), ("lParam", wintypes.LPARAM),
        ("time", wintypes.DWORD), ("pt", wintypes.POINT), ("lPrivate", wintypes.DWORD),
    ]


class _KeyboardEvent(ctypes.Structure):
    _fields_ = [(name, wintypes.DWORD) for name in ("vk", "scan", "flags", "time")] + [
        ("extra", ctypes.c_size_t),
    ]


class _MouseEvent(ctypes.Structure):
    _fields_ = [("point", wintypes.POINT), ("data", wintypes.DWORD), ("flags", wintypes.DWORD),
                ("time", wintypes.DWORD), ("extra", ctypes.c_size_t)]


class ForegroundEvents:
    """Publish a generation only after synchronizing with the hook thread.

    The Windows callback counts events, not distinct sampled HWNDs. It does not
    acquire the input lock. Failure to install, pump, or synchronize yields no
    generation; the caller must not authorize input on that evidence.
    """

    def __init__(self, journal: ForegroundJournal | None = None) -> None:
        self.journal = journal
        self._changed = Condition()
        self._thread: Thread | None = None
        self._post: Callable[[int, int], bool] | None = None
        self._closed = False
        self._stopped = False
        self._generation = 0
        self._requested = 0
        self._processed = 0
        self._input_hooks = False
        self._foreign_input = 0
        self._owned_actions = 0
        self._owned_moves = 0
        self._last_input: Callable[[], int | None] | None = None

    def _input_event(self, *, owned: bool, move: bool) -> None:
        # Plain pointer movement cannot exchange items. The target code also
        # checks the actual pointer before and after every guarded capture.
        with self._changed:
            if owned:
                if move:
                    self._owned_moves += 1
                else:
                    self._owned_actions += 1
            elif not move:
                self._foreign_input += 1

    def input_witness(self) -> tuple[int, int, int, int] | None:
        if self.generation() is None:
            return None
        with self._changed:
            if not self._input_hooks or self._closed or self._stopped or self._last_input is None:
                return None
            tick = self._last_input()
            if tick is None:
                return None
            return self._foreign_input, self._owned_actions, self._owned_moves, tick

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
        if self.journal is not None:
            self.journal.close()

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

        journal = self.journal

        def on_foreground(_hook: Any, _event: int, hwnd: int | None, _object: int,
                          _child: int, thread: int, tick: int) -> None:
            self._event()
            if journal is not None:
                journal.enqueue(hwnd or 0, thread, tick)

        input_callback_type = getattr(ctypes, "WINFUNCTYPE")(
            ctypes.c_ssize_t, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM,
        )
        user.SetWindowsHookExW.argtypes = [ctypes.c_int, input_callback_type, wintypes.HMODULE, wintypes.DWORD]
        user.SetWindowsHookExW.restype = wintypes.HANDLE
        user.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        user.UnhookWindowsHookEx.restype = wintypes.BOOL
        user.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        user.CallNextHookEx.restype = ctypes.c_ssize_t
        kernel.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        kernel.GetModuleHandleW.restype = wintypes.HMODULE

        class LastInput(ctypes.Structure):
            _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]

        user.GetLastInputInfo.argtypes = [ctypes.POINTER(LastInput)]
        user.GetLastInputInfo.restype = wintypes.BOOL
        user.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user.GetAsyncKeyState.restype = ctypes.c_short

        def last_input() -> int | None:
            last = LastInput(ctypes.sizeof(LastInput), 0)
            if not user.GetLastInputInfo(ctypes.byref(last)):
                return None
            if any(user.GetAsyncKeyState(key) & 0x8000 for key in range(1, 255)):
                return None
            return int(last.tick)

        def on_keyboard(code: int, message: int, data: int) -> int:
            if code == 0:
                event = _KeyboardEvent.from_address(data)
                self._input_event(owned=bool(event.flags & 0x10) and event.extra == INPUT_STAMP, move=False)
            return user.CallNextHookEx(None, code, message, data)

        def on_mouse(code: int, message: int, data: int) -> int:
            if code == 0:
                event = _MouseEvent.from_address(data)
                self._input_event(owned=bool(event.flags & 0x01) and event.extra == INPUT_STAMP, move=message == 0x0200)
            return user.CallNextHookEx(None, code, message, data)

        keyboard, mouse = input_callback_type(on_keyboard), input_callback_type(on_mouse)
        module = kernel.GetModuleHandleW(None)
        callback = callback_type(on_foreground)
        msg = _Message()
        ref = ctypes.byref(msg)
        user.PeekMessageW(ref, None, 0, 0, 0)  # create this thread's message queue
        tid = kernel.GetCurrentThreadId()
        hook = user.SetWinEventHook(_FOREGROUND, _FOREGROUND, None, callback, 0, 0, 0)
        if not hook:
            raise OSError("foreground_hook_install_failed")
        if journal is not None:
            user.GetForegroundWindow.restype = wintypes.HWND
            user.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
            user.GetWindowThreadProcessId.restype = wintypes.DWORD
            kernel.GetTickCount.restype = wintypes.DWORD
            if hwnd := user.GetForegroundWindow():
                journal.enqueue(hwnd, user.GetWindowThreadProcessId(hwnd, None), kernel.GetTickCount(), seed=True)
        keys = user.SetWindowsHookExW(13, keyboard, module, 0)  # WH_KEYBOARD_LL
        pointer = user.SetWindowsHookExW(14, mouse, module, 0)  # WH_MOUSE_LL
        try:
            with self._changed:
                self._input_hooks = bool(keys and pointer)
                self._last_input = last_input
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
            with self._changed:
                self._input_hooks = False
            for input_hook in (keys, pointer):
                if input_hook:
                    user.UnhookWindowsHookEx(input_hook)
            if not user.UnhookWinEvent(hook):
                _LOG.warning("Foreground event hook could not be explicitly uninstalled")
