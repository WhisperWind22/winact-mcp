"""Bounded Windows shell activation in a disposable UIA process."""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import re
import subprocess
import sys
from threading import Thread
import time
from collections.abc import Callable
from contextlib import ExitStack
from typing import Any

from winact_mcp.core.operation_cancel import OperationCancellation, operation_cancelled
from winact_mcp.state.frames import FrameRefusal

_MODE = "--task-view-worker"
_TIMEOUT = 3.0


def _shell_pid() -> int:
    user = getattr(ctypes, "windll").user32
    user.GetShellWindow.restype = wintypes.HWND
    hwnd = user.GetShellWindow()
    pid = wintypes.DWORD()
    if hwnd:
        user.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    return pid.value


def task_view_transition(row: dict[str, Any]) -> bool:
    """Explorer temporarily owns this window while switching its shell surface."""
    return bool(row.get("class_name") == "ForegroundStaging"
                and row.get("process", "").casefold() == "explorer.exe"
                and _shell_pid() == row.get("process_id") and row["process_id"] > 0)


def desktop_idle() -> bool:
    """Check the interactive session's last input and physical held state."""
    class Last(ctypes.Structure):
        _fields_ = [("size", wintypes.UINT), ("tick", wintypes.DWORD)]

    system = getattr(ctypes, "windll")
    user = system.user32
    last = Last(ctypes.sizeof(Last), 0)
    if not user.GetLastInputInfo(ctypes.byref(last)):
        raise FrameRefusal("desktop_idle_unavailable")
    idle_ms = (system.kernel32.GetTickCount() - last.tick) & 0xFFFFFFFF
    return idle_ms >= 15000 and not any(user.GetAsyncKeyState(key) & 0x8000 for key in range(1, 255))


def task_tile(shell: tuple[int, int], target: tuple[int, int, str, str],
              expected: dict[str, Any] | None = None, *, deadline: float | None = None) -> dict[str, Any]:
    """Return only the exact target tile; an invoke timeout is uncertain delivery."""
    entry = [sys.executable]
    if not getattr(sys, "frozen", False):
        entry.extend(("-I", "-m", "winact_mcp"))
    try:
        deadline = min(time.monotonic() + _TIMEOUT, deadline) if deadline is not None else time.monotonic() + _TIMEOUT
        data = json.loads(_child_reply(entry, [shell, target, expected, deadline]))
        if reason := data.get("error"):
            if reason not in {"task_view_changed", "target_mismatch", "desktop_busy", "tile_unavailable",
                              "tile_ambiguous", "tile_changed", "task_view_unavailable", "selection_uncertain",
                              "cancelled", "focus_budget_expired", "focus_cancellation_unavailable", "occluded",
                              "taskbar_button_unavailable", "taskbar_button_changed"}:
                raise ValueError
            raise FrameRefusal(reason)
        return data
    except subprocess.TimeoutExpired:
        raise FrameRefusal("selection_uncertain" if expected is not None else "task_view_timeout") from None
    except (OSError, subprocess.CalledProcessError, ValueError, TypeError, AttributeError):
        raise FrameRefusal("selection_uncertain" if expected is not None else "task_view_unavailable") from None


def open_task_view(foreground: tuple[int, int, str, str], deadline: float) -> None:
    task_tile(foreground[:2], foreground, {"open": True}, deadline=deadline)


def select_preview_on_taskbar(foreground: tuple[int, int, str, str], proxy: tuple[int, int, str, str],
                              deadline: float) -> None:
    if sys.platform != "win32":
        raise FrameRefusal("taskbar_button_unavailable")
    task_tile(foreground[:2], proxy, {"taskbar": True}, deadline=deadline)


def _child_reply(entry: list[str], args: list[Any]) -> bytes:
    if sys.platform != "win32":
        raise OSError("Windows required")
    # Pass an explicit OS pipe handle: windowless bootloaders need not expose
    # stdout even when subprocess redirects it. No pixels or state go to disk.
    import msvcrt

    read_fd, write_fd = os.pipe()
    try:
        with ExitStack() as stack:
            handle = msvcrt.get_osfhandle(write_fd)
            os.set_handle_inheritable(handle, True)
            inherited = [handle]
            if len(args) == 4 and args[2] is not None:
                cancelled = operation_cancelled.get()
                if not isinstance(cancelled, OperationCancellation):
                    raise FrameRefusal("focus_cancellation_unavailable")
                kernel = getattr(ctypes, "windll").kernel32
                kernel.CreateEventW.restype = wintypes.HANDLE
                raw = kernel.CreateEventW(None, True, False, None)
                if not raw:
                    raise FrameRefusal("focus_cancellation_unavailable")
                event = ctypes.c_void_p(raw)
                stack.callback(kernel.CloseHandle, event)
                os.set_handle_inheritable(raw, True)
                stack.enter_context(cancelled.subscribe(lambda: kernel.SetEvent(event)))
                inherited.append(raw)
                args = [*args, raw]
            info = subprocess.STARTUPINFO(lpAttributeList={"handle_list": inherited})
            remaining = args[3] - time.monotonic() if len(args) >= 4 else _TIMEOUT
            if remaining <= 0:
                raise FrameRefusal("focus_budget_expired")
            subprocess.run(
                [*entry, _MODE, str(handle), json.dumps(args)],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW, startupinfo=info, timeout=remaining, check=True,
            )
        # The worker writes one small synchronous reply, then exits.
        os.close(write_fd)
        write_fd = -1
        return os.read(read_fd, 8192)
    finally:
        if write_fd != -1:
            os.close(write_fd)
        os.close(read_fd)


def _owns_preview(pid: int) -> bool:
    """A Windows venv launches the base interpreter via one redirector process."""
    parent = os.getppid()
    if pid == parent:
        return True
    if sys.prefix == sys.base_prefix:
        return False

    class Entry(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("usage", wintypes.DWORD), ("pid", wintypes.DWORD),
                    ("heap", ctypes.c_size_t), ("module", wintypes.DWORD), ("threads", wintypes.DWORD),
                    ("parent", wintypes.DWORD), ("priority", wintypes.LONG), ("flags", wintypes.DWORD),
                    ("exe", wintypes.WCHAR * 260)]

    kernel = getattr(ctypes, "windll").kernel32
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    handle = kernel.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if handle in (None, ctypes.c_void_p(-1).value):
        return False
    try:
        entry = Entry()
        entry.size = ctypes.sizeof(entry)
        valid = kernel.Process32FirstW(wintypes.HANDLE(handle), ctypes.byref(entry))
        while valid:
            if entry.pid == parent:
                return bool(entry.parent == pid and entry.exe.casefold() in {"python.exe", "pythonw.exe"})
            valid = kernel.Process32NextW(wintypes.HANDLE(handle), ctypes.byref(entry))
        return False
    finally:
        kernel.CloseHandle(wintypes.HANDLE(handle))


def _work(shell: list[Any], target: list[Any], expected: dict[str, Any] | None, deadline: float,
          cancel_handle: int | None = None) -> dict[str, Any]:
    from winact_mcp.backends.uia_worker import _co_initialize, _co_uninitialize, _create_com_automation, _load_comtypes_client
    from winact_mcp.backends.win32 import PyWin32WindowBackend
    from importlib import import_module

    backend = PyWin32WindowBackend(module_loader=import_module)

    def check_stop() -> None:
        if expected is not None:
            if not cancel_handle:
                raise FrameRefusal("focus_cancellation_unavailable")
            if not desktop_idle():
                raise FrameRefusal("desktop_busy")
            if time.monotonic() >= deadline:
                raise FrameRefusal("focus_budget_expired")
            wait = getattr(ctypes, "windll").kernel32.WaitForSingleObject(ctypes.c_void_p(cancel_handle), 0)
            if wait != 258:  # WAIT_TIMEOUT is the only non-signalled, valid result.
                raise FrameRefusal("cancelled" if not wait else "focus_cancellation_unavailable")

    if expected == {"open": True}:
        return _in_com(_co_initialize, _co_uninitialize,
                       lambda: _open_shell(_load_comtypes_client, backend.active_window, target, check_stop),
                       "selection_uncertain")

    match = re.fullmatch(r"WinAct focus ([0-9a-f]{32})", target[3])
    if match is None or not _owns_preview(target[1]):
        raise FrameRefusal("target_mismatch")
    own_class = "WinActFocusPreview_" + match[1]

    def check_proxy() -> None:
        check_stop()
        # The only selectable window is WinAct's own nonce-titled proxy.
        row = backend._row(target[0])
        if ([row["hwnd"], row["process_id"], row.get("process", "").casefold(), row["title"]] != target
                or row.get("class_name") != own_class or not row.get("visible") or row.get("minimized")):
            raise FrameRefusal("target_mismatch")

    if expected == {"taskbar": True}:
        def guard_taskbar(taskbar: tuple[int, int]) -> None:
            check_proxy()
            active = backend.active_window()
            if [active["hwnd"], active["process_id"]] != shell:
                raise FrameRefusal("task_view_changed")
            if _main_taskbar() != taskbar:
                raise FrameRefusal("taskbar_button_changed")
            check_stop()

        taskbar = _main_taskbar()
        guard_taskbar(taskbar)
        return _in_com(_co_initialize, _co_uninitialize,
                       lambda: _invoke_taskbar_proxy(_create_com_automation, taskbar, target[3],
                                                     lambda: guard_taskbar(taskbar)),
                       "selection_uncertain")

    def fast_guard() -> None:
        check_proxy()
        if _shell_pid() != shell[1] or not shell[1]:
            raise FrameRefusal("task_view_changed")
        active = backend.active_window()
        if ([active["hwnd"], active["process_id"]] != shell or active["process"].casefold() != "explorer.exe"
                or active.get("class_name") != "Windows.UI.Core.CoreWindow" or active["title"] != "Task View"):
            raise FrameRefusal("task_view_changed")
        check_stop()

    def verify() -> None:
        fast_guard()
        windows = backend.list_windows(visible_only=False, limit=512)
        named = [row for row in windows if row["title"] == target[3]]
        if len(windows) >= 512 or len(named) != 1:
            raise FrameRefusal("tile_ambiguous")
        row = named[0]
        if [row["hwnd"], row["process_id"], row.get("process", "").casefold(), row["title"]] != target:
            raise FrameRefusal("target_mismatch")
        fast_guard()

    verify()
    return _in_com(_co_initialize, _co_uninitialize,
                   lambda: _ole_query(_create_com_automation, shell, target[3], verify, fast_guard, expected),
                   "selection_uncertain" if expected is not None else "task_view_unavailable")


def _in_com(initialize: Callable[[], None], uninitialize: Callable[[], None],
            action: Callable[[], dict[str, Any]], uncertain: str) -> dict[str, Any]:
    initialize()
    try:
        return action()
    except FrameRefusal as exc:
        # Clear the COM frame's traceback before uninitializing the apartment.
        return {"error": str(exc)}
    except Exception:
        # A provider may have accepted Invoke before a marshaling failure.
        return {"error": uncertain}
    finally:
        uninitialize()


def _open_shell(factory: Callable[[], Any], active: Callable[[], dict[str, Any]], target: list[Any],
                check_stop: Callable[[], None]) -> dict[str, Any]:
    shell = factory().CreateObject("Shell.Application", dynamic=True)
    row = active()
    if [row["hwnd"], row["process_id"], row["process"].casefold(), row["title"]] != target:
        raise FrameRefusal("task_view_changed")
    check_stop()
    shell.WindowSwitcher()
    return {"opened": True}


def _main_taskbar() -> tuple[int, int]:
    user = getattr(ctypes, "windll").user32
    user.FindWindowW.restype = wintypes.HWND
    hwnd = user.FindWindowW("Shell_TrayWnd", None)
    pid = wintypes.DWORD()
    if hwnd:
        user.GetWindowThreadProcessId(wintypes.HWND(hwnd), ctypes.byref(pid))
    if not hwnd or not pid.value or _shell_pid() != pid.value:
        raise FrameRefusal("taskbar_button_unavailable")
    return hwnd, pid.value


def _invoke_taskbar_proxy(factory: Callable[[], tuple[Any, Any]], taskbar: tuple[int, int], title: str,
                          guard: Callable[[], None]) -> dict[str, Any]:
    automation, api = factory()
    root = automation.ElementFromHandle(ctypes.c_void_p(taskbar[0]))
    if not root or root.CurrentProcessId != taskbar[1]:
        raise FrameRefusal("taskbar_button_unavailable")
    # Windows taskbar accessibility names may append a localized count. The
    # nonce title must be the whole name or its complete, delimited prefix.
    name = automation.CreatePropertyConditionEx(api.UIA_NamePropertyId, title, 2)  # MatchSubstring
    button = automation.CreatePropertyCondition(api.UIA_ControlTypePropertyId, api.UIA_ButtonControlTypeId)
    condition = automation.CreateAndCondition(name, button)

    def find() -> Any:
        matches = root.FindAll(api.TreeScope_Descendants, condition)
        if matches.Length != 1:
            raise FrameRefusal("taskbar_button_unavailable")
        tile = matches.GetElement(0)
        label = tile.CurrentName
        if (tile.CurrentProcessId != taskbar[1] or tile.CurrentIsOffscreen or not tile.CurrentIsEnabled
                or not (label == title or label.startswith((title + " - ", title + ", ",
                                                            title + " – ", title + " — ")))):
            raise FrameRefusal("taskbar_button_unavailable")
        return tile

    tile = find()
    runtime_id = list(tile.GetRuntimeId())
    if not runtime_id:
        raise FrameRefusal("taskbar_button_unavailable")
    try:
        invoke = tile.GetCurrentPattern(api.UIA_InvokePatternId).QueryInterface(api.IUIAutomationInvokePattern)
    except (AttributeError, OSError):
        raise FrameRefusal("taskbar_button_unavailable") from None
    if not invoke:
        raise FrameRefusal("taskbar_button_unavailable")
    guard()
    try:
        current = find()
    except FrameRefusal:
        raise FrameRefusal("taskbar_button_changed") from None
    if list(current.GetRuntimeId()) != runtime_id:
        raise FrameRefusal("taskbar_button_changed")
    guard()
    invoke.Invoke()  # After this point any failure is uncertain; do not fall back.
    return {"invoked": True}


def _ole_query(factory: Callable[[], tuple[Any, Any]], shell: list[Any], title: str, verify: Callable[[], None],
               fast_guard: Callable[[], None], expected: dict[str, Any] | None) -> dict[str, Any]:
    automation, api = factory()
    root = automation.ElementFromHandle(ctypes.c_void_p(shell[0]))
    if not root or root.CurrentProcessId != shell[1]:
        raise FrameRefusal("task_view_changed")
    conditions = (automation.CreatePropertyCondition(api.UIA_NamePropertyId, title),
                  automation.CreatePropertyCondition(api.UIA_ControlTypePropertyId, api.UIA_ListItemControlTypeId),
                  automation.CreatePropertyCondition(api.UIA_ClassNamePropertyId, "ListViewItem"))
    condition = automation.CreateAndCondition(conditions[0], automation.CreateAndCondition(*conditions[1:]))
    matches = root.FindAll(api.TreeScope_Descendants, condition)
    if matches.Length != 1:
        raise FrameRefusal("tile_ambiguous" if matches.Length else "tile_unavailable")
    tile = matches.GetElement(0)
    if tile.CurrentProcessId != shell[1] or tile.CurrentIsOffscreen or not tile.CurrentIsEnabled:
        raise FrameRefusal("tile_unavailable")
    rect = tile.CurrentBoundingRectangle
    data = {"runtime_id": list(tile.GetRuntimeId()), "rect": [rect.left, rect.top, rect.right, rect.bottom]}
    if expected is not None:
        if data != expected:
            raise FrameRefusal("tile_changed")
        pattern = tile.GetCurrentPattern(api.UIA_InvokePatternId).QueryInterface(api.IUIAutomationInvokePattern)
        verify()
        current_rect = tile.CurrentBoundingRectangle
        if (tile.CurrentIsOffscreen or not tile.CurrentIsEnabled or tile.CurrentName != title
                or list(tile.GetRuntimeId()) != expected["runtime_id"]
                or [current_rect.left, current_rect.top, current_rect.right, current_rect.bottom] != data["rect"]):
            raise FrameRefusal("tile_changed")
        fast_guard()
        pattern.Invoke()
    return data


def run_task_view_child(arguments: list[str]) -> int:
    if sys.platform != "win32" or len(arguments) != 2:
        return 2
    import msvcrt

    try:
        payload = json.loads(arguments[1])
        with os.fdopen(msvcrt.open_osfhandle(int(arguments[0]), os.O_WRONLY | os.O_BINARY), "wb") as stream:
            result: dict[str, Any] = {"error": "selection_uncertain" if payload[2] is not None else "task_view_unavailable"}

            def run() -> None:
                nonlocal result
                try:
                    result = _work(*payload)
                except FrameRefusal as exc:
                    result = {"error": str(exc)}
                except Exception:
                    # A provider call may have run before its reply failed.
                    pass

            # Frozen startup hooks can initialize the main thread as STA.
            # The parent kills the disposable process on a blocked provider.
            owner = Thread(target=run, name="task-view-uia-mta")
            owner.start()
            owner.join()
            stream.write(json.dumps(result).encode("ascii"))
        return 0
    except (OSError, ValueError, TypeError):
        return 2
