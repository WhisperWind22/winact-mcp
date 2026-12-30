"""A continuation proves the carried sprite again; it never picks up twice."""

import asyncio
from hashlib import sha256
import time
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, ITEM, MOVE, _PROBE, rect, run
from tests.integration.test_poe2_transfer import _CLICKS, _ItemDesktop
from winact_mcp.core import frame_target
from winact_mcp.core.action_engine import ActionDeliveryError
from winact_mcp.extensions import inventory
from winact_mcp.state import frames


@pytest.mark.parametrize('interrupt', ['delayed', 'new_occupant', 'cursor_drift', 'lost_sprite', 'wrong_mode'])
def test_partial_pickup_only_allows_a_verified_placement(interrupt):
    desktop = _ItemDesktop('missing_sprite')
    args = dict(MOVE, cursor_probe=_PROBE, timeout_ms=0)

    async def scenario(observe, call):
        original = (await observe())['frame_id']
        failed, _ = await call('move_verified', frame_id=original, mode='poe2', **args)
        assert failed['error'] == 'pickup_unverified' and failed['data']['source_cleared']
        pending = failed['data']['continuation_id']
        assert desktop.mouse_events == _CLICKS[:1]
        desktop.held = 144
        before = desktop.events.copy()
        check, _ = await call('cursor_state', frame_id=pending, control_lease_token=desktop.token)
        assert check['data']['holding_item'] is True and desktop.events == before
        if interrupt == 'new_occupant':
            desktop.pixels[8:12, 12:16] = 99
        if interrupt == 'lost_sprite':
            desktop.held = 0
        if interrupt == 'cursor_drift':
            move = desktop.move_to

            def drift(x, y, duration):
                move(x, y, duration)
                if (x, y) == (-26, 10):
                    desktop.cursor = (-27, 10)

            desktop.move_to = drift
        result, _ = await call('move_verified', frame_id=pending,
                               mode='place' if interrupt == 'wrong_mode' else 'recover', **args)
        if interrupt == 'delayed':
            assert result['status'] == 'ok', result
            assert result['data']['destination_confirmed'] and result['data']['cursor_verified']
            assert desktop.mouse_events == _CLICKS and desktop.held == 0
        else:
            assert result['error'] and desktop.mouse_events == _CLICKS[:1]
        replay, _ = await call('move_verified', frame_id=pending, mode='recover', **args)
        assert replay['error'] == 'stale_frame' and desktop.mouse_events.count(_CLICKS[0]) == 1

    run(desktop, scenario, 'poe2')


class _Guild(Desktop):
    """Different cell borders, a rendered carried item and alternating destinations."""

    def __init__(self, width, height, pitch):
        super().__init__()
        self.response = 'normal'
        self.window['rect'] = rect(-40, 0, 9*pitch, 5*pitch)
        self.pixels = np.zeros((5*pitch, 9*pitch, 3), dtype=np.uint8)
        self.pixels[pitch::pitch] = 39
        self.pixels[pitch::pitch, 3*pitch:5*pitch] = 75
        self.pixels[:, ::pitch] = 32
        self.w, self.h = width*pitch, height*pitch
        self.left, self.right, self.probe = [rect(x*pitch, pitch, self.w, self.h) for x in (1, 3, 5)]
        self.reference = rect(7*pitch, pitch, pitch, pitch)
        self.holding = False
        self.sprite = np.zeros((self.h, self.w, 3), dtype=np.uint8)
        self.sprite[3:-3, 3:-3] = (82, 70, 43)
        self.sprite[4::7, 6::6] = (204, 189, 95)
        self.sprite[self.h//3:self.h//2, 5:-6] = 198
        self.background = self.pixels.copy()
        self.pixels[pitch:pitch+self.h, pitch:pitch+self.w] = self.sprite

    def click(self, x, y, **kwargs):
        self.events.append(('click', self.cursor))
        x, y = self.cursor
        i, j = x + 40 - self.w//2, y - self.h//2
        slot = np.s_[j:j+self.h, i:i+self.w]
        self.pixels[slot] = self.sprite if self.holding else self.background[slot]
        self.holding = not self.holding

    def capture(self, **kwargs):
        if not self.holding:
            return super().capture(**kwargs)
        x, y = self.cursor
        i, j = x + 40 - self.w//2, y - self.h//2
        slot = np.s_[j:j+self.h, i:i+self.w]
        self.pixels[slot] = self.sprite
        try:
            return super().capture(**kwargs)
        finally:
            self.pixels[slot] = self.background[slot]


@pytest.mark.parametrize('case', ['resume', 'other_character', 'wrong_item', 'occupied', 'bad_probe',
                                 'foreign_input', 'focus_round_trip', 'quiet_witness_lost', 'hooks_unavailable',
                                 'unwitnessed_motion', 'static_probe', 'foreign_before_place',
                                 'delivered_unknown', 'still_held_unknown',
                                 *[f'{phase}_{fault}' for phase in ('pickup_fault', 'placement_fault', 'recover_fault')
                                   for fault in ('complete', 'partial', 'unknown', 'preflight')]])
def test_native_inventory_recovery_after_expiry(case, monkeypatch):
    elapsed = [0.0]
    clock = SimpleNamespace(monotonic=lambda: time.monotonic() + elapsed[0])
    for module in (frames, frame_target, inventory):
        monkeypatch.setattr(module, 'time', clock)

    label, guard = rect(40, 12, 70, 18), rect(170, 12, 45, 12)
    unknown = case in ('delivered_unknown', 'still_held_unknown')
    phase, _, fault = case.partition('_fault_')
    continuity = 'inventory_input_continuity_unavailable'
    # A separate real-frame replay covers the native detector; this fixture
    # controls each input event and failure independently of panel bitmaps.
    monkeypatch.setattr(inventory, '_character_anchors', lambda *_: ())

    class RecoverableCell(_Guild):
        hidden = not unknown and phase != 'placement'
        actions = moves = foreign = tick = 0
        generation = 1
        hooks = True
        static = False

        def witness(self):
            if fault == 'preflight':
                target = (65, 105) if phase == 'pickup' else (205, 105)
                if self.cursor == target and (phase != 'pickup' or self.actions >= 4):
                    return None
            return (self.foreign, self.actions, self.moves, self.tick) if self.hooks else None

        def move_to_witnessed(self, x, y):
            self.move_to(x, y, 0)
            self.tick += 1
            if case != 'unwitnessed_motion' or not self.hidden:
                self.moves += 1
            if case == 'foreign_before_place' and not self.hidden and (x, y) == (205, 105):
                self.foreign += 1

        def hotkey(self, *keys):
            self.actions += 4
            self.tick += 1
            super().hotkey(*keys)

        def regions_unoccluded(self, *_):
            return True

        def capture(self, **kwargs):
            if (self.hidden or self.static) and self.holding:
                return Desktop.capture(self, **kwargs)
            return super().capture(**kwargs)

        def click(self, x, y, **kwargs):
            placing = self.holding
            if fault and (phase == 'pickup' and not placing or phase in ('placement', 'recover') and placing):
                assert fault != 'preflight'
                self.hooks = False
                super().click(x, y, **kwargs)
                if fault == 'partial':
                    raise ActionDeliveryError('INPUT_PARTIAL', requested=2, inserted=1, stage='click')
                if fault == 'unknown':
                    raise OSError('unclassified input delivery')
                return
            self.actions += 1 if placing and unknown else 2
            self.tick += 1
            if placing and case == 'still_held_unknown':
                self.events.append(('click', self.cursor))
            else:
                super().click(x, y, **kwargs)
            if placing and unknown:
                raise ActionDeliveryError('INPUT_PARTIAL', requested=2, inserted=1, stage='click')

    d = RecoverableCell(1, 1, 70)
    d.lease.release(token=d.token)
    d.lease._clock = clock.monotonic
    d.pixels[12:30, 40:110] = 79
    d.extra_backends = {
        'foreground_events': SimpleNamespace(generation=lambda: d.generation, input_witness=d.witness),
        'region_ocr': lambda *_args, **_kw: {'available':True, 'backend':'fixture','text':'TestHero','confidence':1.0},
    }
    monkeypatch.setattr(inventory, 'empty_backpack_cell', lambda crop: (
        crop.shape == (70, 70, 3) and not crop[1:-1, 1:-1].any()
    ))

    def assert_fault(result, *, stage, expected_clicks):
        assert result['error'] == {
            'complete': continuity, 'partial': 'input_partial', 'unknown': 'input_backend_error',
            'preflight': continuity,
        }[fault], result
        assert sum(row[0] == 'click' for row in d.events) == expected_clicks
        data = result['data']
        assert 'continuation_id' not in data
        assert not data['effect_verified']
        sent = {'complete': True, 'partial': True, 'unknown': None, 'preflight': False}[fault]
        if stage == 'placement':
            assert data['placement_input_sent'] is sent
        assert data['input_sent'] is (True if phase == 'placement' and fault == 'preflight' else sent)
        if fault != 'preflight':
            assert data['delivery_witness_error'] == continuity
            assert data[f"{'pick' if stage == 'pickup' else 'place'}_receipt"]["status"] == {
                'complete': 'COMPLETED', 'partial': 'INPUT_PARTIAL', 'unknown': 'INPUT_BACKEND_ERROR',
            }[fault]
        assert data['last_confirmed_step'] == (
            f'{stage}_sent' if sent is True else 'picked' if stage == 'placement' else
            'source_confirmed' if fault == 'preflight' else 'preflight'
        ), data

    async def scenario(observe, call):
        queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
        grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
        old = d.token = grant['data']['lease']['token']

        async def observe_after_cutoff():
            # Lease transitions reject captures at or before their clock tick.
            # Windows Python 3.11 can share one tick across two MCP calls.
            granted = time.monotonic()
            while time.monotonic() <= granted:
                await asyncio.sleep(.001)
            return (await observe(guard_regions=[guard]))['frame_id']

        original = await observe_after_cutoff()
        args = dict(source=d.left, destination=d.right, cursor_probe=d.probe,
                    empty_reference=d.reference, guard=guard, timeout_ms=0)
        result, _ = await call('move_verified', frame_id=original, mode='poe2', **args,
                               expected_fingerprint=sha256(ITEM.encode()).hexdigest(),
                               inventory_recovery_identity={'character':'TestHero','region':label})
        if fault and phase != 'recover':
            clicks = (0 if phase == 'pickup' else 1) + (fault != 'preflight')
            assert_fault(result, stage=phase, expected_clicks=clicks)
            if phase == 'pickup' and fault == 'preflight':
                assert not d.lease.recovery_pending()
                return
        assert d.lease.recovery_pending(), result
        operation = result['data']['recovery_operation_id']
        if not fault or phase == 'recover':
            assert result['error'] == ('input_partial' if unknown else 'inventory_input_continuity_lost'
                                       if case == 'unwitnessed_motion' else 'pickup_unverified'), result
        assert 'continuation_id' not in result['data']
        elapsed[0] += 400
        d.hidden = False
        if case == 'other_character':
            d.pixels[12:30, 40:110] = 85
        elif case == 'wrong_item':
            d.sprite = d.sprite[::-1, ::-1].copy()
        elif case == 'occupied':
            d.pixels[70:140, 210:280] = 77
        elif case == 'bad_probe':
            args['cursor_probe'] = d.left
        elif case == 'foreign_input':
            # Same-looking art is still visible after an out-of-band exchange.
            d.foreign += 6
        elif case == 'focus_round_trip':
            d.generation += 2
        elif case == 'quiet_witness_lost':
            d.tick += 1
        elif case == 'hooks_unavailable':
            d.hooks = False
        elif case == 'static_probe':
            d.static = True
            d.pixels[70:140, 350:420] = d.sprite
            assert d.cursor == (345, 105)
        forbidden, _ = await call('control_lease_acquire', recovery_token='not-the-owner')
        assert forbidden['data']['reason'] == 'equipment_recovery_unavailable'
        recovered, _ = await call('control_lease_acquire', recovery_token=old)
        d.token = recovered['data']['lease']['token']
        assert d.token != old and recovered['data']['recovery_operation_id'] == operation
        before = sum(row[0] == 'click' for row in d.events)
        fresh = await observe_after_cutoff()
        auth = dict(frame_id=fresh, mode='recover_pending', recovery_operation_id=operation, **args)
        diagnostic, _ = await call('cursor_state', frame_id=fresh, control_lease_token=d.token,
                                   recovery_operation_id=operation)
        assert diagnostic['status'] == 'ok', diagnostic
        assert diagnostic['data']['holding_item'] is None and not diagnostic['data']['transfer_authorized']
        assert diagnostic['data']['input_sent'] is False
        if case == 'static_probe':
            assert diagnostic['data']['probe_art_candidate'] is True, diagnostic
        refused, _ = await call('cursor_state', frame_id=fresh, control_lease_token=old,
                                recovery_operation_id=operation)
        assert refused['error'] == 'control_lease_required'
        rejected, _ = await call('move_verified', control_lease_token=old, **auth)
        assert rejected['error'] == 'control_lease_required'
        results = [r for r, _ in await asyncio.gather(*(call('move_verified', **auth) for _ in range(2)))]
        actual, = [r for r in results if r.get('error') != 'stale_frame']
        if fault:
            if phase == 'recover':
                assert_fault(actual, stage='placement', expected_clicks=before + (fault != 'preflight'))
            else:
                assert actual['error'] == continuity, actual
                assert actual['data']['input_sent'] is False
                assert sum(row[0] == 'click' for row in d.events) == before
            assert d.lease.recovery_pending()
            if fault != 'preflight':
                # Even a readable hook cannot retroactively corroborate that delivery.
                d.hooks = True
                diagnostic, _ = await call('cursor_state', frame_id=(await observe(guard_regions=[guard]))['frame_id'],
                                           control_lease_token=d.token, recovery_operation_id=operation)
                assert diagnostic['data']['placement_may_have_run'] is (phase != 'pickup')
                assert diagnostic['data']['uncertainty_reason'] == 'inventory_input_continuity_lost'
                retry, _ = await call('move_verified', **{
                    **auth, 'frame_id': (await observe(guard_regions=[guard]))['frame_id'],
                })
                assert retry['error'] == 'inventory_input_continuity_lost'
                assert retry['data']['input_sent'] is False and d.lease.recovery_pending()
                assert sum(row[0] == 'click' for row in d.events) == before + (phase == 'recover')
            return
        assert sum(row[0] == 'click' for row in d.events) == before + (case == 'resume')
        if case in ('foreign_input', 'quiet_witness_lost', 'foreign_before_place'):
            assert actual['error'] == 'inventory_input_continuity_lost', actual
        if case == 'hooks_unavailable':
            assert actual['error'] == 'inventory_input_continuity_unavailable', actual
        if case == 'focus_round_trip':
            assert actual['error'] == 'equipment_recovery_geometry_changed', actual
        if case in ('resume', 'delivered_unknown'):
            assert actual['status'] == 'ok', actual
            assert actual['data']['cursor_state'] == 'empty' and actual['data']['destination_confirmed']
            assert bool(actual['data'].get('already_completed')) == (case == 'delivered_unknown')
            assert not d.lease.recovery_pending()
        else:
            assert actual['status'] == 'error' and d.lease.recovery_pending(), actual
            assert actual['data']['input_sent'] is False

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('width,height,pitch', [(1, 1, 70), (2, 2, 35), (2, 3, 70), (2, 4, 35)])
def test_ten_transfers_return_the_exact_inventory(width, height, pitch):
    desktop = _Guild(width, height, pitch)
    original = desktop.pixels.copy()

    async def scenario(observe, call):
        src, dst = desktop.left, desktop.right
        for _ in range(10):
            key = (await observe())['frame_id']
            result, _ = await call('move_verified', frame_id=key, mode='poe2', source=src, destination=dst,
                                   empty_reference=desktop.reference, cursor_probe=desktop.probe, timeout_ms=0)
            data = result['data']
            assert result['status'] == 'ok', result
            assert data['source_confirmed'] and data['destination_confirmed'] and data['effect_verified']
            assert data['observed'] == {'source': 'empty', 'destination': 'item', 'cursor': 'empty'}
            assert not desktop.holding
            src, dst = dst, src
        assert np.array_equal(desktop.pixels, original)
        assert sum(event[0] == 'click' for event in desktop.events) == 20

    run(desktop, scenario, 'poe2')
