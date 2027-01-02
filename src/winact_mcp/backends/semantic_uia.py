"""Native semantic UIA adapter. Keep it and its elements on one MTA owner."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import ctypes
from ctypes import wintypes
from typing import Any

from winact_mcp.backends.uia_worker import (
    _CONTROL_TYPES,
    _co_initialize,
    _co_uninitialize,
    _create_com_automation,
)
from winact_mcp.core.semantic_uia import (
    MAX_NAME,
    MAX_VALUE,
    ActionPattern,
    ActionResult,
    ElementProperties,
    SemanticUia,
    TextChunk,
    UiaActionRejected,
)
from winact_mcp.state.uia_refs import StaleReference, UiaRefs, WindowIdentity

_ACTION_PATTERNS = {
    "invoke": "Invoke", "fill": "Value", "select": "SelectionItem", "toggle": "Toggle",
}


class _WindowsIdentity:
    def __init__(self) -> None:
        load = getattr(ctypes, "WinDLL")
        user = load("user32", use_last_error=True)
        kernel = load("kernel32", use_last_error=True)
        self._foreground = user.GetForegroundWindow
        self._foreground.argtypes = []
        self._foreground.restype = wintypes.HWND
        self._thread = user.GetWindowThreadProcessId
        self._thread.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        self._thread.restype = wintypes.DWORD
        self._open = kernel.OpenProcess
        self._open.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self._open.restype = wintypes.HANDLE
        self._close = kernel.CloseHandle
        self._close.argtypes = [wintypes.HANDLE]
        self._close.restype = wintypes.BOOL
        self._times = kernel.GetProcessTimes
        self._times.argtypes = [wintypes.HANDLE, *([ctypes.POINTER(wintypes.FILETIME)] * 4)]
        self._times.restype = wintypes.BOOL

    def __call__(self, hwnd: int) -> WindowIdentity:
        pid = wintypes.DWORD()
        thread = self._thread(hwnd, ctypes.byref(pid))
        if not thread or not pid.value:
            raise StaleReference()
        process = self._open(0x1000, False, pid.value)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not process:
            raise StaleReference()
        try:
            created, exited, kernel, user = (wintypes.FILETIME() for _ in range(4))
            if not self._times(process, created, exited, kernel, user):
                raise StaleReference()
            current_pid = wintypes.DWORD()
            if self._thread(hwnd, ctypes.byref(current_pid)) != thread or current_pid.value != pid.value:
                raise StaleReference()
            return WindowIdentity(
                hwnd, pid.value, created.dwHighDateTime << 32 | created.dwLowDateTime
            )
        finally:
            self._close(process)

    def is_foreground(self, hwnd: int) -> bool:
        return self._foreground() == hwnd


class ComSemanticAdapter:
    """Hold original elements and revalidate their live ancestry before use."""

    def __init__(self, automation: Any, api: Any) -> None:
        self._automation = automation
        self._api = api
        self._walker = automation.RawViewWalker
        self.window_identity = _WindowsIdentity()

    def root(self, window: WindowIdentity) -> Any:
        return self._automation.ElementFromHandle(ctypes.c_void_p(window.hwnd))

    def close(self) -> None:
        self._walker = None
        self._automation = None

    def matches(self, window: WindowIdentity, element: Any) -> bool:
        if self.window_identity(window.hwnd) != window or not element:
            return False
        # Read the original through the provider. A dead element must never
        # be recovered by re-resolving a matching RuntimeId or locator.
        if element.CurrentProcessId != window.pid:
            return False
        root = self.root(window)
        current = element
        for _ in range(32):
            if not current:
                break
            if self._automation.CompareElements(current, root):
                return current.CurrentNativeWindowHandle == window.hwnd
            current = self._walker.GetParentElement(current)
        return False

    def children(self, element: Any) -> Iterator[Any]:
        child = self._walker.GetFirstChildElement(element)
        while child:
            yield child
            child = self._walker.GetNextSiblingElement(child)

    def _property(self, element: Any, name: str) -> Any:
        return element.GetCurrentPropertyValueEx(getattr(self._api, f"UIA_{name}PropertyId"), True)

    def describe(self, element: Any) -> ElementProperties:
        partial = False

        def read(name: str, expected: type) -> Any:
            nonlocal partial
            try:
                value = self._property(element, name)
                return value if type(value) is expected else None
            except Exception:
                partial = True
                return None

        def clip(value: str | None) -> str | None:
            # Keep an extra character so exact filters cannot match a clipped prefix.
            return None if value is None else value[:MAX_NAME + 1]

        try:
            rect = element.CurrentBoundingRectangle
            bounds = (rect.left, rect.top, rect.right, rect.bottom)
        except Exception:
            bounds = None
            partial = True
        patterns = tuple(
            pattern
            for pattern in ("Invoke", "Toggle", "SelectionItem", "Value", "Text")
            if read(f"Is{pattern}PatternAvailable", bool) is True
        )
        return ElementProperties(
            role=_CONTROL_TYPES.get(read("ControlType", int)),
            name=clip(read("Name", str)),
            automation_id=clip(read("AutomationId", str)),
            password=read("IsPassword", bool),
            enabled=read("IsEnabled", bool),
            focused=read("HasKeyboardFocus", bool),
            offscreen=read("IsOffscreen", bool),
            bounds=bounds,
            patterns=patterns,
            partial=partial,
        )

    def read_value(self, window: WindowIdentity, element: Any, max_chars: int) -> TextChunk | None:
        if not 1 <= max_chars <= MAX_VALUE:
            raise ValueError("invalid_uia_limit")
        self._require_readable(window, element)
        if self._property(element, "IsTextPatternAvailable") is True:
            pattern = element.GetCurrentPattern(self._api.UIA_TextPatternId).QueryInterface(
                self._api.IUIAutomationTextPattern
            )
            document = pattern.DocumentRange
            self._require_readable(window, element)
            value = document.GetText(max_chars + 1)
        elif self._property(element, "IsValuePatternAvailable") is True:
            pattern = element.GetCurrentPattern(self._api.UIA_ValuePatternId).QueryInterface(
                self._api.IUIAutomationValuePattern
            )
            self._require_readable(window, element)
            value = pattern.CurrentValue
        else:
            return None
        if type(value) is not str:
            raise ValueError("invalid_uia_text")
        return TextChunk(value[:max_chars], len(value) <= max_chars)

    def _require_readable(self, window: WindowIdentity, element: Any) -> None:
        if not self.matches(window, element) or self._property(element, "IsPassword") is not False:
            raise StaleReference()

    def _require_action_target(self, window: WindowIdentity, element: Any) -> None:
        try:
            live = self.matches(window, element)
        except Exception:
            raise StaleReference() from None
        if not live:
            raise StaleReference()
        if self._property(element, "IsPassword") is not False:
            raise UiaActionRejected("protected_element")
        if self._property(element, "IsEnabled") is not True:
            raise UiaActionRejected("element_disabled")
        if not self.window_identity.is_foreground(window.hwnd):
            raise UiaActionRejected("focus_changed")

    @staticmethod
    def _require_writable(pattern: Any) -> None:
        # ValuePattern's BOOL is a c_int in the UIA type library.
        readonly = pattern.CurrentIsReadOnly
        if type(readonly) not in (int, bool) or readonly != 0:
            raise UiaActionRejected("element_read_only")

    def action(
        self, window: WindowIdentity, element: Any, pattern: ActionPattern,
        value: str | bool | None, *, mutate: bool,
    ) -> ActionResult:
        try:
            self._require_action_target(window, element)
            name = _ACTION_PATTERNS[pattern]
            availability = f"Is{name}PatternAvailable"
            if self._property(element, availability) is not True:
                raise UiaActionRejected("pattern_unsupported")
            pattern_id = getattr(self._api, f"UIA_{name}PatternId")
            raw_pattern = element.GetCurrentPattern(pattern_id)
            if not raw_pattern:
                raise UiaActionRejected("pattern_unsupported")
            native = raw_pattern.QueryInterface(getattr(self._api, f"IUIAutomation{name}Pattern"))

            if pattern == "fill":
                self._require_writable(native)
            self._require_action_target(window, element)
            satisfied = False
            if pattern == "fill":
                current = native.CurrentValue
                if type(current) is not str:
                    raise UiaActionRejected("uia_unavailable")
                satisfied = current == value
                if mutate and not satisfied:
                    self._require_writable(native)
            elif pattern == "select":
                selected = native.CurrentIsSelected
                if type(selected) not in (int, bool) or selected not in (0, 1):
                    raise UiaActionRejected("uia_unavailable")
                satisfied = selected == 1
            elif pattern == "toggle":
                state = native.CurrentToggleState
                if type(state) is not int or state not in (
                    self._api.ToggleState_Off, self._api.ToggleState_On,
                ):
                    raise UiaActionRejected("toggle_indeterminate")
                satisfied = (state == self._api.ToggleState_On) is value

            if pattern != "invoke":
                # Reading a provider's current state can outlast a focus/identity change.
                self._require_action_target(window, element)
            if not mutate or satisfied:
                return {"ok": True, "satisfied": satisfied, "dispatched": False}
        except (StaleReference, UiaActionRejected):
            raise
        except Exception:
            raise UiaActionRejected("uia_unavailable") from None

        try:
            if pattern == "invoke":
                native.Invoke()
            elif pattern == "fill":
                native.SetValue(value)
            elif pattern == "select":
                native.Select()
            else:
                native.Toggle()
        except Exception:
            # A provider can report failure after committing a change.
            return {"ok": False, "error": "dispatch_unknown"}
        return {"ok": True, "satisfied": False, "dispatched": True}


@contextmanager
def semantic_owner() -> Iterator[SemanticUia]:
    """Create and dispose the native semantic service on the calling thread."""
    _co_initialize()
    automation = adapter = None
    try:
        automation, api = _create_com_automation()
        adapter = ComSemanticAdapter(automation, api)
        refs = UiaRefs()
        try:
            yield SemanticUia(adapter, refs)
        finally:
            refs.restart()
    finally:
        if adapter is not None:
            adapter.close()
        del automation
        _co_uninitialize()
