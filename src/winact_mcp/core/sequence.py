"""Short, non-replayable UI gestures on one observed coordinate system."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from winact_mcp.core import gestures, input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.effect import EffectSpace, EffectWatch, scope
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.vision import bounds, region_points, require_read, sample_region
from winact_mcp.core.vision_state import (
    Condition, NumberCondition, PollInterval, StateProbe, TextCondition, poll_state, validate_static,
)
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
    when: Condition | None = Field(default=None, description='Require this immediate visual state before sending input.')
    verify_state: Condition | None = Field(default=None, description='Wait for this visual state after one delivery.')
    skip_if_satisfied: StrictBool = Field(
        default=False, description='Skip input if the requested postcondition already matches. '
                                   'Requires when and a static verify_state.',
    )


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


class CheckState(_Model):
    type: Literal['check_state']
    condition: Condition
    timeout_ms: Duration = Field(default=0, description='Zero checks once; otherwise wait for the condition to match.')
    poll_ms: PollInterval = Field(default=75, description='Delay between visual samples, in milliseconds.')


Action = Annotated[Click | Scroll | Drag | Keypress | TypeText | Wait | CheckState, Field(discriminator='type')]
Actions = Annotated[list[Action], Field(min_length=1, max_length=12)]


def _validate(op: CheckedAction, actions: list[Action], require_effect: bool, mode: GuardMode) -> None:
    # Reject bad later coordinates or keys before a first, possibly irreversible click.
    total_ms = 0
    for step in actions:
        conditions: tuple[Condition | None, ...] = ()
        if isinstance(step, CheckState):
            conditions = (step.condition,)
            total_ms += step.timeout_ms
        elif isinstance(step, _Verified):
            conditions = (step.when, step.verify_state)
            if step.when is not None:
                validate_static(step.when)
            if step.when is not None or step.verify_state is not None:
                if mode != 'strict':
                    raise FrameRefusal('state_requires_strict_guard')
            if step.skip_if_satisfied:
                if step.when is None or step.verify_state is None:
                    raise FrameRefusal('skip_requires_pre_and_postconditions')
                validate_static(step.verify_state)
            if step.effect and step.verify_state:
                raise FrameRefusal('conflicting_postconditions')
            if step.effect:
                scope(op, step.effect, step.effect_space)
            elif step.effect_space != 'frame' or (step.verify_state is None and (
                require_effect or step.timeout_ms is not None
            )):
                raise FrameRefusal('effect_required')
            if step.effect is not None or step.verify_state is not None:
                total_ms += op.timeout if step.timeout_ms is None else step.timeout_ms
        for condition in conditions:
            if condition is not None:
                require_read(op.context, 'action_sequence')
                condition.region.crop(op.frame.pixels)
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
        elif isinstance(step, Wait):
            total_ms += step.ms
    if total_ms > 15000:
        raise FrameRefusal('sequence_too_long')


def _state_check(op: CheckedAction, cursor: Point) -> None:
    op.target.validate(op.frame, (), (), cursor, {})
    inputs.lease(op.context).check_expiry()


def _wait_state(op: CheckedAction, probe: StateProbe, cursor: Point, timeout: int, poll: int = 75) -> None:
    state = poll_state(op.context, probe,
                       lambda: sample_region(op.target, op.frame, probe.condition.region, cursor=cursor),
                       lambda: _state_check(op, cursor), timeout_ms=timeout, poll_ms=poll)
    op.data['state'] = state.as_dict()
    if not state.matched:
        raise FrameRefusal('state_timeout' if timeout else 'state_not_confirmed')
    op.data.update(effect_verified=True, last_confirmed_step='state_confirmed')


def _prepare_state(op: CheckedAction, step: _Verified, guard: Rectangle | None
                   ) -> tuple[Callable[[Point], None] | None, StateProbe | None]:
    """Take only private evidence; never authorize from an unconfirmed reading."""
    when, verify = step.when, step.verify_state
    post = StateProbe(verify) if verify is not None else None
    current = op.frame
    if guard and when is not None:
        op.target.validate(current, (guard,), region_points(current, guard), current.cursor, {})
    if step.skip_if_satisfied:
        assert post is not None
        region = post.condition.region
        crop = sample_region(op.target, op.frame, region, cursor=op.frame.cursor)
        matched = post.evaluate(op.context, crop, time.monotonic())
        _state_check(op, op.frame.cursor)
        if matched is None:
            raise FrameRefusal('state_not_confirmed')
        if matched:
            # Recheck the postcondition and independent panel anchor from the
            # same capture before reporting a no-input success.
            area = bounds([region, guard]) if guard else region
            pixels = sample_region(op.target, current, area, cursor=current.cursor)
            if guard and not same_pixels(
                guard.crop(current.pixels),
                pixels[guard.top-area.top:guard.top+guard.height-area.top,
                       guard.left-area.left:guard.left+guard.width-area.left],
            ):
                raise FrameRefusal('guard_changed')
            cells = pixels[region.top-area.top:region.top+region.height-area.top,
                           region.left-area.left:region.left+region.width-area.left]
            if not same_pixels(crop, cells):
                raise FrameRefusal('state_changed')
            _state_check(op, current.cursor)
            op.data.update(status='skipped', effect_verified=True, last_confirmed_step='already_satisfied')
            return None, post
    if when is not None:
        # A preceding step may have opened a different panel. Adopt its
        # coordinate patches only after verifying the fresh precondition.
        full = Rectangle(left=0, top=0, width=current.region.width, height=current.region.height)
        pixels = sample_region(op.target, current, full, cursor=current.cursor)
        if guard and not same_pixels(guard.crop(current.pixels), guard.crop(pixels)):
            raise FrameRefusal('guard_changed')
        reference = when.region.crop(pixels)
        if StateProbe(when).evaluate(op.context, reference, time.monotonic()) is not True:
            raise FrameRefusal('precondition_not_confirmed')
        _state_check(op, current.cursor)
        op.frame = replace(current, pixels=pixels)
    changed = isinstance(verify, (TextCondition, NumberCondition)) and verify.comparison == 'changed'

    def prepare(cursor: Point) -> None:
        if changed:
            assert post is not None
            crop = sample_region(op.target, op.frame, post.condition.region, cursor=cursor)
            post.evaluate(op.context, crop, time.monotonic())
            if post.baseline is None:
                raise FrameRefusal('baseline_not_confirmed')
        if when is not None:
            op.target.validate(op.frame, (when.region,), region_points(op.frame, when.region), cursor, {})
        if guard and when is not None:
            op.target.validate(current, (guard,), (), cursor, {})
        _state_check(op, cursor)

    return prepare if when is not None or changed else None, post


def _perform(op: CheckedAction, step: Action, guard: Rectangle | None, mode: GuardMode) -> Point:
    cursor = op.frame.cursor
    if isinstance(step, CheckState):
        _wait_state(op, StateProbe(step.condition), cursor, step.timeout_ms, step.poll_ms)
        return cursor
    watch, post, prepare = None, None, None
    if isinstance(step, _Verified) and (step.when is not None or step.verify_state is not None):
        prepare, post = _prepare_state(op, step, guard)
        if op.data['status'] == 'skipped':
            return cursor
        if step.when is not None:
            # Native guard checks run after pointer motion and before any
            # keyboard modifiers or button events, as well as our final hook.
            guard = step.when.region if guard is None else bounds([guard, step.when.region])
    if isinstance(step, (Click, Scroll)):
        cursor = op.frame.screen(step.point)
    elif isinstance(step, Drag):
        cursor = op.frame.screen(step.start.point)
    if isinstance(step, _Verified) and step.effect:
        watch = EffectWatch(op, step.effect, step.effect_space)
    if prepare is not None or watch is not None:
        start = cursor

        def before_gesture() -> None:
            if watch is not None:
                watch.begin(start)
            if prepare is not None:
                prepare(start)

        op.before_gesture = before_gesture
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
    if post is not None:
        _wait_state(op, post, cursor, op.timeout)
    return cursor


def execute_sequence(op: CheckedAction, actions: list[Action], guard: Rectangle | None,
                     mode: GuardMode, stop_on_error: bool, require_effect: bool) -> None:
    if guard:
        guard.crop(op.frame.pixels)
    _validate(op, actions, require_effect, mode)
    rows: list[dict[str, Any]] = []
    op.data['steps'] = rows
    first_error = None
    for index, step in enumerate(actions):
        row: dict[str, Any] = {'index': index, 'type': step.type, 'input_sent': False, 'effect_verified': False,
               'last_confirmed_step': 'none', 'status': 'error'}
        rows.append(row)
        timeout = step.timeout_ms if isinstance(step, _Verified) and step.timeout_ms is not None else op.timeout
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
                if row['status'] != 'skipped':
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
            if isinstance(step, _Verified):
                row['confirmation'] = ('already_satisfied' if row['status'] == 'skipped' else
                                       'verified' if row['effect_verified'] else
                                       'unverified' if row['input_sent'] is not False else 'not_sent')
            if row['input_sent'] is None or op.data['input_sent'] is False:
                op.data['input_sent'] = row['input_sent']
            if row.get('pointer_moved'):
                op.data['pointer_moved'] = True
    if first_error:
        raise FrameRefusal(first_error)
    effects = [r for r in rows if r['type'] not in {'wait', 'check_state'}]
    evidence = effects or [r for r in rows if r['type'] == 'check_state']
    op.data['effect_verified'] = bool(evidence) and all(r['effect_verified'] for r in evidence)
