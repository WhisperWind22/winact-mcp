from __future__ import annotations

import sys
from types import SimpleNamespace
from typing import Any

import pytest

from winact_mcp.backends.base import UnsupportedPlatformError
from winact_mcp.backends.clipboard import ClipboardUpdate, OwnerUnavailable, PyWin32ClipboardBackend


class FakeClipboardModule:
    CF_UNICODETEXT = 13

    def __init__(self, value: Any = "hello") -> None:
        self.value = value
        self.calls: list[object] = []
        self.sequence = 20
        self.owner = 42

    def GetClipboardSequenceNumber(self) -> int:
        return self.sequence

    def GetClipboardOwner(self) -> int:
        self.calls.append("owner")
        return self.owner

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


@pytest.fixture
def clipboard(monkeypatch: pytest.MonkeyPatch) -> tuple[FakeClipboardModule, PyWin32ClipboardBackend]:
    module = FakeClipboardModule("Сапоги")
    process = SimpleNamespace(GetWindowThreadProcessId=lambda hwnd: (7, 123 if hwnd == 42 else 456))
    monkeypatch.setitem(sys.modules, "win32process", process)
    return module, PyWin32ClipboardBackend(platform_name="Windows", module=module, open_attempts=1)


def test_fresh_read_distinguishes_identical_copies_and_sequence_wrap(clipboard) -> None:
    module, backend = clipboard
    module.sequence = -1
    previous = backend.sequence_number()
    assert previous == 0xFFFFFFFF
    assert backend.read_updated_text(previous, 123) is None
    assert module.calls == []

    for sequence in (1, 2):
        module.sequence = sequence
        assert backend.read_updated_text(previous, 123) == ClipboardUpdate("Сапоги", True)
        previous = sequence
    assert module.calls.count("close") == 2
    assert "empty" not in module.calls
    assert not any(isinstance(call, tuple) and call[0] == "set" for call in module.calls)


def _win32_failure(*args: Any) -> None:
    raise OSError("private data")


def test_fresh_read_rejects_unavailable_sequence(clipboard, monkeypatch) -> None:
    module, backend = clipboard
    module.sequence = 0
    with pytest.raises(RuntimeError, match="^clipboard_sequence_unavailable$"):
        backend.sequence_number()
    monkeypatch.setattr(module, "GetClipboardSequenceNumber", _win32_failure)
    with pytest.raises(RuntimeError, match="^clipboard_sequence_unavailable$"):
        backend.read_updated_text(19, 123)
    assert module.calls == []


@pytest.mark.parametrize("previous,pid", [(0, 123), (19, 0), (19, -1)])
def test_fresh_read_needs_known_baseline_and_pid(clipboard, previous, pid) -> None:
    module, backend = clipboard
    with pytest.raises(ValueError):
        backend.read_updated_text(previous, pid)
    assert module.calls == []


@pytest.mark.parametrize("owner,code", [(0, "unavailable"), (43, "mismatch")])
def test_fresh_read_checks_owner_before_accessing_data(clipboard, owner, code) -> None:
    module, backend = clipboard
    module.owner = owner
    with pytest.raises(RuntimeError, match=f"^clipboard_owner_{code}$"):
        backend.read_updated_text(19, 123)
    assert module.calls == ["open", "owner", "close"]


@pytest.mark.parametrize("owner,reason", [(0, "null_owner"), (None, "owner_lookup_failed"), (42, "pid_unavailable")])
def test_owner_failure_reason_does_not_authorize_text_access(clipboard, monkeypatch, owner, reason):
    module, backend = clipboard
    module.owner = owner
    monkeypatch.setattr(sys.modules["win32process"], "GetWindowThreadProcessId", _win32_failure)
    with pytest.raises(OwnerUnavailable) as error:
        backend.read_updated_text(19, 123)
    assert error.value.reason == reason
    assert module.calls == ["open", "owner", "close"]


@pytest.mark.parametrize("events", [(True, True), (True, False, True)])
def test_another_write_invalidates_the_notification(clipboard, events):
    module, backend = clipboard
    with pytest.raises(RuntimeError, match="clipboard_sequence_changed"):
        backend.read_notified_text(iter(events).__next__, 123)
    assert module.calls[-1] == "close"


def test_notification_cannot_override_foreign_pid(clipboard):
    module, backend = clipboard
    module.owner = 43
    with pytest.raises(RuntimeError, match="clipboard_owner_mismatch"):
        backend.read_notified_text(iter([True, False]).__next__, 123)
    assert ("get", 13) not in module.calls and module.calls[-1] == "close"


def test_opt_in_requires_stable_null_owner_and_new_revision(clipboard, monkeypatch):
    module, backend = clipboard
    module.owner = 0
    assert backend.read_updated_text(20, 123, allow_ownerless=True) is None
    assert module.calls == []
    assert backend.read_updated_text(19, 123, allow_ownerless=True) == ClipboardUpdate("Сапоги", False)
    monkeypatch.setattr(module, "GetClipboardOwner", iter((0, 42)).__next__)
    with pytest.raises(RuntimeError, match="clipboard_owner_mismatch"):
        backend.read_updated_text(19, 123, allow_ownerless=True)


@pytest.mark.parametrize("owner", [43, None, False, -1, _win32_failure])
def test_opt_in_never_treats_foreign_owner_or_api_error_as_null(clipboard, monkeypatch, owner):
    module, backend = clipboard
    if callable(owner):
        monkeypatch.setattr(module, "GetClipboardOwner", owner)
    else:
        module.owner = owner
    with pytest.raises(RuntimeError, match="clipboard_owner_"):
        backend.read_updated_text(19, 123, allow_ownerless=True)
    assert ("get", 13) not in module.calls


@pytest.mark.parametrize("owner,reason", [(None, "owner_lookup_failed"), (42, "pid_unavailable")])
def test_fresh_only_read_accepts_unavailable_owner_after_a_new_revision(clipboard, monkeypatch, owner, reason):
    module, backend = clipboard
    module.owner = owner
    monkeypatch.setattr(sys.modules["win32process"], "GetWindowThreadProcessId", _win32_failure)
    assert backend.read_fresh_text(module.sequence, 123) is None
    assert module.calls == []
    assert backend.read_fresh_text(module.sequence - 1, 123) == ClipboardUpdate("Сапоги", False, reason)
    assert module.calls[-1] == "close"


@pytest.mark.parametrize("owners", [(43,), (None, 43), (None, 42)])
def test_fresh_only_read_still_refuses_foreign_or_changing_identity(clipboard, monkeypatch, owners):
    module, backend = clipboard
    monkeypatch.setattr(module, "GetClipboardOwner", iter(owners).__next__)
    with pytest.raises(RuntimeError, match="clipboard_owner_mismatch"):
        backend.read_fresh_text(module.sequence - 1, 123)
    assert module.calls[-1] == "close"
    if owners[0] == 43:
        assert ("get", 13) not in module.calls


def test_unresolvable_owner_is_not_permission_to_read(clipboard, monkeypatch) -> None:
    module, backend = clipboard
    monkeypatch.setattr(sys.modules["win32process"], "GetWindowThreadProcessId", _win32_failure)
    with pytest.raises(RuntimeError, match="^clipboard_owner_unavailable$"):
        backend.read_updated_text(19, 123)
    assert module.calls == ["open", "owner", "close"]


@pytest.mark.parametrize("values", [(20, 21), (20, 20, 21)])
def test_fresh_read_rejects_change_during_open_or_read(clipboard, monkeypatch, values) -> None:
    module, backend = clipboard
    monkeypatch.setattr(module, "GetClipboardSequenceNumber", iter(values).__next__)
    with pytest.raises(RuntimeError, match="^clipboard_sequence_changed$"):
        backend.read_updated_text(19, 123)
    assert module.calls[-1] == "close"
    if len(values) == 2:
        assert ("get", 13) not in module.calls


def test_fresh_read_rejects_owner_change_during_read(clipboard, monkeypatch) -> None:
    module, backend = clipboard
    monkeypatch.setattr(module, "GetClipboardOwner", iter((42, 43)).__next__)
    with pytest.raises(RuntimeError, match="^clipboard_owner_mismatch$"):
        backend.read_updated_text(19, 123)
    assert module.calls[-1] == "close"


@pytest.mark.parametrize("value", [None, b"not Unicode"])
def test_changed_non_text_clipboard_is_not_a_pending_copy(clipboard, value) -> None:
    module, backend = clipboard
    module.value = value
    with pytest.raises(RuntimeError, match="^clipboard_text_unavailable$"):
        backend.read_updated_text(19, 123)
    assert module.calls[-1] == "close"


@pytest.mark.parametrize(
    "method,code",
    [
        ("OpenClipboard", "clipboard_busy"),
        ("GetClipboardOwner", "clipboard_owner_unavailable"),
        ("GetClipboardData", "clipboard_read_failed"),
        ("CloseClipboard", "clipboard_read_failed"),
    ],
)
def test_fresh_read_sanitizes_api_errors(clipboard, monkeypatch, method, code) -> None:
    module, backend = clipboard
    monkeypatch.setattr(module, method, _win32_failure)
    with pytest.raises(RuntimeError, match=f"^{code}$"):
        backend.read_updated_text(19, 123)
    if method in {"GetClipboardOwner", "GetClipboardData"}:
        assert module.calls[-1] == "close"
