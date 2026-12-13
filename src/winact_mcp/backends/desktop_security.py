"""Lazy Windows identity/desktop diagnostics and fail-closed input preflight."""
from __future__ import annotations

import importlib
import os
import sys
from typing import Any

from winact_mcp.core.action_engine import InputSecurityError


def process_identity(pid: int | None = None) -> dict[str, Any]:
    """Return token identity for a process; never elevate or alter its token."""
    if sys.platform != "win32":
        return {"supported": False}
    import ctypes
    from ctypes import wintypes
    win32api = importlib.import_module("win32api")
    win32con = importlib.import_module("win32con")
    win32security = importlib.import_module("win32security")

    process = win32api.OpenProcess(0x1000, False, os.getpid() if pid is None else int(pid))
    try:
        token = win32security.OpenProcessToken(process, win32con.TOKEN_QUERY)
        try:
            user_sid = win32security.GetTokenInformation(token, win32security.TokenUser)[0]
            integrity = win32security.GetTokenInformation(token, win32security.TokenIntegrityLevel)
            # TOKEN_MANDATORY_LABEL is returned as (PySID, attributes).
            integrity_sid = integrity[0]
            session = wintypes.DWORD()
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
            kernel32.ProcessIdToSessionId.restype = wintypes.BOOL
            if not kernel32.ProcessIdToSessionId(os.getpid() if pid is None else int(pid), ctypes.byref(session)):
                raise ctypes.WinError(ctypes.get_last_error())
            return {
                "session_id": int(session.value),
                "user_sid": win32security.ConvertSidToStringSid(user_sid),
                "elevated": bool(win32security.GetTokenInformation(token, win32security.TokenElevation)),
                "integrity_rid": int(integrity_sid.GetSubAuthority(integrity_sid.GetSubAuthorityCount() - 1)),
            }
        finally:
            token.Close()
    finally:
        process.Close()


def desktop_name() -> str:
    """Name the active input desktop, requesting only object-read access."""
    if sys.platform != "win32":
        raise OSError("Windows input desktops are unavailable on this platform")
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.OpenInputDesktop.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    user32.OpenInputDesktop.restype = wintypes.HANDLE
    user32.GetUserObjectInformationW.argtypes = [
        wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    user32.GetUserObjectInformationW.restype = wintypes.BOOL
    user32.CloseDesktop.argtypes = [wintypes.HANDLE]
    user32.CloseDesktop.restype = wintypes.BOOL
    desktop = user32.OpenInputDesktop(0, False, 0x0001)  # DESKTOP_READOBJECTS
    if not desktop:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        needed = wintypes.DWORD()
        user32.GetUserObjectInformationW(desktop, 2, None, 0, ctypes.byref(needed))  # UOI_NAME
        if not needed.value:
            raise ctypes.WinError(ctypes.get_last_error())
        name = ctypes.create_unicode_buffer((needed.value + ctypes.sizeof(ctypes.c_wchar) - 1) // ctypes.sizeof(ctypes.c_wchar))
        if not user32.GetUserObjectInformationW(desktop, 2, name, ctypes.sizeof(name), ctypes.byref(needed)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not name.value:
            raise OSError("Input desktop has no name")
        return name.value
    finally:
        user32.CloseDesktop(desktop)


def snapshot(target_pid: int | None = None) -> dict[str, Any]:
    """Collect serializable identity and active desktop state without injecting input."""
    if sys.platform != "win32":
        return {"supported": False}
    state: dict[str, Any] = {
        "supported": True, "elevated": None, "integrity_rid": None,
        "session_id": None, "user_sid": None,
        "input_desktop": None, "input_desktop_accessible": False,
    }
    errors: list[str] = []
    try:
        state.update(process_identity())
    except Exception as exc:
        errors.append(f"process identity: {exc}")
    try:
        state["input_desktop"] = desktop_name()
        state["input_desktop_accessible"] = True
    except Exception as exc:
        errors.append(f"input desktop: {exc}")
    try:
        if target_pid is None:
            win32gui = importlib.import_module("win32gui")
            win32process = importlib.import_module("win32process")
            hwnd = win32gui.GetForegroundWindow()
            if not hwnd:
                raise OSError("No foreground window")
            target_pid = win32process.GetWindowThreadProcessId(hwnd)[1]
        state["target_pid"] = int(target_pid)
        state["target"] = process_identity(int(target_pid))
    except Exception as exc:
        errors.append(f"target identity: {exc}")
    if errors:
        state["error"] = "; ".join(errors)
    return state


def evaluate_input_state(state: dict[str, Any]) -> None:
    """Pure guard, shared by the live preflight and platform-independent tests."""
    if state.get("supported") is False:
        return
    if state.get("input_desktop_accessible") is not True or str(state.get("input_desktop", "")).lower() != "default":
        raise InputSecurityError("SECURE_DESKTOP_UNAVAILABLE")
    target = state.get("target", {})
    own_rid = state.get("integrity_rid")
    target_rid = target.get("integrity_rid") if isinstance(target, dict) else None
    if (state.get("error") or type(own_rid) is not int or type(target_rid) is not int
            or type(state.get("elevated")) is not bool
            or type(state.get("session_id")) is not int or not state.get("user_sid")
            or type(target.get("session_id")) is not int or not target.get("user_sid")
            or type(target.get("elevated")) is not bool):
        raise InputSecurityError("INPUT_SECURITY_STATE_UNKNOWN")
    if target["session_id"] != state["session_id"]:
        raise InputSecurityError("INPUT_SECURITY_STATE_UNKNOWN")
    if target_rid > own_rid:
        raise InputSecurityError("INPUT_INTEGRITY_MISMATCH")


def assert_input_allowed(target_pid: int | None = None) -> None:
    """Refuse input that Windows would silently discard or route to a secure desktop."""
    evaluate_input_state(snapshot(target_pid))
