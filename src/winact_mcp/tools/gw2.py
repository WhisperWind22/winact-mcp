"""Opt-in GW2 telemetry, supervised turn measurements and fixed Steam launch."""
from __future__ import annotations

import ctypes
from ntpath import basename
from pathlib import Path
import secrets
import sys
import time
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt

from winact_mcp.backends.capture import CaptureBackendUnavailableError, CaptureRegion
from winact_mcp.core.action_engine import ActionTargetMismatchError
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.core.vision import require_read
from winact_mcp.extensions import gw2_scene
from winact_mcp.extensions.gw2_state import _sample_error, measure_turn, read_state, skyscale_motion
from winact_mcp.schemas import ImageToolResultEnvelope, ToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools import gw2_hud, gw2_review, gw2_routes, windows
from winact_mcp.tools.checked_images import _image
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.observe import _json
from winact_mcp.tools.vision import Hwnd, _error, _target

Pid = Annotated[StrictInt, Field(gt=0, le=4294967295)]
_CLIENTS = {'gw2-64.exe', 'gw2.exe'}


def _client_running() -> bool:
    # Window enumeration misses a minimized client and the windowless launch gap.
    if sys.platform != 'win32':
        raise OSError('process_list_unavailable')
    from ctypes import wintypes as w

    class Entry(ctypes.Structure):
        _fields_ = [('size', w.DWORD), ('usage', w.DWORD), ('pid', w.DWORD), ('heap', ctypes.c_size_t),
                    ('module', w.DWORD), ('threads', w.DWORD), ('parent', w.DWORD), ('priority', w.LONG),
                    ('flags', w.DWORD), ('exe', w.WCHAR * 260)]

    dll = ctypes.WinDLL('kernel32', use_last_error=True)
    dll.CreateToolhelp32Snapshot.argtypes = (w.DWORD, w.DWORD)
    dll.CreateToolhelp32Snapshot.restype = w.HANDLE
    dll.Process32FirstW.argtypes = dll.Process32NextW.argtypes = (w.HANDLE, ctypes.POINTER(Entry))
    dll.CloseHandle.argtypes = (w.HANDLE,)
    snapshot = dll.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise OSError('process_list_unavailable')
    try:
        entry = Entry(size=ctypes.sizeof(Entry))
        if not dll.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise OSError('process_list_unavailable')
        while True:
            if entry.exe.casefold() in _CLIENTS:
                return True
            if not dll.Process32NextW(snapshot, ctypes.byref(entry)):
                if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                    raise OSError('process_list_unavailable')
                return False
    finally:
        dll.CloseHandle(snapshot)


def _result(tool: str, data: dict[str, Any], error: str | None = None) -> ToolResultEnvelope:
    return ToolResultEnvelope(tool=tool, status='error' if error else 'ok', data=data, text=_json(data), error=error)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    previous: dict[str, Any] | None = None
    trial: dict[str, Any] | None = None
    launch_pending = False

    def gw2_state(pid: Pid, timeout_ms: Annotated[StrictInt, Field(ge=10, le=3000)] = 500) -> ToolResultEnvelope:
        nonlocal previous
        if not context.check_policy('gw2_state', {}):
            return _result('gw2_state', {}, 'policy_denied')
        state = read_state(pid, timeout_ms)
        if state['status'] != 'ok':
            previous = None
            return _result('gw2_state', state, state['status'])
        if previous and all(previous[k] == state[k] for k in ('map_id', 'process_id')):
            state['displacement_m'] = [v - u for u, v in zip(previous['position'], state['position'], strict=True)]
            if motion := skyscale_motion(previous, state):
                state['skyscale_motion'] = motion
        previous = state
        return _result('gw2_state', state)

    def gw2_scene_probe(hwnd: Hwnd, pid: Pid) -> ToolResultEnvelope:
        """Estimate visual expansion during manual forward travel. No input, stored images or clearance claims."""
        tool = 'gw2_scene_probe'
        data: dict[str, Any] = {'input_sent': False, 'status': 'unknown', 'clearance': 'unknown'}
        try:
            require_read(context, tool)
            if not all(context.check_policy(name, {'hwnd': hwnd, 'pid': pid}) for name in ('active_window', 'gw2_state')):
                raise FrameRefusal('policy_denied')
            window = context.backends['active_window']()
            if (window.get('hwnd') != hwnd or window.get('process_id') != pid or not window.get('visible')
                    or window.get('minimized') or not window.get('rect')
                    or basename(window.get('process') or '').casefold() not in _CLIENTS):
                raise FrameRefusal('target_mismatch')
            bounds = CaptureRegion.from_mapping(window['rect'])
            w, h = min(1024, bounds.width // 2), min(576, bounds.height // 2)
            if w < 256 or h < 144:
                raise FrameRefusal('window_too_small')
            region = Rectangle(left=(bounds.width - w) // 2, top=(bounds.height - h) // 2, width=w, height=h)
            local = Rectangle(left=0, top=0, width=w, height=h)
            target = _target(context)

            def sample() -> tuple[dict[str, Any], Frame]:
                state = read_state(pid, 300)
                if reason := _sample_error((state,)):
                    raise FrameRefusal(reason)
                frame = target.observe(hwnd, region, actionable=False, visible_regions=(local,))
                if (frame.window.pid != pid or frame.window.bounds != bounds
                        or basename(frame.window.process).casefold() not in _CLIENTS):
                    raise FrameRefusal('target_mismatch')
                if not 0 <= frame.captured_at - state['observed_at'] <= .15:
                    raise FrameRefusal('telemetry_not_fresh')
                return state, frame

            before, first = sample()
            time.sleep(.18)
            target.check(first)
            after, last = sample()
            target.check(first)
            if last.window != first.window:
                raise FrameRefusal('target_changed')
            if reason := _sample_error((before, after)):
                raise FrameRefusal(reason)
            elapsed = last.captured_at - first.captured_at
            if not .15 <= elapsed <= .5:
                raise FrameRefusal('sample_interval_unverified')
            data.update(elapsed_ms=round(elapsed * 1000), observed_at=last.captured_at)
            if reason := gw2_scene.motion_reason(before, after):
                data['reason'] = reason
            else:
                data.update(gw2_scene.expansion(first.pixels, last.pixels))
            return _result(tool, data)
        except (FrameRefusal, CaptureBackendUnavailableError, DisplayTopologyUnavailable,
                ActionTargetMismatchError, ImportError, OSError) as exc:
            return _result(tool, data, _error(exc))

    def gw2_turn_sample(hwnd: Hwnd, pid: Pid, region: Rectangle,
                        phase: Literal['before', 'turned', 'stepped'],
                        camera_mode: Literal['standard', 'action'],
                        method: Literal['manual', 'mouse', 'turn_key', 'about_face'],
                        requested_deg: Literal[-180, -90, -45, 45, 90, 180],
                        trial_id: str | None = None) -> ImageToolResultEnvelope:
        """Collect three ordered screenshots and live courses. Does not turn or step."""
        nonlocal trial
        tool = 'gw2_turn_sample'
        try:
            require_read(context, tool)
            if not context.check_policy('gw2_state', {}):
                raise FrameRefusal('policy_denied')
            target = _target(context)
            local = Rectangle(left=0, top=0, width=region.width, height=region.height)
            frame = target.observe(hwnd, region, actionable=False, visible_regions=(local,))
            if frame.window.pid != pid or basename(frame.window.process).casefold() not in _CLIENTS:
                raise FrameRefusal('target_mismatch')
            state = read_state(pid)
            if state['status'] != 'ok':
                raise FrameRefusal(state['status'])
            target.check(frame)
            if not state['game_focus'] or any(state[k] for k in ('map_open', 'competitive', 'text_focus', 'in_combat')):
                raise FrameRefusal('unsafe_context')
            key = (frame.window, region, camera_mode, method, requested_deg, state['map_id'], state['mount_index'])
            if phase == 'before' and trial_id is None:
                trial = dict(key=key, id=secrets.token_hex(16), samples=[], expires=time.monotonic()+90)
            if (not trial or trial['key'] != key or trial['expires'] < time.monotonic()
                    or (phase != 'before' and trial['id'] != trial_id)
                    or len(trial['samples']) != ('before', 'turned', 'stepped').index(phase)):
                raise FrameRefusal('turn_context_changed')
            trial['samples'].append(state)
            data = dict(trial_id=trial['id'], phase=phase, telemetry=state, camera_mode=camera_mode,
                        method=method, requested_deg=requested_deg, input_sent=False)
            if phase != 'before':
                samples = trial['samples']
                measurement = measure_turn(samples[0], samples[1], state if phase == 'stepped' else None, requested_deg)
                data['measurement'] = measurement
                if phase == 'stepped' or measurement['status'] != 'ok':
                    trial = None
            return _image(tool, data, frame.pixels)
        except Exception as exc:
            trial = None
            return _image(tool, {'verified': False, 'input_sent': False}, error=_error(exc))

    def gw2_launch(confirm: StrictBool = False) -> ToolResultEnvelope:
        """Start only Steam App 1284210 via an explicitly allowlisted Steam executable."""
        nonlocal launch_pending
        tool = 'gw2_launch'
        if not confirm or not all(context.check_policy(name, {'force': True}) for name in (tool, 'launch_app')):
            return _result(tool, {'launched': False}, 'launch_confirmation_or_policy_required')
        try:
            if _client_running():
                launch_pending = False
                return _result(tool, {'launched': False, 'status': 'already_running', 'ready': None})
        except OSError:
            return _result(tool, {'launched': False}, 'process_list_unavailable')
        if launch_pending:
            return _result(tool, {'launched': None, 'retry': False}, 'previous_launch_unconfirmed')
        paths = [Path(str(p)) for p in windows._as_list(windows._launch_config(context).get('allowed_targets'))]
        try:
            steam = [p for p in paths if p.name.casefold() == 'steam.exe' and p.is_absolute()
                     and not str(p).startswith(('\\\\', '//')) and p.resolve(strict=True) == p]
        except (OSError, RuntimeError):
            return _result(tool, {'launched': False}, 'steam_path_unavailable')
        if len(steam) != 1:
            return _result(tool, {'launched': False}, 'allowlist_one_steam_exe')
        launch_pending = True
        result = windows.launch_app(context, str(steam[0]), ['-applaunch', '1284210'], force=True)
        return _result(tool, {**result.data, 'ready': None, 'next': 'observe_new_hwnd_and_wait_for_hud'}, result.error)

    return {'gw2_state': gw2_state, 'gw2_turn_sample': gw2_turn_sample, 'gw2_launch': gw2_launch,
            'gw2_scene_probe': gw2_scene_probe,
            **gw2_routes.handlers(context), **gw2_hud.handlers(context), **gw2_review.handlers(context)}
