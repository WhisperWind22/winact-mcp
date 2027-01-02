"""Public read-only gem motion proof using two same-lease observations."""
from base64 import b64encode
from hashlib import sha256
from types import SimpleNamespace
import time

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, rect, run
from tests.integration.test_poe2_russian_support import _FAST as SUPPORT
from winact_mcp.extensions import cursor, equipment_templates, gem_socket
from winact_mcp.state import control_state, frames


COPY = 'Item Class: Skill Gems\nRarity: Gem\nExtract Shadow\n--------\nLevel: 17\nMana Cost: 65\n'


def paint_support_layout(sample, monkeypatch):
    sample[12:60, 8:32] = (90, 65, 34)
    sample[60:92, 680:728] = (24, 18, 12)
    sample[20:50, 74:107] = (97, 70, 41)
    sample[110:142, 76:108] = (65, 98, 41)
    sample[101:149, 216-24:216+24] = (30, 90, 42)  # Existing neighboring support.
    sample[101:149, 323-24:323+24] = (13, 10, 8)
    sample[101:149, 323-24] = (170, 113, 49)
    for name, tile in (
        ('_BUTTONS', sample[12:60, 8:32]),
        ('_RIGHT_EDGES', sample[60:92, 680:728]),
        ('_EMPTY_UNLOCKED', sample[101:149, 323-24:323+24]),
    ):
        digest = sha256(tile.tobytes()).hexdigest()
        monkeypatch.setattr(gem_socket, name, {2: (digest,)} if name == '_EMPTY_UNLOCKED' else {digest})


@pytest.mark.parametrize('variant', ['held', 'stationary', 'foreign', 'occupied', 'ambiguous', 'bound', 'wrong_binding',
                                     'ownerless_repeat', 'ownerless_single', 'ownerless_mismatch', 'ownerless_stale',
                                     'settle', 'no_settle', 'settle_wrong_art', 'settle_fringe',
                                     'settle_scrolled', 'settle_wrong_size', 'settle_source', 'settle_probe',
                                     'settle_b_foreign', 'settle_b_source', 'settle_refresh_lost',
                                     'settle_follow_foreign', 'settle_blank_refresh',
                                     'source_occupied', 'bad_copy', 'replay', 'other_lease', 'occluded',
                                     'support_held', 'support_wrong_class', 'support_row_change', 'support_glow',
                                     'support_unknown_glow', 'bound_omitted_art', 'bound_wrong_art',
                                     'bound_guard_off', 'archive_missing_art', 'bound_expired',
                                     'bound_scan_turnover', 'bound_other_lease', 'bound_foreground',
                                     'bound_wrong_text', 'bound_id_only', 'bound_window', 'bound_stranger',
                                     'bound_shift_x', 'bound_shift_y', 'forged_edges', 'support_ocr_unavailable',
                                     'support_ocr_mismatch', 'support_ocr_refresh_changed', 'support_capture_changed',
                                     'support_b_occupied', 'support_b_other_row', 'support_lost_after_b',
                                     'support_substituted_after_b', 'support_settle_glow',
                                     'support_ocr_lost', 'support_ocr_substituted', 'support_ocr_source_filled',
                                     'support_ocr_probe_filled', 'settle_b_main_occupied', 'settle_b_main_scrolled'])
def test_gem_motion_keeps_read_only_evidence_and_input_separate(variant, monkeypatch):
    d = Desktop()
    d.lease.release(token=d.token)
    tick = time.get_clock_info('monotonic').resolution
    monkeypatch.setattr(control_state, 'time', SimpleNamespace(monotonic=lambda: time.monotonic()-tick))
    d.window.update(process='PathOfExileSteam.exe', title='Path of Exile 2', rect=rect(-40, 0, 950, 420))
    d.extra_backends = {'foreground_events': SimpleNamespace(generation=lambda: 1)}
    d.regions_unoccluded = lambda hwnd, regions: variant != 'occluded'
    stores = []
    if variant == 'bound_expired':
        issue = frames.FrameStore.issue

        def remember_store(store, *args, **kwargs):
            stores.append(store)
            return issue(store, *args, **kwargs)

        monkeypatch.setattr(frames.FrameStore, 'issue', remember_store)
    foreground = [1]
    d.extra_backends['foreground_events'].generation = lambda: foreground[0]
    baseline = np.zeros((420, 950, 3), dtype=np.uint8)
    d.pixels = baseline.copy()
    row = rect(20, 20, 751, 170)
    row_pixels = d.pixels[20:190, 20:771]
    row_pixels[..., 0] = 31
    row_pixels[75, 400, 0] = 57
    is_support = variant.startswith('support_')
    if is_support:
        paint_support_layout(row_pixels, monkeypatch)
        if variant in ('support_glow', 'support_unknown_glow', 'support_settle_glow'):
            tile = row_pixels[101:149, 299:347]
            tile[0, 7] ^= 1
            tile[24, 20] ^= 1
            style = sha256(tile[gem_socket._socket_stable_disk()].tobytes()).hexdigest()
            monkeypatch.setattr(gem_socket, '_HELD_EMPTY_STYLES', {2: (style,)})
            monkeypatch.setattr(gem_socket, '_RIM_EDGE', {style: tuple(tile[6, 0])})
            if variant == 'support_unknown_glow':
                tile[24, 23] ^= 1
        def ocr(*_args, **_kwargs):
            if variant == 'support_ocr_refresh_changed':
                row_pixels[123, 323] ^= 1
            if variant == 'support_ocr_lost':
                d.pixels[261:309, 511:559] = 0
            elif variant == 'support_ocr_substituted':
                d.pixels[261:309, 511:559] = art[:, ::-1]
            elif variant == 'support_ocr_source_filled':
                d.pixels[290:310, 656:676] = 70
            elif variant == 'support_ocr_probe_filled':
                d.pixels[269:291, 314:336] = 70
            return {'available': variant != 'support_ocr_unavailable', 'confidence': .85,
                    'text': 'Wind Dancer' if variant == 'support_ocr_mismatch' else 'Ghost Dance'}

        d.extra_backends['region_ocr'] = ocr
    baseline[:] = d.pixels
    monkeypatch.setattr(cursor, '_EMPTY_GEM_ROW', {sha256(row_pixels.tobytes()).hexdigest()})
    stable = cursor._gem_row_stable_pixels(fringe=True)
    monkeypatch.setattr(cursor, '_GEM_ROW_FRINGE_CONTENT', sha256(row_pixels[stable].tobytes()).hexdigest())
    monkeypatch.setattr(equipment_templates, '_BACKPACK', {sha256(bytes(68*68*3)).hexdigest()})
    art = np.random.default_rng(12).integers(0, 256, size=(48, 48, 3), dtype=np.uint8)
    source = rect(640, 270, 70, 70)
    a, b = rect(300, 250, 70, 70), rect(500, 250, 70, 70)

    async def scenario(observe, call):
        async def acquire():
            queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
            grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
            d.token = grant['data']['lease']['token']

        def pose(centre, image, **extra):
            x, y = centre
            d.cursor = (x-40, y)
            d.pixels[:] = baseline
            d.pixels[y-24:y+24, x-24:x+24] = image
            if 'offset' in extra:
                d.pixels[:] = baseline
                off = extra['offset']
                d.pixels[y-24:y+24, x-24+off:x+24+off] = image
            if variant == 'source_occupied':
                d.pixels[280:300, 650:670] = 70
            if variant == 'occupied':
                d.pixels[100:120, 100:120] = 70

        await acquire()
        binding = {}
        ownerless = variant.startswith('ownerless_')
        if ownerless or variant == 'wrong_binding' or variant.startswith('bound'):
            pose((675, 305), art)
            d.copy = COPY
            if ownerless:
                d.response = 'ownerless'
                send = d.hotkey

                def send_copy(*keys):
                    if d.events:
                        if variant == 'ownerless_mismatch':
                            d.copy = COPY.replace('Level: 17', 'Level: 18')
                        elif variant == 'ownerless_stale':
                            d.events.append(keys)
                            return
                    send(*keys)

                d.hotkey = send_copy

            if variant == 'bound_id_only':
                observed, blocks = await call('observe', hwnd=10, capture_mode='id_only')
                assert observed['status'] == 'ok' and not blocks
                original = observed['data']['frame_id']
            else:
                original = (await observe())['frame_id']
            inspection, _ = await call('inspect_item', frame_id=original, x=675, y=305,
                                       **({'guard_mode': 'off'} if variant == 'bound_guard_off' else {}),
                                       require_tooltip_match=ownerless and variant != 'ownerless_single',
                                       allow_ownerless=ownerless, timeout_ms=0)
            inspection_data = inspection['data']
            if ownerless:
                assert inspection_data['owner_verified'] is False
                assert inspection_data['confirmation'] == {
                    'ownerless_repeat':'repeat_copy_confirmed', 'ownerless_single':'fresh_copy',
                    'ownerless_mismatch':'copy_mismatch', 'ownerless_stale':'clipboard_not_updated',
                }[variant]
                assert d.events == [('ctrl', 'c')] * (1 if variant == 'ownerless_single' else 2)
            else:
                assert inspection_data['effect_verified'], inspection
            binding = dict(source_observation_id=original, source_inspection_id=(
                '0'*32 if variant == 'wrong_binding' else inspection_data['operation_id']))
            if variant == 'bound_expired':
                stores[0]._expire(original)  # Run the observation timer without a wall-clock wait.
                before_input = d.events.copy()
                stale, _ = await call('inspect_item', frame_id=original, x=675, y=305, timeout_ms=0)
                assert stale['error'] == 'stale_frame' and d.events == before_input
            if variant == 'bound_scan_turnover':
                unrelated = (await observe())['frame_id']
                other, _ = await call('inspect_item', frame_id=unrelated, x=675, y=305,
                                      require_tooltip_match=False, timeout_ms=0)
                assert other['status'] == 'ok'
            if variant == 'bound_other_lease':
                await call('control_lease_release', token=d.token)
                await acquire()
            if variant == 'bound_foreground':
                foreground[0] += 1
            if variant == 'bound_window':
                d.window['title'] = 'Changed title'
        pose((335, 285), art)
        first = (await observe())['frame_id']
        if variant == 'other_lease':
            await call('control_lease_release', token=d.token)
            await acquire()
        if variant == 'stationary':
            d.cursor = (495, 285)
        elif variant == 'ambiguous':
            pose((535, 285), art, offset=6)
        else:
            pose((535, 285), art[:, ::-1] if variant == 'foreign' else art)
        if variant.startswith('settle') or variant == 'no_settle':
            d.pixels[:] = baseline
        if variant == 'settle_b_foreign':
            pose((535, 285), art[:, ::-1])
        elif variant == 'settle_b_source':
            d.pixels[280:300, 650:670] = 70
        elif variant == 'settle_refresh_lost':
            pose((535, 285), art)
        if variant in ('support_row_change', 'support_b_other_row'):
            row_pixels[37, 400] ^= 1
        if variant == 'support_b_occupied':
            row_pixels[110:138, 310:337] ^= 32
        if variant == 'settle_b_main_occupied':
            row_pixels[106:143, 73:109] = 190
        if variant == 'settle_b_main_scrolled':
            row_pixels[:] = np.roll(row_pixels,1,axis=0)
        if variant == 'forged_edges':
            tile = d.pixels[261:309,511:559]
            tile[:5] = tile[-5:] = tile[:, :5] = tile[:, -5:] = 255
        second = (await observe())['frame_id']
        if variant == 'support_capture_changed':
            row_pixels[37, 400] ^= 1
        if variant in ('support_b_occupied', 'support_b_other_row'):
            pose((535, 285), art)
        if variant == 'support_settle_glow':
            row_pixels[107, 299, 0] += 1
        if variant in ('support_lost_after_b', 'support_substituted_after_b'):
            pose((535, 285), np.zeros_like(art) if variant == 'support_lost_after_b' else art[:, ::-1])
        if variant.startswith('settle') or variant == 'no_settle':
            pose((535, 285), art[:, ::-1] if variant == 'settle_wrong_art' else art)
        if variant in ('settle_refresh_lost', 'settle_blank_refresh'):
            d.pixels[:] = baseline
            d.pixels[166+20, 142+20, 0] += 1
        if variant == 'settle_fringe':
            d.pixels[166+20, 142+20, 0] += 1  # Measured RGB fringe, outside the original radius.
        elif variant == 'settle_scrolled':
            d.pixels[20:190, 20:771] = np.roll(d.pixels[20:190, 20:771], 1, axis=0)
            d.pixels[20, 20:771] = 0  # A row edge has scrolled into the capture.
        elif variant == 'settle_source':
            d.pixels[280:300, 650:670] = 70
        elif variant == 'settle_probe':
            d.pixels[275:295, 325:345] = 70
        opts = dict(first_frame_id=second if variant == 'replay' else first, source_copy=COPY,
                    expected_fingerprint=('0'*64 if variant == 'bad_copy' else sha256(COPY.encode()).hexdigest()),
                    source_art_rgb=b64encode(art.tobytes()).decode(), probes=[a,b],
                    empty_row={**row, 'height':169} if variant == 'settle_wrong_size' else row,
                    settle=variant.startswith('settle') or variant in {
                        'support_capture_changed', 'support_b_occupied', 'support_b_other_row',
                        'support_settle_glow', 'support_lost_after_b', 'support_substituted_after_b',
                    }, **binding)
        if is_support:
            opts.pop('empty_row')
            opts['support_socket'] = dict(row=row, socket=2, skill='Ghost Dance')
            if variant != 'support_wrong_class':
                opts.update(source_copy=SUPPORT, expected_fingerprint=sha256(SUPPORT.encode()).hexdigest())
        if variant == 'bound_wrong_text':
            wrong = COPY.replace('Level: 17', 'Level: 18')
            opts.update(source_copy=wrong, expected_fingerprint=sha256(wrong.encode()).hexdigest())
        if variant in ('bound_omitted_art', 'bound_guard_off', 'archive_missing_art', 'bound_expired', 'bound_id_only'):
            opts.pop('source_art_rgb')
        if variant == 'bound_wrong_art':
            opts['source_art_rgb'] = b64encode(art[:, ::-1].tobytes()).decode()
        inspection_events = d.events.copy()
        capture = d.capture
        captures = []

        def record_capture(**kwargs):
            captures.append(kwargs['region'])
            n = len(captures)
            if variant == 'settle_follow_foreign' and n == 2:
                pose((535, 285), art[:, ::-1])
            result = capture(**kwargs)
            if ((n == 1 and variant in ('settle_source', 'settle_wrong_art', 'settle_refresh_lost',
                                        'settle_blank_refresh'))
                    or (n == 2 and variant == 'settle_follow_foreign')):
                pose((535, 285), art)
            return result

        d.capture = record_capture
        reply, blocks = await call('cursor_state', frame_id=second,
                                   control_lease_token='0'*32 if variant == 'bound_stranger' else d.token,
                                   source={**source, 'left': source['left']+(variant == 'bound_shift_x'),
                                           'top': source['top']+(variant == 'bound_shift_y')}, gem_motion=opts)
        assert d.events == inspection_events and not any(block.type == 'image' for block in blocks)
        reasons = {
            'no_settle':'gem_motion_pose_pixels_changed', 'settle_wrong_art':'gem_motion_art_unverified',
            'settle_scrolled':'gem_motion_target_not_proved_empty', 'settle_source':'gem_motion_source_not_empty',
            'settle_b_main_occupied':'gem_motion_target_not_proved_empty',
            'settle_b_main_scrolled':'gem_motion_target_not_proved_empty',
            'settle_probe':'gem_motion_probe_background_unverified',
            'settle_b_foreign':'gem_motion_art_unverified',
            'settle_b_source':'gem_motion_source_not_empty',
            'settle_refresh_lost':'gem_motion_art_unverified',
            'settle_follow_foreign':'gem_motion_art_unverified',
        }
        rejected_binding = ('wrong_binding', 'ownerless_single', 'ownerless_mismatch', 'ownerless_stale',
                            'bound_other_lease', 'bound_foreground', 'bound_wrong_text', 'bound_window',
                            'bound_shift_x', 'bound_shift_y')
        if variant == 'bound_stranger':
            assert reply['status'] == 'error' and reply['error'] == 'control_lease_required', reply
            return
        if variant in ('bad_copy', 'replay', 'other_lease', 'occluded', 'settle_wrong_size', *rejected_binding, *reasons):
            assert reply['status'] == 'error', reply
            assert reply['error'] == {'bad_copy':'gem_motion_original_unverified', 'replay':'gem_motion_frames_mismatch',
                                      'other_lease':'gem_motion_frame_lease_mismatch', 'occluded':'occluded',
                                      **dict.fromkeys(rejected_binding, 'gem_motion_original_unverified'),
                                      'settle_wrong_size':'gem_motion_invalid_layout',
                                      **dict.fromkeys(reasons, 'gem_motion_second_pose_changed')}[variant]
            if variant in reasons:
                expected_reads = {
                    'no_settle': 0, 'settle_b_main_occupied': 0, 'settle_b_main_scrolled': 0,
                    'settle_wrong_art': 0, 'settle_source': 0, 'settle_b_foreign': 0,
                    'settle_b_source': 0, 'settle_refresh_lost': 0, 'settle_follow_foreign': 1,
                }.get(variant, 3)
                assert reply['data']['visual_settle_reads'] == expected_reads
                assert len(captures) == expected_reads + 1
                assert reply['data']['reason'] == reasons[variant]
            return
        data = reply['data']
        if variant in ('support_ocr_lost', 'support_ocr_substituted', 'support_ocr_source_filled',
                       'support_ocr_probe_filled'):
            assert reply['status'] == 'ok' and data['holding_item'] is None and data['sprite_following'] is None
            assert not data['target_empty'] and not data['input_sent'] and not data['transfer_authorized']
            assert data['target_reason'] == 'gem_support_post_ocr_held_pose_changed'
            assert len(captures) == 2
            return
        if variant in ('support_lost_after_b', 'support_substituted_after_b'):
            assert reply['status'] == 'error' and reply['error'] == 'gem_motion_second_pose_changed', reply
            assert data['reason'] == 'gem_motion_held_pose_changed'
            assert len(captures) == 1
            return
        if variant in ('support_wrong_class', 'bound_guard_off', 'bound_wrong_art', 'archive_missing_art'):
            expected = ('gem_motion_original_unverified' if variant in ('support_wrong_class', 'bound_guard_off')
                        else 'gem_motion_original_art_unverified')
            assert reply['error'] == expected, reply
            return
        assert not data['input_sent'] and not data['transfer_authorized'] and data['placement_valid'] is None
        if variant in ('support_held', 'support_glow', 'support_settle_glow'):
            assert len(captures) == (3 if variant == 'support_settle_glow' else 2)
            assert data['holding_item'] and data['target_empty'] and data['sprite_following']
            assert data['socket_region'] == rect(319, 121, 48, 48)
            assert data['source_identity_verified'] is False
            return
        target_refusals = {
            'support_row_change': 'gem_support_initial_row_changed',
            'support_b_occupied': 'gem_support_initial_row_changed',
            'support_b_other_row': 'gem_support_initial_row_changed',
            'support_unknown_glow': 'gem_support_initial_socket_unverified',
            'support_capture_changed': 'gem_support_refresh_row_changed',
            'support_ocr_unavailable': 'gem_support_ocr_unavailable',
            'support_ocr_mismatch': 'gem_support_skill_mismatch',
            'support_ocr_refresh_changed': 'gem_support_post_ocr_row_changed',
        }
        if variant in target_refusals:
            assert data['holding_item'] is True and data['sprite_following'] and not data['target_empty']
            assert data['source_identity_verified'] is False and 'socket_region' not in data
            assert data['target_reason'] == target_refusals[variant]
            return
        bound = ('bound', 'bound_omitted_art', 'ownerless_repeat', 'bound_expired', 'bound_id_only', 'bound_scan_turnover')
        if variant in ('held', *bound, 'settle', 'settle_fringe', 'settle_blank_refresh'):
            assert data['holding_item'] is True and data['target_empty'] and data['icon_displacement'] == [200, 0]
            assert data['source_identity_verified'] is (variant in bound)
            assert 'fingerprint' not in data and data['archived_copy_fingerprint'] == sha256(COPY.encode()).hexdigest()
            if variant in ('settle', 'settle_fringe', 'settle_blank_refresh'):
                assert data['visual_settled'] is True
                assert data['visual_settle_reads'] == (2 if variant == 'settle_blank_refresh' else 1)
        elif variant == 'occupied':
            assert data['holding_item'] is None and data['sprite_following'] is True and not data['target_empty']
            assert data['uncertainty_reason'] == 'gem_motion_target_not_proved_empty'
        else:
            assert data['holding_item'] is None, data
            assert data['uncertainty_reason'] == {'stationary':'gem_motion_art_unverified', 'foreign':'gem_motion_art_unverified',
                                                  'ambiguous':'gem_motion_did_not_follow',
                                                  'forged_edges':'gem_motion_art_unverified',
                                                  'source_occupied':'gem_motion_source_not_empty'}[variant]

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('case', ['neighbor_occupied', 'wrong_skill', 'weak_ocr', 'socket_occupied', 'locked',
                                  'no_main', 'bad_row', 'changed_during_ocr', 'changed_on_refresh',
                                  'unverified_socket', 'mixed', 'policy_denied', 'bad_row_policy_denied'])
def test_gem_support_socket_checks_one_named_socket_without_input(case, monkeypatch):
    d = Desktop()
    d.lease.release(token=d.token)
    tick = time.get_clock_info('monotonic').resolution
    monkeypatch.setattr(control_state, 'time', SimpleNamespace(monotonic=lambda: time.monotonic()-tick))
    d.window.update(process='PathOfExileSteam.exe', rect=rect(-40, 0, 800, 225))
    d.regions_unoccluded = lambda *_: True
    d.pixels = np.zeros((225, 800, 3), dtype=np.uint8)
    d.cursor = (740, 200)
    sample = d.pixels[20:190, 20:771]
    paint_support_layout(sample, monkeypatch)
    if case == 'socket_occupied':
        sample[118:135, 305:341] = (15, 112, 42)
    elif case == 'locked':
        sample[101:149, 299:347] = 12
    elif case == 'no_main':
        sample[110:142, 76:108] = 12
    elif case in ('bad_row', 'bad_row_policy_denied'):
        sample[12:60, 8:32] ^= 1

    denied_ocr = case in ('policy_denied', 'bad_row_policy_denied')
    policy_calls = []
    if denied_ocr:
        allow = d.policy.allow_tool

        def policy(_self, name, args):
            if name == 'read_regions':
                policy_calls.append(name)
                return False
            return allow(name, args)

        monkeypatch.setattr(type(d.policy), 'allow_tool', policy)

    reads = 0

    def ocr(pixels, **_):
        nonlocal reads
        reads += 1
        assert not denied_ocr, 'denied OCR reached its backend'
        assert pixels.shape == (43, 225, 3)
        if case == 'changed_during_ocr':
            sample[123, 323] ^= 1
        return {'available': True, 'confidence': .40 if case == 'weak_ocr' else .85,
                'text': 'Wind Dancer' if case == 'wrong_skill' else 'Ghost Dance'}

    d.extra_backends = {'foreground_events': SimpleNamespace(generation=lambda: 1), 'region_ocr': ocr}

    async def scenario(observe, call):
        queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
        grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
        d.token = grant['data']['lease']['token']
        row = rect(20, 20, 751, 170)
        initial = (await observe())['frame_id']
        policy_calls.clear()
        if case == 'changed_on_refresh':
            sample[37, 400] ^= 1
        result, blocks = await call(
            'cursor_state', frame_id=initial, control_lease_token=d.token,
            gem_support_socket=dict(row=row, socket=5 if case == 'unverified_socket' else 2, skill='Ghost Dance'),
            keep_socket_diagnostic=True,
            **({'gem_empty_row': row} if case == 'mixed' else {}),
        )
        assert not d.events and not any(block.type == 'image' for block in blocks)
        data = result['data']
        if case == 'mixed':
            assert result['error'] == 'invalid_gem_motion_arguments'
        elif case == 'policy_denied':
            assert result['status'] == 'error' and result['error'] == 'policy_denied'
            assert policy_calls == ['read_regions']
        else:
            assert not data['input_sent'] and not data['transfer_authorized']
            if case == 'neighbor_occupied':
                assert data['target_empty'] is True and data['socket_region'] == rect(319, 121, 48, 48)
                diagnostic, images = await call('operation_results', frame_id=initial,
                                                control_lease_token=d.token, ref=data['diagnostic_ref'])
                assert diagnostic['status'] == 'ok' and images[0].type == 'image'
                import base64
                from io import BytesIO
                from PIL import Image
                assert Image.open(BytesIO(base64.b64decode(images[0].data))).size == (24, 24)
                before = reads
                review, _ = await call('cursor_state', frame_id=initial, control_lease_token=d.token,
                                       gem_support_sockets=dict(row=row, sockets=[5, 2, 1], skill='Ghost Dance'))
                assert reads == before + 1 and not d.events and not review['data']['transfer_authorized']
                sockets = review['data']['sockets']
                assert [(s['socket'], s['target_empty']) for s in sockets] == [(5, None), (2, True), (1, None)]
                assert sockets[1]['socket_region'] == data['socket_region']
                assert all('socket_region' not in s for s in (sockets[0], sockets[2]))
            else:
                assert data['target_empty'] is None and 'socket_region' not in data
                assert data['target_reason'] == {
                    'wrong_skill': 'gem_support_skill_mismatch',
                    'weak_ocr': 'gem_support_ocr_unconfirmed',
                    'no_main': 'gem_support_initial_row_incomplete',
                    'bad_row': 'gem_support_initial_geometry_unverified',
                    'bad_row_policy_denied': 'gem_support_initial_geometry_unverified',
                    'changed_during_ocr': 'gem_support_post_ocr_row_changed',
                    'changed_on_refresh': 'gem_support_refresh_row_changed',
                }.get(case, 'gem_support_initial_socket_unverified')
                if case == 'bad_row_policy_denied':
                    assert result['status'] == 'ok' and not policy_calls

    run(d, scenario, 'poe2')


@pytest.mark.parametrize(('mode', 'capture_count', 'ocr_count', 'outcome'), [
    ('stable', 2, 1, None),
    ('before', 4, 1, None),
    ('after', 4, 1, None),
    ('persistent', 2, 0, 'gem_support_refresh_row_changed'),
    ('replaced_on_confirmation', 3, 0, 'gem_support_refresh_row_changed'),
    ('deadline', 1, 0, 'gem_support_refresh_row_changed'),
    ('moved', 2, 0, 'cursor_moved'),
])
def test_support_socket_reconfirms_only_a_transient_peripheral_redraw(mode, capture_count, ocr_count, outcome, monkeypatch):
    d = Desktop()
    d.lease.release(token=d.token)
    tick = time.get_clock_info('monotonic').resolution
    monkeypatch.setattr(control_state, 'time', SimpleNamespace(monotonic=lambda: time.monotonic()-tick))
    d.window.update(process='PathOfExileSteam.exe', rect=rect(-40, 0, 800, 225))
    d.regions_unoccluded = lambda *_: True
    d.pixels = np.zeros((225, 800, 3), dtype=np.uint8)
    d.cursor = (740, 200)
    sample = d.pixels[20:190, 20:771]
    paint_support_layout(sample, monkeypatch)
    captures = []
    ocr_calls = []
    elapsed = 0.0

    def ocr(*_args, **_kwargs):
        ocr_calls.append(True)
        return {'available': True, 'confidence': .85, 'text': 'Ghost Dance'}

    d.extra_backends = {'foreground_events': SimpleNamespace(generation=lambda: 1), 'region_ocr': ocr}

    def pause(_seconds):
        nonlocal elapsed
        if mode == 'deadline':
            elapsed += 1.1

    d.sleep = pause
    monkeypatch.setattr(gem_socket, 'time', SimpleNamespace(monotonic=lambda: time.monotonic()+elapsed))
    record = d.capture

    def capture(**kwargs):
        captures.append(kwargs['region'])
        n = len(captures)
        fringe = ((n == 1 and mode not in ('stable', 'after')) or (n == 2 and mode in ('after', 'persistent')))
        if fringe:
            sample[158, 400] ^= 1
        if mode == 'replaced_on_confirmation' and n == 3:
            sample[120:138, 314:336] ^= 32
        if mode == 'moved' and n == 2:
            d.cursor = (739, 200)
        try:
            return record(**kwargs)
        finally:
            if fringe:
                sample[158, 400] ^= 1

    async def scenario(observe, call):
        queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
        grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
        d.token = grant['data']['lease']['token']
        initial = (await observe())['frame_id']
        d.capture = capture
        result, _ = await call('cursor_state', frame_id=initial, control_lease_token=d.token,
                               gem_support_socket=dict(row=rect(20, 20, 751, 170), socket=2, skill='Ghost Dance'))
        assert not d.events and len(captures) == capture_count and len(ocr_calls) == ocr_count
        if mode == 'moved':
            assert result['error'] == outcome
        else:
            data = result['data']
            assert data['input_sent'] is False and data['transfer_authorized'] is False
            if outcome is None:
                assert data['target_empty'] is True and data['socket_region'] == rect(319, 121, 48, 48)
            else:
                assert data['target_empty'] is None and data['target_reason'] == outcome

    run(d, scenario, 'poe2')


@pytest.mark.parametrize('case', [
    'empty', 'shifted', 'glow', 'filled_main', 'filled_flank', 'filled_support', 'filled_header',
    'wrong_panel', 'unrecognized_dark', 'occluded', 'changed', 'mixed_arguments',
])
def test_gem_empty_row_before_pickup(case, monkeypatch):
    d = Desktop()
    d.lease.release(token=d.token)
    tick = time.get_clock_info('monotonic').resolution
    monkeypatch.setattr(control_state, 'time', SimpleNamespace(monotonic=lambda: time.monotonic()-tick))
    d.window.update(process='PathOfExileSteam.exe', title='Path of Exile 2', rect=rect(-40, 0, 800, 225))
    d.extra_backends = {'foreground_events': SimpleNamespace(generation=lambda: 1)}
    d.regions_unoccluded = lambda *_: case != 'occluded'
    d.pixels = np.zeros((225, 800, 3), dtype=np.uint8)
    d.cursor = (740, 200)
    row = rect(20, 20, 751, 170)
    sample = d.pixels[20:190, 20:771]
    sample[:] = 9
    # Positive calibration fixture. The former darkness heuristic would
    # also accept this independently different dark centre with the same chrome.
    chrome = (
        ((8, 12, 32, 60), (15, 20, 21, 33, 37, 39, 29, 19, 50, 42, 67, 98, 27, 46, 98, 30, 49, 50)),
        ((680, 60, 728, 92), (20, 24, 22, 16, 12, 16, 18, 19, 17, 14, 12, 13, 7, 4, 4, 4, 4, 4, 4, 7, 5, 10, 11, 8)),
        ((158, 62, 222, 78), (35, 35, 35, 34, 33, 38, 38, 37, 22, 25, 25, 21, 21, 23, 22, 21)),
    )
    for (x, y, right, bottom), values in chrome:
        blocks = np.array(values, dtype=np.uint8).reshape((bottom-y)//8, (right-x)//8)
        sample[y:bottom, x:right] = blocks.repeat(8, axis=0).repeat(8, axis=1)[..., None]
    monkeypatch.setattr(cursor, '_EMPTY_GEM_ROW', {sha256(sample.tobytes()).hexdigest()})
    fringe = cursor._gem_row_stable_pixels(fringe=True)
    monkeypatch.setattr(cursor, '_GEM_ROW_FRINGE_CONTENT', sha256(sample[fringe].tobytes()).hexdigest())
    if case == 'shifted':
        sample[:] = np.roll(sample, -7, axis=0)
    elif case == 'glow':
        sample[166, 142] = 80
    elif case == 'unrecognized_dark':
        sample[120:132, 81:98] = (13, 15, 16)
    elif case == 'filled_main':
        sample[115:132, 80:104] = [24, 53, 71]
    elif case == 'filled_flank':
        sample[118:131, 70:75] = [30, 60, 47]
    elif case == 'filled_support':
        sample[110:117, 530:537] = 60
    elif case == 'filled_header':
        sample[26:33, 203:214] = 90
    elif case == 'wrong_panel':
        sample[:] = 9

    async def scenario(observe, call):
        queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
        grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
        d.token = grant['data']['lease']['token']
        frame = (await observe())['frame_id']
        if case == 'changed':
            sample[115:132, 80:104] = 85
        extra = {'source': row} if case == 'mixed_arguments' else {}
        result, blocks = await call('cursor_state', frame_id=frame, control_lease_token=d.token,
                                     gem_empty_row=row, **extra)
        assert not d.events and not any(block.type == 'image' for block in blocks)
        if case in ('occluded', 'mixed_arguments'):
            assert result['error'] == ('occluded' if case == 'occluded' else 'invalid_gem_motion_arguments')
        elif case in ('empty', 'glow'):
            assert result['data'] == dict(target_empty=True, input_sent=False, transfer_authorized=False)
        else:
            assert result['data'] == dict(target_empty=None, input_sent=False, transfer_authorized=False,
                                          uncertainty_reason='gem_motion_target_not_proved_empty')

    run(d, scenario, 'poe2')


def test_second_socket_rim_phases_require_exact_disk_and_correct_slot(monkeypatch):
    before = np.zeros((170, 751, 3), dtype=np.uint8)
    paint_support_layout(before, monkeypatch)
    held = before.copy()
    held[101, 305] += 2
    held[107, 299] += 1
    mask = gem_socket._socket_disk()
    phases = {sha256(frame[101:149, 299:347][mask].tobytes()).hexdigest() for frame in (before, held)}
    monkeypatch.setattr(gem_socket, "_SECOND_DISKS", phases)
    spec = gem_socket.SupportSocket(row=frames.Rectangle(**rect(0, 0, 751, 170)), socket=2, skill="Покров")
    assert gem_socket.same_held_support_row(before, held, spec)
    assert gem_socket.support_socket_geometry(held, spec) is None
    assert gem_socket._held_empty_style(held[101:149, 299:347], 1) is None
    for y, x in ((125, 323), (101, 305), (107, 299), (125, 216)):
        changed = held.copy()
        changed[y, x, 0] ^= 1
        assert not gem_socket.same_held_support_row(before, changed, spec)
