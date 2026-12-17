"""Short, non-replayable UI gestures on one observed coordinate system."""

from __future__ import annotations

from dataclasses import replace
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from winact_mcp.core import gestures, input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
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


class Click(Position):
    type: Literal['click']
    button: Button = 'left'
    ctrl: StrictBool = False
    shift: StrictBool = False
    alt: StrictBool = False
    effect: Rectangle | None = None


class Scroll(Position):
    type: Literal['scroll']
    direction: Direction
    steps: Steps = 1
    interval_ms: Interval = 60
    ctrl: StrictBool = False
    shift: StrictBool = False


class Drag(_Model):
    type: Literal['drag']
    start: Position
    end: Position
    button: Button = 'left'
    duration_ms: Duration = 400


class Keypress(_Model):
    type: Literal['keypress']
    key: str
    modifiers: list[str] = Field(default_factory=list, max_length=3)
    duration_ms: Duration = 60


class TypeText(_Model):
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


def _validate(op: CheckedAction, actions: list[Action]) -> None:
    # Reject bad later coordinates or keys before a first, possibly irreversible click.
    total_ms = 0
    for step in actions:
        if isinstance(step, (Click, Scroll)):
            op.frame.screen(step.point)
            if isinstance(step, Click) and step.effect:
                step.effect.crop(op.frame.pixels)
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
    if isinstance(step, Click):
        op.point_input(step.point, guard, mode, click=True, button=step.button, ctrl=step.ctrl,
                       shift=step.shift, alt=step.alt, effect=step.effect)
        return op.frame.screen(step.point)
    if isinstance(step, Scroll):
        gestures.scroll(op, step.point, step.direction, step.steps, step.interval_ms, step.ctrl, step.shift, guard, mode)
        return op.frame.screen(step.point)
    if isinstance(step, Drag):
        gestures.drag(op, step.start.point, step.end.point, step.button, step.duration_ms, guard, mode)
        return op.frame.screen(step.end.point)
    if isinstance(step, Keypress):
        gestures.keypress(op, step.key, step.modifiers, step.duration_ms, guard, mode)
    elif isinstance(step, TypeText):
        gestures.type_text(op, step.text, step.method, step.clear_first, guard, mode, force=step.force)
    else:
        remaining = step.ms
        while remaining:
            delay = min(remaining, 50)
            inputs.sleep(op.context, delay / 1000)
            op.target.validate(op.frame, (), (), cursor, {})
            remaining -= delay
    return cursor


def execute_sequence(op: CheckedAction, actions: list[Action], guard: Rectangle | None,
                     mode: GuardMode, stop_on_error: bool) -> None:
    if guard:
        guard.crop(op.frame.pixels)
    _validate(op, actions)
    rows: list[dict[str, Any]] = []
    op.data['steps'] = rows
    first_error = None
    for index, step in enumerate(actions):
        row: dict[str, Any] = {'index': index, 'type': step.type, 'input_sent': False, 'effect_verified': False,
               'last_confirmed_step': 'none', 'status': 'error'}
        rows.append(row)
        child = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, row)
        try:
            inputs.lease(op.context).check_expiry()
            op.target.validate(op.frame, (), (), op.frame.cursor, {})
            try:
                cursor = _perform(child, step, guard, mode)
            except FrameRefusal as exc:
                # Only a failed visual postcondition is safe to continue past.
                if stop_on_error or not isinstance(step, Click) or str(exc) != 'verification_failed':
                    raise
                first_error = str(exc)
                row['error'] = first_error
                cursor = op.frame.screen(step.point)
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
            if row['input_sent'] is None or op.data['input_sent'] is False:
                op.data['input_sent'] = row['input_sent']
            if row.get('pointer_moved'):
                op.data['pointer_moved'] = True
    if first_error:
        raise FrameRefusal(first_error)
    effects = [r for r in rows if r['type'] != 'wait']
    op.data['effect_verified'] = bool(effects) and all(r['effect_verified'] for r in effects)
