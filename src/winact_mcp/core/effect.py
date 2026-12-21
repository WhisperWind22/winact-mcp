"""Visual postconditions bound to the original foreground window, not desktop coordinates."""

from __future__ import annotations

import time
from typing import Any, Literal

from winact_mcp.backends.capture import MAX_CAPTURE_HEIGHT, MAX_CAPTURE_PIXELS, MAX_CAPTURE_WIDTH, CaptureRegion
from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, TargetStage
from winact_mcp.core.verification import evaluate_condition
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle

EffectSpace = Literal['frame', 'window']


def scope(op: CheckedAction, box: Rectangle, space: EffectSpace) -> CaptureRegion:
    if not op.context.check_policy('screenshot', {}):
        raise FrameRefusal('policy_denied')
    bounds = op.frame.window.bounds if space == 'window' else op.frame.region
    if box.left + box.width > bounds.width or box.top + box.height > bounds.height:
        raise FrameRefusal('outside_window' if space == 'window' else 'outside_frame')
    left, top = bounds.left + box.left, bounds.top + box.top
    vl, vt, vr, vb = op.context.backends['display_topology'].snapshot().virtual_bounds
    if left < vl or top < vt or left + box.width > vr or top + box.height > vb:
        raise FrameRefusal('outside_window')
    if box.width > MAX_CAPTURE_WIDTH or box.height > MAX_CAPTURE_HEIGHT or box.width * box.height > MAX_CAPTURE_PIXELS:
        raise FrameRefusal('regions_too_large')
    return CaptureRegion(left, top, box.width, box.height)


class EffectWatch:
    def __init__(self, op: CheckedAction, box: Rectangle, space: EffectSpace,
                 rgb: tuple[int, int, int] | None = None) -> None:
        self.op = op
        self.region = scope(op, box, space)
        self.center = (box.width // 2, box.height // 2)
        self.rgb = rgb
        if rgb is not None and any(not 0 <= c <= 255 for c in rgb):
            raise FrameRefusal('invalid_rgb')
        self.baseline: Any = None
        op.data.update(effect=box.model_dump(), effect_space=space, timeout_ms=op.timeout)
        op.record_effect_geometry(self.region)

    def _sample(self, cursor: Point, stage: TargetStage) -> Any:
        op = self.op
        x, y = self.center
        point = (self.region.left + x, self.region.top + y)
        lease = inputs.lease(op.context)
        try:
            op.target.validate(op.frame, (), (point,), cursor, {})
            lease.check_expiry()
            pixels = op.target.capture(self.region)
            op.target.validate(op.frame, (), (point,), cursor, {})
            lease.check_expiry()
            return pixels
        except FrameRefusal as exc:
            op.record_target_change(exc, stage)
            raise

    def _color(self, pixels: Any) -> bool:
        x, y = self.center
        return bool((pixels[y, x] == self.rgb).all())

    def begin(self, cursor: Point) -> None:
        self.baseline = self._sample(cursor, "preflight")
        if self.rgb is not None and self._color(self.baseline):
            raise FrameRefusal('already_matched')

    def verify(self, cursor: Point) -> None:
        op = self.op
        deadline = time.monotonic() + op.timeout / 1000
        remaining = op.timeout
        while True:
            op.last = self._sample(cursor, "post_input")
            if self.rgb is None:
                verdict = evaluate_condition('changed', before=self.baseline, after=op.last)
                op.data['diff_ratio'] = verdict['diff_ratio']
                matched = verdict['matched']
            else:
                matched = self._color(op.last)
            if matched:
                op.data.update(effect_verified=True, last_confirmed_step='verified')
                return
            delay = min(50, remaining, int((deadline - time.monotonic()) * 1000 + 0.999))
            if delay <= 0:
                raise FrameRefusal('verification_failed')
            inputs.sleep(op.context, delay / 1000)
            remaining -= delay
