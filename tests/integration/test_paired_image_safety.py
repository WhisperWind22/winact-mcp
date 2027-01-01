"""Image references, foreground ownership and paired evidence on the synthetic desktop."""

from types import SimpleNamespace

import pytest

from tests.integration.test_checked_tools import rect, run
from tests.integration.test_frame_action_geometry import CounterDesktop
from winact_mcp.core import frame_target
from winact_mcp.state import frames
from winact_mcp.tools import checked, checked_images


@pytest.mark.parametrize('mode', ['full', 'delta', 'id_only'])
def test_image_reference_is_not_an_action_id_and_read_does_not_reissue_or_spend_it(mode, monkeypatch):
    d = CounterDesktop()
    clock = SimpleNamespace(now=20.0)
    clock.monotonic = lambda: clock.now
    for module in (checked, checked_images, frames, frame_target):
        monkeypatch.setattr(module, 'time', clock)

    async def scenario(_, call):
        original, _ = await call('observe', hwnd=10, capture_mode=mode, ttl_seconds=1)
        frame_id = original['data']['frame_id']
        image_ref = original['data']['image_ref']
        assert frame_id != image_ref
        clock.now += .25
        image, images = await call('observe', hwnd=10, original_ref=image_ref)
        assert image['data']['image_ref'] == image_ref and image['data']['actionable'] is False
        assert 'frame_id' not in image['data'] and images[0].type == 'image'
        denied, _ = await call('keypress_checked', frame_id=image_ref, control_lease_token=d.token,
                               key='esc', duration_ms=0)
        assert denied['error'] == 'stale_frame' and not d.events
        success, _ = await call('keypress_checked', frame_id=frame_id, control_lease_token=d.token,
                                key='esc', duration_ms=0)
        assert success['data']['input_sent'] and success['data']['source_expires_in_ms'] == 750
        spent, _ = await call('observe', hwnd=10, original_ref=image_ref)
        assert spent['status'] == 'ok'
        clock.now += .75
        expired, _ = await call('observe', hwnd=10, original_ref=image_ref)
        assert expired['error'] in {'stale_frame', 'image_reference_unavailable'}
        assert len(d.events) == 2

    run(d, scenario)


@pytest.mark.parametrize('blocked', [
    'before_pre', 'before_post', 'after_pre', 'after_post',
    'unknown', 'point_unknown', 'old_pixels', 'clear',
])
def test_pair_checks_both_captures_against_small_overlay_at_nonzero_crop_offset(blocked):
    d = CounterDesktop()
    origin = rect(4, 5, 29, 16)
    named = [{'id': 'counter', **rect(23, 7, 8, 6)}]
    d.capture_trace = []
    d.armed = False
    d.overlay = False
    capture = d.capture
    click = d.click
    hit_test = d.hit_test

    def after_capture(*, region, **kwargs):
        result = capture(region=region, **kwargs)
        if d.armed:
            input_sent = bool(d.events)
            d.capture_trace.append((input_sent, region))
            if ((blocked == 'before_post' and not input_sent and region.left == -17 and region.width == 8)
                    or (blocked == 'after_post' and input_sent and region.left == -36 and region.width == 29)):
                d.overlay = True
        return result

    def clicked(x, y, **kwargs):
        click(x, y, **kwargs)
        if blocked == 'after_pre':
            d.overlay = True

    d.capture = after_capture
    d.click = clicked

    def unoccluded(hwnd, regions):
        assert hwnd == 10
        assert [r.as_monitor() for r in regions] == [rect(-17, 7, 8, 6)]
        if blocked == 'unknown':
            raise OSError('synthetic z-order unavailable')
        # The only obstruction is a one-pixel window at (-15, 8), away from
        # corners, center, click, and the separate effect region.
        return not d.overlay

    def point_metadata(x, y):
        if blocked == 'point_unknown' and (x, y) == (-17, 7):
            raise OSError('synthetic native point lookup failure')
        return hit_test(x, y)

    d.regions_unoccluded = unoccluded
    d.hit_test = point_metadata

    async def scenario(observe, call):
        if blocked == 'old_pixels':
            d.pixels[8, 25] = (100, 140, 190)
        before = await observe(region=origin)
        if blocked == 'old_pixels':
            d.pixels[8, 25] = 0
        d.overlay = blocked == 'before_pre'
        d.armed = True
        result, images = await call('act_checked', **d.args(before), x=10, y=9,
                                    effect=rect(24, 8), effect_space='window', timeout_ms=0,
                                    compare_regions=True, return_regions=named)
        assert result['status'] == 'ok' and result['data']['input_sent'], result
        pair = result['data']['evidence_pair']
        assert pair['operation_id'] == result['data']['operation_id']
        if blocked == 'clear':
            assert pair['status'] == 'captured'
        else:
            assert pair['status'] == 'unavailable', result
            assert 'regions' not in pair and result['data']['regions'][0]['id'] == 'counter'
        assert images[0].type == 'image' and d.events == [('click', (-26, 14))]

    run(d, scenario)
