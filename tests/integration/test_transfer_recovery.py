"""A continuation proves the carried sprite again; it never picks up twice."""

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, MOVE, _PROBE, rect, run
from tests.integration.test_poe2_transfer import _CLICKS, _ItemDesktop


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
