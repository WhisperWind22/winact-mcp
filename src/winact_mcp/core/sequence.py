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
from winact_mcp.core.frame_target import GuardChanged, same_pixels
from winact_mcp.core.vision import bounds, region_points, require_read, sample_region
from winact_mcp.core.vision_state import (
    Condition, NumberCondition, PollInterval, StateProbe, TextCondition, VisibleCondition, poll_state, validate_static,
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


class ExpectedTransition(_Model):
    """Check fresh destination pixels after a title or foreground change; never reuse the source frame."""

    hwnd: Annotated[StrictInt, Field(gt=0, description='Expected foreground window handle after input.')]
    pid: Annotated[StrictInt, Field(gt=0, description='Expected foreground process ID after input.')]
    condition: VisibleCondition = Field(description='Expected pixel signature in destination window coordinates.')

    def verify(self, op: CheckedAction) -> None:
        change = op.data.get('target_transition', {})
        if op.data['input_sent'] is not True:
            op.data['transition_verification'] = {'status': 'unknown', 'reason': 'input_not_confirmed'}
            return
        if not (change.get('hwnd_changed') or change.get('title_changed')):
            op.data['transition_verification'] = {'status': 'unknown', 'reason': 'transition_not_observed'}
            return
        probe = StateProbe(self.condition)
        try:
            op.verify_transition(hwnd=self.hwnd, pid=self.pid, region=self.condition.region,
                                 points=probe.points_in(self.condition.region),
                                 matches=lambda pixels: probe.evaluate(op.context, pixels, time.monotonic()) is True)
        except Exception:
            # A capture/backend error cannot replace the original input refusal.
            op.data['transition_verification'] = {'status': 'unknown', 'reason': 'observation_unavailable'}


class _Verified(_Model):
    effect: Rectangle | None = None
    effect_space: EffectSpace = 'frame'
    timeout_ms: Duration | None = None
    when: Condition | None = Field(default=None, description='Require this immediate visual state before sending input.')
    verify_state: Condition | None = Field(default=None, description='Wait for this visual state after one delivery.')
    verify_transition: ExpectedTransition | None = Field(
        default=None, description='After a title or foreground change, verify the explicit destination. '
                                  'Stops the sequence and never authorizes more input.',
    )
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
    for index, step in enumerate(actions):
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
            if step.verify_transition is not None:
                if mode == 'off':
                    raise FrameRefusal('transition_requires_guard')
                if step.verify_state is not None:
                    raise FrameRefusal('conflicting_postconditions')
            if step.skip_if_satisfied:
                if step.when is None or step.verify_state is None:
                    raise FrameRefusal('skip_requires_pre_and_postconditions')
                validate_static(step.verify_state)
            if step.effect:
                try:
                    scope(op, step.effect, step.effect_space)
                except FrameRefusal as exc:
                    if str(exc) in {'outside_window', 'outside_frame'}:
                        op.data['field'] = f'actions[{index}].effect_space'
                    raise
            elif step.effect_space != 'frame':
                op.data['field'] = f'actions[{index}].effect_space'
                raise FrameRefusal('effect_required')
            elif step.verify_state is None and (step.timeout_ms is not None or
                                                require_effect and step.verify_transition is None):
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


def _wait_state(op: CheckedAction, probe: StateProbe, cursor: Point, timeout: int, poll: int = 75,
                *, before_sample: Callable[[], None] | None = None) -> None:
    region = probe.condition.region
    points = probe.points_in(region)

    def sample() -> Any:
        if before_sample is not None:
            before_sample()
        return sample_region(op.target, op.frame, region, cursor=cursor, sample_points=points)

    op.data['task_result'] = 'unknown'
    state = poll_state(op.context, probe, sample, lambda: _state_check(op, cursor), timeout_ms=timeout, poll_ms=poll)
    evidence = state.as_dict()
    result = 'verified' if state.matched else 'mismatch' if state.last == 'mismatch' else 'unknown'
    # The last sample can match after the deadline; that is not a confirmation.
    task_evidence = ({**evidence, 'state': 'unknown', 'reason': 'deadline_exceeded'}
                     if not state.matched and state.last == 'confirmed' else evidence)
    op.data.update(state=evidence, task_evidence=task_evidence, task_result=result)
    if not state.matched:
        raise FrameRefusal('state_timeout' if timeout else 'state_not_confirmed')
    op.data['last_confirmed_step'] = 'state_confirmed'


def _verify_both(op: CheckedAction, watch: EffectWatch, post: StateProbe, cursor: Point) -> None:
    # Observe both under one time budget. A missing visual effect must not
    # swallow the time available to observe the requested state.
    deadline = time.monotonic() + op.timeout / 1000

    def sample_effect() -> None:
        if not op.data['effect_verified']:
            try:
                watch.verify(cursor)
            except FrameRefusal as exc:
                if str(exc) != 'verification_failed':
                    raise
            finally:
                op.last = watch.op.last

    watch.op.timeout = 0
    _wait_state(op, post, cursor, op.timeout, before_sample=sample_effect)
    if op.data['effect_verified']:
        return

    # The earlier state may no longer hold when a delayed effect arrives.
    # It cannot authorize the next input until measured again after that effect.
    op.data['task_result'] = 'unknown'
    op.data.pop('state')
    op.data.pop('task_evidence')
    op.data['last_confirmed_step'] = 'input_sent'
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise FrameRefusal('verification_failed')
    watch.op.timeout = remaining
    try:
        watch.verify(cursor)
    finally:
        op.last = watch.op.last
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        op.data['task_evidence'] = {'state': 'unknown', 'reason': 'deadline_exceeded'}
        raise FrameRefusal('state_timeout')
    _wait_state(op, post, cursor, remaining)


def _prepare_state(op: CheckedAction, step: _Verified, guard: Rectangle | None
                   ) -> tuple[Callable[[Point], None] | None, StateProbe | None]:
    """Take only private evidence; never authorize from an unconfirmed reading."""
    when, verify = step.when, step.verify_state
    pre = StateProbe(when) if when is not None else None
    post = StateProbe(verify) if verify is not None else None
    current = op.frame
    if guard and when is not None:
        op.target.validate(current, (guard,), region_points(current, guard), current.cursor, {})
    if step.skip_if_satisfied:
        assert post is not None
        region = post.condition.region
        crop = sample_region(op.target, op.frame, region, cursor=op.frame.cursor,
                             sample_points=post.points_in(region))
        matched = post.evaluate(op.context, crop, time.monotonic())
        _state_check(op, op.frame.cursor)
        if matched is None:
            raise FrameRefusal('state_not_confirmed')
        if matched:
            # Recheck the postcondition and independent panel anchor from the
            # same capture before reporting a no-input success.
            area = bounds([region, guard]) if guard else region
            pixels = sample_region(op.target, current, area, cursor=current.cursor,
                                   sample_points=post.points_in(area))
            if guard:
                old = guard.crop(current.pixels)
                new = pixels[guard.top-area.top:guard.top+guard.height-area.top,
                             guard.left-area.left:guard.left+guard.width-area.left]
                if not same_pixels(old, new):
                    raise GuardChanged(current, 0, guard, 'action_guard', old, new)
            cells = pixels[region.top-area.top:region.top+region.height-area.top,
                           region.left-area.left:region.left+region.width-area.left]
            if not same_pixels(crop, cells):
                raise FrameRefusal('state_changed')
            _state_check(op, current.cursor)
            op.data.update(status='skipped', task_result='verified', last_confirmed_step='already_satisfied',
                           task_evidence={'state': 'confirmed', 'matched': True, 'source': 'before_input'})
            return None, post
    if pre is not None:
        # A preceding step may have opened a different panel. Adopt its
        # coordinate patches only after verifying the fresh precondition.
        full = Rectangle(left=0, top=0, width=current.region.width, height=current.region.height)
        pixels = sample_region(op.target, current, full, cursor=current.cursor,
                               sample_points=pre.points_in(full))
        if guard:
            old, new = guard.crop(current.pixels), guard.crop(pixels)
            if not same_pixels(old, new):
                raise GuardChanged(current, 0, guard, 'action_guard', old, new)
        reference = pre.condition.region.crop(pixels)
        if pre.evaluate(op.context, reference, time.monotonic()) is not True:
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
        if pre is not None:
            region = pre.condition.region
            points = region_points(op.frame, region, sample_points=pre.points_in(region))
            op.target.validate(op.frame, (region,), points, cursor, {})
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
        if isinstance(step, Scroll):
            op.record_point_geometry(step.point)
    elif isinstance(step, Drag):
        cursor = op.frame.screen(step.start.point)
        op.record_point_geometry(step.start.point, endpoint=step.end.point)
    if isinstance(step, _Verified) and step.effect:
        # A dual check samples the visual effect without waiting during each
        # state probe. Keep its temporary timeout off the gesture's action.
        effect_op = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, op.data) if post else op
        watch = EffectWatch(effect_op, step.effect, step.effect_space)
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
    if watch is not None and post is not None:
        _verify_both(op, watch, post, cursor)
    elif watch is not None:
        watch.verify(cursor)
    elif post is not None:
        _wait_state(op, post, cursor, op.timeout)
    return cursor


def _task_expectation(condition: Condition) -> dict[str, Any]:
    expectation = condition.model_dump(exclude={'text'}, exclude_none=True)
    if isinstance(condition, TextCondition) and condition.text is not None:
        expectation['expected_text_redacted'] = True
    return expectation


def _execute_steps(op: CheckedAction, actions: list[Action], guard: Rectangle | None,
                   mode: GuardMode, stop_on_error: bool, require_effect: bool,
                   rows: list[dict[str, Any]]) -> None:
    first_error = None
    for index, step in enumerate(actions):
        window = op.frame.window
        before = {'hwnd': window.hwnd, 'process_id': window.pid}
        row: dict[str, Any] = {'index': index, 'type': step.type, 'input_sent': False, 'effect_verified': False,
                              'task_result': 'not_checked', 'last_confirmed_step': 'none', 'status': 'error',
                              'window_before': before, 'window_after': None}
        rows.append(row)
        condition = step.condition if isinstance(step, CheckState) else (
            step.verify_state if isinstance(step, _Verified) else None
        )
        transition = step.verify_transition if isinstance(step, _Verified) else None
        if condition is not None:
            row['task_expectation'] = _task_expectation(condition)
        elif transition is not None:
            row['task_expectation'] = transition.model_dump()
        timeout = step.timeout_ms if isinstance(step, _Verified) and step.timeout_ms is not None else op.timeout
        child = CheckedAction(op.context, op.target, op.frame, op.token, timeout, row)
        pixel_mismatch = False
        try:
            inputs.lease(op.context).check_expiry()
            op.target.validate(op.frame, (), (), op.frame.cursor, {})
            # Explicit observation landmarks bind every step to the original
            # panel. A previous click may replace it without changing HWND or
            # the pixels at the next point. Automatic guards can change as an
            # intended effect, so only mandatory landmarks are checked here.
            op.target.check_state(op.frame, pixel_guards=False)
            try:
                cursor = _perform(child, step, guard, mode)
            except FrameRefusal as exc:
                # Continue mode only applies to pixel-only steps with a
                # sampled (but unmet) visual effect, not uncertain delivery.
                pixel_mismatch = (str(exc) == 'verification_failed'
                                  and row['input_sent'] is True and 'diff_ratio' in row)
                if (stop_on_error or require_effect or condition is not None
                        or transition is not None or not pixel_mismatch):
                    raise
                first_error = str(exc)
                row.update(error=first_error, stopped_at='post_input')
                cursor = op.frame.cursor
                if isinstance(step, (Click, Scroll)):
                    cursor = op.frame.screen(step.point)
                elif isinstance(step, Drag):
                    cursor = op.frame.screen(step.end.point)
            op.target.validate(op.frame, (), (), cursor, {})
            row['window_after'] = before
            inputs.lease(op.context).check_expiry()
            if transition is not None:
                raise FrameRefusal('target_transition_not_observed')
            op.frame = replace(op.frame, cursor=cursor)
            if 'error' not in row:
                if row['status'] != 'skipped':
                    row['status'] = 'ok'
                op.data['last_confirmed_step'] = f'step_{index}'
        except FrameRefusal as exc:
            row['error'] = str(exc)
            child.record_target_change(exc, child.delivery_stage())
            if 'target_transition' in row:
                target = row['target_transition']
                if target['to_hwnd'] is not None:
                    row['window_after'] = {'hwnd': target['to_hwnd'], 'process_id': target['to_pid']}
                op.data['target_transition'] = {'step_index': index, **target}
            if child.guard_thumbnail is not None:
                op.guard_thumbnail = child.guard_thumbnail
            raise
        except ControlLeaseExpiredError:
            row['error'] = 'control_lease_expired'
            raise
        except Exception:
            row['error'] = 'operation_unavailable'
            raise
        finally:
            if row['status'] == 'error':
                row.setdefault('stopped_at', 'verification' if isinstance(step, CheckState) else child.delivery_stage())
            row.setdefault('confirmed_input_events', 0 if row['input_sent'] is False else None)
            if transition is not None:
                transition.verify(child)
                verification = row['transition_verification']
                op.data['transition_verification'] = {'step_index': index, **verification}
                if row['input_sent'] is not False:
                    row.update(task_result=verification['status'], task_evidence=verification)
                if verification['status'] == 'verified':
                    row['transition_outcome'] = 'expected_destination_verified'
                elif row.get('target_transition', {}).get('focus_lost'):
                    row['transition_outcome'] = 'focus_lost'
            elif row.get('target_transition', {}).get('focus_lost'):
                row['transition_outcome'] = 'focus_lost'
            if (row['status'] == 'error' and row['input_sent'] is not False
                    and not pixel_mismatch and row['task_result'] == 'not_checked'):
                row['task_result'] = 'unknown'
            if row['task_result'] == 'unknown' and 'task_evidence' not in row:
                row['task_evidence'] = {'state': 'unknown', 'reason': row['error']}
            if child.last is not None:
                op.last = child.last
            if isinstance(step, _Verified):
                confirmed = (row['task_result'] == 'verified' if condition is not None or transition is not None
                             else row['effect_verified'])
                row['confirmation'] = ('already_satisfied' if row['status'] == 'skipped' else
                                       'verified' if confirmed else
                                       'unverified' if row['input_sent'] is not False else 'not_sent')
                row['effect_status'] = (
                    'not_requested' if step.effect is None else 'verified' if row['effect_verified'] else
                    'not_checked' if row['input_sent'] is False else
                    'not_matched' if row.get('error') == 'verification_failed'
                    and 'diff_ratio' in row else 'unknown'
                )
            # The aggregate answers whether any step sent input. Keep an
            # uncertain later step explicit without losing a prior known send.
            if row['input_sent'] is True or op.data['input_sent'] is False:
                op.data['input_sent'] = row['input_sent']
            for flag in ('pointer_moved', 'clipboard_written'):
                if row.get(flag):
                    op.data[flag] = True
    if first_error:
        raise FrameRefusal(first_error)


def execute_sequence(op: CheckedAction, actions: list[Action], guard: Rectangle | None,
                     mode: GuardMode, stop_on_error: bool, require_effect: bool) -> None:
    if guard:
        guard.crop(op.frame.pixels)
    _validate(op, actions, require_effect, mode)
    rows: list[dict[str, Any]] = []
    op.data['steps'] = rows
    try:
        _execute_steps(op, actions, guard, mode, stop_on_error, require_effect, rows)
    finally:
        if rows and 'error' in rows[-1]:
            op.data.update(stopped_step=rows[-1]['index'], stopped_at=rows[-1]['stopped_at'])
        inputs_only = [row for row in rows if row['type'] not in {'wait', 'check_state'}]
        op.data['effect_verified'] = bool(inputs_only) and all(row['effect_verified'] for row in inputs_only)
        for row in reversed(rows):
            result = row['task_result']
            if result == 'not_checked':
                continue
            if result == 'verified' and (len(rows) < len(actions) or row is not rows[-1]
                                         and rows[-1]['status'] == 'error'):
                op.data.update(task_result='unknown',
                               task_evidence={'step_index': rows[-1]['index'], 'state': 'unknown',
                                              'reason': 'sequence_incomplete'})
            else:
                op.data.update(task_result=result, task_evidence={'step_index': row['index'], **row['task_evidence']})
                if 'task_expectation' in row:
                    op.data['task_expectation'] = row['task_expectation']
            break
