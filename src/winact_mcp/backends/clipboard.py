"""Bounded pywin32 clipboard adapter for the interactive Windows session."""

from __future__ import annotations

import importlib
import time
from typing import Any

from .base import UnsupportedPlatformError, is_windows, unsupported_windows_status

_DWORD_MAX = 0xFFFFFFFF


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

    def _verified_owner(self, expected_pid: int) -> int:
        try:
            owner = self._clipboard.GetClipboardOwner()
            if type(owner) is not int or owner <= 0:
                raise RuntimeError("clipboard_owner_unavailable")
            process = importlib.import_module("win32process")
            _, pid = process.GetWindowThreadProcessId(owner)
        except Exception:
            raise RuntimeError("clipboard_owner_unavailable") from None
        if type(pid) is not int or pid <= 0:
            raise RuntimeError("clipboard_owner_unavailable")
        if pid != expected_pid:
            raise RuntimeError("clipboard_owner_mismatch")
        return owner

    def _read_open_text(self) -> str | None:
        text_format = self._clipboard.CF_UNICODETEXT
        if not self._clipboard.IsClipboardFormatAvailable(text_format):
            return None
        value = self._clipboard.GetClipboardData(text_format)
        return value if isinstance(value, str) else None

    def read_updated_text(self, previous: int, expected_pid: int) -> str | None:
        """Read only a new, stable clipboard revision owned by the target process."""
        if type(previous) is not int or not 0 < previous <= _DWORD_MAX:
            raise ValueError("invalid_clipboard_sequence")
        if type(expected_pid) is not int or not 0 < expected_pid <= _DWORD_MAX:
            raise ValueError("invalid_clipboard_owner")
        sequence = self.sequence_number()
        if sequence == previous:
            return None

        self._open()
        try:
            # Opening can block, and fetching delayed data can trigger rendering.
            if self.sequence_number() != sequence:
                raise RuntimeError("clipboard_sequence_changed")
            owner = self._verified_owner(expected_pid)
            try:
                text = self._read_open_text()
            except Exception:
                raise RuntimeError("clipboard_read_failed") from None
            if text is None:
                raise RuntimeError("clipboard_text_unavailable")
            if self._verified_owner(expected_pid) != owner:
                raise RuntimeError("clipboard_owner_mismatch")
            if self.sequence_number() != sequence:
                raise RuntimeError("clipboard_sequence_changed")
            return text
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
