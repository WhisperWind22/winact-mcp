"""Short, non-replayable UI gestures on one observed coordinate system."""

from __future__ import annotations

from dataclasses import replace
from functools import partial
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from winact_mcp.core import gestures, input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.effect import EffectSpace, EffectWatch, scope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle

Button = Literal['left', 'right', 'middle']
Direction = Literal['up', 'down', 'left', 'right']
Method = Literal['unicode', 'clipboard']
Duration = Annotated[StrictInt, Field(ge=0, le=5000)]
Steps = Annotated[StrictInt, Field(ge=1, le=30)]
Interval = Annotated[StrictInt, Field(ge=0, le=1000)]
Text = Annotated[str, Field(min_length=1, max_length=4096)]


class _Model(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Position(_Model):
    x: StrictInt
    y: StrictInt

    @property
    def point(self) -> Point:
        return self.x, self.y


class _Verified(_Model):
    effect: Rectangle | None = None
    effect_space: EffectSpace = 'frame'
    timeout_ms: Duration | None = None


class Click(Position, _Verified):
    type: Literal['click']
    button: Button = 'left'
    ctrl: StrictBool = False
    shift: StrictBool = False
    alt: StrictBool = False
    duration_ms: Duration = 0


class Scroll(Position, _Verified):
    type: Literal['scroll']
    direction: Direction
    steps: Steps = 1
    interval_ms: Interval = 60
    ctrl: StrictBool = False
    shift: StrictBool = False


class Drag(_Verified):
    type: Literal['drag']
    start: Position
    end: Position
    button: Button = 'left'
    duration_ms: Duration = 400


class Keypress(_Verified):
    type: Literal['keypress']
    key: str
    modifiers: list[str] = Field(default_factory=list, max_length=3)
    duration_ms: Duration = 60


class TypeText(_Verified):
    type: Literal['type_text']
    text: Text = Field(repr=False)
    method: Method = 'unicode'
    clear_first: StrictBool = False
    force: StrictBool = False


class Wait(_Model):
    type: Literal['wait']
    ms: Duration


Action = Annotated[Click | Scroll | Drag | Keypress | TypeText | Wait, Field(discriminator='type')]
Actions = Annotated[list[Action], Field(min_length=1, max_length=12)]


def _validate(op: CheckedAction, actions: list[Action], require_effect: bool) -> None:
    # Reject bad later coordinates or keys before a first, possibly irreversible click.
    total_ms = 0
    for step in actions:
        if not isinstance(step, Wait):
            if step.effect:
                scope(op, step.effect, step.effect_space)
            elif require_effect or step.timeout_ms is not None or step.effect_space != 'frame':
                raise FrameRefusal('effect_required')
        if isinstance(step, (Click, Scroll)):
            op.frame.screen(step.point)
            if isinstance(step, Click):
                total_ms += step.duration_ms
            if isinstance(step, Scroll):
                total_ms += (step.steps - 1) * step.interval_ms
        elif isinstance(step, Drag):
            op.frame.screen(step.start.point)
            op.frame.screen(step.end.point)
            total_ms += step.duration_ms
        elif isinstance(step, Keypress):
            gestures.validate_keypress(step.key, step.modifiers)
            total_ms += step.duration_ms
        elif isinstance(step, TypeText):
            gestures.validate_text(step.text)
            if step.method == 'clipboard' and not op.context.check_policy('set_clipboard', {'force': step.force}):
                raise FrameRefusal('policy_denied')
        else:
            total_ms += step.ms
    if total_ms > 15000:
        raise FrameRefusal('sequence_too_long')


def _perform(op: CheckedAction, step: Action, guard: Rectangle | None, mode: GuardMode) -> Point:
    cursor = op.frame.cursor
    watch = None
    if isinstance(step, (Click, Scroll)):
        cursor = op.frame.screen(step.point)
    elif isinstance(step, Drag):
        cursor = op.frame.screen(step.start.point)
    if not isinstance(step, Wait) and step.effect:
        watch = EffectWatch(op, step.effect, step.effect_space)
        start = cursor
        op.before_gesture = partial(watch.begin, start)
    if isinstance(step, Click):
        op.point_input(step.point, guard, mode, click=True, button=step.button, ctrl=step.ctrl,
                       shift=step.shift, alt=step.alt, duration_ms=step.duration_ms, before_press=op.before_gesture)
    elif isinstance(step, Scroll):
        gestures.scroll(op, step.point, step.direction, step.steps, step.interval_ms, step.ctrl, step.shift, guard, mode)
    elif isinstance(step, Drag):
        gestures.drag(op, step.start.point, step.end.point, step.button, step.duration_ms, guard, mode)
        cursor = op.frame.screen(step.end.point)
    elif isinstance(step, Keypress):
        gestures.keypress(op, step.key, step.modifiers, step.duration_ms, guard, mode)
    elif isinstance(step, TypeText):
        gestures.type_text(op, step.text, step.method, step.clear_first, guard, mode, force=step.force)
    else:
        remaining = step.ms
        while remaining:
            delay = min(remaining, 50)
            inputs.sleep(op.context, delay / 1000)
            op.target.validate(op.frame, (), (), cursor, {})
            inputs.lease(op.context).check_expiry()
            remaining -= delay
    if watch:
        watch.verify(cursor)
    return cursor


def execute_sequence(op: CheckedAction, actions: list[Action], guard: Rectangle | None,
                     mode: GuardMode, stop_on_error: bool, require_effect: bool) -> None:
    if guard:
        guard.crop(op.frame.pixels)
    _validate(op, actions, require_effect)
    rows: list[dict[str, Any]] = []
    op.data['steps'] = rows
    first_error = None
    for index, step in enumerate(actions):
        row: dict[str, Any] = {'index': index, 'type': step.type, 'input_sent': False, 'effect_verified': False,
               'last_confirmed_step': 'none', 'status': 'error'}
        rows.append(row)
        timeout = step.timeout_ms if not isinstance(step, Wait) and step.timeout_ms is not None else op.timeout
        child = CheckedAction(op.context, op.target, op.frame, op.token, timeout, row)
        try:
            inputs.lease(op.context).check_expiry()
            op.target.validate(op.frame, (), (), op.frame.cursor, {})
            try:
                cursor = _perform(child, step, guard, mode)
            except FrameRefusal as exc:
                # Only a failed visual postcondition is safe to continue past.
                if stop_on_error or require_effect or str(exc) != 'verification_failed':
                    raise
                first_error = str(exc)
                row['error'] = first_error
                cursor = op.frame.cursor
                if isinstance(step, (Click, Scroll)):
                    cursor = op.frame.screen(step.point)
                elif isinstance(step, Drag):
                    cursor = op.frame.screen(step.end.point)
            op.target.validate(op.frame, (), (), cursor, {})
            inputs.lease(op.context).check_expiry()
            op.frame = replace(op.frame, cursor=cursor)
            if 'error' not in row:
                row['status'] = 'ok'
                op.data['last_confirmed_step'] = f'step_{index}'
        except FrameRefusal as exc:
            row['error'] = str(exc)
            raise
        except ControlLeaseExpiredError:
            row['error'] = 'control_lease_expired'
            raise
        finally:
            if child.last is not None:
                op.last = child.last
            if not isinstance(step, Wait):
                row['confirmation'] = ('verified' if row['effect_verified'] else
                                       'unverified' if row['input_sent'] is not False else 'not_sent')
            if row['input_sent'] is None or op.data['input_sent'] is False:
                op.data['input_sent'] = row['input_sent']
            if row.get('pointer_moved'):
                op.data['pointer_moved'] = True
    if first_error:
        raise FrameRefusal(first_error)
    effects = [r for r in rows if r['type'] != 'wait']
    op.data['effect_verified'] = bool(effects) and all(r['effect_verified'] for r in effects)
