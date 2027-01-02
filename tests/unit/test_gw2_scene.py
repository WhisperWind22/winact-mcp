"""Synthetic imagery only; never attach to MumbleLink or a game window."""
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from PIL import Image

from tests.integration.test_checked_tools import Desktop, rect, run
from winact_mcp.extensions import gw2_scene
from winact_mcp.tools import gw2


def _images():
    rng = np.random.default_rng(27)
    image = Image.fromarray(rng.integers(0, 256, (72, 128), dtype=np.uint8)).resize((256, 144), Image.Resampling.BILINEAR)
    zoom = image.resize((256, 144), Image.Resampling.BILINEAR, box=(21.333, 12., 234.667, 132.))
    return np.asarray(image.convert('RGB')), np.asarray(zoom.convert('RGB'))


def test_sector_evidence_does_not_spread_to_static_or_textureless_areas():
    first, zoom = _images()
    last = first.copy()
    last[:, :90] = zoom[:, :90]
    last[:, 156:] = 0
    result = gw2_scene.expansion(first, last)
    assert result['rapid_expansion'] == ['left']
    assert result['sectors']['left']['expansion_pct'] == pytest.approx(20, abs=2)
    assert 'right' not in result['sectors']
    blank = np.zeros_like(first)
    assert gw2_scene.expansion(blank, blank)['reason'] == 'insufficient_texture'


@pytest.mark.parametrize(('end', 'reason'), [
    ({'position': [0, 0, 0]}, 'insufficient_translation'),
    ({'position': [1, 0, 0]}, 'not_forward_motion'),
    ({'position': [0, 1, 1]}, 'not_forward_motion'),
    ({'camera_front': [0, .2, .98]}, 'camera_changed'),
])
def test_reject_unrelated_motion(end, reason):
    start = dict(position=[0, 0, 0], camera_front=[0, 0, 1], camera_heading=0.)
    assert gw2_scene.motion_reason(start, start | {'position': [0, 0, 1]} | end) == reason


def test_probe_keeps_crops_local_and_rejects_combat(monkeypatch):
    first, zoom = _images()
    desktop = Desktop()
    desktop.window.update(process='Gw2-64.exe', rect=rect(-40, 0, 512, 288))
    desktop.regions_unoccluded = lambda *_: True
    desktop.pixels = np.zeros((288, 512, 3), dtype=np.uint8)
    desktop.pixels[72:216, 128:384] = first
    samples = iter([1, 2, 3])

    def read(pid, timeout):
        tick = next(samples)
        if tick == 2:
            desktop.pixels[72:216, 128:384] = zoom
        return dict(status='ok', tick=tick, observed_at=10. + .18 * (tick - 1), mount_index=8, process_id=pid,
                    game_focus=True, competitive=False, text_focus=False, map_open=False, in_combat=tick == 3,
                    map_id=28, camera_front=[0, 0, 1], camera_heading=0., position=[0, 0, tick])

    monkeypatch.setattr(gw2, 'read_state', read)
    clock = iter([10., 10.18])
    monkeypatch.setattr(gw2, 'time', SimpleNamespace(sleep=lambda _: None))
    original = gw2.frame_target

    def target(ctx):
        real = original(ctx)
        def observe(*args, **kwargs):
            return replace(real.observe(*args, **kwargs), captured_at=next(clock))
        return SimpleNamespace(observe=observe, check=real.check)

    monkeypatch.setattr(gw2, 'frame_target', target)

    async def scenario(observe, call):
        result, blocks = await call('gw2_scene_probe', hwnd=10, pid=51)
        assert result['data']['rapid_expansion'] == ['left', 'center', 'right']
        assert result['data']['clearance'] == 'unknown' and not result['data']['input_sent']
        assert all(block.type != 'image' for block in blocks)
        refused, _ = await call('gw2_scene_probe', hwnd=10, pid=51)
        assert refused['error'] == 'unsafe_context' and not desktop.events

    run(desktop, scenario, 'gw2')
