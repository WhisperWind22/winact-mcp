"""Visual slot transfers with optional PoE2 description verification."""

from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import combinations
import time
from typing import Any, Literal

import numpy as np

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.state.frames import FRAME_TTL, Continuation, FrameRefusal, FrameStore, Rectangle


@dataclass(frozen=True, eq=False)
class SlotEvidence:
    item: Any
    empty: Any

    def classify(self, crop: Any) -> str:
        if np.array_equal(crop, self.empty):
            return "empty"
        if np.array_equal(crop, self.item):
            return "item"
        return "unknown"

    def expected(self, *, pickup: bool, probe: bool) -> Any:
        crops = (self.empty, self.empty if pickup else self.item)
        if probe:
            return np.hstack((*crops, self.item if pickup else self.empty))
        return np.hstack(crops)


def _description(op: CheckedAction, slot: Rectangle, guard: Rectangle) -> str:
    from winact_mcp.core.scan import read_confirmed

    # Copy and park have their own receipts. They must never mark the transfer as
    # sent or verified, nor overwrite its delivery receipt on a later refusal.
    reader = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
    try:
        text = read_confirmed(reader, slot.center, guard)
    finally:
        if reader.data.get("input_sent", False) is not False:
            op.data["pointer_moved"] = True
    op.frame = reader.frame
    return text


def _held_scale(pixels: Any, slot: Rectangle, item: Any) -> int:
    """A quad tab renders a carried icon at twice its stored size."""
    if same_pixels(slot.crop(pixels), item):
        return 1
    from PIL import Image

    x, y = slot.center
    w, h = slot.width, slot.height
    if x < w or y < h or x + w > pixels.shape[1] or y + h > pixels.shape[0]:
        return 0
    enlarged = pixels[y-h:y+h, x-w:x+w]
    reduced = np.asarray(Image.fromarray(enlarged).resize((w, h), Image.Resampling.BILINEAR))
    # Do not infer a held item from occupancy, the green hover tint or a
    # featureless patch. Also require the same sprite to follow the pointer.
    if np.ptp(item) < 40 or np.ptp(reduced) < 40 or np.abs(item.astype(np.int16) - reduced).mean() > 24:
        return 0
    return 2 if np.corrcoef(item.ravel(), reduced.ravel())[0, 1] >= 0.90 else 0


def _poe_clicks(op: CheckedAction, source: Rectangle, dest: Rectangle, empty: Rectangle,
                probe: Rectangle, guard: Rectangle, slots: SlotEvidence) -> None:
    """Pick once. Only a positively identified moving sprite authorizes placement."""
    from winact_mcp.core.scan_guard import ScanGuard, _visible_match

    frame = op.frame
    controls = ScanGuard(op, guard).controls
    regions = (source, dest, empty, probe, *controls)
    op.execute(source.center, regions)
    op.data.update(pick_receipt=op.data["action_receipt"], last_confirmed_step="pickup_sent")
    op.frame = replace(frame, cursor=frame.screen(source.center))

    def approach(slot: Rectangle, checks: tuple[Rectangle, ...], carried: Any = None) -> Any:
        action = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
        action.execute(slot.center, checks, hover=True)
        cursor = frame.screen(slot.center)
        x, y = slot.center
        cover = Rectangle(left=max(0, x - slot.width), top=max(0, y - slot.height),
                          width=2 * slot.width, height=2 * slot.height)
        deadline = time.monotonic() + op.timeout / 1000
        reason = "pickup_unverified" if carried is None else "held_item_changed"
        # A guild tab can acknowledge a pickup several frames after the
        # pointer reaches the probe. Poll observations, never the click.
        for attempt in range(1 + op.timeout // 50):
            if attempt:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                inputs.sleep(op.context, min(remaining, 0.05))
            op.target.check(frame, cursor)
            current = op.target.capture(frame.region)
            op.target.check(frame, cursor)
            if op.target.cursor() != cursor:
                raise FrameRefusal("cursor_moved")
            inputs.lease(op.context).check_expiry()
            frame.check_age()
            if not same_pixels(guard.crop(current), guard.crop(frame.pixels)):
                raise FrameRefusal("guard_changed")
            # A stale capture can still show the sprite or tooltip at the
            # previous position, over a tab or slot. Do not authorize any
            # further input until the sprite has actually arrived.
            if carried is None:
                scale = _held_scale(current, probe, slots.item)
                if not scale:
                    continue
            elif not same_pixels(dest.crop(current), carried):
                # Compare the core: transparent margins on a quad tab now
                # show different neighbours.
                continue
            if not same_pixels(empty.crop(current), slots.empty):
                reason = "empty_reference_changed"
                continue
            if not all(_visible_match(box, cover, frame.pixels, current) for box in controls):
                reason = "guard_changed"
                continue
            if carried is None:
                if not same_pixels(dest.crop(current), slots.empty):
                    reason = "destination_occupied"
                    continue
                if not same_pixels(source.crop(current), slots.empty):
                    continue
                op.data.update(last_confirmed_step="picked", cursor_state="item", held_scale=scale)
            else:
                if not same_pixels(source.crop(current), slots.empty):
                    raise FrameRefusal("source_refilled")
                if not same_pixels(probe.crop(current), slots.empty):
                    continue
            op.frame = replace(frame, cursor=cursor, pixels=current)
            return current
        raise FrameRefusal(reason)

    # A departing tooltip can obscure the probe and reference on the
    # pre-move frame. Only park here; both must be proved after parking.
    picked = approach(probe, (guard,))
    if not all(same_pixels(box.crop(picked), box.crop(frame.pixels)) for box in controls):
        raise FrameRefusal("guard_changed")
    approach(dest, regions, probe.crop(picked))
    place = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
    try:
        place.execute(dest.center, regions)
    finally:
        if "action_receipt" in place.data:
            op.data["place_receipt"] = place.data["action_receipt"]
        if place.data.get("input_sent", False) is not False:
            op.data["cursor_state"] = "unknown"
    op.data["last_confirmed_step"] = "placement_sent"


def transfer(op: CheckedAction, store: FrameStore, mode: Literal["drag", "pick", "place", "poe2"],
             source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
             guard: Rectangle, cursor_probe: Rectangle | None = None,
             expected_fingerprint: str | None = None) -> None:
    frame = op.frame
    if mode == "poe2":
        from winact_mcp.extensions.poe2 import matches_process

        if not matches_process(frame.window.process):
            raise FrameRefusal("unsupported_process")
        if cursor_probe is None:
            raise FrameRefusal("cursor_probe_required")
        if not all(op.context.check_policy(tool, {}) for tool in ("inspect_item", "screenshot")):
            raise FrameRefusal("policy_denied")
    elif expected_fingerprint is not None:
        raise FrameRefusal("fingerprint_requires_poe2")
    pickup = mode == "pick"
    footprints = (source, destination) if cursor_probe is None else (source, destination, cursor_probe)
    cells = (*footprints, empty_reference)
    regions = (*cells, guard)
    if (len({(r.width, r.height) for r in cells}) != 1
            or any(a.overlaps(b) for a, b in combinations(regions, 2))):
        raise FrameRefusal("invalid_footprints")
    item, target, empty = (r.crop(frame.pixels) for r in (source, destination, empty_reference))
    if same_pixels(item, empty):
        raise FrameRefusal("source_empty")
    if not same_pixels(target, empty):
        raise FrameRefusal("destination_occupied")
    if cursor_probe is not None and not same_pixels(cursor_probe.crop(frame.pixels), empty):
        raise FrameRefusal("cursor_probe_occupied")
    slots = SlotEvidence(item, empty)
    if frame.pending:
        if frame.pending.owner != op.token or frame.pending.regions != regions:
            raise FrameRefusal("invalid_continuation")
        op.data.update(operation_id=frame.pending.operation_id, last_confirmed_step="picked")
    op.data.update(mode=mode, source=source.model_dump(), destination=destination.model_dump(),
                   cursor_verified=False, expected="both_empty" if pickup else "item_at_destination")
    points = tuple(frame.screen(r.center) for r in footprints)
    op.target.check(frame, *points)
    fixed = guard.crop(frame.pixels)
    exact = {"kind": "unchanged", "epsilon": 0, "change_threshold": 0}
    description = None
    sampled_pixels = None
    if mode == "poe2":
        op.data.update(source_confirmed=False, destination_confirmed=False)
        op.target.validate(frame, regions, points, frame.cursor, {})
        description = _description(op, source, guard)
        fingerprint = sha256(description.encode()).hexdigest()
        if expected_fingerprint is not None and fingerprint != expected_fingerprint:
            raise FrameRefusal("source_description_mismatch")
        op.data.update(source_confirmed=True, fingerprint=fingerprint, last_confirmed_step="source_confirmed")

    def sample() -> Any:
        nonlocal sampled_pixels
        # All evidence must belong to the same capture, including the independent
        # empty reference. Never adopt a changed background as the new baseline.
        pixels = op.target.capture(frame.region)
        op.target.check(frame, *points)
        frame.check_age()
        inputs.lease(op.context).check_expiry()
        if not same_pixels(guard.crop(pixels), fixed):
            raise FrameRefusal("guard_changed")
        if not same_pixels(empty_reference.crop(pixels), empty):
            raise FrameRefusal("empty_reference_changed")
        if description is not None:
            sampled_pixels = pixels
        return np.hstack(tuple(r.crop(pixels) for r in footprints))

    references = {source: empty_reference} if frame.pending else None
    if cursor_probe is not None:
        op.data.update(cursor_probe=cursor_probe.model_dump(), expected_cursor="item" if pickup else "empty")
        if frame.pending:
            # Recheck the held sprite on the probe, then prove it followed the
            # pointer to the still-empty destination before authorizing a click.
            approach = CheckedAction(op.context, op.target, frame, op.token, op.timeout, {})
            try:
                approach.execute(destination.center, regions, hover=True,
                                 references={source: empty_reference, cursor_probe: source},
                                 baseline=slots.expected(pickup=False, probe=True),
                                 observe=sample, condition=exact)
            finally:
                if approach.data.get("input_sent", False) is not False:
                    op.data["pointer_moved"] = True
                if "action_receipt" in approach.data:
                    op.data["approach_receipt"] = approach.data["action_receipt"]
            op.frame = replace(frame, cursor=frame.screen(destination.center))
            references = {source: empty_reference, destination: source}

    start = destination.center if mode == "place" else source.center
    endpoint = destination.center if mode == "drag" else None
    expected = slots.expected(pickup=pickup, probe=cursor_probe is not None)

    def verify_slots() -> None:
        final = op
        try:
            if cursor_probe is None:
                op.execute(start, regions, endpoint=endpoint, references=references,
                           baseline=expected, observe=sample, condition=exact)
            else:
                final = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
                checks = (guard,) if description is not None else (guard, empty_reference, cursor_probe)
                final.execute(cursor_probe.center, checks, hover=True,
                              baseline=expected, observe=sample, condition=exact)
        finally:
            op.last = final.last
            if final is not op and "action_receipt" in final.data:
                op.data["cursor_receipt"] = final.data["action_receipt"]
            if "observation" in final.data:
                op.data["observation"] = final.data["observation"]
            if op.last is not None:
                crops = np.hsplit(op.last, len(footprints))
                op.data["observed"] = {
                    "source": slots.classify(crops[0]), "destination": slots.classify(crops[1]),
                    "cursor": slots.classify(crops[2]) if cursor_probe else "unknown",
                }

    if description is not None:
        assert cursor_probe is not None
        _poe_clicks(op, source, destination, empty_reference, cursor_probe, guard, slots)
    elif cursor_probe is not None:
        # The sprite can obscure either slot. Deliver once and move off the
        # slots before deciding the effect, even if later verification fails.
        op.execute(start, regions, endpoint=endpoint, references=references)
        op.frame = replace(frame, cursor=frame.screen(endpoint or start))
    verify_slots()
    if description is not None:
        # Only the capture that proved the source cleared, the same sprite at
        # destination and an empty cursor can authorize a copy at the new slot.
        assert cursor_probe is not None and sampled_pixels is not None
        op.data["last_confirmed_step"] = "slots_verified"
        op.frame = replace(frame, pixels=sampled_pixels, cursor=frame.screen(cursor_probe.center))
        if _description(op, destination, guard) != description:
            raise FrameRefusal("destination_description_mismatch")
        op.data.update(destination_confirmed=True, last_confirmed_step="destination_confirmed")
        # The copy moved the cursor. Prove both slots and the empty cursor in
        # one fresh capture against the original references, without dragging.
        verify_slots()

    position = cursor_probe.center if cursor_probe else endpoint or start
    op.data.update(effect_verified=True, cursor_position=list(position))
    if cursor_probe is not None:
        op.data.update(cursor_verified=True, cursor_state=op.data["observed"]["cursor"])
    if pickup:
        pending = Continuation(op.token, op.data["operation_id"], regions)
        continuation = replace(frame, cursor=frame.screen(position), pending=pending,
                               expires=time.monotonic() + FRAME_TTL)
        op.data.update(last_confirmed_step="picked", continuation_id=store.issue(continuation))
    else:
        op.data["last_confirmed_step"] = "placed"
