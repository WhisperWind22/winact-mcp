"""Visual outcomes are independent of successful input delivery."""

import numpy as np
import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import EFFECT, rect, run


@pytest.mark.parametrize('timeout,expected', [(0, False), (50, False), (300, True)])
def test_window_effect_waits_outside_observed_crop_without_replay(timeout, expected):
    d = GestureDesktop('delayed')
    d.tool_profile = 'poe2'

    async def scenario(observe, call):
        frame = await observe(region=rect(2, 2, 16, 16))
        result, _ = await call('act_checked', **d.args(frame), x=6, y=6, effect=EFFECT, effect_space='window',
                               rgb=[20, 40, 60], options={'timeout_ms': timeout})
        assert d.events == [('click', (-32, 8))]
        assert result['data']['effect_verified'] is expected
        assert result.get('error') == (None if expected else 'verification_failed')

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('failure', ['none', 'missing', 'outside', 'focus_loss', 'no_change'])
def test_sequence_waits_for_key_and_text_results_or_stops_before_next_input(failure):
    d = GestureDesktop('focus_loss' if failure == 'focus_loss' else 'delayed')
    d.tool_profile = 'poe2'

    def type_text(text):
        assert d.now >= .1
        d.events.append(('typed', text))
        if failure != 'no_change':
            d.pixels[8:12, 24:28] = 127

    d.type_text = type_text

    async def scenario(observe, call):
        args = d.args(await observe(region=rect(2, 2, 16, 16)))
        check = dict(effect=EFFECT, effect_space='window', timeout_ms=250)
        steps = [dict(type='keypress', key='i', duration_ms=10, **check),
                 dict(type='type_text', text='42', **check), dict(type='wait', ms=1)]
        if failure == 'missing':
            steps.append(dict(type='click', x=4, y=8))
        if failure == 'outside':
            steps[1]['effect'] = rect(37, 9)
        result, _ = await call('action_sequence', **args, require_effect=True, stop_on_error=False,
                               options={'timeout_ms': 0}, actions=steps)
        if failure in {'missing', 'outside'}:
            assert not d.events and result['error'] in {'effect_required', 'outside_window'}
            return
        data = result['data']
        if failure == 'focus_loss':
            assert result['error'] == 'target_mismatch' and len(data['steps']) == 1
            assert d.events[-1] == ('key_up', 'i')
            return
        assert d.events == [('key_down', 'i'), ('key_up', 'i'), ('typed', '42')]
        assert data['steps'][0]['confirmation'] == 'verified'
        if failure == 'no_change':
            assert result['error'] == 'verification_failed' and len(data['steps']) == 2
            assert data['steps'][1]['confirmation'] == 'unverified' and not data['effect_verified']
        else:
            assert data['effect_verified'] and len(data['steps']) == 3

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('kind', ['scroll', 'drag', 'click'])
def test_hover_alone_is_not_an_effect(kind):
    d = GestureDesktop('highlight')
    d.wheel_step = lambda *_: d.events.append('wheel')
    d.move_to = lambda x, y, duration: (setattr(d, 'cursor', (x, y)), d.pixels[8:12, 24:28].fill(90))

    async def scenario(observe, call):
        point = dict(x=7, y=8)
        step = dict(type=kind, effect=EFFECT, timeout_ms=0)
        if kind == 'drag':
            step.update(start=point, end=dict(x=12, y=12), duration_ms=10)
        else:
            step.update(point)
            if kind == 'scroll':
                step.update(direction='down')
        result, _ = await call('action_sequence', **d.args(await observe()), actions=[step], require_effect=True)
        assert result['error'] == 'verification_failed' and result['data']['input_sent']

    run(d, scenario)


def test_backpack_map_distinguishes_dark_texture_tint_and_ambiguous_specks():
    d = GestureDesktop()
    d.window['rect'] = rect(-40, 0, 840, 350)
    d.pixels = np.full((350, 840, 3), 5, dtype=np.uint8)
    d.pixels[:70, 70:140:2] += 4
    d.pixels[8, 79] = 20
    d.pixels[:70, 140:210, 2] = 30
    d.pixels[31, 242] = 90

    async def scenario(observe, call):
        frame = await observe()
        result, _ = await call('grid_scan', frame_id=frame['frame_id'], region=rect(0, 0, 840, 350),
                               size=12, rows=5, empty_reference=rect(0, 0, 70, 70))
        data = result['data']
        assert data['occupancy_estimated']
        assert data['occupancy'][0][:4] == ['empty', 'empty', 'occupied', 'unknown']
        assert dict(column=2, row=1) not in data['empty_cells']
        assert data['unknown_cells'] == [dict(column=4, row=1)]

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('size,rows', [(12, 5), (12, 12), (24, 24)])
def test_only_changed_nonempty_cells_are_reinspected_after_consumption(size, rows):
    d = GestureDesktop()
    d.tool_profile = 'poe2'
    d.window['rect'] = rect(-40, 0, size*12, rows*12)
    d.pixels = np.zeros((rows*12, size*12, 3), dtype=np.uint8)
    d.pixels[12:24, 12:24] = 200
    d.pixels[13:23, 13:23] = 80

    async def scenario(observe, call):
        args = dict(region=rect(0, 0, size*12, rows*12), size=size, rows=rows,
                    empty_reference=rect(0, 0, 12, 12), outline_rgb=[200]*3)
        frame = await observe()
        baseline, _ = await call('grid_scan', frame_id=frame['frame_id'], track_changes=True, **args)
        data = baseline['data']
        assert data['occupancy'][1][:3] == ['empty', 'occupied', 'empty']
        await call('inspect_many', **d.args(frame), points=data['changed_points'])
        d.pixels[12:24, 12:24] = 0
        d.pixels[14:21, 28:32] = 50
        frame = await observe()
        delta, _ = await call('grid_scan', frame_id=frame['frame_id'], since_id=data['snapshot_id'], **args)
        updated = delta['data']
        assert updated['occupancy'][1][:3] == ['empty', 'empty', 'unknown']
        assert updated['changed_cells'] == [dict(column=2, row=2), dict(column=3, row=2)]
        assert updated['changed_points'] == [dict(id='c3r2', x=30, y=18)]
        result, _ = await call('inspect_many', **d.args(frame), points=updated['changed_points'])
        assert result['data']['confirmed'] == 1 and d.events == [('ctrl', 'c')]*2
        frame = await observe()
        unchanged, _ = await call('grid_scan', frame_id=frame['frame_id'], since_id=updated['snapshot_id'], **args)
        assert unchanged['data']['changed_points'] == []
        args['region']['width'] -= 1
        mismatch, _ = await call('grid_scan', frame_id=frame['frame_id'], since_id=data['snapshot_id'], **args)
        assert mismatch['error'] == 'grid_snapshot_mismatch'

    run(d, scenario, 'poe2')
