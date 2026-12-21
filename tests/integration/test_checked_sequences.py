"""Frame-relative UI sequences: preflight, interrupted delivery and fresh evidence."""

import base64
import io

from PIL import Image
import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import EFFECT, rect, run


class Buttons(GestureDesktop):
    def click(self, x, y, **kwargs):
        self.modified_click(kwargs['button'], ())

    def modified_click(self, button, modifiers):
        self.events.append((self.cursor, button, modifiers))
        if self.response != 'timeout':
            self.pixels[8:12, 24:28] += 30


@pytest.mark.parametrize('button,modifiers', [
    ('right', ()), ('middle', ()), ('right', ('ctrl',)), ('left', ('shift',)),
    ('right', ('shift',)), ('middle', ('alt',)), ('right', ('ctrl', 'shift', 'alt')),
])
def test_click_modifiers_deliver_once_and_verify_effect(button, modifiers):
    d = Buttons()
    d.tool_profile = 'poe2'

    async def scenario(observe, call):
        args = d.args(await observe())
        result, _ = await call('act_checked', **args, effect=EFFECT, x=10, y=12, button=button,
                               **dict.fromkeys(modifiers, True))
        assert result['data']['effect_verified'] and d.events == [((-30, 12), button, modifiers)]
        replay, _ = await call('act_checked', **args, effect=EFFECT, x=10, y=12, button=button)
        assert replay['error'] == 'stale_frame' and len(d.events) == 1

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('fault', ['normal', 'focus_loss', 'geometry', 'outside', 'bad_key'])
def test_sequence_prevalidates_and_stops_before_second_click_even_if_continue(fault):
    d = Buttons(fault)
    d.tool_profile = 'poe2'

    async def scenario(observe, call):
        steps = [dict(type='click', button='right', x=6, y=8), dict(type='wait', ms=250),
                 dict(type='click', x=40 if fault == 'outside' else 21, y=9)]
        if fault == 'bad_key':
            steps.append(dict(type='keypress', key='not-a-key'))
        result, _ = await call('action_sequence', **d.args(await observe(region=rect(2, 2, 36, 20))),
                               stop_on_error=False, actions=steps, return_frame=True,
                               options={'compact': True})
        data = result['data']
        if fault in {'outside', 'bad_key'}:
            assert result['error'] in {'outside_frame', 'unsupported_key'} and not d.events
        elif fault == 'normal':
            assert d.events == [((-32, 10), 'right', ()), ((-17, 11), 'left', ())]
            assert [r['status'] for r in data['steps']] == ['ok'] * 3
            assert 'image' not in result and data['input_sent'] and not data['effect_verified']
            follow, _ = await call('keypress_checked', **d.args(data), key='esc')
            assert follow['data']['input_sent'] and d.events[-1] == ('key_up', 'esc')
        else:
            assert d.events == [((-32, 10), 'right', ())]
            assert result['error'] in {'window_or_display_changed', 'target_mismatch'}
            assert data['input_sent'] and data['steps'][-1]['status'] == 'error'
            assert 'frame_id' not in data

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('stop', [True, False])
def test_unmet_click_effect_is_never_replayed(stop):
    d = Buttons('timeout')

    async def scenario(observe, call):
        result, _ = await call('action_sequence', **d.args(await observe()), timeout_ms=0,
                               stop_on_error=stop, actions=[dict(type='click', x=7, y=8, effect=EFFECT),
                                                           dict(type='keypress', key='esc')])
        assert result['error'] == 'verification_failed' and result['data']['input_sent']
        assert d.events == [((-33, 8), 'left', ())] + ([] if stop else [('key_down', 'esc'), ('key_up', 'esc')])

    run(d, scenario)


def test_jpeg_does_not_replace_guard_pixels_or_change_observed_origin():
    d = Buttons()
    d.tool_profile = 'poe2'

    async def scenario(observe, call):
        region = rect(2, 2, 36, 20)
        frame, images = await call('observe', hwnd=10, region=region,
                                   options=dict(ttl_seconds=120, image_format='jpeg', jpeg_quality=20))
        data = frame['data']
        assert 0 < data['expires_in_ms'] <= 120000 and images[0].mimeType == 'image/jpeg'
        assert Image.open(io.BytesIO(base64.b64decode(images[0].data))).size == (36, 20)
        click, blocks = await call('act_checked', **d.args(data, 'strict'), x=4, y=8,
                                   effect=rect(22, 6), return_frame=True, options=dict(image_format='jpeg'))
        assert click['data']['effect_verified'] and click['data']['frame_id'] != data['frame_id']
        assert d.events == [((-34, 10), 'left', ())] and blocks[0].mimeType == 'image/jpeg'
        assert Image.open(io.BytesIO(base64.b64decode(blocks[0].data))).size == (36, 20)
        result, _ = await call('keypress_checked', **d.args(click['data'], 'strict'), key='i', guard=rect(22, 6))
        assert result['data']['input_sent']

    run(d, scenario, 'poe2')


def test_fifty_points_and_one_bad_copy_preserve_later_refs_and_sheet():
    d = Buttons()
    normal = d.copy
    d.tool_profile = 'poe2'

    def copy(*keys):
        d.copy = 'unrecognized' if len(d.events) == 1 else normal
        d.events.append(keys)
        d.seq += 1

    d.hotkey = copy

    async def scenario(observe, call):
        frame = await observe(options={'ttl_seconds': 120})
        points = [dict(id=str(i), x=6 + i % 20, y=8 + i // 20) for i in range(50)]
        result, blocks = await call('inspect_many', **d.args(frame), points=points,
                                    options=dict(limit=50, timeout_ms=0, delay_ms=0,
                                                 require_tooltip_match=False, capture_tooltips=True))
        data = result['data']
        assert data['processed'] == 50 and data['confirmed'] == 49 and data['retry_indices'] == []
        assert data['read_summary']['reasons'] == {'parse': {'unsupported_format': 1}}
        assert data['results'][1]['raw_text'] == 'unrecognized' and data['results'][-1]['text_ref'] == 'text:49'
        assert len(d.events) == 50 and blocks[0].type == 'image'

    run(d, scenario, 'poe2')
