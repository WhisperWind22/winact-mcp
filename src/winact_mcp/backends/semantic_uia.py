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
    ElementProperties,
    SemanticUia,
    TextChunk,
)
from winact_mcp.state.uia_refs import StaleReference, UiaRefs, WindowIdentity


class _WindowsIdentity:
    def __init__(self) -> None:
        load = getattr(ctypes, "WinDLL")
        user = load("user32", use_last_error=True)
        kernel = load("kernel32", use_last_error=True)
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
