"""Windows server ownership via the lifetime of a non-inheritable named handle."""

from __future__ import annotations

import hashlib
import re
from threading import Lock
from typing import Any, Protocol


class DesktopOwnerError(RuntimeError):
    """A stable, data-free startup or disposal failure."""


class _MutexAPI(Protocol):
    def scope(self) -> tuple[str, int, str, str]: ...
    def create(self, name: str) -> tuple[int, bool]: ...
    def close(self, handle: int) -> None: ...


def mutex_name(sid: str, session: int, station: str, desktop: str) -> str:
    if (
        not isinstance(sid, str)
        or not re.fullmatch(r"S-1-(?:[0-9]+-)*[0-9]+", sid)
        or type(session) is not int
        or not 0 <= session <= 0xFFFFFFFF
        or any(
            not isinstance(value, str) or not value or "\0" in value
            for value in (station, desktop)
        )
    ):
        raise DesktopOwnerError("desktop_owner_unavailable")
    scope = "\0".join((sid, str(session), station.casefold(), desktop.casefold()))
    # Keep the same mutex across upgrades so older servers cannot share control.
    return "Local\\windows-gui-mcp-" + hashlib.sha256(scope.encode("utf-8")).hexdigest()


class _WindowsMutexAPI:
    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        # WinDLL and last-error helpers exist only on Windows.
        self._ctypes: Any = ctypes
        kernel = self._ctypes.WinDLL("kernel32", use_last_error=True)
        user = self._ctypes.WinDLL("user32", use_last_error=True)
        self._create = kernel.CreateMutexW
        self._create.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        self._create.restype = wintypes.HANDLE
        self._close = kernel.CloseHandle
        self._close.argtypes = [wintypes.HANDLE]
        self._close.restype = wintypes.BOOL
        self._thread = kernel.GetCurrentThreadId
        self._thread.argtypes = []
        self._thread.restype = wintypes.DWORD
        self._desktop = user.GetThreadDesktop
        self._desktop.argtypes = [wintypes.DWORD]
        self._desktop.restype = wintypes.HANDLE
        self._station = user.GetProcessWindowStation
        self._station.argtypes = []
        self._station.restype = wintypes.HANDLE
        self._info = user.GetUserObjectInformationW
        self._info.argtypes = [
            wintypes.HANDLE,
            ctypes.c_int,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self._info.restype = wintypes.BOOL

    def _object_name(self, handle: int) -> str:
        import ctypes
        from ctypes import wintypes

        if not handle:
            raise DesktopOwnerError("desktop_owner_unavailable")
        needed = wintypes.DWORD()
        self._info(handle, 2, None, 0, ctypes.byref(needed))  # UOI_NAME, size in bytes
        unit = ctypes.sizeof(ctypes.c_wchar)
        if not 0 < needed.value <= 65536 or needed.value % unit:
            raise DesktopOwnerError("desktop_owner_unavailable")
        buf = ctypes.create_unicode_buffer(needed.value // unit)
        if not self._info(handle, 2, buf, ctypes.sizeof(buf), ctypes.byref(needed)):
            raise DesktopOwnerError("desktop_owner_unavailable")
        return buf.value

    def scope(self) -> tuple[str, int, str, str]:
        from .desktop_security import process_identity

        identity = process_identity()
        # Both handles are borrowed. A secure-desktop switch must not change the
        # scope of a server attached to its original thread desktop.
        return (
            identity["user_sid"],
            identity["session_id"],
            self._object_name(self._station()),
            self._object_name(self._desktop(self._thread())),
        )

    def create(self, name: str) -> tuple[int, bool]:
        self._ctypes.set_last_error(0)
        handle = self._create(None, False, name)
        error = self._ctypes.get_last_error()
        if not handle:
            raise DesktopOwnerError("desktop_owner_unavailable")
        if error not in (0, 183):  # 183 is ERROR_ALREADY_EXISTS.
            self.close(handle)
            raise DesktopOwnerError("desktop_owner_unavailable")
        return handle, error == 183

    def close(self, handle: int) -> None:
        if not self._close(handle):
            raise DesktopOwnerError("desktop_owner_unavailable")


class DesktopOwner:
    def __init__(self, api: _MutexAPI, handle: int) -> None:
        self._api = api
        self._handle: int | None = handle
        self._lock = Lock()

    def close(self) -> None:
        with self._lock:
            handle = self._handle
            self._handle = None
            if handle is not None:
                try:
                    self._api.close(handle)
                except Exception:
                    raise DesktopOwnerError("desktop_owner_unavailable") from None

    def __enter__(self) -> DesktopOwner:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def acquire_desktop_owner(api: _MutexAPI | None = None) -> DesktopOwner:
    """Atomically admit only the creator, including between runtimes in one process.

    No thread ever waits for or owns the mutex. Even an abandoned foreign
    mutex is a collision while a handle to it exists. Closing our own handle
    needs no thread affinity and can never release another owner's mutex.
    """
    try:
        if api is None:
            api = _WindowsMutexAPI()
        name = mutex_name(*api.scope())
        handle, existing = api.create(name)
        if not handle:
            raise DesktopOwnerError("desktop_owner_unavailable")
        if existing:
            api.close(handle)
            raise DesktopOwnerError("desktop_owner_busy")
        return DesktopOwner(api, handle)
    except DesktopOwnerError:
        raise
    except Exception:
        raise DesktopOwnerError("desktop_owner_unavailable") from None
