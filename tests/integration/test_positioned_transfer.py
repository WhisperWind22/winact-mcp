"""Same-position background evidence through a complete in-memory PoE transfer."""

from hashlib import sha256
import time
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_tools import ITEM, Desktop, rect, run
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.extensions.slot_vision import follow_match, tiled_slot_match
from winact_mcp.state import frames


def _box(rectangle):
    x, y, w, h = (rectangle[key] for key in ('left', 'top', 'width', 'height'))
    return np.s_[y:y+h, x:x+w]


def _center(rectangle):
    return rectangle['left'] + rectangle['width']//2 - 40, rectangle['top'] + rectangle['height']//2


class _TexturedDesktop(Desktop):
    def __init__(self, columns, variant):
        super().__init__()
        self.variant = variant
        self.response = 'normal'
        self.window['rect'] = rect(-40, 0, 500, 250)
        self.extra_backends = {'foreground_events': SimpleNamespace(generation=lambda: self.generation)}
        self.generation = 1
        self.visible = True
        yy, xx = np.indices((250, 500))
        self.pixels = np.repeat(((3*xx + 7*yy) % 19).astype(np.uint8)[:, :, None], 3, axis=2)
        self.w, self.h = 32*columns, 32
        self.source, self.destination, self.probe = [rect(x, 100, self.w, self.h) for x in (32, 162, 335)]
        self.reference, self.guard = rect(49, 189, 32, 32), rect(7, 13, 24, 7)
        # The three empty backgrounds cannot match the reference or each other.
        self.pixels[_box(self.source)] += 20
        self.pixels[_box(self.destination)] += 35
        self.pixels[_box(self.probe)] += 50
        self.empty = self.pixels.copy()
        iy, ix = np.indices((self.h, self.w))
        self.mask = (2 < iy) & (iy < self.h-3) & (3 < ix) & (ix < self.w-4)
        self.art = np.stack((90+(ix//3 % 2)*130, 50+(iy//3 % 2)*170, 70+((ix+iy)//5 % 2)*120), axis=2).astype('uint8')
        self.held = False
        self.hidden = variant == 'recover'
        self.copies = []
        self.drifted = False

    def regions_unoccluded(self, hwnd, regions):
        return self.visible

    def put(self, box):
        self.pixels[_box(box)][self.mask] = self.art[self.mask]

    def drift_margin(self, box):
        self.pixels[box['top']-4, box['left']+6] ^= 40
        self.drifted = True

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        if (self.variant == 'source_changed_before_copy' and not self.drifted and not self.copies
                and self.cursor == _center(self.source)):
            self.pixels[self.source['top']+5, self.source['left']+6] ^= 20
            self.drifted = True
        if self.drifted or not self.copies:
            return
        if self.cursor == _center(self.source):
            if self.variant == 'pickup_hover_margin':
                self.drift_margin(self.source)
            if self.variant == 'similar_source_after_copy':
                before = self.pixels[_box(self.source)].copy()
                self.pixels[self.source['top']+5, self.source['left']+6] ^= 20
                assert follow_match(self.pixels[_box(self.source)], before)
                self.drifted = True
        if self.cursor == _center(self.destination) and self.variant == 'placement_hover_margin':
            self.drift_margin(self.destination)

    def click(self, x, y, **kwargs):
        self.events.append(('click', self.cursor))
        if self.cursor == _center(self.source):
            assert not self.held
            self.held = True
            self.pixels[_box(self.source)] = self.empty[_box(self.source)]
            if self.variant == 'source_residue':
                self.pixels[self.source['top']+2, self.source['left']+2] ^= 20
        else:
            assert self.cursor == _center(self.destination) and self.held
            self.held = False
            self.put(self.destination)
            if self.variant == 'different_silhouette':
                self.pixels[self.destination['top']+5, self.destination['left']+6] ^= 20
            if self.variant == 'unclear_probe_after_place':
                self.pixels[self.probe['top']-4, self.probe['left']+20] ^= 20

    def capture(self, **kwargs):
        if not self.held or self.hidden:
            return super().capture(**kwargs)
        x, y = self.cursor
        footprint = rect(x+40-self.w//2, y-self.h//2, self.w, self.h)
        view = self.pixels[_box(footprint)]
        snapshot = view.copy()
        self.put(footprint)
        if self.variant == 'similar_held_at_destination' and self.cursor == _center(self.destination):
            original = view.copy()
            view[5, 6] ^= 20
            assert follow_match(view, original)
            self.drifted = True
        try:
            return super().capture(**kwargs)
        finally:
            view[:] = snapshot

    def hotkey(self, *keys):
        self.copies.append(self.cursor)
        if self.cursor == _center(self.source) and self.variant == 'destination_changed_during_copy':
            self.put(self.destination)
        if self.cursor == _center(self.destination) and self.variant == 'different_description':
            self.copy = ITEM.replace('68', '69')
        super().hotkey(*keys)

    @property
    def clicks(self):
        return [event[1] for event in self.events if event[0] == 'click']


@pytest.mark.parametrize(('columns', 'variant', 'error', 'click_count'), [
    (1, 'success', None, 2),
    (2, 'success', None, 2),
    (2, 'recover', 'pickup_unverified', 1),
    (2, 'source_residue', 'pickup_unverified', 1),
    (1, 'different_silhouette', 'verification_failed', 2),
    (2, 'unclear_probe_after_place', 'verification_failed', 2),
    (1, 'different_description', 'destination_description_mismatch', 2),
    (2, 'occupied_destination', 'destination_occupied', 0),
    (2, 'clipped_source', 'transfer_footprint_not_proved', 0),
    (1, 'occupied_clearance', 'cursor_probe_occupied', 0),
    (1, 'panel_changed', 'transfer_background_panel_changed', 0),
    (1, 'occlusion', 'occluded', 0),
    (1, 'old_lease', 'transfer_background_lease_mismatch', 0),
    (1, 'missing_background', 'stale_frame', 0),
    (1, 'expired_background', 'stale_frame', 0),
    (2, 'destination_changed_during_copy', 'guard_changed', 0),
    (2, 'pickup_hover_margin', 'transfer_footprint_not_proved', 0),
    (2, 'pickup_press_margin', 'guard_changed', 0),
    (2, 'similar_source_after_copy', 'source_changed', 0),
    (2, 'source_changed_before_copy', 'inventory_inspection_changed', 0),
    (2, 'placement_hover_margin', 'transfer_footprint_not_proved', 1),
    (2, 'placement_press_margin', 'guard_changed', 1),
    (2, 'similar_held_at_destination', 'held_item_changed', 1),
    (1, 'no_human_background', 'transfer_operator_confirmation_required', 0),
    (1, 'no_human_cursor', 'transfer_operator_confirmation_required', 0),
    (1, 'no_fingerprint', 'invalid_transfer_background_arguments', 0),
    (1, 'wrong_fingerprint', 'source_description_mismatch', 0),
    (1, 'off_center', 'cursor_probe_center_required', 0),
])
def test_positioned_transfer_never_substitutes_other_slot_pixels(monkeypatch, columns, variant, error, click_count):
    desktop = _TexturedDesktop(columns, variant)
    assert not tiled_slot_match(desktop.empty[_box(desktop.probe)], desktop.empty[_box(desktop.reference)])
    args = dict(source=desktop.source, destination=desktop.destination, cursor_probe=desktop.probe,
                empty_reference=desktop.reference, guard=desktop.guard, timeout_ms=0)
    digest = sha256(ITEM.encode()).hexdigest()
    click_source, click_dest = map(_center, (desktop.source, desktop.destination))
    if variant in {'pickup_press_margin', 'placement_press_margin'}:
        validate = FrameTarget.validate
        point, box = ((click_source, desktop.source) if variant == 'pickup_press_margin'
                      else (click_dest, desktop.destination))

        def admit_then_change_margin(target, frame, regions, points, cursor, references, **kwargs):
            validate(target, frame, regions, points, cursor, references, **kwargs)
            # Change the edge after the engine's click preflight but before press.
            if not desktop.drifted and desktop.copies and len(regions) >= 4 and points == (point,) and cursor == point:
                desktop.drift_margin(box)

        monkeypatch.setattr(FrameTarget, 'validate', admit_then_change_margin)

    async def scenario(observe, call):
        baseline_args = {'ttl_seconds': 1} if variant == 'expired_background' else {}
        baseline = (await observe(**baseline_args))['frame_id']
        desktop.put(desktop.source)
        if variant == 'old_lease':
            desktop.token = desktop.lease.acquire(owner='second', ttl_ms=30000, force=True)['lease']['token']
        if variant == 'occupied_destination':
            desktop.put(desktop.destination)
        if variant == 'clipped_source':
            desktop.pixels[110:120, desktop.source['left']+desktop.w:desktop.source['left']+desktop.w+4] = 190
        if variant == 'occupied_clearance':
            desktop.pixels[96, 360] ^= 20
        if variant == 'panel_changed':
            desktop.pixels[15, 10] ^= 20
        if variant == 'occlusion':
            desktop.visible = False
        desktop.cursor = _center(desktop.probe)
        if variant == 'off_center':
            desktop.cursor = (desktop.cursor[0]+1, desktop.cursor[1])
        action = (await observe())['frame_id']
        opts = dict(frame_id=action, mode='poe2', equipment_endpoint='source', **args,
                    empty_positions=dict(frame_id='0'*32 if variant == 'missing_background' else baseline,
                                         operator_confirmed_empty=variant != 'no_human_background',
                                         operator_confirmed_cursor_empty=variant != 'no_human_cursor'))
        if variant != 'no_fingerprint':
            opts['expected_fingerprint'] = '1'*64 if variant == 'wrong_fingerprint' else digest
        if variant == 'expired_background':
            expired = time.monotonic() + 2
            monkeypatch.setattr(frames, 'time', SimpleNamespace(monotonic=lambda: expired))
        result, _ = await call('move_verified', **opts)
        assert result.get('error') == error, result
        assert desktop.clicks == [click_source, click_dest][:click_count]
        if variant.endswith('_margin') or variant.startswith('similar_') or variant == 'source_changed_before_copy':
            assert desktop.drifted
        data = result['data']
        if variant == 'recover':
            continuation = data['continuation_id']
            assert data['input_sent'] and desktop.held and desktop.lease.recovery_pending()
            unknown, _ = await call('cursor_state', frame_id=continuation, control_lease_token=desktop.token)
            assert unknown['data']['holding_item'] is None
            assert 'do not retry the pickup or calibrate an empty cursor' in unknown['data']['next_step']
            desktop.hidden = False
            desktop.put(desktop.destination)
            blocked, _ = await call('cursor_state', frame_id=continuation, control_lease_token=desktop.token)
            assert blocked['data']['uncertainty_reason'] == 'destination_not_proved_empty'
            assert blocked['data']['holding_item'] is None and not blocked['data']['transfer_authorized']
            assert desktop.clicks == [click_source] and desktop.lease.recovery_pending()
            desktop.pixels[_box(desktop.destination)] = desktop.empty[_box(desktop.destination)]
            known, _ = await call('cursor_state', frame_id=continuation, control_lease_token=desktop.token)
            assert known['data']['holding_item'] is True
            result, _ = await call('move_verified', frame_id=continuation, mode='recover', **args)
            data = result['data']
            assert result['status'] == 'ok' and desktop.clicks == [click_source, click_dest], result
            replay, _ = await call('move_verified', frame_id=continuation, mode='recover', **args)
            assert replay['error'] == 'stale_frame' and desktop.clicks == [click_source, click_dest]
        if variant == 'placement_press_margin':
            assert desktop.held and desktop.lease.recovery_pending() and data['input_sent']
            continuation = data['continuation_id']
            x, y = desktop.destination['left']+6, desktop.destination['top']-4
            desktop.pixels[y, x] = desktop.empty[y, x]
            recovered, _ = await call('move_verified', frame_id=continuation, mode='recover', **args)
            assert recovered['status'] == 'ok' and desktop.clicks == [click_source, click_dest]
            assert not desktop.lease.recovery_pending()
            return
        if variant in {'success', 'recover'}:
            assert data['empty_evidence'] == 'operator_confirmed_same_position'
            assert data['observed'] == {'source': 'empty', 'destination': 'item', 'cursor': 'empty'}
            assert data['effect_verified'] and data['cursor_verified'] and data['destination_confirmed']
            assert not desktop.held and not desktop.lease.recovery_pending()
            assert desktop.copies == [click_source, click_dest]
            if variant == 'success':
                renewed_frame = (await observe())['frame_id']
                replay, _ = await call('move_verified', **{**opts, 'frame_id': renewed_frame})
                assert replay['error'] == 'stale_frame' and desktop.clicks == [click_source, click_dest]
        elif click_count:
            assert data['input_sent'] and not data['effect_verified'] and desktop.lease.recovery_pending()
            assert ('continuation_id' in data) == (click_count == 1)
        else:
            assert not data['input_sent'] and not data['effect_verified'] and not desktop.lease.recovery_pending()
            assert not desktop.copies or variant in {
                'wrong_fingerprint', 'destination_changed_during_copy', 'pickup_hover_margin',
                'pickup_press_margin', 'similar_source_after_copy',
            }

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize(("fields", "error"), [
    (("equipment_endpoint",), "equipment_endpoint_requires_poe2"),
    (("empty_positions",), "invalid_transfer_background_arguments"),
    (("equipment_endpoint", "empty_positions"), "equipment_endpoint_requires_poe2"),
    (("expired",), "stale_frame"),
])
def test_positioned_recovery_rejects_initial_options_without_spending_continuation(monkeypatch, fields, error):
    desktop = _TexturedDesktop(2, 'recover')
    args = dict(source=desktop.source, destination=desktop.destination, cursor_probe=desktop.probe,
                empty_reference=desktop.reference, guard=desktop.guard, timeout_ms=0)

    async def scenario(observe, call):
        baseline = (await observe())["frame_id"]
        desktop.put(desktop.source)
        desktop.cursor = _center(desktop.probe)
        action = (await observe())["frame_id"]
        initial = dict(
            equipment_endpoint="source",
            empty_positions=dict(frame_id=baseline, operator_confirmed_empty=True,
                                 operator_confirmed_cursor_empty=True),
        )
        pickup, _ = await call("move_verified", frame_id=action, mode="poe2",
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(), **args, **initial)
        assert pickup["error"] == "pickup_unverified"
        pending = pickup["data"]["continuation_id"]
        desktop.hidden = False
        cursor = desktop.cursor
        before = list(desktop.copies)
        source, destination = map(_center, (desktop.source, desktop.destination))
        recover = dict(frame_id=pending, mode="recover", **args)

        other, _ = await call("move_verified", **recover, control_lease_token="0" * 32, **initial)
        assert other["error"] == "control_lease_required" and other["data"]["input_sent"] is False
        missing, _ = await call("move_verified", **{**recover, "frame_id": "0" * 32})
        assert missing["error"] == "stale_frame" and missing["data"]["input_sent"] is False

        if fields == ("expired",):
            now = time.monotonic() + frames.FRAME_TTL + 1
            monkeypatch.setattr(frames, "time", SimpleNamespace(monotonic=lambda: now))
            extra = {}
        else:
            extra = {name: initial[name] for name in fields}
        refused, _ = await call("move_verified", **recover, **extra)
        assert refused["error"] == error and refused["data"]["input_sent"] is False
        assert desktop.cursor == cursor and desktop.copies == before and desktop.clicks == [source]
        assert desktop.held and desktop.lease.recovery_pending()

        if fields != ("expired",):
            confirmed, _ = await call("move_verified", **recover)
            assert confirmed["status"] == "ok" and confirmed["data"]["resumed"]
            assert confirmed["data"]["observed"] == {"source": "empty", "destination": "item", "cursor": "empty"}
            assert confirmed["data"]["empty_evidence"] == "operator_confirmed_same_position"
            assert desktop.copies == [source, destination] and desktop.clicks == [source, destination]
            assert not desktop.held and not desktop.lease.recovery_pending()

        replayed, _ = await call("move_verified", **recover)
        assert replayed["error"] == "stale_frame" and replayed["data"]["input_sent"] is False
        assert desktop.clicks == ([source] if fields == ("expired",) else [source, destination])

    run(desktop, scenario, 'poe2')


@pytest.mark.parametrize("variant", ["different_sizes", "equipment_source", "equipment_destination"])
def test_unproved_equipment_geometry_stops_before_reading_description_or_sending_input(variant):
    desktop = _TexturedDesktop(2, 'normal')
    desktop.put(desktop.source)
    desktop.cursor = _center(desktop.probe)
    if variant == "different_sizes":
        desktop.source["height"] += 8
    cursor = desktop.cursor

    async def scenario(observe, call):
        frame = (await observe())["frame_id"]
        equipment = "destination" if variant == "equipment_destination" else "source"
        result, _ = await call("move_verified", frame_id=frame, mode="poe2", equipment_endpoint=equipment,
                               source=desktop.source, destination=desktop.destination, cursor_probe=desktop.probe,
                               empty_reference=desktop.reference, guard=desktop.guard)
        data = result["data"]
        if variant == "different_sizes":
            assert result["error"] == "invalid_footprints"
            assert data["footprint_evidence"] == "size_mismatch"
            assert data["footprint_sizes"] == {"source": [64, 40], "destination": [64, 32], "cursor_probe": [64, 32]}
        else:
            assert result["error"] == "equipment_background_required"
            assert data["footprint_evidence"] == "equipment_background_unproved"
            assert data["equipment_endpoint"] == equipment
        assert data["input_sent"] is False and not desktop.events and not desktop.copies
        assert desktop.cursor == cursor and not desktop.lease.recovery_pending()

    run(desktop, scenario, "poe2")
