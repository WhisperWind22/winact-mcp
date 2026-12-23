"""Visual slot transfers with optional PoE2 description verification."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from hashlib import sha256
from itertools import combinations
import time
from typing import Any, Literal

import numpy as np

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.scan_guard import ScanGuard, _delivery_match, _matches, _visible_match, guard_diagnostics
from winact_mcp.extensions.slot_vision import follow_match, held_evidence, placement_tint, slot_match, tiled_slot_match
from winact_mcp.state.frames import FRAME_TTL, Continuation, FrameRefusal, FrameStore, Rectangle


@dataclass(frozen=True, eq=False)
class SlotEvidence:
    item: Any
    empty: Any
    reference: Any

    def classify(self, crop: Any) -> str:
        if tiled_slot_match(crop, self.reference):
            return "empty"
        if slot_match(crop, self.item):
            return "item"
        return "unknown"

    def expected(self, *, pickup: bool, probe: bool) -> Any:
        crops = (self.empty, self.empty if pickup else self.item)
        if probe:
            return np.hstack((*crops, self.item if pickup else self.empty))
        return np.hstack(crops)


def _relay_guard(op: CheckedAction, reader: CheckedAction) -> None:
    for key in ("guard_index", "changed_pixels", "total_pixels", "changed_ratio", "suspected_reason",
                "recoverable", "guard_evidence", "tooltip_evidence"):
        if key in reader.data:
            op.data[key] = reader.data[key]


def _description(op: CheckedAction, slot: Rectangle, guard: Rectangle) -> str:
    from winact_mcp.core.scan import read_confirmed

    # Copy and park have their own receipts. They must never mark the transfer as
    # sent or verified, nor overwrite its delivery receipt on a later refusal.
    reader = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
    try:
        text = read_confirmed(reader, slot.center, guard)
    except FrameRefusal as exc:
        if str(exc) == "guard_changed":
            _relay_guard(op, reader)
        raise
    finally:
        if reader.data.get("input_sent", False) is not False:
            op.data["pointer_moved"] = True
    op.frame = reader.frame
    return text


def _poe_clicks(op: CheckedAction, source: Rectangle, dest: Rectangle, empty: Rectangle,
                probe: Rectangle, guard: Rectangle, slots: SlotEvidence) -> None:
    """Pick at most once. Recovery can only run the placement half."""
    frame = op.frame
    hover = CheckedAction(op.context, op.target, frame, op.token, op.timeout, {})
    tracker = ScanGuard(hover, guard)
    controls = tracker.controls
    regions = (source, dest, empty, probe, *controls)
    if frame.pending is None:
        op.data["transfer_stage"] = "pickup"
        tracker.begin(source.center)
        hover.execute(source.center, regions, hover=True, pixel_match=_delivery_match(op, regions, controls))
        op.data["pointer_moved"] = True
        inputs.sleep(op.context, min(.08, op.timeout / 1000))
        try:
            current = tracker.sample(source.center)
        except FrameRefusal as exc:
            if str(exc) == "guard_changed":
                _relay_guard(op, hover)
            raise
        if not follow_match(source.crop(current), slots.item):
            raise FrameRefusal("source_changed")
        # Validate the actual hovered pixels again inside the input engine.
        # No click can move the cursor back onto a stale target.
        op.frame = replace(frame, cursor=frame.screen(source.center), pixels=current)
        _pickup_delivery(op, lambda: op.execute(source.center, regions,
                                                pixel_match=_delivery_match(op, regions, controls)))
        op.data.update(pick_receipt=op.data["action_receipt"], last_confirmed_step="pickup_sent")
        op.frame = replace(frame, cursor=frame.screen(source.center))
    else:
        op.frame = replace(frame, cursor=op.target.cursor())
        op.data.update(last_confirmed_step="pickup_sent", resumed=True)

    def approach(slot: Rectangle, checks: tuple[Rectangle, ...], carried: Any = None) -> Any:
        action = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
        action.execute(slot.center, checks, hover=True, pixel_match=_delivery_match(op, checks, controls))
        op.data["pointer_moved"] = True
        cursor = frame.screen(slot.center)
        x, y = slot.center
        cover = Rectangle(left=max(0, x - slot.width), top=max(0, y - slot.height),
                          width=2 * slot.width, height=2 * slot.height)
        deadline = time.monotonic() + op.timeout / 1000
        reason = "pickup_unverified" if carried is None else "held_item_changed"
        settled = False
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
            if not _matches(guard.crop(current), guard.crop(frame.pixels)):
                op.data.update(guard_diagnostics(controls, frame.pixels, current))
                raise FrameRefusal("guard_changed")
            # A stale capture can still show the sprite or tooltip at the
            # previous position, over a tab or slot. Do not authorize any
            # further input until the sprite has actually arrived.
            cleared = tiled_slot_match(source.crop(current), slots.reference)
            op.data["source_cleared"] = cleared
            if carried is None:
                scale, confidence, tint = held_evidence(current, probe, slots.item)
                op.data.update(cursor_confidence=confidence, placement_valid=tint)
                if not scale:
                    continue
            elif not follow_match(dest.crop(current), carried):
                settled = False
                continue
            if not slot_match(empty.crop(current), slots.reference):
                reason = "empty_reference_changed"
                continue
            if not all(_visible_match(box, cover, frame.pixels, current) for box in controls):
                reason = "guard_changed"
                continue
            if carried is None:
                if not cleared:
                    continue
                op.data.update(last_confirmed_step="picked", cursor_state="item", held_scale=scale)
                if not tiled_slot_match(dest.crop(current), slots.reference):
                    op.data["destination_state"] = "unknown"
                    reason = "destination_occupied"
                    continue
            else:
                # A double-size sprite can cover part of the adjacent source.
                # The entire slot was empty at the probe; recheck the exposed
                # part now and the full source after placement.
                if not cleared and not (op.data["held_scale"] == 2 and cover.overlaps(source)
                                        and _visible_match(source, cover, picked, current)):
                    raise FrameRefusal("source_refilled")
                if not tiled_slot_match(probe.crop(current), slots.reference):
                    continue
                valid = placement_tint(dest.crop(current))
                op.data["placement_valid"] = valid
                if valid is False:
                    reason = "placement_invalid"
                    settled = False
                    continue
                if not settled and op.timeout >= 50:
                    # Reject a late red indicator or moving cursor before pressing.
                    settled = True
                    continue
            op.frame = replace(frame, cursor=cursor, pixels=current)
            return current
        if reason == "guard_changed":
            op.data.update(guard_diagnostics(controls, frame.pixels, current))
        raise FrameRefusal(reason)

    # A departing tooltip can obscure the probe and reference on the
    # pre-move frame. Only park here; both must be proved after parking.
    op.data["transfer_stage"] = "held_probe"
    picked = approach(probe, (guard,))
    if not all(_matches(box.crop(picked), box.crop(frame.pixels)) for box in controls):
        op.data.update(guard_diagnostics(controls, frame.pixels, picked))
        raise FrameRefusal("guard_changed")
    op.data["transfer_stage"] = "placement"
    approach(dest, regions, probe.crop(picked))
    place = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
    try:
        place.execute(dest.center, regions, pixel_match=_delivery_match(op, regions, controls))
    finally:
        if "action_receipt" in place.data:
            op.data["place_receipt"] = place.data["action_receipt"]
        if place.data.get("input_sent", False) is not False:
            op.data.update(cursor_state="unknown", input_sent=place.data["input_sent"],
                           last_confirmed_step="placement_sent")
    op.data["last_confirmed_step"] = "placement_sent"


def _pickup_delivery(op: CheckedAction, deliver: Callable[[], None]) -> None:
    try:
        deliver()
    finally:
        if op.data.get("input_sent", False) is not False:
            window = op.frame.window
            inputs.lease(op.context).note_pickup(op.token, op.data["operation_id"], (window.hwnd, window.pid))


def transfer(op: CheckedAction, store: FrameStore, mode: Literal["drag", "pick", "place", "poe2", "recover"],
             source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
             guard: Rectangle, cursor_probe: Rectangle | None = None,
             expected_fingerprint: str | None = None) -> None:
    pending = op.frame.pending
    with inputs.pickup_operation(pending.operation_id if pending else op.data["operation_id"]):
        _transfer(op, store, mode, source, destination, empty_reference, guard, cursor_probe,
                  expected_fingerprint)


def _transfer(op: CheckedAction, store: FrameStore, mode: Literal["drag", "pick", "place", "poe2", "recover"],
              source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
              guard: Rectangle, cursor_probe: Rectangle | None, expected_fingerprint: str | None) -> None:
    frame = op.frame
    manager = inputs.lease(op.context)
    if manager.recovery_pending() and (
        frame.pending is None or not manager.recovery_matches(op.token, frame.pending.operation_id)
    ):
        raise FrameRefusal("manual_recovery_required")
    poe = mode in ("poe2", "recover")
    if poe:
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
    if pickup and cursor_probe is None and manager.target() is not None:
        op.data["reason"] = "target_lease_requires_cursor_probe"
        raise FrameRefusal("cursor_probe_required")
    footprints = (source, destination) if cursor_probe is None else (source, destination, cursor_probe)
    cells = (*footprints, empty_reference)
    regions = (*cells, guard)
    if (len({(r.width, r.height) for r in (footprints if poe else cells)}) != 1
            or empty_reference.width > source.width or empty_reference.height > source.height
            or any(a.overlaps(b) for a, b in combinations(regions, 2))):
        raise FrameRefusal("invalid_footprints")
    item, target, empty = (r.crop(frame.pixels) for r in (source, destination, empty_reference))
    if tiled_slot_match(item, empty):
        raise FrameRefusal("source_empty")
    if not tiled_slot_match(target, empty):
        op.data["destination_state"] = "unknown"
        raise FrameRefusal("destination_occupied")
    op.data["destination_state"] = "empty"
    if cursor_probe is not None and not tiled_slot_match(cursor_probe.crop(frame.pixels), empty):
        raise FrameRefusal("cursor_probe_occupied")
    slots = SlotEvidence(item, target, empty)
    if frame.pending:
        if (frame.pending.owner != op.token or frame.pending.regions != regions
                or (frame.pending.fingerprint is not None) != (mode == "recover")):
            raise FrameRefusal("invalid_continuation")
        op.data.update(operation_id=frame.pending.operation_id, last_confirmed_step="picked")
    op.data.update(mode=mode, source=source.model_dump(), destination=destination.model_dump(),
                   cursor_verified=False, expected="both_empty" if pickup else "item_at_destination")
    points = tuple(frame.screen(r.center) for r in footprints)
    op.target.check(frame, *points)
    fixed = guard.crop(frame.pixels)
    exact = {"kind": "unchanged", "epsilon": 0, "change_threshold": 0}
    fingerprint = None
    sampled_pixels = None
    if poe:
        op.data.update(source_confirmed=False, destination_confirmed=False)
        if mode == "recover":
            if frame.pending is None or frame.pending.fingerprint is None:
                raise FrameRefusal("invalid_continuation")
            fingerprint = frame.pending.fingerprint
        else:
            op.data["transfer_stage"] = "source_preflight"
            op.target.validate(frame, regions, points, frame.cursor, {},
                               pixel_match=_delivery_match(op, regions, (guard,)))
            op.data["transfer_stage"] = "source_description"
            fingerprint = sha256(_description(op, source, guard).encode()).hexdigest()
            # Revalidate the disjoint empty footprints after parking, before
            # the source hover can obscure them with another tooltip.
            op.data["transfer_stage"] = "source_recheck"
            op.target.validate(op.frame, cells, points, op.frame.cursor, {},
                               pixel_match=_delivery_match(op, cells, (guard,), exact=True))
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
        if not (_matches if poe else same_pixels)(guard.crop(pixels), fixed):
            op.data.update(guard_diagnostics((guard,), frame.pixels, pixels))
            raise FrameRefusal("guard_changed")
        if not slot_match(empty_reference.crop(pixels), empty):
            raise FrameRefusal("empty_reference_changed")
        if poe:
            sampled_pixels = pixels
        # Canonicalize proven equivalents only; unknown pixels must still
        # fail the engine's exact comparison with the expected sequence.
        crops = []
        for r in footprints:
            crop = r.crop(pixels)
            state = slots.classify(crop)
            crops.append(slots.empty if state == "empty" else item if state == "item" else crop)
        return np.hstack(crops)

    references = {source: empty_reference} if frame.pending else None
    if cursor_probe is not None:
        op.data.update(cursor_probe=cursor_probe.model_dump(), expected_cursor="item" if pickup else "empty")
        if frame.pending and not poe:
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
        if poe:
            op.data["transfer_stage"] = "slot_verification"
        final = op
        try:
            if cursor_probe is None:
                op.execute(start, regions, endpoint=endpoint, references=references,
                           baseline=expected, observe=sample, condition=exact)
            else:
                final = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
                checks = (guard,) if poe else (guard, empty_reference, cursor_probe)
                final.execute(cursor_probe.center, checks, hover=True,
                              pixel_match=_delivery_match(op, checks, (guard,), exact=not poe),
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

    if poe:
        assert cursor_probe is not None
        try:
            _poe_clicks(op, source, destination, empty_reference, cursor_probe, guard, slots)
        except FrameRefusal:
            # There is no continuation after a placement attempt, even if
            # delivery is uncertain. Only an unplaced pickup can be resumed.
            if op.data["last_confirmed_step"] in ("pickup_sent", "picked"):
                pending = Continuation(op.token, op.data["operation_id"], regions, fingerprint)
                continuation = replace(frame, pending=pending, expires=time.monotonic() + FRAME_TTL)
                op.data.update(recoverable=True, continuation_id=store.issue(continuation))
            raise
    elif cursor_probe is not None:
        # The sprite can obscure either slot. Deliver once and move off the
        # slots before deciding the effect, even if later verification fails.
        def deliver() -> None:
            op.execute(start, regions, endpoint=endpoint, references=references)

        if pickup:
            _pickup_delivery(op, deliver)
        else:
            deliver()
        op.frame = replace(frame, cursor=frame.screen(endpoint or start))
    if pickup and cursor_probe is None:
        _pickup_delivery(op, verify_slots)
    else:
        verify_slots()
    if fingerprint is not None:
        # Only the capture that proved the source cleared, the same sprite at
        # destination and an empty cursor can authorize a copy at the new slot.
        assert cursor_probe is not None and sampled_pixels is not None
        op.data["last_confirmed_step"] = "slots_verified"
        op.frame = replace(frame, pixels=sampled_pixels, cursor=frame.screen(cursor_probe.center))
        op.data["transfer_stage"] = "destination_description"
        if sha256(_description(op, destination, guard).encode()).hexdigest() != fingerprint:
            raise FrameRefusal("destination_description_mismatch")
        op.data.update(destination_confirmed=True, last_confirmed_step="destination_confirmed")
        # The copy moved the cursor. Prove both slots and the empty cursor in
        # one fresh capture against the original references, without dragging.
        verify_slots()

    position = cursor_probe.center if cursor_probe else endpoint or start
    op.data.update(effect_verified=True, cursor_position=list(position))
    op.data.pop("transfer_stage", None)
    if cursor_probe is not None:
        op.data.update(cursor_verified=True, cursor_state=op.data["observed"]["cursor"])
    if pickup:
        pending = Continuation(op.token, op.data["operation_id"], regions)
        continuation = replace(frame, cursor=frame.screen(position), pending=pending,
                               expires=time.monotonic() + FRAME_TTL)
        op.data.update(last_confirmed_step="picked", continuation_id=store.issue(continuation))
    else:
        if op.data.get("cursor_verified") and op.data.get("cursor_state") == "empty":
            manager.resolve_pickup(op.token, op.data["operation_id"])
        elif (mode == "place" and frame.pending is not None and cursor_probe is None
              and op.data["input_sent"] is True
              and op.data["observed"] == {"source": "empty", "destination": "item", "cursor": "unknown"}):
            # Legacy clients prove placement by the exact slot transition
            # under the same continuation and lease, not by observing the cursor.
            current = manager.validate(token=op.token)
            if current["ok"] and current["lease"].get("target") is None:
                manager.resolve_pickup(op.token, frame.pending.operation_id)
        op.data["last_confirmed_step"] = "placed"
