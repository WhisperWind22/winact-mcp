"""Bounded pywin32 clipboard adapter for the interactive Windows session."""

from __future__ import annotations

import importlib
import time
from typing import Any

from .base import UnsupportedPlatformError, is_windows, unsupported_windows_status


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
        last_error: Exception | None = None
        for attempt in range(self._open_attempts):
            try:
                self._clipboard.OpenClipboard()
                return
            except Exception as exc:
                last_error = exc
                if attempt + 1 < self._open_attempts:
                    time.sleep(self._retry_delay)
        raise RuntimeError("clipboard_busy") from last_error

    def get_text(self) -> str | None:
        self._open()
        try:
            text_format = self._clipboard.CF_UNICODETEXT
            if not self._clipboard.IsClipboardFormatAvailable(text_format):
                return None
            value = self._clipboard.GetClipboardData(text_format)
            return value if isinstance(value, str) else None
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
