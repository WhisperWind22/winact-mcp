"""Windows-only adapters loaded exclusively by explicit runtime factories."""

from __future__ import annotations

import importlib
import ntpath
import subprocess
from threading import Lock
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from functools import cached_property
from typing import TYPE_CHECKING, Any, cast

from winact_mcp.core.action_engine import ActionDeliveryError, ActionTargetMismatchError

from .base import (
    AvailabilityState,
    BackendStatus,
    BackendUnavailableError,
    ModuleFinder,
    is_windows,
    module_available,
    unsupported_windows_status,
)
from .capture import CaptureRegion
from .input import CountAwareInputBackend, normalize_key

if TYPE_CHECKING:
    from winact_mcp.extensions.native.sidecar import NativeSidecarFrame

KEY_TO_SCANCODE: dict[str, int] = {
    "escape": 0x01,
    "esc": 0x01,
    "1": 0x02,
    "2": 0x03,
    "3": 0x04,
    "4": 0x05,
    "5": 0x06,
    "6": 0x07,
    "7": 0x08,
    "8": 0x09,
    "9": 0x0A,
    "0": 0x0B,
    "minus": 0x0C,
    "-": 0x0C,
    "equals": 0x0D,
    "=": 0x0D,
    "backspace": 0x0E,
    "tab": 0x0F,
    "q": 0x10,
    "w": 0x11,
    "e": 0x12,
    "r": 0x13,
    "t": 0x14,
    "y": 0x15,
    "u": 0x16,
    "i": 0x17,
    "o": 0x18,
    "p": 0x19,
    "[": 0x1A,
    "]": 0x1B,
    "enter": 0x1C,
    "return": 0x1C,
    "ctrl": 0x1D,
    "control": 0x1D,
    "lctrl": 0x1D,
    "ctrlleft": 0x1D,
    "a": 0x1E,
    "s": 0x1F,
    "d": 0x20,
    "f": 0x21,
    "g": 0x22,
    "h": 0x23,
    "j": 0x24,
    "k": 0x25,
    "l": 0x26,
    ";": 0x27,
    "'": 0x28,
    "`": 0x29,
    "shift": 0x2A,
    "lshift": 0x2A,
    "shiftleft": 0x2A,
    "\\": 0x2B,
    "z": 0x2C,
    "x": 0x2D,
    "c": 0x2E,
    "v": 0x2F,
    "b": 0x30,
    "n": 0x31,
    "m": 0x32,
    ",": 0x33,
    ".": 0x34,
    "/": 0x35,
    "rshift": 0x36,
    "shiftright": 0x36,
    "alt": 0x38,
    "lalt": 0x38,
    "altleft": 0x38,
    "space": 0x39,
    " ": 0x39,
    "capslock": 0x3A,
    "caps": 0x3A,
    **{f"f{index}": value for index, value in enumerate(range(0x3B, 0x45), 1)},
    "f11": 0x57,
    "f12": 0x58,
    "win": 0x5B,
    "winleft": 0x5B,
    "lwin": 0x5B,
    "cmd": 0x5B,
    "winright": 0x5C,
    "rwin": 0x5C,
    "up": 0x48,
    "left": 0x4B,
    "right": 0x4D,
    "down": 0x50,
    "home": 0x47,
    "end": 0x4F,
    "pageup": 0x49,
    "pgup": 0x49,
    "pagedown": 0x51,
    "pgdn": 0x51,
    "insert": 0x52,
    "delete": 0x53,
    "del": 0x53,
    "rctrl": 0x1D,
    "ctrlright": 0x1D,
    "ralt": 0x38,
    "altright": 0x38,
}

EXTENDED_KEYS = frozenset(
    {
        "up",
        "left",
        "right",
        "down",
        "home",
        "end",
        "pageup",
        "pgup",
        "pagedown",
        "pgdn",
        "insert",
        "delete",
        "del",
        "rctrl",
        "ctrlright",
        "ralt",
        "altright",
        "win",
        "winleft",
        "lwin",
        "cmd",
        "winright",
        "rwin",
    }
)

_INPUT_MOUSE = 0
_INPUT_KEYBOARD = 1
_KEYEVENTF_EXTENDEDKEY = 0x0001
_KEYEVENTF_KEYUP = 0x0002
_KEYEVENTF_UNICODE = 0x0004
_KEYEVENTF_SCANCODE = 0x0008
_MOUSEEVENTF_MOVE = 0x0001
_MOUSEEVENTF_LEFTDOWN = 0x0002
_MOUSEEVENTF_LEFTUP = 0x0004
_MOUSEEVENTF_RIGHTDOWN = 0x0008
_MOUSEEVENTF_RIGHTUP = 0x0010
_MOUSEEVENTF_MIDDLEDOWN = 0x0020
_MOUSEEVENTF_MIDDLEUP = 0x0040
_MOUSEEVENTF_WHEEL = 0x0800
_MOUSEEVENTF_HWHEEL = 0x1000
_WHEEL_DELTA = 120
_WHEEL_STEPS = {
    "up": (_MOUSEEVENTF_WHEEL, _WHEEL_DELTA),
    "down": (_MOUSEEVENTF_WHEEL, -_WHEEL_DELTA),
    "left": (_MOUSEEVENTF_HWHEEL, -_WHEEL_DELTA),
    "right": (_MOUSEEVENTF_HWHEEL, _WHEEL_DELTA),
}
_MOUSE_BUTTON_FLAGS = {
    "left": (_MOUSEEVENTF_LEFTDOWN, _MOUSEEVENTF_LEFTUP),
    "right": (_MOUSEEVENTF_RIGHTDOWN, _MOUSEEVENTF_RIGHTUP),
    "middle": (_MOUSEEVENTF_MIDDLEDOWN, _MOUSEEVENTF_MIDDLEUP),
}
_INTEGRITY_BANDS = frozenset(
    {"low", "medium", "high", "system", "unknown", "unavailable"}
)
_INTEGRITY_RANKS = {"low": 0, "medium": 1, "high": 2, "system": 3}


def unicode_code_units(text: str) -> tuple[int, ...]:
    """Return UTF-16LE code units for documented ``KEYEVENTF_UNICODE`` input."""
    encoded = str(text).encode("utf-16-le", "surrogatepass")
    return tuple(
        int.from_bytes(encoded[index : index + 2], byteorder="little")
        for index in range(0, len(encoded), 2)
    )


def _sanitized_integrity_evidence(value: Any) -> dict[str, str]:
    """Allowlist independent token-comparison evidence for public receipts."""
    if not isinstance(value, dict):
        return {
            "injector": "unavailable",
            "target": "unavailable",
            "verdict": "unavailable",
        }
    injector = str(value.get("injector", "unknown")).casefold()
    target = str(value.get("target", "unknown")).casefold()
    if injector not in _INTEGRITY_BANDS or target not in _INTEGRITY_BANDS:
        return {"injector": "unknown", "target": "unknown", "verdict": "unknown"}
    verdict = str(value.get("verdict", "unknown")).casefold()
    if verdict not in {"proven", "unknown", "unavailable"}:
        verdict = "unknown"
    return {"injector": injector, "target": target, "verdict": verdict}


def scancode_for(key: str) -> int:
    """Return a Set-1 scan code or raise for an unsupported key."""
    normalized = normalize_key(key)
    try:
        return KEY_TO_SCANCODE[normalized]
    except KeyError:
        raise KeyError(f"unsupported key for SendInput: {key!r}") from None


def supported_scancode_keys() -> tuple[str, ...]:
    """Return stable sorted key names accepted by SendInput."""
    return tuple(sorted(KEY_TO_SCANCODE))


class SendInputBackend(CountAwareInputBackend):
    """ctypes SendInput adapter initialized only on explicit construction."""

    name = "sendinput"
    unicode_available = True

    @staticmethod
    def validate_keys(*keys: str) -> None:
        """Validate a complete sequence without creating or sending input."""
        for key in keys:
            scancode_for(key)

    def validate_button(self, button: str) -> None:
        """Reject unsupported buttons before movement or held-state tracking."""
        self._button_flags(button)

    def __init__(self, *, platform_name: str | None = None) -> None:
        status = probe_win32_backend("sendinput", platform_name=platform_name)
        status.require_available()
        import ctypes
        from ctypes import wintypes

        ulong_ptr = ctypes.c_size_t

        class MouseInput(ctypes.Structure):
            _fields_ = [
                ("dx", wintypes.LONG),
                ("dy", wintypes.LONG),
                ("mouseData", wintypes.DWORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ulong_ptr),
            ]

        class KeyboardInput(ctypes.Structure):
            _fields_ = [
                ("wVk", wintypes.WORD),
                ("wScan", wintypes.WORD),
                ("dwFlags", wintypes.DWORD),
                ("time", wintypes.DWORD),
                ("dwExtraInfo", ulong_ptr),
            ]

        class HardwareInput(ctypes.Structure):
            _fields_ = [
                ("uMsg", wintypes.DWORD),
                ("wParamL", wintypes.WORD),
                ("wParamH", wintypes.WORD),
            ]

        class InputUnion(ctypes.Union):
            _fields_ = [
                ("mi", MouseInput),
                ("ki", KeyboardInput),
                ("hi", HardwareInput),
            ]

        class Input(ctypes.Structure):
            _fields_ = [("type", wintypes.DWORD), ("u", InputUnion)]

        win_dll: Any = getattr(ctypes, "WinDLL")
        user32 = win_dll("user32", use_last_error=True)
        user32.SendInput.restype = wintypes.UINT
        self._ctypes = ctypes
        self._user32 = user32
        self._mouse_input_type = MouseInput
        self._keyboard_input_type = KeyboardInput
        self._input_union_type = InputUnion
        self._input_type = Input
        self._wintypes = wintypes
        self._integrity_probe: Callable[[int | None], dict[str, str]] = (
            self._compare_integrity
        )

    def _send(self, inputs: list[Any], *, stage: str) -> None:
        count = len(inputs)
        if not count:
            return
        array = (self._input_type * count)(*inputs)
        sent = self._user32.SendInput(
            count,
            self._ctypes.byref(array),
            self._ctypes.sizeof(self._input_type),
        )
        if sent != count:
            raise ActionDeliveryError(
                "INPUT_PARTIAL" if sent else "INPUT_BLOCKED_OR_UIPI",
                requested=count,
                inserted=int(sent),
                stage=stage,
                integrity=self.compare_integrity(),
            )

    def compare_integrity(self, target_window: int | None = None) -> dict[str, str]:
        """Compare injector and target process integrity without exposing token data."""
        try:
            return _sanitized_integrity_evidence(self._integrity_probe(target_window))
        except Exception:
            return {
                "injector": "unavailable",
                "target": "unavailable",
                "verdict": "unavailable",
            }

    def _compare_integrity(self, target_window: int | None = None) -> dict[str, str]:
        """Read only the token integrity bands for this process and a target window."""
        ctypes = self._ctypes
        wintypes = self._wintypes
        user32 = self._user32
        window = int(target_window or user32.GetForegroundWindow())
        if not window:
            return {
                "injector": "unavailable",
                "target": "unavailable",
                "verdict": "unavailable",
            }
        target_pid = wintypes.DWORD()
        if not user32.GetWindowThreadProcessId(window, ctypes.byref(target_pid)):
            return {
                "injector": "unavailable",
                "target": "unavailable",
                "verdict": "unavailable",
            }
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        advapi32.OpenProcessToken.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.HANDLE),
        )
        advapi32.OpenProcessToken.restype = wintypes.BOOL
        target_process = kernel32.OpenProcess(0x1000, False, target_pid.value)
        if not target_process:
            return {
                "injector": "unavailable",
                "target": "unavailable",
                "verdict": "unavailable",
            }
        target_token = wintypes.HANDLE()
        injector_token = wintypes.HANDLE()
        try:
            if not advapi32.OpenProcessToken(
                kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(injector_token)
            ) or not advapi32.OpenProcessToken(
                target_process, 0x0008, ctypes.byref(target_token)
            ):
                return {
                    "injector": "unavailable",
                    "target": "unavailable",
                    "verdict": "unavailable",
                }
            injector = self._token_integrity_band(advapi32, injector_token, 25)
            target = self._token_integrity_band(advapi32, target_token, 25)
        finally:
            if injector_token.value:
                kernel32.CloseHandle(injector_token)
            if target_token.value:
                kernel32.CloseHandle(target_token)
            kernel32.CloseHandle(target_process)
        if injector not in _INTEGRITY_RANKS or target not in _INTEGRITY_RANKS:
            return {"injector": injector, "target": target, "verdict": "unknown"}
        return {"injector": injector, "target": target, "verdict": "proven"}

    def _token_integrity_band(self, advapi32: Any, token: Any, info_class: int) -> str:
        """Map TOKEN_MANDATORY_LABEL's SID RID to its public integrity band."""
        ctypes = self._ctypes
        wintypes = self._wintypes
        advapi32.GetTokenInformation.restype = wintypes.BOOL
        needed = wintypes.DWORD()
        advapi32.GetTokenInformation(token, info_class, None, 0, ctypes.byref(needed))
        if not needed.value:
            return "unavailable"
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(
            token, info_class, buffer, needed.value, ctypes.byref(needed)
        ):
            return "unavailable"

        class SidAndAttributes(ctypes.Structure):  # type: ignore[name-defined]
            _fields_ = [("Sid", ctypes.c_void_p), ("Attributes", wintypes.DWORD)]

        sid = ctypes.cast(buffer, ctypes.POINTER(SidAndAttributes)).contents.Sid
        if not sid:
            return "unavailable"
        advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
        advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
        count = advapi32.GetSidSubAuthorityCount(sid)
        if not count or not count.contents.value:
            return "unavailable"
        rid = advapi32.GetSidSubAuthority(sid, count.contents.value - 1)
        if not rid:
            return "unavailable"
        value = int(rid.contents.value)
        if value >= 0x4000:
            return "system"
        if value >= 0x3000:
            return "high"
        if value >= 0x2000:
            return "medium"
        if value >= 0x1000:
            return "low"
        return "unknown"

    def _key_input(self, key: str, *, key_up: bool) -> Any:
        normalized = normalize_key(key)
        flags = _KEYEVENTF_SCANCODE
        if normalized in EXTENDED_KEYS:
            flags |= _KEYEVENTF_EXTENDEDKEY
        if key_up:
            flags |= _KEYEVENTF_KEYUP
        from winact_mcp.backends.foreground_events import INPUT_STAMP
        keyboard = self._keyboard_input_type(
            0, scancode_for(normalized), flags, 0, INPUT_STAMP
        )
        return self._input_type(_INPUT_KEYBOARD, self._input_union_type(ki=keyboard))

    def _unicode_input(self, code_unit: int, *, key_up: bool) -> Any:
        flags = _KEYEVENTF_UNICODE | (_KEYEVENTF_KEYUP if key_up else 0)
        from winact_mcp.backends.foreground_events import INPUT_STAMP
        keyboard = self._keyboard_input_type(0, int(code_unit), flags, 0, INPUT_STAMP)
        return self._input_type(_INPUT_KEYBOARD, self._input_union_type(ki=keyboard))

    def _mouse_input(
        self, flags: int, *, dx: int = 0, dy: int = 0, data: int = 0
    ) -> Any:
        from winact_mcp.backends.foreground_events import INPUT_STAMP
        mouse = self._mouse_input_type(
            int(dx), int(dy), int(data) & 0xFFFFFFFF, flags, 0, INPUT_STAMP
        )
        return self._input_type(_INPUT_MOUSE, self._input_union_type(mi=mouse))

    @staticmethod
    def _button_flags(button: str) -> tuple[int, int]:
        try:
            return _MOUSE_BUTTON_FLAGS[str(button).casefold()]
        except KeyError:
            raise ValueError(f"unsupported mouse button: {button!r}") from None

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        del duration
        if not self._user32.SetCursorPos(int(x), int(y)):
            raise OSError("SetCursorPos failed")

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None:
        del duration
        self._send([self._mouse_input(_MOUSEEVENTF_MOVE, dx=dx, dy=dy)], stage="mouse")

    def move_to_witnessed(self, x: int, y: int) -> None:
        """Deliver a tagged pointer movement; the caller remeasures the actual position."""
        metrics = self._user32.GetSystemMetrics
        left, top, width, height = (metrics(index) for index in (76, 77, 78, 79))
        if not (width > 0 and height > 0 and left <= x < left+width and top <= y < top+height):
            raise OSError("Virtual desktop coordinates unavailable")
        # Centre of the normalized bucket, valid also for negative monitor origins.
        dx = ((x-left)*65536 + 32768)//width
        dy = ((y-top)*65536 + 32768)//height
        flags = _MOUSEEVENTF_MOVE | 0x8000 | 0x4000 | 0x2000  # ABSOLUTE | VIRTUALDESK | MOVE_NOCOALESCE
        self._send([self._mouse_input(flags, dx=dx, dy=dy)], stage="mouse")

    def click(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        clicks: int = 1,
        interval: float = 0.0,
        button: str = "left",
    ) -> None:
        import time

        down, up = self._button_flags(button)
        if x is not None and y is not None:
            self.move_to(x, y)
        for index in range(max(1, int(clicks))):
            self._send([self._mouse_input(down), self._mouse_input(up)], stage="mouse")
            if interval > 0 and index + 1 < clicks:
                time.sleep(float(interval))

    def mouse_down(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        down, _ = self._button_flags(button)
        if x is not None and y is not None:
            self.move_to(x, y)
        self._send([self._mouse_input(down)], stage="mouse")

    def mouse_up(
        self,
        x: int | None = None,
        y: int | None = None,
        *,
        button: str = "left",
    ) -> None:
        _, up = self._button_flags(button)
        if x is not None and y is not None:
            self.move_to(x, y)
        self._send([self._mouse_input(up)], stage="mouse")

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None:
        if x is not None and y is not None:
            self.move_to(x, y)
        self._send(
            [self._mouse_input(_MOUSEEVENTF_WHEEL, data=int(amount) * _WHEEL_DELTA)],
            stage="wheel",
        )

    def key_down(self, key: str) -> None:
        self._send([self._key_input(key, key_up=False)], stage="key")

    def key_up(self, key: str) -> None:
        self._send([self._key_input(key, key_up=True)], stage="key")

    def _modified_mouse(self, modifiers: tuple[str, ...], *events: Any, stage: str) -> None:
        """Submit the entire chord in one non-interleaved SendInput batch."""
        inputs = [self._key_input(key, key_up=False) for key in modifiers]
        inputs.extend(events)
        inputs.extend(self._key_input(key, key_up=True) for key in reversed(modifiers))
        self._send(inputs, stage=stage)

    def modified_click(self, button: str, modifiers: tuple[str, ...]) -> None:
        down, up = self._button_flags(button)
        stage = "ctrl_click" if button == "left" and modifiers == ("ctrl",) else "modified_click"
        self._modified_mouse(modifiers, self._mouse_input(down), self._mouse_input(up), stage=stage)

    def ctrl_click(self) -> None:
        self.modified_click("left", ("ctrl",))

    def wheel_step(self, direction: str, modifiers: tuple[str, ...]) -> None:
        try:
            flags, delta = _WHEEL_STEPS[direction]
        except KeyError:
            raise ValueError(f"unsupported wheel direction: {direction!r}") from None
        self._modified_mouse(modifiers, self._mouse_input(flags, data=delta), stage="wheel")

    def hotkey(self, *keys: str) -> None:
        self._send(
            [self._key_input(key, key_up=False) for key in keys]
            + [self._key_input(key, key_up=True) for key in reversed(keys)],
            stage="key",
        )

    def type_text(self, text: str) -> None:
        if not self.unicode_available:
            raise ActionDeliveryError(
                "BACKEND_UNAVAILABLE",
                requested=0,
                inserted=0,
                stage="unicode",
            )
        inputs = [
            event
            for code_unit in unicode_code_units(text)
            for event in (
                self._unicode_input(code_unit, key_up=False),
                self._unicode_input(code_unit, key_up=True),
            )
        ]
        self._send(inputs, stage="unicode")


def _process_basename(pid: int | None) -> str | None:
    """Read a process image with limited rights and expose only its basename.

    Query errors leave the application identity unknown, so target expectations
    continue to fail closed. No process path is retained in window metadata.
    """
    if not pid:
        return None
    try:
        import ctypes
        from ctypes import wintypes

        win_dll: Any = getattr(ctypes, "WinDLL")
        kernel32 = win_dll("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.QueryFullProcessImageNameW.argtypes = (
            wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        )
        kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(0x1000, False, int(pid))
        if not handle:
            return None
        try:
            buffer = ctypes.create_unicode_buffer(32768)
            size = wintypes.DWORD(len(buffer))
            if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
                return None
            return ntpath.basename(buffer.value) or None
        finally:
            kernel32.CloseHandle(handle)
    except Exception:
        return None


class _WindowUnavailable(ActionTargetMismatchError):
    """Never supply an uncertain window identity to a guarded action."""

    def __init__(self, reason: str) -> None:
        self.public_code = reason
        super().__init__(
            hit=None,
            decision={"reasons": [reason], "mismatch": True, "prevented": True, "force_bypassed": False},
            stage="window_identity",
        )


class ForegroundRequestRefused(RuntimeError):
    """The Win32 foreground API returned false; no alternate activation is attempted."""


class PyWin32WindowBackend:
    """pywin32 window-management adapter initialized only on demand."""

    name = "pywin32"

    def __init__(
        self,
        *,
        module_loader: Callable[[str], Any],
        uia_worker_factory: Callable[[], Any] | None = None,
    ) -> None:
        self._module_loader = module_loader
        self._gui = module_loader("win32gui")
        self._process = module_loader("win32process")
        self._uia_worker_factory = uia_worker_factory
        self._uia_worker: Any | None = None
        self._uia_worker_lock = Lock()

    def cursor_position(self) -> tuple[int, int]:
        """Read signed screen coordinates without moving the cursor."""
        x, y = self._gui.GetCursorPos()
        return int(x), int(y)

    def active_window_handle(self) -> int:
        """Return the current foreground window handle."""
        return int(self._gui.GetForegroundWindow() or 0)

    def window_title(self, handle: int) -> str:
        """Return a window title for a caller-supplied handle."""
        return str(self._gui.GetWindowText(int(handle)))

    def _process_id(self, handle: int) -> int | None:
        try:
            thread, pid = self._process.GetWindowThreadProcessId(int(handle))
            return int(pid) if thread and pid else None
        except Exception:
            return None

    def _rect(self, handle: int) -> dict[str, int] | None:
        try:
            left, top, right, bottom = self._gui.GetWindowRect(int(handle))
        except Exception:
            return None
        return {
            "left": int(left),
            "top": int(top),
            "right": int(right),
            "bottom": int(bottom),
            "width": max(0, int(right) - int(left)),
            "height": max(0, int(bottom) - int(top)),
        }

    def _row(self, handle: int) -> dict[str, Any]:
        title = self.window_title(handle)
        row: dict[str, Any] = {
            "hwnd": int(handle),
            "title": title,
            "visible": bool(self._gui.IsWindowVisible(int(handle))),
            "process_id": self._process_id(handle),
            "rect": self._rect(handle),
        }
        process = _process_basename(row["process_id"])
        if process is not None:
            row["process"] = process
        get_class_name = getattr(self._gui, "GetClassName", None)
        if callable(get_class_name):
            try:
                row["class_name"] = str(get_class_name(int(handle)))
                row["class"] = row["class_name"]
            except Exception:
                pass
        for key, fn in (
            ("minimized", getattr(self._gui, "IsIconic", None)),
            ("maximized", self._is_maximized),
        ):
            if callable(fn):
                try:
                    row[key] = bool(fn(int(handle)))
                except Exception:
                    pass
        return row

    @staticmethod
    def _matches(row: dict[str, Any], *, app_name: str | None, window_title: str | None) -> bool:
        if window_title and str(window_title).casefold() not in str(row.get("title", "")).casefold():
            return False
        if app_name:
            needle = str(app_name).casefold()
            haystack = " ".join(
                str(row.get(key, "")) for key in ("title", "class_name", "process_id", "process")
            ).casefold()
            if needle not in haystack:
                return False
        return True

    def list_windows(
        self,
        *,
        app_name: str | None = None,
        window_title: str | None = None,
        visible_only: bool = True,
        limit: int = 80,
    ) -> list[dict[str, Any]]:
        """Enumerate top-level windows with sanitized metadata."""
        rows: list[dict[str, Any]] = []

        def callback(handle: int, _: Any) -> bool:
            if len(rows) >= max(1, int(limit)):
                # Returning False makes EnumWindows report failure; pywin32
                # can then raise for an unrelated native last-error value.
                # Keep enumeration successful without reading more metadata.
                return True
            try:
                row = self._row(int(handle))
            except Exception:
                return True
            if visible_only and (not row.get("visible") or row.get("minimized") or not row.get("title")):
                return True
            if self._matches(row, app_name=app_name, window_title=window_title):
                rows.append(row)
            return True

        self._gui.EnumWindows(callback, None)
        return rows

    def active_window(self) -> dict[str, Any]:
        """Reject missing or changing identities rather than returning a stale target."""
        hwnd = self.active_window_handle()
        if not hwnd:
            raise _WindowUnavailable("no_foreground")
        row = self._row(hwnd)
        current = self.active_window_handle()
        if not current:
            raise _WindowUnavailable("no_foreground")
        if current != hwnd:
            raise _WindowUnavailable("foreground_changed")
        if not row["process_id"] or not row.get("process"):
            raise _WindowUnavailable("process_unavailable")
        if self._process_id(hwnd) != row["process_id"]:
            raise _WindowUnavailable("foreground_changed")
        if row.get("minimized"):
            raise _WindowUnavailable("window_minimized")
        return row

    @contextmanager
    def watch_window_process(self, hwnd: int) -> Iterator[Callable[[int], str] | None]:
        """Pin the original owner before WM_CLOSE. Never reopen a recycled PID."""
        pid = self._process_id(hwnd)
        if not pid:
            raise _WindowUnavailable("target_unavailable")
        try:
            event = self._module_loader("win32event")
            api = self._module_loader("win32api")
            process = api.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE only
        except Exception:
            # Observing process lifetime is optional; it requires separate rights.
            process = None

        def wait(timeout_ms: int) -> str:
            try:
                result = event.WaitForSingleObject(process, timeout_ms)
            except Exception:
                return "unknown"
            if result == event.WAIT_OBJECT_0:
                return "exited"
            if result == event.WAIT_TIMEOUT:
                return "still_running"
            return "unknown"

        try:
            if self._process_id(hwnd) != pid:
                raise _WindowUnavailable("target_changed")
            yield wait if process else None
        finally:
            if process:
                process.Close()

    def _is_maximized(self, handle: int) -> bool:
        """Read current placement through an API exported by pywin32."""
        # win32gui does not expose IsZoomed. Placement's restore flags describe
        # a future restore; only showCmd == SW_SHOWMAXIMIZED means maximized now.
        return bool(self._gui.GetWindowPlacement(int(handle))[1] == 3)

    def window_state(self, handle: int) -> dict[str, Any]:
        """Observe one target without depending on its title or process metadata."""
        hwnd = int(handle)
        state: dict[str, Any] = {"hwnd": hwnd, "exists": bool(self._gui.IsWindow(hwnd))}
        if not state["exists"]:
            return state
        state.update(
            visible=bool(self._gui.IsWindowVisible(hwnd)),
            minimized=bool(self._gui.IsIconic(hwnd)),
            maximized=self._is_maximized(hwnd),
            foreground=self.active_window_handle() == hwnd,
        )
        return state

    @cached_property
    def _foreground_thread_info(self) -> Callable[[], Any]:
        """WindowFromPoint ignores mouse capture on the foreground input queue."""
        import ctypes
        from ctypes import wintypes as wt

        class GuiThreadInfo(ctypes.Structure):
            _fields_ = [
                ("cbSize", wt.DWORD), ("flags", wt.DWORD),
                ("hwndActive", wt.HWND), ("hwndFocus", wt.HWND), ("hwndCapture", wt.HWND),
                ("hwndMenuOwner", wt.HWND), ("hwndMoveSize", wt.HWND), ("hwndCaret", wt.HWND),
                ("rcCaret", wt.RECT),
            ]

        query = getattr(ctypes, "WinDLL")("user32").GetGUIThreadInfo
        query.argtypes = [wt.DWORD, ctypes.POINTER(GuiThreadInfo)]
        query.restype = wt.BOOL

        def read() -> GuiThreadInfo:
            info = GuiThreadInfo()
            info.cbSize = ctypes.sizeof(info)
            if not query(0, ctypes.byref(info)):
                raise RuntimeError("mouse_capture_unavailable")
            return info

        return read

    def mouse_capture_window(self, expected_hwnd: int) -> int:
        """Verify the input queue still belongs to the sampled foreground."""
        info = self._foreground_thread_info()
        if info.hwndActive != expected_hwnd or self.active_window_handle() != expected_hwnd:
            raise RuntimeError("foreground_changed")
        return int(info.hwndCapture or 0)

    def hit_test(self, x: int, y: int) -> dict[str, Any]:
        """Return metadata for the window at a screen point."""
        handle = int(self._gui.WindowFromPoint((int(x), int(y))))
        hit = {"x": int(x), "y": int(y), "window": self._row(handle)}
        get_ancestor = getattr(self._gui, "GetAncestor", None)
        if callable(get_ancestor):
            try:
                root = int(get_ancestor(handle, 2))  # GA_ROOT; preserve the child hit.
                if root:
                    hit["root_window"] = self._row(root)
            except Exception:
                pass
        return hit

    @cached_property
    def _set_capture_thread_dpi(self) -> Callable[[int], int | None]:
        import ctypes
        from ctypes import wintypes as wt

        set_context = getattr(ctypes, "WinDLL")("user32").SetThreadDpiAwarenessContext
        set_context.argtypes = [wt.HANDLE]
        set_context.restype = wt.HANDLE
        return cast(Callable[[int], int | None], set_context)

    @contextmanager
    def physical_capture_coordinates(self) -> Iterator[None]:
        """Use per-monitor physical coordinates, even under a system-aware host."""
        try:
            set_context = self._set_capture_thread_dpi
            previous = set_context(-4)  # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2
        except (AttributeError, OSError):
            raise RuntimeError("window_dpi_unavailable") from None
        if not previous:
            raise RuntimeError("window_dpi_unavailable")
        try:
            yield
        finally:
            if not set_context(previous):
                raise RuntimeError("window_dpi_unavailable")

    def capture_window_pixels(self, hwnd: int, native: Mapping[str, Any]) -> NativeSidecarFrame:
        from .window_sidecar import capture_wgc

        return capture_wgc(hwnd, native)

    @cached_property
    def _capture_window_queries(self) -> tuple[Any, Any]:
        import ctypes
        from ctypes import wintypes as wt

        load = getattr(ctypes, "WinDLL")
        dwm = load("dwmapi").DwmGetWindowAttribute
        dwm.argtypes = [wt.HWND, wt.DWORD, wt.LPVOID, wt.DWORD]
        dwm.restype = wt.LONG
        region = load("user32").GetWindowRgnBox
        region.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        region.restype = ctypes.c_int
        return dwm, region

    def visible_capture_window(self, hwnd: int) -> dict[str, Any]:
        """Read physical bounds and visibility for an exact top-level HWND, without focus."""
        import ctypes
        from ctypes import wintypes as wt

        gui = self._gui
        if not gui.IsWindow(hwnd) or gui.GetWindowLong(hwnd, -16) & 0x40000000:  # GWL_STYLE / WS_CHILD
            return {}
        thread, pid = self._process.GetWindowThreadProcessId(hwnd)
        if not thread or not pid:
            return {}
        row = {"process_id": pid, "thread_id": thread, "minimized": bool(gui.IsIconic(hwnd)),
               "visible": bool(gui.IsWindowVisible(hwnd))}
        if row["minimized"] or not row["visible"]:
            return row
        dwm, region = self._capture_window_queries
        cloaked, visible = wt.DWORD(), wt.RECT()
        if dwm(hwnd, 14, ctypes.byref(cloaked), ctypes.sizeof(cloaked)) != 0:  # DWMWA_CLOAKED
            raise RuntimeError("window_visibility_unavailable")
        if cloaked.value:
            row["visible"] = False
            return row
        # Layered, transparent, or redirection-less windows can expose pixels
        # from below. Explicit window regions may also have holes.
        if gui.GetWindowLong(hwnd, -20) & (0x80000 | 0x20 | 0x200000) or region(hwnd, ctypes.byref(visible)):
            return {**row, "unsupported_surface": True}
        if dwm(hwnd, 9, ctypes.byref(visible), ctypes.sizeof(visible)) != 0:  # DWMWA_EXTENDED_FRAME_BOUNDS
            raise RuntimeError("window_bounds_unavailable")
        return {
            **row, "bounds": tuple(gui.GetWindowRect(hwnd)),
            "visible_bounds": (visible.left, visible.top, visible.right, visible.bottom),
        }

    def _transparent_overlay(self, hwnd: int) -> bool:
        # WS_EX_TRANSPARENT alone says nothing about pixels. Only allow a
        # layered, click-through window with explicit global alpha zero.
        try:
            style = self._gui.GetWindowLong(hwnd, -20)
            if style & 0x80020 != 0x80020:
                return False
            _, alpha, flags = self._gui.GetLayeredWindowAttributes(hwnd)
            return bool(flags & 2) and alpha == 0  # LWA_ALPHA
        except Exception:
            return False

    def regions_unoccluded(self, hwnd: int, regions: tuple[CaptureRegion, ...]) -> bool:
        """Bound visible top-level occlusion in the same pixel space as GetWindowRect."""
        return self._blocking_window(hwnd, regions) is None

    def point_obstruction(self, hwnd: int, *points: tuple[int, int]) -> dict[str, Any] | None:
        """Return the first possible visual blocker across the checked points."""
        blocker = self._blocking_window(hwnd, tuple(CaptureRegion(x, y, 1, 1) for x, y in points))
        if blocker is None:
            return None
        pid = self._process_id(blocker)
        if pid is None:
            raise RuntimeError("window_identity_unavailable")
        return {"hwnd": blocker, "process_id": pid}

    def _blocking_window(self, hwnd: int, regions: tuple[CaptureRegion, ...]) -> int | None:
        gui = self._gui
        top = int(gui.GetWindow(hwnd, 0))  # GW_HWNDFIRST
        handle = top
        previous = 0
        seen: set[int] = set()
        while handle and len(seen) < 1024:
            if handle in seen or not gui.IsWindow(handle) or (previous and int(gui.GetWindow(handle, 3)) != previous):
                raise RuntimeError("window_order_unavailable")
            if handle == hwnd:
                if int(gui.GetWindow(hwnd, 0)) != top:
                    raise RuntimeError("window_order_unavailable")
                return None
            if gui.IsWindowVisible(handle) and not gui.IsIconic(handle):
                left, upper, right, lower = gui.GetWindowRect(handle)
                if right <= left or lower <= upper:
                    raise RuntimeError("window_bounds_unavailable")
                overlaps = any(left < r.left + r.width and r.left < right
                               and upper < r.top + r.height and r.top < lower for r in regions)
                if overlaps and not self._transparent_overlay(handle):
                    return handle
            seen.add(handle)
            previous, handle = handle, int(gui.GetWindow(handle, 2))  # GW_HWNDNEXT
        raise RuntimeError("window_order_unavailable")

    def window_routing(self, hwnd: int, x: int | None = None, y: int | None = None) -> dict[str, Any]:
        """Sample screen occlusion and input routing independently; never send input."""
        gui = self._gui
        if (x is None) != (y is None):
            raise ValueError("point_requires_both_coordinates")
        point = (x, y) if x is not None and y is not None else self.cursor_position()
        x, y = point
        foreground = self.active_window_handle()
        rows: dict[int, dict[str, Any]] = {}

        def row(handle: int) -> dict[str, Any] | None:
            if not handle:
                return None
            if handle not in rows:
                rows[handle] = self._row(handle)
            return rows[handle]

        target = row(hwnd) if gui.IsWindow(hwnd) else None
        parent = int(gui.GetAncestor(hwnd, 2)) if target is not None else 0  # GA_ROOT
        foreground_row = row(foreground)
        hit = int(gui.WindowFromPoint(point) or 0)
        hit_row = row(hit)
        hit_root = row(int(gui.GetAncestor(hit, 2))) if hit else None
        visual: dict[str, Any] = {"status": "unavailable", "blocker": None}
        target_status = "unavailable"
        if target is not None and parent != hwnd:
            target_status = "not_top_level"
        elif target is not None and target.get("minimized"):
            target_status = "minimized"
        elif target is not None and not target.get("visible"):
            target_status = "hidden"
        elif (target is not None and target.get("process_id") and target.get("rect")
              and target.get("minimized") is False):
            target_status = "visible"
            rect = target["rect"]
            if not (rect["left"] <= x < rect["right"] and rect["top"] <= y < rect["bottom"]):
                visual["status"] = "outside_target"
            else:
                try:
                    blocker = self._blocking_window(hwnd, (CaptureRegion(x, y, 1, 1),))
                    if blocker is None:
                        visual["status"] = "clear"
                    else:
                        visual = {"status": "possibly_obscured", "blocker": row(blocker)}
                except Exception:
                    # A failed Z-order probe does not erase independent input evidence.
                    pass

        mouse: dict[str, Any] = {"source": "unknown", "recipient": None, "root": None, "targets_window": None}
        keyboard = None
        if foreground:
            try:
                info = self._foreground_thread_info()
                if info.hwndActive != foreground:
                    raise RuntimeError("foreground_changed")
                focused = row(int(info.hwndFocus or 0))
                captured = int(info.hwndCapture or 0)
                recipient = row(captured) if captured else hit_row
                root = row(int(gui.GetAncestor(captured, 2))) if captured else hit_root
                current = self._foreground_thread_info()
                if (current.hwndActive, current.hwndFocus, current.hwndCapture) != (
                    info.hwndActive, info.hwndFocus, info.hwndCapture
                ):
                    raise RuntimeError("routing_changed")
                keyboard = focused if focused and focused.get("process_id") else None
                if (recipient and root and recipient.get("process_id") and root.get("process_id")
                        and root.get("visible") and root.get("minimized") is False):
                    mouse = {
                        "source": "mouse_capture" if captured else "point_hit",
                        "recipient": recipient,
                        "root": root,
                        "targets_window": target is not None and target_status == "visible" and root["hwnd"] == hwnd
                        and root["process_id"] == target["process_id"] == recipient["process_id"],
                    }
            except Exception:
                # Do not guess a receiver if the foreground queue is unavailable.
                pass
        if (self.active_window_handle() != foreground or int(gui.WindowFromPoint(point) or 0) != hit
                or any(self._process_id(handle) != value["process_id"] for handle, value in rows.items())):
            raise _WindowUnavailable("routing_changed")
        return {
            "point": {"x": x, "y": y},
            "target": target,
            "target_status": target_status,
            "foreground": foreground_row,
            "keyboard_focus": keyboard,
            "point_hit": hit_row,
            "point_root": hit_root,
            "mouse": mouse,
            "visual": visual,
            "same_pid_different_hwnd": bool(
                target and foreground_row and target.get("process_id")
                and target["process_id"] == foreground_row["process_id"] and hwnd != foreground
            ),
        }

    def _uia_target_handle(
        self, *, app_name: str | None, window_title: str | None
    ) -> int | None:
        """Find a requested top-level target without using ``list_windows``."""
        if app_name is None and window_title is None:
            return self.active_window_handle() or None
        target: int | None = None

        def callback(handle: int, _: Any) -> bool:
            nonlocal target
            if target is not None:
                return True
            try:
                row = self._row(int(handle))
            except Exception:
                return True
            if not row.get("visible") or not row.get("title"):
                return True
            if self._matches(row, app_name=app_name, window_title=window_title):
                target = int(handle)
                # A normal early stop can raise through pywin32 when last
                # error is nonzero. Keep the first match and skip later rows.
            return True

        try:
            self._gui.EnumWindows(callback, None)
        except Exception:
            return None
        return target

    def uia_snapshot(
        self,
        *,
        app_name: str | None = None,
        window_title: str | None = None,
        depth: int = 3,
    ) -> list[dict[str, Any]]:
        """Return a copied UIA tree without substituting a Win32 window list."""
        target_handle = self._uia_target_handle(app_name=app_name, window_title=window_title)
        if target_handle is None:
            from winact_mcp.backends.uia_worker import UiaSnapshotUnavailableError

            raise UiaSnapshotUnavailableError("uia_target_unavailable")
        with self._uia_worker_lock:
            if self._uia_worker is None:
                from winact_mcp.backends.uia_worker import UiaSnapshotProcess

                factory = self._uia_worker_factory or UiaSnapshotProcess
                self._uia_worker = factory()
            worker = self._uia_worker
        result = worker.snapshot(
            target_handle=target_handle, depth=max(0, min(int(depth), 10))
        )
        if not result.available:
            from winact_mcp.backends.uia_worker import UiaSnapshotUnavailableError

            raise UiaSnapshotUnavailableError(str(result.code or "uia_unavailable"))
        return [dict(tree) for tree in result.trees]

    def window_op(self, handle: int, *, op: str, force: bool = False) -> dict[str, Any]:
        """Perform a bounded top-level window operation."""
        hwnd = int(handle)
        normalized = str(op).strip().casefold()
        show_window = getattr(self._gui, "ShowWindow", None)
        if normalized in {"minimize", "restore", "maximize"} and not callable(show_window):
            raise RuntimeError("ShowWindow is unavailable")
        show_window_fn = cast(Callable[[int, int], Any], show_window)
        if normalized == "minimize":
            show_window_fn(hwnd, 6)
        elif normalized == "restore":
            show_window_fn(hwnd, 9)
        elif normalized == "maximize":
            show_window_fn(hwnd, 3)
        elif normalized in {"foreground", "activate"}:
            if self._gui.IsIconic(hwnd):
                raise _WindowUnavailable("window_minimized")
            try:
                self._gui.SetForegroundWindow(hwnd)
            except Exception as exc:
                # SetForegroundWindow does not document a last-error code for
                # denial. PyWin32 raises error(0, "SetForegroundWindow", ...).
                if (getattr(exc, "winerror", None), getattr(exc, "funcname", None)) != (0, "SetForegroundWindow"):
                    raise
                raise ForegroundRequestRefused("foreground_request_refused") from None
        elif normalized == "close":
            # force is policy consent, not permission to kill or to block on
            # the recipient's message loop (e.g. an unsaved-work dialog).
            self._gui.PostMessage(hwnd, 0x0010, 0, 0)
        else:
            raise ValueError(f"unsupported window operation: {op!r}")
        if normalized == "close":
            # The target may already have been destroyed by WM_CLOSE.  A
            # title/rectangle lookup must not turn that into a delivery error.
            try:
                window = self.window_state(hwnd)
            except Exception:  # noqa: BLE001 - post-close observation cannot undo delivery
                window = {"hwnd": hwnd, "verification": "unavailable"}
        else:
            window = self._row(hwnd)
        return {"hwnd": hwnd, "op": normalized, "window": window}

    def launch_app(
        self, target: str, args: list[str] | None = None, cwd: str | None = None, force: bool = False
    ) -> dict[str, Any]:
        """Launch a process only after higher-level policy approval."""
        del force
        process = subprocess.Popen([str(target), *(args or [])], cwd=cwd or None)
        return {"process_id": int(process.pid), "target": str(target)}


class PyWinAutoBackend:
    """Minimal lazy UI Automation boundary for later snapshot tools."""

    name = "pywinauto"

    def __init__(self, *, module_loader: Callable[[str], Any]) -> None:
        self._module = module_loader("pywinauto")

    def desktop(self, *, backend: str = "uia") -> Any:
        """Create a pywinauto Desktop only when explicitly requested."""
        return self._module.Desktop(backend=backend)


WIN32_CAPABILITIES = {
    "sendinput": ("keyboard", "mouse", "release_all"),
    "pywin32": ("window_enumeration", "foreground_window"),
    "pywinauto": ("uia", "window_automation"),
    "win32_display_topology": ("monitor_enumeration", "per_monitor_dpi", "virtual_screen"),
}


def probe_win32_backend(
    name: str,
    *,
    platform_name: str | None = None,
    finder: ModuleFinder | None = None,
) -> BackendStatus:
    """Probe one Windows adapter without importing it."""
    normalized = str(name).strip().casefold()
    capabilities = WIN32_CAPABILITIES.get(normalized, ())
    if normalized not in WIN32_CAPABILITIES:
        return BackendStatus(
            name=normalized,
            state=AvailabilityState.UNAVAILABLE,
            reason=f"unknown Win32 backend: {normalized}",
        )
    if not is_windows(platform_name):
        return unsupported_windows_status(
            normalized,
            value=platform_name,
            capabilities=capabilities,
        )
    dependencies = {
        "sendinput": (),
        "pywin32": ("win32gui", "win32process"),
        "pywinauto": ("pywinauto",),
        "win32_display_topology": (),
    }[normalized]
    kwargs = {"finder": finder} if finder is not None else {}
    missing = [
        dependency
        for dependency in dependencies
        if not module_available(dependency, **kwargs)
    ]
    if missing:
        return BackendStatus(
            name=normalized,
            state=AvailabilityState.UNAVAILABLE,
            reason=f"optional dependency is not installed: {missing[0]}",
            capabilities=capabilities,
        )
    return BackendStatus(
        name=normalized,
        state=AvailabilityState.AVAILABLE,
        reason="backend is available",
        capabilities=capabilities,
    )


_SM_XVIRTUALSCREEN = 76
_SM_YVIRTUALSCREEN = 77
_SM_CXVIRTUALSCREEN = 78
_SM_CYVIRTUALSCREEN = 79
_MDT_EFFECTIVE_DPI = 0
_MONITORINFOF_PRIMARY = 0x1


def enumerate_monitors(*, platform_name: str | None = None) -> dict[str, Any]:
    """Enumerate monitors, per-monitor DPI, and the signed virtual-screen rect.

    Returns the Raw topology dict contract consumed by
    ``DisplayTopologyService.enumerate_fn``: top-level ``virtual`` and
    ``monitors`` keys. Off-Windows this raises ``BackendUnavailableError``
    without importing ctypes (probe-before-import convention).

    Note: monitor entries never include a "rotation" key. ``MonitorInfo``
    accepts one (defaulting to "unknown") as reserved-for-future-use, but it
    is not populated from Win32 here and is not part of the topology
    fingerprint's staleness contract (WR-02).
    """
    if not is_windows(platform_name):
        raise BackendUnavailableError(
            unsupported_windows_status(
                "win32_display_topology",
                value=platform_name,
                capabilities=WIN32_CAPABILITIES["win32_display_topology"],
            )
        )
    import ctypes
    from ctypes import wintypes

    class _Rect(ctypes.Structure):
        _fields_ = [
            ("left", wintypes.LONG),
            ("top", wintypes.LONG),
            ("right", wintypes.LONG),
            ("bottom", wintypes.LONG),
        ]

    class _MonitorInfoExW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", _Rect),
            ("rcWork", _Rect),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * 32),
        ]

    win_dll: Any = getattr(ctypes, "WinDLL")
    user32 = win_dll("user32", use_last_error=True)

    virtual = {
        "left": int(user32.GetSystemMetrics(_SM_XVIRTUALSCREEN)),
        "top": int(user32.GetSystemMetrics(_SM_YVIRTUALSCREEN)),
        "width": int(user32.GetSystemMetrics(_SM_CXVIRTUALSCREEN)),
        "height": int(user32.GetSystemMetrics(_SM_CYVIRTUALSCREEN)),
    }

    monitors: list[dict[str, Any]] = []

    def _dpi_for_monitor(hmonitor: int) -> tuple[int, int, str, str | None]:
        dpi_x = ctypes.c_uint()
        dpi_y = ctypes.c_uint()
        try:
            shcore = win_dll("shcore", use_last_error=True)
            result = shcore.GetDpiForMonitor(
                hmonitor, _MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y)
            )
            if result != 0:
                raise OSError(f"GetDpiForMonitor failed with HRESULT {result}")
        except (AttributeError, OSError) as exc:
            return 96, 96, "fallback_96", type(exc).__name__
        return int(dpi_x.value), int(dpi_y.value), "get_dpi_for_monitor", None

    win_func_type: Any = getattr(ctypes, "WINFUNCTYPE")
    monitor_enum_proc = win_func_type(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(_Rect),
        wintypes.LPARAM,
    )

    def _callback(hmonitor: Any, _hdc: Any, _rect: Any, _lparam: Any) -> bool:
        info = _MonitorInfoExW()
        info.cbSize = ctypes.sizeof(_MonitorInfoExW)
        if not user32.GetMonitorInfoW(hmonitor, ctypes.byref(info)):
            return True
        dpi_x, dpi_y, dpi_source, dpi_reason = _dpi_for_monitor(hmonitor)
        entry: dict[str, Any] = {
            "bounds": (
                int(info.rcMonitor.left),
                int(info.rcMonitor.top),
                int(info.rcMonitor.right),
                int(info.rcMonitor.bottom),
            ),
            "work": (
                int(info.rcWork.left),
                int(info.rcWork.top),
                int(info.rcWork.right),
                int(info.rcWork.bottom),
            ),
            "dpi_x": dpi_x,
            "dpi_y": dpi_y,
            "primary": bool(info.dwFlags & _MONITORINFOF_PRIMARY),
            "device": str(info.szDevice),
            "dpi_source": dpi_source,
        }
        if dpi_reason is not None:
            entry["dpi_reason"] = dpi_reason
        monitors.append(entry)
        return True

    callback = monitor_enum_proc(_callback)
    user32.EnumDisplayMonitors(None, None, callback, 0)

    return {"virtual": virtual, "monitors": monitors}


class Win32MonitorEnumerator:
    """Probe-gated adapter exposing monitor/DPI/virtual-screen enumeration."""

    name = "win32_display_topology"

    def __init__(self, *, platform_name: str | None = None) -> None:
        status = probe_win32_backend(
            "win32_display_topology", platform_name=platform_name
        )
        if not status.available:
            # Raise BackendUnavailableError (not the generic per-state dispatch
            # from status.require_available()) so construction fails the same
            # way enumerate_monitors() does off-Windows -- a single catchable
            # error type for this adapter's contract.
            raise BackendUnavailableError(status)
        self._platform_name = platform_name

    def enumerate(self) -> dict[str, Any]:
        """Return the Raw topology dict contract for DisplayTopologyService."""
        return enumerate_monitors(platform_name=self._platform_name)


def create_window_backend(
    name: str,
    *,
    platform_name: str | None = None,
    finder: ModuleFinder | None = None,
    module_loader: Callable[[str], Any] = importlib.import_module,
) -> PyWin32WindowBackend | PyWinAutoBackend:
    """Explicitly import and construct a pywin32 or pywinauto adapter."""
    status = probe_win32_backend(name, platform_name=platform_name, finder=finder)
    status.require_available()
    if status.name == "pywin32":
        try:
            return PyWin32WindowBackend(module_loader=module_loader)
        except Exception as exc:
            raise BackendUnavailableError(
                BackendStatus(
                    name=status.name,
                    state=AvailabilityState.UNAVAILABLE,
                    reason=f"pywin32 initialization failed ({type(exc).__name__})",
                    capabilities=status.capabilities,
                )
            ) from None
    if status.name == "pywinauto":
        try:
            return PyWinAutoBackend(module_loader=module_loader)
        except Exception as exc:
            raise BackendUnavailableError(
                BackendStatus(
                    name=status.name,
                    state=AvailabilityState.UNAVAILABLE,
                    reason=f"pywinauto initialization failed ({type(exc).__name__})",
                    capabilities=status.capabilities,
                )
            ) from None
    raise ValueError("sendinput is an input backend, not a window backend")


def configure_dpi_awareness(*, platform_name: str | None = None) -> bool:
    """Apply process DPI awareness only during explicit Windows startup."""
    if not is_windows(platform_name):
        return False
    import ctypes

    windll: Any = getattr(ctypes, "windll")
    try:
        windll.shcore.SetProcessDpiAwareness(2)
        return True
    except (AttributeError, OSError):
        try:
            return bool(windll.user32.SetProcessDPIAware())
        except (AttributeError, OSError):
            return False


__all__ = [
    "EXTENDED_KEYS",
    "KEY_TO_SCANCODE",
    "PyWin32WindowBackend",
    "PyWinAutoBackend",
    "SendInputBackend",
    "Win32MonitorEnumerator",
    "configure_dpi_awareness",
    "create_window_backend",
    "enumerate_monitors",
    "probe_win32_backend",
    "scancode_for",
    "supported_scancode_keys",
    "unicode_code_units",
]
