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


@pytest.mark.parametrize('mode', ['strict', 'relaxed', 'off'])
@pytest.mark.parametrize('changed', [True, False])
@pytest.mark.parametrize('profile', ['full', 'poe2'])
def test_sequence_rechecks_observed_panel_landmark_before_next_input(mode, changed, profile):
    class Panels(Buttons):
        def modified_click(self, button, modifiers):
            super().modified_click(button, modifiers)
            if changed:
                # The new panel has the same pixels at the next click point,
                # but the explicitly observed panel landmark has disappeared.
                self.pixels[0:4, 0:4] = 91

    d = Panels()
    d.tool_profile = profile

    async def scenario(observe, call):
        options = {'guard_regions': [rect(0, 0)]}
        frame = await observe(**({'options': options} if profile == 'poe2' else options))
        result, _ = await call('action_sequence', **d.args(frame, mode), stop_on_error=False,
                               actions=[dict(type='click', x=6, y=8), dict(type='click', x=34, y=18)])
        if changed:
            assert result['error'] == 'guard_changed'
            assert d.events == [((-34, 8), 'left', ())]
            assert result['data']['input_sent'] is True
            assert result['data']['effect_verified'] is False
            assert result['data']['steps'][1]['input_sent'] is False
            assert result['data']['last_confirmed_step'] == 'step_0'
            assert result['data']['steps'][1]['guard_check']['source'] == 'explicit_landmark'
            assert 'frame_id' not in result['data']
        else:
            assert result['status'] == 'ok'
            assert len(d.events) == 2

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


@pytest.mark.parametrize("fault", ["child", "capture", "unavailable", "same_pid_hwnd"])
@pytest.mark.parametrize("after_first", [False, True])
def test_recipient_change_stops_sequence_without_replay(fault, after_first):
    class Routed(Buttons):
        def mouse_capture_window(self, expected_hwnd):
            assert expected_hwnd == self.window["hwnd"]
            if self.events or not after_first:
                if fault == "unavailable":
                    raise RuntimeError("query failed")
                if fault == "capture":
                    return 99
            return 0

        def hit_test(self, x, y):
            if self.events or not after_first:
                if fault == "child":
                    return {"window": dict(self.window, hwnd=99, process_id=999), "root_window": self.window}
                if fault == "same_pid_hwnd":
                    return {"window": dict(self.window, hwnd=99)}
            return super().hit_test(x, y)

    d = Routed("normal")

    async def scenario(observe, call):
        result, _ = await call("action_sequence", **d.args(await observe()), stop_on_error=False,
                               actions=[dict(type="click", x=7, y=8), dict(type="click", x=21, y=9)])
        if fault == "unavailable":
            assert result["error"] == "ownership_unavailable"
        else:
            assert result["error"] == "target_mismatch"
            detail = result["data"]["target_transition"]
            assert detail["recipient_issue"] == {
                "capture": "mouse_capture_mismatch", "child": "child_identity_mismatch",
                "same_pid_hwnd": "point_window_mismatch",
            }[fault]
        assert result["data"]["input_sent"] is after_first
        assert not result["data"]["effect_verified"]
        assert d.events == ([((-33, 8), "left", ())] if after_first else [])

    run(d, scenario)


@pytest.mark.parametrize("mode", ["strict", "relaxed", "off"])
@pytest.mark.parametrize("gesture", ["click", "scroll", "drag"])
def test_hover_replaces_panel_before_first_press_even_when_point_is_unchanged(mode, gesture):
    class HoverPanel(Buttons):
        def move_to(self, x, y, duration):
            super().move_to(x, y, duration)
            self.pixels[0:4, 0:4] = 155  # Only the explicitly observed tab changes.

    desktop = HoverPanel()

    async def scenario(observe, call):
        frame = await observe(guard_regions=[rect(0, 0)])
        step = dict(type=gesture, x=30, y=18)
        if gesture == "scroll":
            step["direction"] = "down"
        elif gesture == "drag":
            step = dict(type="drag", start=dict(x=30, y=18), end=dict(x=16, y=10))
        result, _ = await call("action_sequence", **desktop.args(frame, mode),
                               actions=[step, dict(type="keypress", key="esc")], stop_on_error=False)
        assert desktop.moves == [(-10, 18)]
        assert not desktop.events
        assert result["error"] == "guard_changed"
        data = result["data"]
        assert data["pointer_moved"] and data["input_sent"] is False
        assert len(data["steps"]) == 1
        assert data["steps"][0]["guard_check"]["source"] == "explicit_landmark"

    run(desktop, scenario)
