"""Read-only Windows/Wine probes that require only the standard library."""
from __future__ import annotations

import ctypes
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from typing import Any


@contextmanager
def read_mapping(name: str, size: int) -> Iterator[Callable[[], bytes]]:
    """Sample an existing named mapping without creating or writing it."""
    if sys.platform != 'win32':
        raise OSError('unavailable')
    kernel = ctypes.WinDLL('kernel32', use_last_error=True)
    ptr, dword = ctypes.c_void_p, ctypes.c_uint32
    kernel.OpenFileMappingW.argtypes = (dword, ctypes.c_int, ctypes.c_wchar_p)
    kernel.OpenFileMappingW.restype = ptr
    kernel.MapViewOfFile.argtypes = (ptr, dword, dword, dword, ctypes.c_size_t)
    kernel.MapViewOfFile.restype = ptr
    kernel.CloseHandle.argtypes = kernel.UnmapViewOfFile.argtypes = (ptr,)
    read_only = 4  # FILE_MAP_READ
    handle = kernel.OpenFileMappingW(read_only, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        view = kernel.MapViewOfFile(handle, read_only, 0, 0, size)
        if not view:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield lambda: ctypes.string_at(view, size)
        finally:
            kernel.UnmapViewOfFile(view)
    finally:
        kernel.CloseHandle(handle)


def mapping_error_reason(exc: OSError) -> str:
    if sys.platform != 'win32':
        return 'windows_python_required'
    code = getattr(exc, 'winerror', 0)
    return {2: 'mapping_not_found', 5: 'access_denied'}.get(code, 'mapping_unavailable')


def client_running(matches_process: Callable[[str], bool]) -> bool:
    # Window enumeration misses a minimized client and the windowless launch gap.
    if sys.platform != 'win32':
        raise OSError('process_list_unavailable')

    class Entry(ctypes.Structure):
        _fields_ = [('size', wintypes.DWORD), ('usage', wintypes.DWORD), ('pid', wintypes.DWORD),
                    ('heap', ctypes.c_size_t), ('module', wintypes.DWORD), ('threads', wintypes.DWORD),
                    ('parent', wintypes.DWORD), ('priority', wintypes.LONG), ('flags', wintypes.DWORD),
                    ('exe', wintypes.WCHAR * 260)]

    dll = ctypes.WinDLL('kernel32', use_last_error=True)
    dll.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    dll.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    dll.Process32FirstW.argtypes = dll.Process32NextW.argtypes = (wintypes.HANDLE, ctypes.POINTER(Entry))
    dll.CloseHandle.argtypes = (wintypes.HANDLE,)
    snapshot = dll.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise OSError('process_list_unavailable')
    try:
        entry = Entry(size=ctypes.sizeof(Entry))
        if not dll.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise OSError('process_list_unavailable')
        while True:
            if matches_process(entry.exe):
                return True
            if not dll.Process32NextW(snapshot, ctypes.byref(entry)):
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise OSError('process_list_unavailable')
                return False
    finally:
        dll.CloseHandle(snapshot)


def _dll(name: str) -> Any:
    if sys.platform == 'win32':
        try:
            return ctypes.WinDLL(name)
        except (AttributeError, OSError):
            pass
    return None


def _win_api(dll, name, result, *args):
    fn = getattr(dll, name)
    fn.argtypes = args
    fn.restype = result
    return fn


def _window_probe(user, pid: int) -> tuple[dict[str, Any], int | None, int | None]:
    result: dict[str, Any] = {
        'visible': None, 'client_size': None, 'client_origin': None, 'foreground': None,
    }
    try:
        get_pid = _win_api(user, 'GetWindowThreadProcessId', wintypes.DWORD,
                           wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    except AttributeError:
        return result, None, None

    owner = wintypes.DWORD()
    owner_ptr = ctypes.byref(owner)

    def window_pid(hwnd: int) -> int | None:
        if get_pid(hwnd, owner_ptr):
            return owner.value or None
        return None

    match = None
    ambiguous = False

    def inspect(hwnd, _):
        nonlocal match, ambiguous
        try:
            if is_visible(hwnd) and not is_iconic(hwnd):
                candidate = window_pid(hwnd)
                if candidate is None:
                    ambiguous = True
                elif candidate == pid:
                    ambiguous |= match is not None
                    match = hwnd
        except OSError:
            ambiguous = True
        return True

    target = None
    try:
        callback = getattr(ctypes, 'WINFUNCTYPE')(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        enum = _win_api(user, 'EnumWindows', wintypes.BOOL, callback, wintypes.LPARAM)
        is_visible = _win_api(user, 'IsWindowVisible', wintypes.BOOL, wintypes.HWND)
        is_iconic = _win_api(user, 'IsIconic', wintypes.BOOL, wintypes.HWND)
        if enum(callback(inspect), 0):
            result['visible'] = True if match is not None else (None if ambiguous else False)
            if match is not None and not ambiguous and window_pid(match) == pid:
                target = match
    except (AttributeError, OSError):
        pass

    if target is not None:
        try:
            get_client = _win_api(user, 'GetClientRect', wintypes.BOOL,
                                  wintypes.HWND, ctypes.POINTER(wintypes.RECT))
            rect = wintypes.RECT()
            if get_client(target, ctypes.byref(rect)):
                width, height = rect.right - rect.left, rect.bottom - rect.top
                if width > 0 and height > 0:
                    result['client_size'] = [width, height]
        except (AttributeError, OSError):
            pass
        try:
            to_screen = _win_api(user, 'ClientToScreen', wintypes.BOOL,
                                 wintypes.HWND, ctypes.POINTER(wintypes.POINT))
            origin = wintypes.POINT()
            if to_screen(target, ctypes.byref(origin)):
                result['client_origin'] = [origin.x, origin.y]
        except (AttributeError, OSError):
            pass

    foreground = None
    try:
        get_foreground = _win_api(user, 'GetForegroundWindow', wintypes.HWND)
        hwnd = get_foreground()
        if hwnd and (candidate := window_pid(hwnd)) is not None:
            result['foreground'] = candidate == pid
            if candidate == pid:
                foreground = hwnd
    except (AttributeError, OSError):
        pass
    return result, target, foreground


def _dpi_probe(user, hwnd: int | None) -> dict[str, Any]:
    result: dict[str, Any] = {'window_dpi': None, 'window_awareness': None, 'probe_awareness': None}
    if hwnd is not None:
        try:
            get_dpi = _win_api(user, 'GetDpiForWindow', wintypes.UINT, wintypes.HWND)
            result['window_dpi'] = get_dpi(hwnd) or None
        except (AttributeError, OSError):
            pass
    try:
        get_awareness = _win_api(user, 'GetAwarenessFromDpiAwarenessContext', ctypes.c_int, ctypes.c_void_p)
    except AttributeError:
        return result
    names = {0: 'unaware', 1: 'system', 2: 'per_monitor'}
    for key, api, args, argtypes in (
        ('window_awareness', 'GetWindowDpiAwarenessContext', (hwnd,), (wintypes.HWND,)),
        ('probe_awareness', 'GetThreadDpiAwarenessContext', (), ()),
    ):
        if args == (None,):
            continue
        try:
            context = _win_api(user, api, ctypes.c_void_p, *argtypes)(*args)
            if context:
                result[key] = names.get(get_awareness(context))
        except (AttributeError, OSError):
            pass
    return result


def _capture_probe(user, hwnd: int | None) -> dict[str, bool | None]:
    result: dict[str, bool | None] = {
        'gdi_api_available': None, 'gdi_blit_1x1': None, 'content_verified': False,
    }
    gdi = _dll('gdi32')
    if user is None or gdi is None:
        return result

    hdc, handle, integer, boolean = wintypes.HDC, wintypes.HANDLE, ctypes.c_int, wintypes.BOOL
    try:
        get_dc = _win_api(user, 'GetDC', hdc, wintypes.HWND)
        release_dc = _win_api(user, 'ReleaseDC', integer, wintypes.HWND, hdc)
        create_dc = _win_api(gdi, 'CreateCompatibleDC', hdc, hdc)
        delete_dc = _win_api(gdi, 'DeleteDC', boolean, hdc)
        create_bitmap = _win_api(gdi, 'CreateCompatibleBitmap', handle, hdc, integer, integer)
        delete_object = _win_api(gdi, 'DeleteObject', boolean, handle)
        select_object = _win_api(gdi, 'SelectObject', handle, hdc, handle)
        blit = _win_api(gdi, 'BitBlt', boolean, hdc, integer, integer, integer, integer,
                       hdc, integer, integer, wintypes.DWORD)
    except AttributeError:
        result['gdi_api_available'] = False
        return result

    result['gdi_api_available'] = True
    if hwnd is None:
        return result

    # A successful copy only proves that GDI accepted a tiny blit, not that it
    # captured the game correctly. Never read back, encode or export the bitmap.
    result['gdi_blit_1x1'] = False
    source = memory = bitmap = None
    try:
        source = get_dc(hwnd)
        if source and (memory := create_dc(source)) and (bitmap := create_bitmap(source, 1, 1)):
            if select_object(memory, bitmap):
                result['gdi_blit_1x1'] = bool(blit(memory, 0, 0, 1, 1, source, 0, 0, 0x00CC0020))  # SRCCOPY
    except OSError:
        pass
    finally:
        if memory:
            delete_dc(memory)  # Deselects the bitmap before it is deleted.
        if bitmap:
            delete_object(bitmap)
        if source:
            release_dc(hwnd, source)
    return result


def readiness_probe(pid: int) -> dict[str, Any]:
    """Report bounded window and API diagnostics without exporting pixels or sending input."""
    ntdll = _dll('ntdll')
    user = _dll('user32')
    window, target, foreground = _window_probe(user, pid)
    capture_target = target if target == foreground and window['client_size'] else None
    return {
        'platform': 'windows_python' if sys.platform == 'win32' else 'non_windows_python',
        'wine': None if ntdll is None else hasattr(ntdll, 'wine_get_version'),
        'window': window,
        'dpi': _dpi_probe(user, target),
        'capture': _capture_probe(user, capture_target),
        'input': {'send_input_available': None if user is None else hasattr(user, 'SendInput'),
                  'delivery_verified': False},
    }
