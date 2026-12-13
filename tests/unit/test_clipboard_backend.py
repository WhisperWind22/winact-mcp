from __future__ import annotations

from typing import Any

import pytest

from winact_mcp.backends.base import UnsupportedPlatformError
from winact_mcp.backends.clipboard import PyWin32ClipboardBackend


class FakeClipboardModule:
    CF_UNICODETEXT = 13

    def __init__(self, value: Any = "hello") -> None:
        self.value = value
        self.calls: list[object] = []

    def OpenClipboard(self) -> None:
        self.calls.append("open")

    def CloseClipboard(self) -> None:
        self.calls.append("close")

    def IsClipboardFormatAvailable(self, value: int) -> bool:
        self.calls.append(("available", value))
        return self.value is not None

    def GetClipboardData(self, value: int) -> Any:
        self.calls.append(("get", value))
        return self.value

    def EmptyClipboard(self) -> None:
        self.calls.append("empty")

    def SetClipboardText(self, text: str, value: int) -> None:
        self.calls.append(("set", text, value))
        self.value = text


def test_clipboard_backend_reads_and_writes_unicode_text_and_always_closes() -> None:
    module = FakeClipboardModule("Привет")
    backend = PyWin32ClipboardBackend(platform_name="Windows", module=module)

    assert backend.get_text() == "Привет"
    backend.set_text("готово")

    assert module.value == "готово"
    assert module.calls == [
        "open",
        ("available", 13),
        ("get", 13),
        "close",
        "open",
        "empty",
        ("set", "готово", 13),
        "close",
    ]


def test_clipboard_backend_closes_after_read_failure() -> None:
    module = FakeClipboardModule(object())
    backend = PyWin32ClipboardBackend(platform_name="Windows", module=module)

    assert backend.get_text() is None
    assert module.calls[-1] == "close"


def test_clipboard_backend_rejects_non_windows_platform() -> None:
    with pytest.raises(UnsupportedPlatformError):
        PyWin32ClipboardBackend(platform_name="Linux", module=FakeClipboardModule())
