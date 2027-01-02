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
from winact_mcp.core.operation_cancel import check_cancelled
from winact_mcp.core.scan_guard import ScanGuard, _delivery_match
from winact_mcp.core.scan_vision import guard_diagnostics, guard_pixels_match, visible_pixels_match
from winact_mcp.extensions.equipment_motion import RecoveryIdentity
from winact_mcp.extensions.equipment_templates import empty_backpack_cell
from winact_mcp.extensions.slot_vision import (
    follow_match, held_evidence, inventory_cell_art_score, placement_tint, slot_match, tiled_slot_match,
)
from winact_mcp.extensions.transfer_background import EmptyPositions, check_visibility, load_background
from winact_mcp.extensions.transfer_delivery import deliver_pickup, input_witness, record_placement, require_witness
from winact_mcp.extensions.transfer_identity import character_name_matches
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.frames import FRAME_TTL, Continuation, Frame, FrameRefusal, FrameStore, PositionedBackground, Rectangle


@dataclass(slots=True)
class InventoryRecovery:
    original: Frame
    regions: tuple[Rectangle, ...]
    fingerprint: str
    identity: RecoveryIdentity
    witness: tuple[int, int, int, int] | None
    placement_may_have_run: bool = False


# Native C+I crop at 2560×1440. These static pieces of panel chrome are
# shared by the observed clean and held phases; none contains the name.
_CHARACTER_ANCHORS = (
    (Rectangle(left=290, top=9, width=30, height=23), "58a3fc2fb194570a67710978d7e4e5587862ee4c4b2c51bc8e5b5bd056357626"),  # pragma: allowlist secret -- UI pixel digest
    (Rectangle(left=342, top=57, width=28, height=29), "3d82d094c5f701af0f12fa1930a62cb7831e0b031d4fbd469dbc560e37c3aff8"),  # pragma: allowlist secret -- UI pixel digest
    (Rectangle(left=504, top=56, width=21, height=31), "39fef114965f160b1b212b7e8f81edb9fcbabca6ae70efd90928d115cf9c7e59"),  # pragma: allowlist secret -- UI pixel digest
    (Rectangle(left=2120, top=7, width=24, height=22), "d2c699703758fc747737169627e79562cdda99c75c4d9c98346f02b16770d523"),  # pragma: allowlist secret -- UI pixel digest
)


def _character_anchors(frame: Frame, label: Rectangle) -> tuple[Rectangle, ...]:
    if ((frame.region.left-frame.window.bounds.left, frame.region.top-frame.window.bounds.top,
         frame.region.width, frame.region.height) != (0,75,2554,1130)
            or not (374 <= label.left and 54 <= label.top
                    and label.left+label.width <= 511 and label.top+label.height <= 88
                    and label.width >= 45 and label.height >= 16)
            or any(sha256(box.crop(frame.pixels).tobytes()).hexdigest() != digest
                   for box, digest in _CHARACTER_ANCHORS)):
        raise FrameRefusal("inventory_character_panel_unverified")
    return tuple(box for box, _ in _CHARACTER_ANCHORS)


def _check_recovery_identity(op: CheckedAction, original: Frame, identity: RecoveryIdentity,
                             regions: tuple[Rectangle, ...]) -> None:
    active = op.frame
    manager = inputs.lease(op.context)
    if (active.window != original.window or active.region != original.region or active.foreground_generation is None
            or active.foreground_generation != original.foreground_generation):
        raise FrameRefusal("equipment_recovery_geometry_changed")
    if not manager.active_generation(op.token) or manager.target() != (active.window.hwnd, active.window.pid):
        raise FrameRefusal("control_lease_required")
    label = identity.region
    if label.width * label.height > 65536 or any(label.overlaps(box) for box in regions):
        raise FrameRefusal("invalid_equipment_recovery_identity_region")
    if not op.context.check_policy("read_regions", {}):
        raise FrameRefusal("policy_denied")
    anchors = _character_anchors(original, label)
    check_visibility(op, active, (*regions, label, *anchors))
    current = op.target.refresh(active, active.region, active.cursor)
    check_visibility(op, active, (*regions, label, *anchors))
    _character_anchors(current, label)
    if not same_pixels(label.crop(original.pixels), label.crop(current.pixels)):
        raise FrameRefusal("equipment_recovery_character_changed")

    def recheck() -> None:
        check_cancelled()
        manager.check_expiry()
        active.check_age()
        op.target.check(active, active.cursor)

    if not character_name_matches(op, current, label, identity.character, expires=active.expires, recheck=recheck):
        raise FrameRefusal("equipment_recovery_character_unverified")


@dataclass(frozen=True, eq=False)
class SlotEvidence:
    item: Any
    empty: Any
    reference: Any
    positioned: PositionedBackground | None = None

    def _footprint_empty(self, crop: Any, *, source: bool) -> bool:
        if self.positioned is not None:
            backing = self.positioned.source if source else self.positioned.destination
            return same_pixels(crop, backing)
        return tiled_slot_match(crop, self.reference)

    def source_empty(self, crop: Any) -> bool:
        return self._footprint_empty(crop, source=True)

    def destination_empty(self, crop: Any) -> bool:
        return self._footprint_empty(crop, source=False)

    def probe_empty(self, pixels: Any, probe: Rectangle) -> bool:
        if self.positioned is not None:
            return same_pixels(self.positioned.clearance.crop(pixels), self.positioned.probe_pixels)
        return tiled_slot_match(probe.crop(pixels), self.reference)

    def reference_stable(self, crop: Any) -> bool:
        return (same_pixels if self.positioned is not None else slot_match)(crop, self.reference)

    def destination_item(self, crop: Any) -> bool:
        assert self.positioned is not None
        # Only the registered backing may differ. No shift, crop, threshold or
        # ignoring unmatched pixels: an altered silhouette fails closed.
        src_mask = np.any(self.item != self.positioned.source, axis=2)
        dst_mask = np.any(crop != self.positioned.destination, axis=2)
        return bool(np.array_equal(src_mask, dst_mask) and np.array_equal(self.item[src_mask], crop[dst_mask]))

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
                "recoverable", "guard_evidence", "tooltip_evidence", "source_tooltip_bounds", "suggested_relocation"):
        if key in reader.data:
            op.data[key] = reader.data[key]


def _description(op: CheckedAction, slot: Rectangle, guard: Rectangle, *, exact_footprint: bool = False,
                 inventory_source: bool = False) -> str:
    from winact_mcp.core.scan import read_confirmed

    # Copy and park have their own receipts. They must never mark the transfer as
    # sent or verified, nor overwrite its delivery receipt on a later refusal.
    reader = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
    try:
        text = read_confirmed(reader, slot.center, guard, footprint=slot if exact_footprint else None,
                              inventory_source=inventory_source)
    except FrameRefusal as exc:
        if str(exc) == "guard_changed":
            _relay_guard(op, reader)
        raise
    finally:
        if reader.data.get("input_sent", False) is not False:
            op.data["pointer_moved"] = True
    op.frame = reader.frame
    if "source_tooltip_bounds" in reader.data:
        op.data["source_tooltip_bounds"] = reader.data["source_tooltip_bounds"]
    return text


def _unchanged(expected: Any, current: Any, regions: tuple[Rectangle, ...]) -> None:
    if any(not same_pixels(r.crop(expected), r.crop(current)) for r in regions):
        raise FrameRefusal("trial_slots_changed")


def _poe_clicks(op: CheckedAction, source: Rectangle, dest: Rectangle, empty: Rectangle,
                probe: Rectangle, guard: Rectangle, slots: SlotEvidence, unchanged: tuple[Rectangle, ...],
                recovery: InventoryRecovery | None, *, require_visibility: bool = False) -> None:
    """Pick at most once. Recovery can only run the placement half."""
    frame = op.frame
    hover = CheckedAction(op.context, op.target, frame, op.token, op.timeout, {})
    tracker = ScanGuard(hover, guard)
    controls = tracker.controls
    positioned = slots.positioned is not None
    probe_check = slots.positioned.clearance if slots.positioned is not None else probe
    edges = slots.positioned.edges if slots.positioned is not None else ()
    identity = ((recovery.identity.region, *_character_anchors(recovery.original, recovery.identity.region))
                if recovery else ())
    regions = (source, dest, empty, probe_check, *edges, *controls, *unchanged, *identity)
    cell_art = (not positioned and empty_backpack_cell(dest.crop(frame.pixels))
                and empty_backpack_cell(probe.crop(frame.pixels)) and empty_backpack_cell(slots.reference))
    exact_press = positioned or bool(unchanged) or recovery is not None or cell_art

    def visible() -> None:
        if positioned or recovery is not None or cell_art or require_visibility:
            check_visibility(op, frame, regions)

    def check_edges(pixels: Any) -> None:
        if not all(same_pixels(r.crop(frame.pixels), r.crop(pixels)) for r in edges):
            raise FrameRefusal("transfer_footprint_not_proved")

    def before_press(action: CheckedAction, checks: tuple[Rectangle, ...] = regions, *,
                     native_source: bool = False) -> None:
        # The ordinary engine validation runs before this callback. Recheck
        # exact pixels after the visibility query, immediately before delivery.
        trusted = action.frame
        if native_source:
            check_visibility(op, trusted, checks)
        else:
            visible()
        op.target.validate(trusted, checks, (trusted.cursor,), trusted.cursor, {},
                           pixel_match=_delivery_match(op, checks, controls, exact=True))

    def final_witness() -> None:
        assert recovery is not None
        require_witness(op, recovery.witness, quiet=True)
        # Synchronizing the witness may block; check foreground and actual
        # cursor again immediately before returning to the final press path.
        op.target.check(op.frame, op.frame.cursor)
        if op.target.cursor() != op.frame.cursor:
            raise FrameRefusal("cursor_moved")
        inputs.lease(op.context).check_expiry()

    if frame.pending is None:
        op.data["transfer_stage"] = "pickup"
        native_source = tracker.bind_inventory_source(source.center, footprint=source,
                                                      exclude=(dest, empty, probe_check, *edges, *unchanged, *identity))
        pickup_checks = tuple(dict.fromkeys((*regions, *tracker.controls)))
        tracker.begin(source.center)
        visible()
        hover.execute(source.center, pickup_checks, hover=True,
                      pixel_match=_delivery_match(op, pickup_checks, tracker.controls, exact=positioned))
        op.data["pointer_moved"] = True
        inputs.sleep(op.context, min(.08, op.timeout / 1000))
        try:
            current = tracker.sample(source.center)
            # A slow frame can still show the unhovered slot. Give the game
            # one more render interval before binding the pre-click pixels.
            if op.timeout > 80 and same_pixels(source.crop(current), slots.item):
                inputs.sleep(op.context, min(.12, (op.timeout - 80) / 1000))
                current = tracker.sample(source.center)
        except FrameRefusal as exc:
            if str(exc) == "guard_changed":
                _relay_guard(op, hover)
            raise
        crop = source.crop(current)
        if not (same_pixels if positioned else follow_match)(crop, slots.item):
            raise FrameRefusal("source_changed")
        check_edges(current)
        _unchanged(frame.pixels, current, unchanged)
        if exact_press or native_source:
            card = tracker.card
            if card is not None and any(card[0].overlaps(box) for box in (dest, empty, probe_check)):
                tracker.suggest_source_relocation(current, (card[0],))
                raise FrameRefusal("pickup_footprint_obscured")
            if not slots.destination_empty(dest.crop(current)):
                op.data["destination_state"] = "unknown"
                raise FrameRefusal("destination_occupied")
            if not slots.probe_empty(current, probe):
                raise FrameRefusal("cursor_probe_occupied")
            # A native source may cover the inventory heading. ScanGuard
            # already checked all visible witnesses against the clean frame.
            fixed_controls = identity if native_source else (*controls, *identity)
            if (not same_pixels(empty.crop(current), slots.reference)
                    or not all(same_pixels(box.crop(frame.pixels), box.crop(current)) for box in fixed_controls)):
                raise FrameRefusal("guard_changed")
        # Validate the actual hovered pixels again inside the input engine.
        # No click can move the cursor back onto a stale target.
        op.frame = replace(frame, cursor=frame.screen(source.center), pixels=current)
        if recovery is not None:
            recovery.witness = require_witness(op, recovery.witness)
        pickup_completed = False
        witness_error = None
        try:
            deliver_pickup(op, lambda: op.execute(
                source.center, pickup_checks,
                pixel_match=_delivery_match(op, pickup_checks, tracker.controls, exact=positioned),
                before_press=(lambda: before_press(op, pickup_checks, native_source=native_source))
                if exact_press or native_source else None,
                before_delivery=final_witness if recovery else None,
            ))
            pickup_completed = True
        finally:
            if "action_receipt" in op.data:
                op.data["pick_receipt"] = op.data["action_receipt"]
            if op.data["input_sent"] is True:
                op.data["last_confirmed_step"] = "pickup_sent"
            if recovery is not None and inputs.lease(op.context).recovery_matches(op.token, op.data["operation_id"]):
                inputs.lease(op.context).transfer_recovery(op.token, op.data["operation_id"], save=recovery)
                op.data["recovery_operation_id"] = op.data["operation_id"]
                stamp = recovery.witness
                recovery.witness = None  # A partially observed pickup is not identity evidence.
                witness_error = _observe_delivery_witness(
                    op, recovery, stamp, actions=(2,) if pickup_completed else (0, 1, 2),
                )
                if not pickup_completed:
                    recovery.witness = None
        if witness_error is not None:
            raise witness_error
        op.frame = replace(frame, cursor=frame.screen(source.center))
    else:
        op.frame = replace(frame, cursor=op.target.cursor())
        op.data.update(last_confirmed_step="pickup_sent", resumed=True)

    def approach(slot: Rectangle, checks: tuple[Rectangle, ...], carried: Any = None) -> Any:
        action = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
        visible()
        stamp = require_witness(op, recovery.witness, quiet=True) if recovery else None
        if recovery is None or op.frame.cursor != frame.screen(slot.center):
            action.execute(slot.center, checks, hover=True, witnessed_hover=recovery is not None,
                           pixel_match=_delivery_match(op, checks, controls, exact=positioned))
            if recovery is not None:
                recovery.witness = require_witness(op, stamp, moved=True)
        op.data["pointer_moved"] = True
        cursor = frame.screen(slot.center)
        x, y = slot.center
        cover = Rectangle(left=max(0, x - slot.width), top=max(0, y - slot.height),
                          width=2 * slot.width, height=2 * slot.height)
        polls = op.timeout // 50
        deadline = time.monotonic() + op.timeout / 1000 if polls else 0.0
        reason = "pickup_unverified" if carried is None else "held_item_changed"
        last_valid_attempt: int | None = None
        # A guild tab can acknowledge a pickup several frames after the
        # pointer reaches the probe. Poll observations, never the click.
        # Below the polling interval, placement still gets its mandatory pair
        # of independent captures, back-to-back with no polling sleep.
        minimum_reads = 1 if carried is None else 2
        for attempt in range(max(minimum_reads, 1 + polls)):
            if attempt and polls:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                inputs.sleep(op.context, min(remaining, 0.05))
            op.target.check(frame, cursor)
            visible()
            current = op.target.capture(frame.region)
            visible()
            op.target.check(frame, cursor)
            if op.target.cursor() != cursor:
                raise FrameRefusal("cursor_moved")
            inputs.lease(op.context).check_expiry()
            frame.check_age()
            if not guard_pixels_match(guard.crop(current), guard.crop(frame.pixels)):
                op.data.update(guard_diagnostics(controls, frame.pixels, current))
                raise FrameRefusal("guard_changed")
            _unchanged(frame.pixels, current, (*unchanged, *identity))
            # A stale capture can still show the sprite or tooltip at the
            # previous position, over a tab or slot. Do not authorize any
            # further input until the sprite has actually arrived.
            cleared = slots.source_empty(source.crop(current))
            op.data["source_cleared"] = cleared
            if carried is None:
                if (positioned or cell_art) and slots.probe_empty(current, probe):
                    continue
                scale, confidence, tint = held_evidence(current, probe, slots.item)
                if not scale and cell_art and cleared and slots.destination_empty(dest.crop(current)):
                    artwork = probe.crop(current)
                    confidence = inventory_cell_art_score(artwork, slots.item)
                    if confidence >= .90:
                        scale, tint = 1, placement_tint(artwork)
                op.data.update(cursor_confidence=confidence, placement_valid=tint)
                if not scale:
                    continue
            else:
                observed = dest.crop(current)
                matches = follow_match(observed, carried) or (
                    cell_art and inventory_cell_art_score(observed, carried) >= .90
                    and inventory_cell_art_score(observed, slots.item) >= .90
                    and not slots.destination_empty(observed)
                )
                if (positioned and not slots.destination_item(observed)) or not matches:
                    continue
            if not slots.reference_stable(empty.crop(current)):
                reason = "empty_reference_changed"
                continue
            if not all((same_pixels(box.crop(frame.pixels), box.crop(current)) if positioned
                        else visible_pixels_match(box, cover, frame.pixels, current)) for box in controls):
                reason = "guard_changed"
                continue
            check_edges(current)
            if carried is None:
                if not cleared:
                    continue
                op.data.update(last_confirmed_step="picked", cursor_state="item", held_scale=scale)
                if not slots.destination_empty(dest.crop(current)):
                    op.data["destination_state"] = "unknown"
                    reason = "destination_occupied"
                    continue
            else:
                # A double-size sprite can cover part of the adjacent source.
                # The entire slot was empty at the probe; recheck the exposed
                # part now and the full source after placement.
                if not cleared and not (not positioned and op.data["held_scale"] == 2 and cover.overlaps(source)
                                        and visible_pixels_match(source, cover, picked, current)):
                    raise FrameRefusal("source_refilled")
                if not slots.probe_empty(current, probe):
                    continue
                valid = placement_tint(dest.crop(current))
                op.data["placement_valid"] = valid
                if valid is False:
                    reason = "placement_invalid"
                    continue
                if last_valid_attempt != attempt - 1:
                    # Any failed check between observations restarts settling.
                    last_valid_attempt = attempt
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
    if not all((same_pixels if positioned else guard_pixels_match)(box.crop(picked), box.crop(frame.pixels)) for box in controls):
        op.data.update(guard_diagnostics(controls, frame.pixels, picked))
        raise FrameRefusal("guard_changed")
    op.data.update(transfer_stage="placement", placement_input_sent=False)
    approach(dest, regions, probe.crop(picked))
    place = CheckedAction(op.context, op.target, op.frame, op.token, op.timeout, {})
    witness_error = None
    try:
        place.execute(dest.center, regions, pixel_match=_delivery_match(op, regions, controls, exact=positioned),
                      before_press=(lambda: before_press(place)) if exact_press else None,
                      before_delivery=final_witness if recovery else None)
    finally:
        delivery = record_placement(op, place, recovery)
        if delivery is not False:
            op.data["cursor_state"] = "unknown"
            if delivery is True:
                op.data["last_confirmed_step"] = "placement_sent"
            if recovery is not None:
                stamp = recovery.witness
                recovery.witness = None
                witness_error = _observe_delivery_witness(op, recovery, stamp, actions=(0, 1, 2))
    if witness_error is not None:
        raise witness_error


def _observe_delivery_witness(op: CheckedAction, recovery: InventoryRecovery,
                              stamp: tuple[int, int, int, int] | None, *,
                              actions: tuple[int, ...]) -> FrameRefusal | None:
    # Keep the delivery exception (if any) and publish the corroboration
    # failure separately. A lost witness must never rewrite a click receipt.
    try:
        recovery.witness = require_witness(op, stamp, actions=actions)
    except FrameRefusal as exc:
        op.data["delivery_witness_error"] = str(exc)
        return exc
    return None


def transfer_option_error(mode: str, equipment_endpoint: str | None, empty_positions: EmptyPositions | None,
                          expected_fingerprint: str | None) -> str | None:
    if equipment_endpoint is not None and mode != "poe2":
        return "equipment_endpoint_requires_poe2"
    if empty_positions is not None and (mode != "poe2" or expected_fingerprint is None):
        return "invalid_transfer_background_arguments"
    return None


def transfer(op: CheckedAction, store: FrameStore, mode: Literal["drag", "pick", "place", "poe2", "recover"],
             source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
             guard: Rectangle, cursor_probe: Rectangle | None = None,
             expected_fingerprint: str | None = None, empty_positions: EmptyPositions | None = None,
             *, unchanged: tuple[Rectangle, ...] = (),
             equipment_endpoint: Literal["source", "destination"] | None = None,
             recovery_identity: RecoveryIdentity | None = None, require_visibility: bool = False) -> None:
    pending = op.frame.pending
    with inputs.pickup_operation(pending.operation_id if pending else op.data["operation_id"]):
        _transfer(op, store, mode, source, destination, empty_reference, guard, cursor_probe,
                  expected_fingerprint, empty_positions, unchanged, equipment_endpoint, recovery_identity=recovery_identity,
                  require_visibility=require_visibility)


def _transfer(op: CheckedAction, store: FrameStore, mode: Literal["drag", "pick", "place", "poe2", "recover"],
              source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
              guard: Rectangle, cursor_probe: Rectangle | None, expected_fingerprint: str | None,
              empty_positions: EmptyPositions | None, unchanged: tuple[Rectangle, ...],
              equipment_endpoint: Literal["source", "destination"] | None, *,
              recovery_identity: RecoveryIdentity | None = None, fresh_recovery: bool = False,
              already_placed: bool = False, require_visibility: bool = False) -> None:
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
    if reason := transfer_option_error(mode, equipment_endpoint, empty_positions, expected_fingerprint):
        raise FrameRefusal(reason)
    pickup = mode == "pick"
    if pickup and cursor_probe is None and manager.target() is not None:
        op.data["reason"] = "target_lease_requires_cursor_probe"
        raise FrameRefusal("cursor_probe_required")
    footprints = (source, destination) if cursor_probe is None else (source, destination, cursor_probe)
    cells = (*footprints, empty_reference)
    regions = (*cells, guard)
    if len({(r.width, r.height) for r in (footprints if poe else cells)}) != 1:
        if poe:
            op.data.update(
                footprint_evidence="size_mismatch",
                footprint_sizes={name: [box.width, box.height] for name, box in zip(
                    ("source", "destination", "cursor_probe"), footprints, strict=True)},
                next_step="The complete footprints must have equal sizes. Do not crop a slot or its item to force a fit.",
            )
        raise FrameRefusal("invalid_footprints")
    if (empty_reference.width > source.width or empty_reference.height > source.height
            or any(a.overlaps(b) for a, b in combinations(regions, 2))):
        raise FrameRefusal("invalid_footprints")
    if equipment_endpoint is not None and empty_positions is None:
        op.data.update(
            equipment_endpoint=equipment_endpoint,
            footprint_evidence="equipment_background_unproved",
            next_step=("Record the same equipment slot empty with the destination, probe and required clearance "
                       "visible and empty in an earlier observation. Do not substitute an inventory cell or another slot."),
        )
        raise FrameRefusal("equipment_background_required")
    item, target, empty = (r.crop(frame.pixels) for r in (source, destination, empty_reference))
    positioned = frame.pending.positioned if frame.pending else None
    controls: tuple[Rectangle, ...] = (guard,)
    if empty_positions is not None or positioned is not None:
        controls = ScanGuard(op, guard).controls
    if empty_positions is not None:
        assert cursor_probe is not None
        positioned = load_background(op, store, empty_positions, source, destination, cursor_probe, empty_reference, controls)
    slots = SlotEvidence(item, target, empty, positioned)
    if slots.source_empty(item):
        raise FrameRefusal("source_empty")
    if not slots.destination_empty(target):
        guidance = ("Inspect the full destination and cursor without input. If an item may be held, stop for "
                    "manual recovery; do not retry the pickup or reuse this frame.")
        if frame.pending is None:
            guidance += (" The exact registered backing differed." if positioned else
                         " Only with an empty cursor, observe again with a separate verified empty cell on "
                         "the same grid, clear of hover, tooltip and tint.")
        op.data.update(destination_state="unknown", next_step=guidance,
                       destination_evidence=("positioned_background_mismatch" if positioned else
                                             "empty_reference_mismatch"))
        raise FrameRefusal("destination_occupied")
    op.data["destination_state"] = "empty"
    if cursor_probe is not None and not slots.probe_empty(frame.pixels, cursor_probe):
        raise FrameRefusal("cursor_probe_occupied")
    recovery = None
    initial_witness = None
    if frame.pending:
        if (frame.pending.owner != op.token or frame.pending.regions != regions
                or (frame.pending.fingerprint is not None) != (mode == "recover")):
            raise FrameRefusal("invalid_continuation")
        op.data.update(operation_id=frame.pending.operation_id, last_confirmed_step="picked")
        record = manager.transfer_recovery(op.token, frame.pending.operation_id)
        if isinstance(record, InventoryRecovery):
            recovery = record
            if not fresh_recovery:
                op.frame = op.target.refresh(frame, frame.region, op.target.cursor())
                _check_recovery_identity(op, record.original, record.identity, regions)
                op.frame = frame
    elif recovery_identity is not None:
        if (not all(70 <= side <= 71 for side in (source.width, source.height))
                or not all(empty_backpack_cell(box.crop(frame.pixels)) for box in (destination, empty_reference))
                or cursor_probe is None or not empty_backpack_cell(cursor_probe.crop(frame.pixels))):
            raise FrameRefusal("inventory_recovery_requires_native_cells")
        _check_recovery_identity(op, frame, recovery_identity, regions)
        initial_witness = input_witness(op)
        mover = inputs.validated_backend(op.context, "mouse_move_relative", None)
        if isinstance(mover, ToolResultEnvelope):
            raise FrameRefusal(mover.error or "input_unavailable")
        if not callable(getattr(mover[1], "move_to_witnessed", None)):
            raise FrameRefusal("inventory_input_continuity_unavailable")
    op.data.update(mode=mode, source=source.model_dump(), destination=destination.model_dump(),
                   cursor_verified=False, expected="both_empty" if pickup else "item_at_destination")
    points = tuple(frame.screen(r.center) for r in footprints)
    op.target.check(frame, *points)
    fixed = guard.crop(frame.pixels)
    exact = {"kind": "unchanged", "epsilon": 0, "change_threshold": 0}
    fingerprint = None
    sampled_pixels = None
    position_states: tuple[str, str, str] | None = None
    if positioned is not None:
        op.data["empty_evidence"] = "operator_confirmed_same_position"
    if poe:
        op.data.update(source_confirmed=False, destination_confirmed=False)
        if mode == "recover":
            if frame.pending is None or frame.pending.fingerprint is None:
                raise FrameRefusal("invalid_continuation")
            fingerprint = frame.pending.fingerprint
        else:
            op.data["transfer_stage"] = "source_preflight"
            preflight = ((source, destination, empty_reference, positioned.clearance, *positioned.edges, *controls)
                         if positioned else regions) + unchanged
            op.target.validate(frame, preflight, points, frame.cursor, {},
                               pixel_match=_delivery_match(op, preflight, controls, exact=positioned is not None))
            op.data["transfer_stage"] = "source_description"
            fingerprint = sha256(_description(
                op, source, guard, exact_footprint=positioned is not None or recovery_identity is not None,
                inventory_source=True,
            ).encode()).hexdigest()
            # Revalidate the disjoint empty footprints after parking, before
            # the source hover can obscure them with another tooltip.
            op.data["transfer_stage"] = "source_recheck"
            # The tooltip's bottom rim can linger after its centre has
            # disappeared. Keep the original reference for the exact check.
            if op.timeout:
                inputs.sleep(op.context, min(.08, op.timeout / 1000))
            recheck = preflight if positioned is not None else (*cells, *unchanged)
            op.target.validate(op.frame, recheck, points, op.frame.cursor, {},
                               pixel_match=_delivery_match(op, recheck, controls, exact=True))
        if expected_fingerprint is not None and fingerprint != expected_fingerprint:
            raise FrameRefusal("source_description_mismatch")
        op.data.update(source_confirmed=True, fingerprint=fingerprint, last_confirmed_step="source_confirmed")
        if recovery_identity is not None:
            witness = require_witness(op, initial_witness, actions=(4, 8))
            recovery = InventoryRecovery(frame, regions, fingerprint, recovery_identity, witness)

    def sample() -> Any:
        nonlocal sampled_pixels, position_states
        # All evidence must belong to the same capture, including the independent
        # empty reference. Never adopt a changed background as the new baseline.
        visibility_regions: tuple[Rectangle, ...] = ()
        if positioned is not None:
            visibility_regions = (source, destination, positioned.clearance, empty_reference, *positioned.edges, *controls)
        elif require_visibility:
            visibility_regions = (*regions, *unchanged)
        if visibility_regions:
            check_visibility(op, frame, visibility_regions)
        pixels = op.target.capture(frame.region)
        op.target.check(frame, *points)
        if visibility_regions:
            check_visibility(op, frame, visibility_regions)
        frame.check_age()
        inputs.lease(op.context).check_expiry()
        if not (guard_pixels_match if poe else same_pixels)(guard.crop(pixels), fixed):
            op.data.update(guard_diagnostics((guard,), frame.pixels, pixels))
            raise FrameRefusal("guard_changed")
        if not slots.reference_stable(empty_reference.crop(pixels)):
            raise FrameRefusal("empty_reference_changed")
        if recovery is not None:
            landmarks = (recovery.identity.region, *_character_anchors(recovery.original, recovery.identity.region))
            _unchanged(frame.pixels, pixels, landmarks)
            check_visibility(op, frame, (*regions, *landmarks))
        if poe:
            _unchanged(frame.pixels, pixels, unchanged)
            sampled_pixels = pixels
        if positioned is not None:
            assert cursor_probe is not None
            if not all(same_pixels(r.crop(frame.pixels), r.crop(pixels)) for r in controls):
                raise FrameRefusal("guard_changed")
            if not all(same_pixels(r.crop(frame.pixels), r.crop(pixels)) for r in positioned.edges):
                raise FrameRefusal("transfer_footprint_not_proved")
            position_states = (
                "empty" if slots.source_empty(source.crop(pixels)) else "unknown",
                "item" if slots.destination_item(destination.crop(pixels)) else "unknown",
                "empty" if slots.probe_empty(pixels, cursor_probe) else "unknown",
            )
            # Verifier sees only explicit classifications, never a raw crop
            # that could accidentally equal a canonical empty image.
            return np.array([[[state != "unknown"] * 3 for state in position_states]], dtype=np.uint8)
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
    expected = (np.ones((1, 3, 3), dtype=np.uint8) if positioned is not None
                else slots.expected(pickup=pickup, probe=cursor_probe is not None))

    def verify_slots() -> None:
        nonlocal position_states
        position_states = None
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
                stamp = require_witness(op, recovery.witness) if recovery else None
                final.execute(cursor_probe.center, checks, hover=True, witnessed_hover=recovery is not None,
                              pixel_match=_delivery_match(op, checks, (guard,), exact=not poe),
                              baseline=expected, observe=sample, condition=exact)
                if recovery is not None:
                    recovery.witness = require_witness(op, stamp, moved=True)
        finally:
            op.last = final.last
            if final is not op and "action_receipt" in final.data:
                op.data["cursor_receipt"] = final.data["action_receipt"]
            if "observation" in final.data:
                op.data["observation"] = final.data["observation"]
            if positioned is not None and position_states is not None:
                op.data["observed"] = dict(zip(("source", "destination", "cursor"), position_states, strict=True))
                assert sampled_pixels is not None
                if final.last is not None:
                    op.last = np.hstack([r.crop(sampled_pixels) for r in footprints])
            elif op.last is not None:
                crops = np.hsplit(op.last, len(footprints))
                op.data["observed"] = {
                    "source": slots.classify(crops[0]), "destination": slots.classify(crops[1]),
                    "cursor": slots.classify(crops[2]) if cursor_probe else "unknown",
                }

    confirm_only = recovery is not None and (recovery.placement_may_have_run or already_placed)
    if poe and not confirm_only:
        assert cursor_probe is not None
        try:
            _poe_clicks(op, source, destination, empty_reference, cursor_probe, guard, slots, unchanged, recovery,
                        require_visibility=require_visibility)
        except FrameRefusal:
            # Only a standalone unplaced pickup can be resumed. A trial's
            # reservation and untouched-slot proof cannot travel with this
            # two-slot continuation, so leave its manual recovery barrier set.
            if not fresh_recovery and not unchanged and recovery is None and op.data["last_confirmed_step"] in ("pickup_sent", "picked"):
                pending = Continuation(op.token, op.data["operation_id"], regions, fingerprint, positioned)
                continuation = replace(frame, pending=pending, expires=time.monotonic() + FRAME_TTL)
                op.data.update(recoverable=True, continuation_id=store.issue(continuation))
            raise
    elif not poe and cursor_probe is not None:
        # The sprite can obscure either slot. Deliver once and move off the
        # slots before deciding the effect, even if later verification fails.
        def deliver() -> None:
            op.execute(start, regions, endpoint=endpoint, references=references)

        if pickup:
            deliver_pickup(op, deliver)
        else:
            deliver()
        op.frame = replace(frame, cursor=frame.screen(endpoint or start))
    if pickup and cursor_probe is None:
        deliver_pickup(op, verify_slots)
    else:
        verify_slots()
    if fingerprint is not None:
        # Only the capture that proved the source cleared, the same sprite at
        # destination and an empty cursor can authorize a copy at the new slot.
        assert cursor_probe is not None and sampled_pixels is not None
        op.data["last_confirmed_step"] = "slots_verified"
        op.frame = replace(frame, pixels=sampled_pixels, cursor=frame.screen(cursor_probe.center))
        op.data["transfer_stage"] = "destination_description"
        stamp = require_witness(op, recovery.witness) if recovery else None
        if sha256(_description(
            op, destination, guard, exact_footprint=positioned is not None or recovery is not None,
        ).encode()).hexdigest() != fingerprint:
            raise FrameRefusal("destination_description_mismatch")
        if recovery is not None:
            recovery.witness = require_witness(op, stamp, actions=(4, 8))
        op.data.update(destination_confirmed=True, last_confirmed_step="destination_confirmed")
        # The copy moved the cursor. Prove both slots and the empty cursor in
        # one fresh capture against the original references, without dragging.
        verify_slots()
        if recovery is not None:
            require_witness(op, recovery.witness)
        op.frame = replace(frame, pixels=sampled_pixels, cursor=frame.screen(cursor_probe.center))

    position = cursor_probe.center if cursor_probe else endpoint or start
    op.data.update(effect_verified=True, cursor_position=list(position))
    if confirm_only:
        op.data["already_completed"] = True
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


def inspect_inventory_recovery(op: CheckedAction, operation_id: str) -> dict[str, Any]:
    record = inputs.lease(op.context).transfer_recovery(op.token, operation_id)
    if not isinstance(record, InventoryRecovery) or op.frame.pending is not None:
        raise FrameRefusal("inventory_recovery_unavailable")
    data: dict[str, Any] = dict(holding_item=None, input_sent=False, transfer_authorized=False,
                                recovery_operation_id=operation_id,
                                placement_may_have_run=record.placement_may_have_run)
    try:
        _check_recovery_identity(op, record.original, record.identity, record.regions)
        stamp = require_witness(op, record.witness, quiet=True)
        fresh, old = op.frame, record.original
        source, destination, probe, reference, guard = record.regions
        pixels = op.target.refresh(fresh, fresh.region, fresh.cursor).pixels
        require_witness(op, stamp, quiet=True)
        slots = SlotEvidence(source.crop(old.pixels), destination.crop(old.pixels), reference.crop(old.pixels))
        controls = (guard, reference, record.identity.region, *_character_anchors(old, record.identity.region),
                    *old.guards[:old.required_guard_count])
        if not all(same_pixels(box.crop(old.pixels), box.crop(pixels)) for box in controls):
            raise FrameRefusal("guard_changed")
        data.update(source_empty=slots.source_empty(source.crop(pixels)),
                    destination_empty=slots.destination_empty(destination.crop(pixels)),
                    probe_art_candidate=(
                        fresh.cursor == fresh.screen(probe.center)
                        and (same_pixels(probe.crop(pixels), slots.item)
                             or inventory_cell_art_score(probe.crop(pixels), slots.item) >= .90)
                    ))
    except FrameRefusal as exc:
        data["uncertainty_reason"] = str(exc)
    else:
        data["uncertainty_reason"] = "inventory_single_pose_inconclusive"
    return data


def recover_inventory(op: CheckedAction, store: FrameStore, operation_id: str,
                      regions: tuple[Rectangle, Rectangle, Rectangle, Rectangle, Rectangle]) -> None:
    manager = inputs.lease(op.context)
    record = manager.transfer_recovery(op.token, operation_id)
    if not isinstance(record, InventoryRecovery) or regions != record.regions or op.frame.pending is not None:
        raise FrameRefusal("inventory_recovery_unavailable")
    _check_recovery_identity(op, record.original, record.identity, regions)
    require_witness(op, record.witness, quiet=True)
    fresh = op.frame
    source, destination, probe, reference, guard = regions
    old = record.original
    controls = tuple(dict.fromkeys((guard, reference, *old.guards[:old.required_guard_count],
                                   *fresh.guards[:fresh.required_guard_count])))
    if not all(same_pixels(box.crop(old.pixels), box.crop(fresh.pixels)) for box in controls):
        raise FrameRefusal("guard_changed")
    slots = SlotEvidence(source.crop(old.pixels), destination.crop(old.pixels), reference.crop(old.pixels))
    already_placed = (slots.source_empty(source.crop(fresh.pixels))
                      and slots.classify(destination.crop(fresh.pixels)) == "item")
    # Fresh frame supplies window identity, expiry and pointer. The proof's
    # original art/backing remain immutable. The internal marker is never
    # issued as a capability and only skips pickup in the normal engine.
    pending = Continuation(op.token, operation_id, regions, record.fingerprint)
    op.frame = replace(fresh, pixels=old.pixels, pending=pending,
                       guards=controls, required_guard_count=len(controls))
    op.data.update(operation_id=operation_id, recovery_operation_id=operation_id, resumed=True)
    with inputs.pickup_operation(operation_id):
        _transfer(op, store, "recover", source, destination, reference, guard, probe,
                  record.fingerprint, None, (), None, fresh_recovery=True, already_placed=already_placed)
