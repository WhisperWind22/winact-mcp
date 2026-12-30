"""Exercise read-only equipment motion evidence through the public MCP tool."""
from base64 import b64encode
from hashlib import sha256
from types import SimpleNamespace
import time

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, rect, run
from winact_mcp.extensions import equipment_motion, equipment_templates, inventory
from winact_mcp.state import control_state
from winact_mcp.state.frames import Rectangle


@pytest.mark.parametrize('case', ['held', 'stationary', 'foreign', 'occupied_target', 'occupied_source',
                                  'different_character', 'other_lease', 'same_frame', 'occluded'])
@pytest.mark.parametrize('rows', [1, 2])
def test_equipment_cursor_diagnostics_never_enable_input(case, rows, monkeypatch):
    d = Desktop()
    d.lease.release(token=d.token)
    tick = time.get_clock_info('monotonic').resolution
    monkeypatch.setattr(control_state, 'time', SimpleNamespace(monotonic=lambda: time.monotonic()-tick))
    d.window.update(process='PathOfExileSteam.exe', title='Path of Exile 2', rect=rect(-40, 0, 2554, 1440))
    d.extra_backends = {
        'foreground_events': SimpleNamespace(generation=lambda: 1),
        'region_ocr': lambda *_a, **_k: {'available': True, 'text': 'Other' if case == 'different_character'
                                        else 'TestHero', 'confidence': 1.0},
    }
    d.regions_unoccluded = lambda *_: case != 'occluded'
    d.pixels = np.zeros((1440, 2554, 3), dtype=np.uint8)
    clean = d.pixels[75:1205].copy()

    def box(*args):
        return Rectangle(**rect(*args))

    h = 70 * rows
    source = box(2045, 453, 142, 77) if rows == 1 else box(1834, 921, 140, h)
    a, b = box(1974, 711, 140, h), box(2394, 921, 140, h)
    label = box(395, 57, 112, 31)
    monkeypatch.setattr(inventory, '_CHARACTER_ANCHORS', tuple(
        (region, sha256(region.crop(clean).tobytes()).hexdigest()) for region, _ in inventory._CHARACTER_ANCHORS))
    monkeypatch.setattr(equipment_templates, '_WEAPON_I_MARKERS', tuple(
        (left, sha256(bytes(80 * 23 * 3)).hexdigest()) for left, _ in equipment_templates._WEAPON_I_MARKERS))
    monkeypatch.setattr(equipment_templates, '_BACKPACK', {sha256(bytes(68 * 68 * 3)).hexdigest()})
    art = np.random.default_rng(1).integers(0, 255, size=(source.height, source.width, 3), dtype=np.uint8)
    if rows == 1:
        monkeypatch.setattr(equipment_templates, '_EQUIPMENT', {
            (351, -258, 77, 142): equipment_templates._interior_digest(source.crop(clean)),
        })

    async def scenario(observe, call):
        async def acquire():
            queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
            grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
            d.token = grant['data']['lease']['token']

        def pose(probe, picture):
            d.cursor = (probe.center[0]-40, probe.center[1]+75)
            area = d.pixels[75:1205]
            area[:] = clean
            shown = a if case == 'stationary' else probe
            marked = shown.model_copy(update={'left': shown.left-1, 'top': shown.top-1})
            trim_y, trim_x = (picture.shape[0]-h)//2, (picture.shape[1]-140)//2
            marked.crop(area)[:] = picture[trim_y:trim_y+h, trim_x:trim_x+140]
            if case == 'occupied_target' and probe == a:
                b.crop(area)[10:25, 10:25] = 75
            if case == 'occupied_source':
                source.crop(area)[10:25, 10:25] = 80

        capture = rect(0, 75, 2554, 1130)
        await acquire()
        pose(a, art)
        first = (await observe(region=capture))['frame_id']
        if case == 'other_lease':
            await call('control_lease_release', token=d.token)
            await acquire()
        pose(b, art[::-1] if case == 'foreign' else art)
        second = (await observe(region=capture))['frame_id']
        outcome, _ = await call('cursor_state', frame_id=second, control_lease_token=d.token,
                                source=source.model_dump(), equipment_cursor_motion={
            'first_frame_id': second if case == 'same_frame' else first,
            'source_art_rgb': b64encode(art.tobytes()).decode(), 'probes': [a.model_dump(), b.model_dump()],
            'columns': list(range(1694, 1694+13*70, 70)), 'rows': list(range(711, 711+6*70, 70)),
            'identity': {'character': 'TestHero', 'region': label.model_dump()},
        })
        assert not d.events and not d.lease.recovery_pending()
        expected_error = {'different_character': 'equipment_cursor_character_unverified',
                          'other_lease': 'equipment_cursor_frame_lease_mismatch',
                          'same_frame': 'equipment_cursor_frames_mismatch', 'occluded': 'occluded'}
        if case in expected_error:
            assert outcome['error'] == expected_error[case], outcome
            return
        assert outcome['status'] == 'ok', outcome
        data = outcome['data']
        assert data['input_sent'] is False and data['transfer_authorized'] is False
        assert data['source_identity_verified'] is False
        if case == 'held':
            assert data['holding_item'] is True and data['sprite_following'] is True
            assert data['cursor_offsets'] == [[-1, -1], [-1, -1]]
            assert [data['item_width'], data['item_height']] == [2, rows]
            assert data['target_empty_when_uncovered'] and data['source_empty']
        else:
            assert data['holding_item'] is None and not data['sprite_following']

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('source_shape,target_shape', [((77, 142), (70, 140)), ((71, 141), (77, 142))])
def test_wide_native_core_preserves_art_and_placement_boundary(source_shape, target_shape):
    rng = np.random.default_rng(13)
    art = rng.integers(0, 255, size=(*source_shape, 3), dtype=np.uint8)
    h, w = target_shape
    target = Rectangle(left=15, top=15, width=w, height=h)
    common_w, common_h = min(source_shape[1], w)-4, min(source_shape[0], h)-4
    x, y = (source_shape[1]-common_w)//2, (source_shape[0]-common_h)//2
    core = art[y:y+common_h, x:x+common_w]
    canvas = np.full((h+30, w+30, 3), (12, 39, 12), dtype=np.uint8)
    assert equipment_motion._forecast_probe(target.crop(canvas), art, bounded=True)

    def render(dx, dy, texture):
        frame = canvas.copy()
        left = target.left+(w-common_w)//2+dx
        top = target.top+(h-common_h)//2+dy
        frame[top:top+common_h, left:left+common_w] = texture
        return equipment_motion._locate_equipment_sprite(frame, target, art, target)

    assert render(-1, 1, core) == target
    assert render(-6, 1, core) is None
    impostor = core.copy()
    impostor[:, :common_w//4] = rng.integers(0, 255, size=impostor[:, :common_w//4].shape, dtype=np.uint8)
    assert render(-1, 1, impostor) is None
