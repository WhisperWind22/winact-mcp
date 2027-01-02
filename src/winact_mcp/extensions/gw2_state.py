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


def _wine_present() -> bool | None:
    if sys.platform != 'win32':
        return None
    try:
        return hasattr(ctypes.WinDLL('ntdll'), 'wine_get_version')
    except OSError:
        return None


def _window_probe(pid: int) -> dict[str, Any]:
    result: dict[str, Any] = {'visible': None, 'client_size': None, 'foreground': None}
    if sys.platform != 'win32':
        return result

    from ctypes import wintypes

    try:
        user = ctypes.WinDLL('user32')
        callback = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        user.EnumWindows.argtypes = (callback, wintypes.LPARAM)
        user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
        user.GetWindowThreadProcessId.restype = wintypes.DWORD
        user.IsWindowVisible.argtypes = user.IsIconic.argtypes = (wintypes.HWND,)
        user.GetClientRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
        user.GetForegroundWindow.argtypes = ()
        user.GetForegroundWindow.restype = wintypes.HWND
    except (AttributeError, OSError):
        return result

    owner = wintypes.DWORD()
    owner_ptr = ctypes.byref(owner)

    def window_pid(hwnd: int) -> int | None:
        if user.GetWindowThreadProcessId(hwnd, owner_ptr):
            return owner.value or None
        return None

    match = None
    ambiguous = False

    @callback
    def inspect(hwnd, _):
        nonlocal match, ambiguous
        try:
            if user.IsWindowVisible(hwnd) and not user.IsIconic(hwnd):
                candidate = window_pid(hwnd)
                if candidate is None:
                    ambiguous = True
                elif candidate == pid:
                    ambiguous |= match is not None
                    match = hwnd
        except OSError:
            ambiguous = True
        return True

    try:
        if user.EnumWindows(inspect, 0):
            result['visible'] = True if match is not None else (None if ambiguous else False)
            if match is not None and not ambiguous and window_pid(match) == pid:
                rect = wintypes.RECT()
                if user.GetClientRect(match, ctypes.byref(rect)):
                    width, height = rect.right - rect.left, rect.bottom - rect.top
                    if width > 0 and height > 0:
                        result['client_size'] = [width, height]
    except OSError:
        pass

    try:
        foreground = user.GetForegroundWindow()
        if foreground and (candidate := window_pid(foreground)) is not None:
            result['foreground'] = candidate == pid
    except OSError:
        pass
    return result


def _main(argv: list[str] | None = None) -> int:
    import argparse

    class ProbeParser(argparse.ArgumentParser):
        def error(self, message):
            # argparse's default errors echo arbitrary command-line values.
            super().error('expected a positive Windows PID up to 4294967295 and optional --readiness')

    parser = ProbeParser(description='Probe an existing GW2 MumbleLink mapping without capturing the desktop.')
    parser.add_argument('pid', type=int, help='Windows process ID of the running GW2 client')
    parser.add_argument('--readiness', action='store_true',
                        help='also report Wine presence, visible client size, and foreground ownership')
    args = parser.parse_args(argv)
    if not 0 < args.pid <= 0xffffffff:
        parser.error('')
    state = _read_state(args.pid, 500, diagnostic=True)
    if args.readiness:
        mumblelink = {'status': state['status'], 'tick': state.get('tick')}
        if 'reason' in state:
            mumblelink['reason'] = state['reason']
        result = {'wine': _wine_present(), 'window': _window_probe(args.pid), 'mumblelink': mumblelink}
    else:
        result = {k: state[k] for k in ('status', 'reason', 'process_id', 'tick', 'map_id') if k in state}
    print(json.dumps(result))
    return 0 if state['status'] == 'ok' else 1


if __name__ == '__main__':
    sys.exit(_main())
