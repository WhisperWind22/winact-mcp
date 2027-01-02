"""Read the existing GW2 MumbleLink mapping; never create or write it."""
from __future__ import annotations

import ctypes
import json
import math
import struct
import sys
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from itertools import pairwise
from typing import Any

# LinkedMem uses 2-byte Windows wchar_t even on hosts running offline fixtures.
_CONTEXT = 1108
_SIZE = _CONTEXT + 85


@contextmanager
def _mapping() -> Iterator[Callable[[], bytes]]:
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
    handle = kernel.OpenFileMappingW(read_only, False, 'MumbleLink')
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        view = kernel.MapViewOfFile(handle, read_only, 0, 0, _SIZE)
        if not view:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            yield lambda: ctypes.string_at(view, _SIZE)
        finally:
            kernel.UnmapViewOfFile(view)
    finally:
        kernel.CloseHandle(handle)


def heading(x: float, z: float) -> float | None:
    return math.degrees(math.atan2(x, z)) % 360 if x or z else None


def delta(start: float | None, end: float | None) -> float | None:
    return None if start is None or end is None else (end - start + 180) % 360 - 180


def _decode(raw: bytes, pid: int) -> dict[str, Any]:
    version, tick = struct.unpack_from('<II', raw)
    # GW2 intentionally advertises context_len=48; UI and PID follow it.
    map_id, map_type, flags, actual_pid, mount = struct.unpack_from('<II12xI28xIB', raw, _CONTEXT + 28)
    if actual_pid and actual_pid != pid:
        return {'status': 'target_mismatch'}
    if version != 2 or not actual_pid or raw[44:556].decode('utf-16-le').partition('\0')[0] != 'Guild Wars 2':
        return {'status': 'unavailable'}
    pos = list(struct.unpack_from('<3f', raw, 8))
    avatar = list(struct.unpack_from('<3f', raw, 20))
    camera = list(struct.unpack_from('<3f', raw, 568))
    if not all(math.isfinite(n) for n in (*pos, *avatar, *camera)):
        return {'status': 'unavailable'}
    a, c = heading(avatar[0], avatar[2]), heading(camera[0], camera[2])
    identity = json.loads(raw[592:1104].decode('utf-16-le').partition('\0')[0] or '{}')
    if not isinstance(identity, dict) or identity.get('map_id', map_id) != map_id:
        return {'status': 'unavailable'}

    def number(key: str) -> int | None:
        value = identity.get(key)
        return value if type(value) is int and 0 <= value <= 65535 else None

    return dict(status='ok', source='MumbleLink', process_id=pid, tick=tick, map_id=map_id,
                map_type=map_type, position=pos if map_id else None, mount_index=mount,
                avatar_front=avatar, camera_front=camera, avatar_heading=a, camera_heading=c,
                camera_offset_deg=delta(a, c), profession=number('profession'), spec=number('spec'),
                ui_size=number('uisz'), map_open=bool(flags & 1), game_focus=bool(flags & 8),
                competitive=bool(flags & 16), text_focus=bool(flags & 32), in_combat=bool(flags & 64))


def read_state(pid: int, timeout_ms: int = 500) -> dict[str, Any]:
    """Require a new tick on every attachment, including after a map change."""
    return _read_state(pid, timeout_ms, diagnostic=False)


def _read_state(pid: int, timeout_ms: int, *, diagnostic: bool) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_ms / 1000
    previous = None
    try:
        with _mapping() as sample:
            while True:
                raw = sample()
                # The writer has no lock. Discard a copy concurrent with an update.
                if raw == sample():
                    state = _decode(raw, pid)
                    if state['status'] != 'ok':
                        if diagnostic and state['status'] == 'unavailable':
                            return {'status': 'unavailable', 'reason': 'invalid_mapping_data'}
                        return state
                    now = time.monotonic()
                    if previous and previous['map_id'] == state['map_id'] and previous['tick'] != state['tick']:
                        if not state['map_id']:
                            return {'status': 'loading', 'process_id': pid, 'tick': state['tick']}
                        return {**state, 'observed_at': now, 'tick_changed_at': now}
                    previous = state
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {'status': 'stale' if previous else 'unavailable'}
                time.sleep(min(.01, remaining))
    except OSError as exc:
        if not diagnostic:
            return {'status': 'unavailable'}
        code = getattr(exc, 'winerror', 0)
        reason = {2: 'mapping_not_found', 5: 'access_denied'}.get(code, 'mapping_unavailable')
        return {'status': 'unavailable', 'reason': reason if sys.platform == 'win32' else 'windows_python_required'}
    except (ValueError, struct.error, RecursionError):
        return {'status': 'unavailable', 'reason': 'invalid_mapping_data'} if diagnostic else {'status': 'unavailable'}


def _sample_error(samples: tuple[dict[str, Any], ...]) -> str | None:
    if any(s['status'] != 'ok' for s in samples):
        return 'telemetry_unavailable'
    if any(len({s[key] for s in samples}) != 1 for key in ('process_id', 'map_id', 'mount_index')):
        return 'context_changed'
    # Compare successive uint32 ticks across wrap, rejecting repeats and backwards jumps.
    for a, b in pairwise(samples):
        if not 0 < (b['tick'] - a['tick']) % (1 << 32) < (1 << 31) or b['observed_at'] <= a['observed_at']:
            return 'stale'
    if any(not s['game_focus'] or any(s[k] for k in ('in_combat', 'competitive', 'map_open', 'text_focus'))
           for s in samples):
        return 'unsafe_context'
    return None


def skyscale_motion(before: dict[str, Any], after: dict[str, Any]) -> dict[str, Any] | None:
    """Signed rise and ground-plane course between observations, not clearance or airborne status."""
    if after['mount_index'] != 8 or _sample_error((before, after)):
        return None
    elapsed = after['observed_at'] - before['observed_at']
    if elapsed > 3:
        return None
    dx, dy, dz = after['displacement_m']
    horizontal = math.hypot(dx, dz)
    course = heading(dx, dz) if horizontal >= .1 else None
    turn = delta(before['avatar_heading'], after['avatar_heading'])
    drift = delta(after['avatar_heading'], course)
    # A short forward press can rotate the mount without translating it.
    if course is not None:
        motion = 'moving'
    elif abs(dy) >= .1:
        motion = 'ascending' if dy > 0 else 'descending'
    elif turn is None:
        motion = 'unknown'
    else:
        motion = 'turning' if abs(turn) >= 1 else 'stationary'
    return dict(elapsed_ms=round(elapsed * 1000), rise_m=round(dy, 3),
                horizontal_m=round(horizontal, 3), distance_m=round(math.hypot(horizontal, dy), 3),
                course_deg=None if course is None else round(course, 2) % 360,
                motion=motion, turn_deg=None if turn is None else round(turn, 2),
                course_offset_deg=None if drift is None else round(drift, 2))


def measure_turn(before: dict[str, Any], turned: dict[str, Any], stepped: dict[str, Any] | None,
                 requested: float) -> dict[str, Any]:
    """Measure motion, not input delivery. Only a subsequent step can confirm the turn."""
    samples = (before, turned) if stepped is None else (before, turned, stepped)
    if reason := _sample_error(samples):
        return {'status': reason, 'verified': False}

    x0, _, z0 = before['position']
    x1, _, z1 = turned['position']
    drift = math.hypot(x1-x0, z1-z0)
    initial = before['avatar_heading']
    avatar = delta(initial, turned['avatar_heading'])
    camera = delta(before['camera_heading'], turned['camera_heading'])
    error = delta(requested, avatar)
    lateral = None
    if initial is not None:
        angle = math.radians(initial)
        lateral = (x1-x0)*math.cos(angle) - (z1-z0)*math.sin(angle)
    if avatar is None:
        motion = 'heading_unknown'
    elif drift > .1:
        motion = 'lateral_drift' if lateral is not None and abs(lateral) > .1 else 'position_drift'
    elif abs(avatar) >= 1:
        motion = 'avatar_turn'
    elif camera is None:
        motion = 'camera_unknown'
    else:
        motion = 'camera_only' if abs(camera) >= 1 else 'no_rotation'

    result: dict[str, Any] = dict(status='ok', verified=False, requested_deg=requested, motion=motion,
                                  avatar_delta_deg=avatar, camera_delta_deg=camera, error_deg=error,
                                  drift_m=drift, lateral_m=lateral, camera_only=motion == 'camera_only')
    if stepped is None:
        return result

    x2, _, z2 = stepped['position']
    distance = math.hypot(x2-x1, z2-z1)
    course = heading(x2-x1, z2-z1) if distance >= .1 else None
    step_error = delta(turned['avatar_heading'], course)
    target_error = delta(requested, delta(initial, course))
    result.update(step_heading=course, step_error_deg=step_error, target_error_deg=target_error, step_m=distance,
                  verified=motion == 'avatar_turn' and all(
                      e is not None and abs(e) <= 5 for e in (error, step_error, target_error)))
    return result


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


def _readiness_probe(pid: int) -> dict[str, Any]:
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


def _main(argv: list[str] | None = None) -> int:
    import argparse

    class ProbeParser(argparse.ArgumentParser):
        def error(self, message):
            # argparse's default errors echo arbitrary command-line values.
            super().error('expected a positive Windows PID up to 4294967295 and optional --readiness')

    parser = ProbeParser(description='Probe an existing GW2 MumbleLink mapping without sending input.')
    parser.add_argument('pid', type=int, help='Windows process ID of the running GW2 client')
    parser.add_argument('--readiness', action='store_true',
                        help='also report Wine, window geometry, DPI, and capture/input diagnostics; exports no pixels')
    args = parser.parse_args(argv)
    if not 0 < args.pid <= 0xffffffff:
        parser.error('')
    state = _read_state(args.pid, 500, diagnostic=True)
    if args.readiness:
        mumblelink = {'status': state['status'], 'tick': state.get('tick')}
        if 'reason' in state:
            mumblelink['reason'] = state['reason']
        result = {**_readiness_probe(args.pid), 'mumblelink': mumblelink}
    else:
        result = {k: state[k] for k in ('status', 'reason', 'process_id', 'tick', 'map_id') if k in state}
    print(json.dumps(result))
    return 0 if state['status'] == 'ok' else 1


if __name__ == '__main__':
    sys.exit(_main())
