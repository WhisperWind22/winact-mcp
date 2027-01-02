"""Opt-in GW2 telemetry, supervised turn measurements and fixed Steam launch."""
from __future__ import annotations

from pathlib import Path
import secrets
import time
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt

from winact_mcp.backends.capture import CaptureBackendUnavailableError, CaptureRegion
from winact_mcp.backends.win32_probe import client_running
from winact_mcp.core.capture import frame_target
from winact_mcp.core.action_engine import ActionTargetMismatchError
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.core.vision import observation_error, require_read
from winact_mcp.extensions import gw2_scene
from winact_mcp.extensions.game_profiles import GW2
from winact_mcp.extensions.gw2_state import sample_error, measure_turn, read_state, skyscale_motion
from winact_mcp.schemas import ImageToolResultEnvelope, ToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools import gw2_hud, gw2_review, gw2_routes, windows
from winact_mcp.tools.checked_images import image_result
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.policy import structured_result
from winact_mcp.tools.vision import Hwnd

Pid = Annotated[StrictInt, Field(gt=0, le=4294967295)]


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    previous: dict[str, Any] | None = None
    trial: dict[str, Any] | None = None
    launch_pending = False

    def gw2_state(pid: Pid, timeout_ms: Annotated[StrictInt, Field(ge=10, le=3000)] = 500) -> ToolResultEnvelope:
        nonlocal previous
        if not context.check_policy('gw2_state', {}):
            return structured_result('gw2_state', {}, 'policy_denied')
        state = read_state(pid, timeout_ms)
        if state['status'] != 'ok':
            previous = None
            return structured_result('gw2_state', state, state['status'])
        if previous and all(previous[k] == state[k] for k in ('map_id', 'process_id')):
            state['displacement_m'] = [v - u for u, v in zip(previous['position'], state['position'], strict=True)]
            if motion := skyscale_motion(previous, state):
                state['skyscale_motion'] = motion
        previous = state
        return structured_result('gw2_state', state)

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
                    or not GW2.matches_process(window.get('process') or '')):
                raise FrameRefusal('target_mismatch')
            bounds = CaptureRegion.from_mapping(window['rect'])
            w, h = min(1024, bounds.width // 2), min(576, bounds.height // 2)
            if w < 256 or h < 144:
                raise FrameRefusal('window_too_small')
            region = Rectangle(left=(bounds.width - w) // 2, top=(bounds.height - h) // 2, width=w, height=h)
            local = Rectangle(left=0, top=0, width=w, height=h)
            target = frame_target(context)

            def sample() -> tuple[dict[str, Any], Frame]:
                state = read_state(pid, 300)
                if reason := sample_error((state,)):
                    raise FrameRefusal(reason)
                frame = target.observe(hwnd, region, actionable=False, visible_regions=(local,))
                if (frame.window.pid != pid or frame.window.bounds != bounds
                        or not GW2.matches_process(frame.window.process)):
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
            if reason := sample_error((before, after)):
                raise FrameRefusal(reason)
            elapsed = last.captured_at - first.captured_at
            if not .15 <= elapsed <= .5:
                raise FrameRefusal('sample_interval_unverified')
            data.update(elapsed_ms=round(elapsed * 1000), observed_at=last.captured_at)
            if reason := gw2_scene.motion_reason(before, after):
                data['reason'] = reason
            else:
                data.update(gw2_scene.expansion(first.pixels, last.pixels))
            return structured_result(tool, data)
        except (FrameRefusal, CaptureBackendUnavailableError, DisplayTopologyUnavailable,
                ActionTargetMismatchError, ImportError, OSError) as exc:
            return structured_result(tool, data, observation_error(exc))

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
            target = frame_target(context)
            local = Rectangle(left=0, top=0, width=region.width, height=region.height)
            frame = target.observe(hwnd, region, actionable=False, visible_regions=(local,))
            if frame.window.pid != pid or not GW2.matches_process(frame.window.process):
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
            return image_result(tool, data, frame.pixels)
        except Exception as exc:
            trial = None
            return image_result(tool, {'verified': False, 'input_sent': False}, error=observation_error(exc))

    def gw2_launch(confirm: StrictBool = False) -> ToolResultEnvelope:
        """Start only Steam App 1284210 via an explicitly allowlisted Steam executable."""
        nonlocal launch_pending
        tool = 'gw2_launch'
        if not confirm or not all(context.check_policy(name, {'force': True}) for name in (tool, 'launch_app')):
            return structured_result(tool, {'launched': False}, 'launch_confirmation_or_policy_required')
        try:
            if client_running(GW2.matches_process):
                launch_pending = False
                return structured_result(tool, {'launched': False, 'status': 'already_running', 'ready': None})
        except OSError:
            return structured_result(tool, {'launched': False}, 'process_list_unavailable')
        if launch_pending:
            return structured_result(tool, {'launched': None, 'retry': False}, 'previous_launch_unconfirmed')
        paths = [Path(str(p)) for p in windows.launch_targets(context)]
        try:
            steam = [p for p in paths if p.name.casefold() == 'steam.exe' and p.is_absolute()
                     and not str(p).startswith(('\\\\', '//')) and p.resolve(strict=True) == p]
        except (OSError, RuntimeError):
            return structured_result(tool, {'launched': False}, 'steam_path_unavailable')
        if len(steam) != 1:
            return structured_result(tool, {'launched': False}, 'allowlist_one_steam_exe')
        launch_pending = True
        result = windows.launch_app(context, str(steam[0]), ['-applaunch', '1284210'], force=True)
        return structured_result(tool, {**result.data, 'ready': None, 'next': 'observe_new_hwnd_and_wait_for_hud'}, result.error)

    return {'gw2_state': gw2_state, 'gw2_turn_sample': gw2_turn_sample, 'gw2_launch': gw2_launch,
            'gw2_scene_probe': gw2_scene_probe,
            **gw2_routes.handlers(context), **gw2_hud.handlers(context), **gw2_review.handlers(context)}
