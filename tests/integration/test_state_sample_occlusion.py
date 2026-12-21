"""Only RGB samples belonging to the bound target may confirm a visual state."""

import pytest

from tests.integration.test_checked_tools import Desktop, rect, run


ORIGIN = (-40, 0)  # The desktop fixture's foreground window is left of the primary monitor.
AREA = rect(24, 8, 6, 6)
SAMPLES = ((1, 1), (2, 3))  # Neither sample lies at the center or a corner.
CROP = rect(10, 3, 25, 17)


def condition(region, value):
    return {'kind': 'panel', 'region': region,
            'samples': [{'x': x, 'y': y, 'rgb': [value] * 3} for x, y in SAMPLES]}


class DesktopWithOverlay(Desktop):
    def __init__(self):
        super().__init__()
        self.response = 'normal'
        self.cover = False
        self.cover_on_move = False
        self.cover_after = None
        self.cover_after_count = 1
        self.sample = SAMPLES[1]
        self.reads = []

    def hit_test(self, x, y):
        if self.cover and (x, y) == (ORIGIN[0] + AREA['left'] + self.sample[0], AREA['top'] + self.sample[1]):
            return {'window': {'hwnd': 20, 'process_id': 52}}
        return super().hit_test(x, y)

    def capture(self, *, region, **kwargs):
        frame = super().capture(region=region, **kwargs)
        key = (region.left, region.top, region.width, region.height)
        self.reads.append(key)
        if key == self.cover_after and self.reads.count(key) == self.cover_after_count:
            self.cover = True
        return frame

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        if self.cover_on_move:
            self.cover = True

    def matching_pixels(self):
        # If sampled through the overlay, the displayed RGB is indistinguishable.
        self.pixels[8:14, 24:30].fill(80)


@pytest.mark.parametrize(('cover', 'crop'), [('before', False), ('after', True), ('clear', True)])
def test_postcondition_sample_occlusion_never_unlocks_or_replays_next_step(cover, crop):
    d = DesktopWithOverlay()
    scope = rect(AREA['left'] - CROP['left'], AREA['top'] - CROP['top'], 6, 6) if crop else AREA
    click = d.click

    def advance(x, y, **kwargs):
        click(x, y, **kwargs)
        d.matching_pixels()
        if cover == 'before':
            d.cover = True
        elif cover == 'after':
            d.cover_after = (-16, 8, 6, 6)

    d.click = advance

    async def scenario(observe, call):
        frame = await observe(region=CROP) if crop else await observe()
        args = {'frame_id': frame['frame_id'], 'control_lease_token': d.token, 'guard': rect(0, 0, 3, 3)}
        follow_x, follow_y = (21, 15) if crop else (34, 18)
        actions = [{'type': 'click', 'x': 5, 'y': 5, 'verify_state': condition(scope, 80), 'timeout_ms': 0},
                   {'type': 'click', 'x': follow_x, 'y': follow_y}]
        result, _ = await call('action_sequence', **args, stop_on_error=False, actions=actions)
        if cover == 'clear':
            assert result['status'] == 'ok' and len(d.events) == 2
            assert result['data']['steps'][0]['task_result'] == 'verified'
        else:
            assert result.get('error') == 'target_mismatch', result
            step, = result['data']['steps']
            assert step['input_sent'] and step['task_result'] == 'unknown'
            assert step['target_transition']['point_occluded']
            replay, _ = await call('action_sequence', **args, stop_on_error=False, actions=actions)
            assert replay['error'] == 'stale_frame' and not replay['data']['input_sent']
            assert len(d.events) == 1

    run(d, scenario)


@pytest.mark.parametrize(('mode', 'cover'), [
    ('when', 'initial'), ('when', 'before_delivery'), ('when', 'clear'),
    ('skip', 'initial'), ('skip', 'combined_capture'), ('skip', 'clear'),
])
def test_semantic_preflight_and_no_input_skip_recheck_interior_samples(mode, cover):
    d = DesktopWithOverlay()
    d.matching_pixels()

    async def scenario(observe, call):
        frame = await observe()
        actions = [{'type': 'click', 'x': 5, 'y': 5, 'when': condition(AREA, 80),
                    'verify_state': condition(AREA, 80), 'timeout_ms': 0},
                   {'type': 'click', 'x': 34, 'y': 18}]
        if mode == 'skip':
            actions[0]['skip_if_satisfied'] = True
        if cover == 'initial':
            d.cover = True
        elif cover == 'combined_capture':
            # The initial postcondition crop was clear. The following capture
            # spans the postcondition and the independent guard.
            d.cover_after = (-40, 0, 30, 14)
        elif cover == 'before_delivery':
            d.cover_on_move = True
        result, _ = await call('action_sequence', frame_id=frame['frame_id'], guard=rect(0, 0, 3, 3),
                               control_lease_token=d.token, stop_on_error=False, actions=actions)
        if cover == 'clear':
            assert result['status'] == 'ok'
            assert result['data']['steps'][0]['status'] == ('skipped' if mode == 'skip' else 'ok')
            assert len(d.events) == (1 if mode == 'skip' else 2)
        else:
            assert result.get('error') == 'target_mismatch', result
            step, = result['data']['steps']
            assert step['status'] == 'error' and step['task_result'] != 'verified'
            assert step['target_transition']['point_occluded'] and not d.events

    run(d, scenario)


@pytest.mark.parametrize(('attempt', 'cover'), [(1, 'before'), (1, 'after'), (2, 'after'), (1, 'clear'), (2, 'clear')])
def test_wait_for_state_hit_tests_initial_and_polled_window_relative_samples(attempt, cover):
    d = DesktopWithOverlay()
    if attempt == 1:
        d.matching_pixels()
    else:
        def update(seconds):
            d.now += seconds
            d.matching_pixels()
        d.sleep = update
    d.sample = SAMPLES[0]
    d.cover = cover == 'before'
    if cover == 'after':
        d.cover_after = (-16, 8, 6, 6)
        d.cover_after_count = attempt

    async def scenario(_, call):
        result, _ = await call('wait_for_state', hwnd=10, control_lease_token=d.token,
                               condition=condition(AREA, 80), timeout_ms=500 if attempt > 1 else 0)
        if cover == 'clear':
            assert result['status'] == 'ok' and result['data']['samples'] == attempt
        else:
            assert result.get('error') == 'target_mismatch', result
            assert d.reads.count((-16, 8, 6, 6)) == (0 if cover == 'before' else attempt)
        assert not result['data']['input_sent'] and not d.events

    run(d, scenario)
