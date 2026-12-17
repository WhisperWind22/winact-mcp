"""Bounded pywin32 clipboard adapter for the interactive Windows session."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import cache
import importlib
import sys
import time
from typing import Any

from .base import UnsupportedPlatformError, is_windows, unsupported_windows_status

_DWORD_MAX = 0xFFFFFFFF


@dataclass(frozen=True, slots=True)
class ClipboardUpdate:
    text: str = field(repr=False)
    owner_verified: bool
    owner_status: str | None = None
    freshness: str = "sequence"


class OwnerUnavailable(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__("clipboard_owner_unavailable")
        self.reason = reason


@cache
def _owner_api() -> Any:
    if sys.platform != "win32":
        raise OSError("clipboard_owner_unavailable")
    import ctypes
    from ctypes import wintypes

    get_owner = ctypes.WinDLL("user32", use_last_error=True).GetClipboardOwner
    get_owner.argtypes = []
    get_owner.restype = wintypes.HWND
    return get_owner


def _native_owner() -> int:
    """pywin32 raises on a null HWND even when Win32 reports no error."""
    if sys.platform != "win32":
        raise OSError("clipboard_owner_unavailable")
    import ctypes

    get_owner = _owner_api()
    ctypes.set_last_error(0)
    hwnd = get_owner()
    if not hwnd and ctypes.get_last_error():
        raise OSError("clipboard_owner_unavailable")
    return int(hwnd or 0)


class PyWin32ClipboardBackend:
    """Read and write Unicode text while always closing the Win32 clipboard."""

    name = "pywin32"

    def __init__(
        self,
        *,
        platform_name: str | None = None,
        module: Any | None = None,
        open_attempts: int = 5,
        retry_delay: float = 0.02,
    ) -> None:
        if not is_windows(platform_name):
            raise UnsupportedPlatformError(
                unsupported_windows_status("pywin32_clipboard", value=platform_name)
            )
        self._clipboard = module or importlib.import_module("win32clipboard")
        self._get_owner = (lambda: module.GetClipboardOwner()) if module is not None else _native_owner
        self._open_attempts = max(1, int(open_attempts))
        self._retry_delay = max(0.0, float(retry_delay))

    def _open(self) -> None:
        for attempt in range(self._open_attempts):
            try:
                self._clipboard.OpenClipboard()
                return
            except Exception:
                if attempt + 1 < self._open_attempts:
                    time.sleep(self._retry_delay)
        raise RuntimeError("clipboard_busy")

    def sequence_number(self) -> int:
        """Return a comparable change token; zero means no clipboard access."""
        try:
            value = self._clipboard.GetClipboardSequenceNumber()
        except Exception:
            raise RuntimeError("clipboard_sequence_unavailable") from None
        # pywin32 exposes the Win32 DWORD as a signed C int on some versions.
        if type(value) is not int or not -(1 << 31) <= value <= _DWORD_MAX or not value:
            raise RuntimeError("clipboard_sequence_unavailable")
        return value & _DWORD_MAX

    @contextmanager
    def watch_updates(self) -> Iterator[Callable[[], bool]]:
        """One message-only window per copy, owned and drained by the calling thread."""
        if sys.platform != "win32":
            raise RuntimeError("clipboard_sequence_unavailable")
        import ctypes
        from ctypes import wintypes as wt

        user = ctypes.WinDLL("user32", use_last_error=True)
        create = user.CreateWindowExW
        create.argtypes = [wt.DWORD, wt.LPCWSTR, wt.LPCWSTR, wt.DWORD, ctypes.c_int, ctypes.c_int,
                           ctypes.c_int, ctypes.c_int, wt.HWND, wt.HMENU, wt.HINSTANCE, wt.LPVOID]
        create.restype = wt.HWND
        for func in (user.AddClipboardFormatListener, user.RemoveClipboardFormatListener, user.DestroyWindow):
            func.argtypes = [wt.HWND]
            func.restype = wt.BOOL
        peek = user.PeekMessageW
        peek.argtypes = [ctypes.POINTER(wt.MSG), wt.HWND, wt.UINT, wt.UINT, wt.UINT]
        peek.restype = wt.BOOL
        hwnd = create(0, "STATIC", None, 0, 0, 0, 0, 0, -3, None, None, None)  # HWND_MESSAGE
        if not hwnd:
            raise RuntimeError("clipboard_sequence_unavailable")
        try:
            if not user.AddClipboardFormatListener(hwnd):
                raise RuntimeError("clipboard_sequence_unavailable")
            message = wt.MSG()

            def changed() -> bool:
                # WM_CLIPBOARDUPDATE, PM_REMOVE. Never pump unrelated UI messages.
                if not peek(ctypes.byref(message), hwnd, 0x031D, 0x031D, 1):
                    return False
                if message.message != 0x031D:  # WM_QUIT bypasses message filters.
                    user.PostQuitMessage(message.wParam)
                    raise RuntimeError("clipboard_sequence_unavailable")
                return True

            try:
                yield changed
            finally:
                user.RemoveClipboardFormatListener(hwnd)
        finally:
            user.DestroyWindow(hwnd)

    def read_notified_text(self, changed: Callable[[], bool], expected_pid: int) -> ClipboardUpdate | None:
        """Read after an independent change notification when the counter is unavailable."""
        if not changed():
            return None

        return self._read_revision(expected_pid, True, changed, allow_unknown_owner=True, notified=True)

    def _verified_owner(self, expected_pid: int, allow_ownerless: bool) -> int:
        try:
            owner = self._get_owner()
        except Exception:
            raise OwnerUnavailable("owner_lookup_failed") from None
        if type(owner) is not int or owner < 0:
            raise OwnerUnavailable("owner_lookup_failed")
        if not owner:
            if allow_ownerless is True:
                return 0
            raise OwnerUnavailable("null_owner")
        try:
            process = importlib.import_module("win32process")
            _, pid = process.GetWindowThreadProcessId(owner)
        except Exception:
            raise OwnerUnavailable("pid_unavailable") from None
        if type(pid) is not int or pid <= 0:
            raise OwnerUnavailable("pid_unavailable")
        if pid != expected_pid:
            raise RuntimeError("clipboard_owner_mismatch")
        return owner

    def _read_open_text(self) -> str | None:
        text_format = self._clipboard.CF_UNICODETEXT
        if not self._clipboard.IsClipboardFormatAvailable(text_format):
            return None
        value = self._clipboard.GetClipboardData(text_format)
        return value if isinstance(value, str) else None

    def read_updated_text(self, previous: int, expected_pid: int, *,
                          allow_ownerless: bool = False) -> ClipboardUpdate | None:
        """Require a new stable revision; only an explicit NULL HWND can be unverified."""
        return self._read_sequence(previous, expected_pid, allow_ownerless, allow_unknown_owner=False)

    def read_fresh_text(self, previous: int, expected_pid: int) -> ClipboardUpdate | None:
        """Opt-in read: accept stable owner lookup failures, never a known foreign PID."""
        return self._read_sequence(previous, expected_pid, True, allow_unknown_owner=True)

    def _read_sequence(self, previous: int, expected_pid: int, allow_ownerless: bool, *,
                       allow_unknown_owner: bool) -> ClipboardUpdate | None:
        if type(previous) is not int or not 0 < previous <= _DWORD_MAX:
            raise ValueError("invalid_clipboard_sequence")
        if type(expected_pid) is not int or not 0 < expected_pid <= _DWORD_MAX:
            raise ValueError("invalid_clipboard_owner")
        sequence = self.sequence_number()
        if sequence == previous:
            return None
        return self._read_revision(expected_pid, allow_ownerless, lambda: self.sequence_number() != sequence,
                                   allow_unknown_owner=allow_unknown_owner)

    def _read_revision(self, expected_pid: int, allow_ownerless: bool, changed: Callable[[], bool],
                       *, allow_unknown_owner: bool, notified: bool = False) -> ClipboardUpdate:
        def identity() -> tuple[int, str | None]:
            try:
                return self._verified_owner(expected_pid, allow_ownerless), None
            except OwnerUnavailable as exc:
                if not allow_unknown_owner:
                    raise
                return 0, exc.reason

        self._open()
        try:
            # Opening can block, and fetching delayed data can trigger rendering.
            if changed():
                raise RuntimeError("clipboard_sequence_changed")
            owner = identity()
            try:
                text = self._read_open_text()
            except Exception:
                raise RuntimeError("clipboard_read_failed") from None
            if text is None:
                raise RuntimeError("clipboard_text_unavailable")
            if identity() != owner:
                raise RuntimeError("clipboard_owner_mismatch")
            if changed():
                raise RuntimeError("clipboard_sequence_changed")
            return ClipboardUpdate(text, bool(owner[0]), owner[1], "clipboard_update" if notified else "sequence")
        finally:
            try:
                self._clipboard.CloseClipboard()
            except Exception:
                raise RuntimeError("clipboard_read_failed") from None

    def get_text(self) -> str | None:
        self._open()
        try:
            return self._read_open_text()
        finally:
            self._clipboard.CloseClipboard()

    def set_text(self, text: str) -> None:
        self._open()
        try:
            self._clipboard.EmptyClipboard()
            self._clipboard.SetClipboardText(
                str(text), self._clipboard.CF_UNICODETEXT
            )
        finally:
            self._clipboard.CloseClipboard()


__all__ = ["PyWin32ClipboardBackend"]
