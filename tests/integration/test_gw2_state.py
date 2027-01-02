"""Binary MumbleLink fixtures and supervised, non-interactive MCP trials."""
from contextlib import contextmanager
import json
import math
import struct
from types import SimpleNamespace

import pytest

from tests.integration.test_checked_tools import Desktop, rect, run
from winact_mcp.backends import win32_probe
from winact_mcp.core.navigation import delta
from winact_mcp.extensions import gw2_state as link
from winact_mcp.policy import structured_result


def record(tick, pid=51, map_id=15, front=(0, 0, 1), mount=5):
    b = bytearray(1364)
    struct.pack_into('<II6f', b, 0, 2, tick, 1.25, 7, -4, *front)
    name = 'Guild Wars 2'.encode('utf-16-le')
    b[44:44+len(name)] = name
    struct.pack_into('<3f', b, 568, 1, 0, 0)
    identity = json.dumps(dict(name='private-character', profession=3, spec=70, uisz=2)).encode('utf-16-le')
    b[592:592+len(identity)] = identity
    struct.pack_into('<I', b, 1104, 48)
    struct.pack_into('<II', b, 1136, map_id, 5)
    struct.pack_into('<I', b, 1156, 0x79)
    struct.pack_into('<IB', b, 1188, pid, mount)
    return bytes(b)


def feed(monkeypatch, *frames):
    @contextmanager
    def mapping(_name, _size):
        i = 0

        def sample():
            nonlocal i
            value = frames[min(i//2, len(frames)-1)]
            i += 1
            return value
        yield sample
    monkeypatch.setattr(win32_probe, 'read_mapping', mapping)


def test_tick_rollover_map_change_and_redaction(monkeypatch):
    feed(monkeypatch, record(70, map_id=7), record(0xffffffff), record(0))
    s = link.read_state(51)
    assert s['tick'] == 0 and s['position'] == [1.25, 7, -4] and s['map_id'] == 15
    assert s['mount_index'] == 5 and s['profession'] == 3 and s['spec'] == 70 and s['ui_size'] == 2
    assert all(s[k] for k in ('game_focus', 'text_focus', 'map_open', 'in_combat', 'competitive'))
    assert s['camera_offset_deg'] == 90 and 'private-character' not in str(s)
    assert s['tick_changed_at'] == s['observed_at']
    feed(monkeypatch, record(1), record(2, front=(0, 1, 0)))
    s = link.read_state(51)
    assert s['avatar_heading'] is None and s['camera_offset_deg'] is None


@pytest.mark.parametrize('pid,expected', [(51, 'stale'), (52, 'target_mismatch')])
def test_no_coordinates_on_failure(monkeypatch, pid, expected):
    feed(monkeypatch, record(3))
    assert link.read_state(pid, 10) == {'status': expected}
    monkeypatch.setattr(win32_probe, 'read_mapping', lambda *_: (_ for _ in ()).throw(OSError()))
    assert link.read_state(pid) == {'status': 'unavailable'}


@pytest.mark.parametrize('code,reason', [(2, 'mapping_not_found'), (5, 'access_denied'), (99, 'mapping_unavailable')])
def test_probe_explains_mapping_failure_without_leaking_host_details(monkeypatch, code, reason):
    def fail(_name, _size):
        error = OSError('private host detail')
        error.winerror = code
        raise error

    monkeypatch.setattr(win32_probe, 'read_mapping', fail)
    monkeypatch.setattr(win32_probe.sys, 'platform', 'win32')
    assert link._read_state(51, 100, diagnostic=True) == {'status': 'unavailable', 'reason': reason}
    assert link.read_state(51) == {'status': 'unavailable'}


def readiness_apis(monkeypatch, windows, foreground, bounds, *, origins=None, enumerated=True):
    def enum_windows(visit, lparam):
        for hwnd in windows:
            if not visit(hwnd, lparam):
                return 0
        return enumerated

    def owner(hwnd, out):
        if windows[hwnd][0] is None:
            return 0
        out._obj.value = windows[hwnd][0]
        return 1

    def client_rect(hwnd, out):
        if hwnd not in bounds:
            return 0
        out._obj.left, out._obj.top, out._obj.right, out._obj.bottom = bounds[hwnd]
        return 1

    def client_to_screen(hwnd, out):
        if origins is None or hwnd not in origins:
            return 0
        out._obj.x, out._obj.y = origins[hwnd]
        return 1

    user = SimpleNamespace(
        EnumWindows=enum_windows,
        GetWindowThreadProcessId=owner,
        IsWindowVisible=lambda hwnd: windows[hwnd][1],
        IsIconic=lambda hwnd: windows[hwnd][2],
        GetClientRect=client_rect,
        GetForegroundWindow=lambda: foreground,
        ClientToScreen=client_to_screen,
    )
    ntdll = SimpleNamespace(wine_get_version=object())
    gdi = SimpleNamespace()

    def dll(name):
        return {'ntdll': ntdll, 'user32': user, 'gdi32': gdi}[name]

    monkeypatch.setattr(win32_probe.sys, 'platform', 'win32')
    monkeypatch.setattr(win32_probe.ctypes, 'WinDLL', dll, raising=False)
    monkeypatch.setattr(win32_probe.ctypes, 'WINFUNCTYPE', win32_probe.ctypes.CFUNCTYPE, raising=False)
    return user, gdi


def capture_apis(user, gdi, *, failure=None):
    calls = []

    def api(name, value):
        def invoke(*args):
            calls.append((name, *args))
            if name == failure:
                return 0
            if failure == 'BitBlt_error' and name == 'BitBlt':
                raise OSError('private host path')
            return value
        return invoke

    user.GetDC = api('GetDC', 5)
    user.ReleaseDC = api('ReleaseDC', 1)
    for name, value in (('CreateCompatibleDC', 6), ('CreateCompatibleBitmap', 7), ('SelectObject', 8),
                        ('BitBlt', 1), ('DeleteDC', 1), ('DeleteObject', 1)):
        setattr(gdi, name, api(name, value))
    return calls


def test_optional_readiness_checks_pid_and_redacts_telemetry(monkeypatch, capsys):
    hwnd = 0x100000001 if win32_probe.ctypes.sizeof(win32_probe.ctypes.c_void_p) == 8 else 1
    user, gdi = readiness_apis(monkeypatch,
                               {hwnd: (51, True, False), 2: (51, False, False), 3: (51, True, True),
                                4: (52, True, False)},
                               hwnd, {hwnd: (0, 0, 1000, 700)}, origins={hwnd: (-1430, 20)})
    context = 0x100000005 if win32_probe.ctypes.sizeof(win32_probe.ctypes.c_void_p) == 8 else 5
    user.GetDpiForWindow = lambda handle: {hwnd: 144}[handle]
    user.GetWindowDpiAwarenessContext = lambda handle: {hwnd: context}[handle]
    user.GetThreadDpiAwarenessContext = lambda: 9
    user.GetAwarenessFromDpiAwarenessContext = lambda handle: {context: 2, 9: 0}[handle]

    def unexpected(*args):
        pytest.fail('readiness sent input or read back the bitmap')

    user.SendInput = gdi.GetDIBits = unexpected
    calls = capture_apis(user, gdi)
    feed(monkeypatch, record(0xffffffff), record(0))
    assert link._main(['--readiness', '51']) == 0
    assert json.loads(capsys.readouterr().out) == {
        'platform': 'windows_python',
        'wine': True,
        'window': {'visible': True, 'client_size': [1000, 700], 'client_origin': [-1430, 20], 'foreground': True},
        'dpi': {'window_dpi': 144, 'window_awareness': 'per_monitor', 'probe_awareness': 'unaware'},
        'capture': {'gdi_api_available': True, 'gdi_blit_1x1': True, 'content_verified': False},
        'input': {'send_input_available': True, 'delivery_verified': False},
        'mumblelink': {'status': 'ok', 'tick': 0},
    }
    assert calls == [
        ('GetDC', hwnd), ('CreateCompatibleDC', 5), ('CreateCompatibleBitmap', 5, 1, 1), ('SelectObject', 6, 7),
        ('BitBlt', 6, 0, 0, 1, 1, 5, 0, 0, 0x00CC0020),
        ('DeleteDC', 6), ('DeleteObject', 7), ('ReleaseDC', hwnd, 5),
    ]


def test_default_probe_keeps_legacy_output_without_window_queries(monkeypatch, capsys):
    def unexpected_dll(*args):
        pytest.fail('legacy probe queried desktop APIs')

    monkeypatch.setattr(win32_probe.ctypes, 'WinDLL', unexpected_dll, raising=False)
    feed(monkeypatch, record(3), record(4))
    assert link._main(['51']) == 0
    assert json.loads(capsys.readouterr().out) == {'status': 'ok', 'process_id': 51, 'tick': 4, 'map_id': 15}


@pytest.mark.parametrize('windows,foreground,bounds,enumerated,expected', [
    ({1: (52, True, False), 2: (51, False, False), 3: (51, True, True)}, 1, {}, True,
     (False, None, False)),
    ({1: (51, True, False), 2: (52, True, False)}, 2, {1: (0, 0, 800, 600)}, True,
     (True, [800, 600], False)),
    ({1: (51, True, False), 2: (51, True, False)}, 1, {1: (0, 0, 800, 600)}, True,
     (True, None, True)),
    ({1: (None, True, False)}, 1, {}, True, (None, None, None)),
    ({1: (51, True, False), 2: (None, True, False)}, 0, {1: (0, 0, 800, 600)}, True,
     (True, None, None)),
    ({1: (51, True, False)}, 0, {}, True, (True, None, None)),
    ({1: (51, True, False)}, 0, {1: (0, 0, 800, 0)}, True, (True, None, None)),
    ({1: (51, True, False)}, 1, {1: (0, 0, 800, 600)}, False, (None, None, True)),
])
def test_window_readiness_preserves_independent_unknowns(
        monkeypatch, windows, foreground, bounds, enumerated, expected):
    user, _ = readiness_apis(monkeypatch, windows, foreground, bounds, enumerated=enumerated)
    actual, _, _ = win32_probe._window_probe(user, 51)
    assert actual == dict(zip(('visible', 'client_size', 'foreground'), expected), client_origin=None)


@pytest.mark.parametrize('other_pid,other_visible', [(52, True), (51, False), (51, True)])
def test_readiness_skips_capture_without_unique_foreground_client(monkeypatch, other_pid, other_visible):
    user, gdi = readiness_apis(monkeypatch, {1: (51, True, False), 2: (other_pid, other_visible, False)},
                               2, {1: (0, 0, 800, 600)})
    calls = capture_apis(user, gdi)
    result = win32_probe.readiness_probe(51)
    assert result['window']['foreground'] is (other_pid == 51)
    assert result['capture'] == {'gdi_api_available': True, 'gdi_blit_1x1': None, 'content_verified': False}
    assert not calls


@pytest.mark.parametrize('failure,cleanup', [
    ('GetDC', []),
    ('CreateCompatibleDC', [('ReleaseDC', 1, 5)]),
    ('CreateCompatibleBitmap', [('DeleteDC', 6), ('ReleaseDC', 1, 5)]),
    ('SelectObject', [('DeleteDC', 6), ('DeleteObject', 7), ('ReleaseDC', 1, 5)]),
    ('BitBlt', [('DeleteDC', 6), ('DeleteObject', 7), ('ReleaseDC', 1, 5)]),
    ('BitBlt_error', [('DeleteDC', 6), ('DeleteObject', 7), ('ReleaseDC', 1, 5)]),
])
def test_readiness_distinguishes_capture_failure_from_api_availability(monkeypatch, failure, cleanup):
    user, gdi = readiness_apis(monkeypatch, {1: (51, True, False)}, 1, {1: (0, 0, 800, 600)})
    calls = capture_apis(user, gdi, failure=failure)
    result = win32_probe.readiness_probe(51)
    assert result['capture'] == {'gdi_api_available': True, 'gdi_blit_1x1': False, 'content_verified': False}
    assert [call for call in calls if call[0] in ('DeleteDC', 'DeleteObject', 'ReleaseDC')] == cleanup


def test_readiness_preserves_independent_diagnostics_with_missing_exports(monkeypatch):
    user, _ = readiness_apis(monkeypatch, {1: (51, True, False)}, 1, {}, origins={1: (0, 0)})
    user.GetDpiForWindow = lambda hwnd: 0
    user.GetThreadDpiAwarenessContext = lambda: 9
    user.GetAwarenessFromDpiAwarenessContext = lambda context: 1
    result = win32_probe.readiness_probe(51)
    assert result['window'] == {'visible': True, 'client_size': None, 'client_origin': [0, 0], 'foreground': True}
    assert result['dpi'] == {'window_dpi': None, 'window_awareness': None, 'probe_awareness': 'system'}
    assert result['capture'] == {'gdi_api_available': False, 'gdi_blit_1x1': None, 'content_verified': False}
    assert result['input'] == {'send_input_available': False, 'delivery_verified': False}


@pytest.mark.parametrize('platform,wine', [('linux', None), ('win32', False), ('win32', None)])
def test_readiness_keeps_wine_separate_from_loading_and_unavailable_window(monkeypatch, capsys, platform, wine):
    def dll(name):
        if name == 'ntdll' and wine is False:
            return SimpleNamespace()
        raise OSError('private host path')

    monkeypatch.setattr(win32_probe.sys, 'platform', platform)
    monkeypatch.setattr(win32_probe.ctypes, 'WinDLL', dll, raising=False)
    feed(monkeypatch, record(3, map_id=0), record(4, map_id=0))
    assert link._main(['51', '--readiness']) == 1
    captured = capsys.readouterr()
    assert not captured.err
    assert json.loads(captured.out) == {
        'platform': 'windows_python' if platform == 'win32' else 'non_windows_python',
        'wine': wine,
        'window': {'visible': None, 'client_size': None, 'client_origin': None, 'foreground': None},
        'dpi': {'window_dpi': None, 'window_awareness': None, 'probe_awareness': None},
        'capture': {'gdi_api_available': None, 'gdi_blit_1x1': None, 'content_verified': False},
        'input': {'send_input_available': None, 'delivery_verified': False},
        'mumblelink': {'status': 'loading', 'tick': 4},
    }


def test_readiness_does_not_expose_mismatched_mapping_tick(monkeypatch, capsys):
    readiness_apis(monkeypatch, {}, 0, {})
    feed(monkeypatch, record(938, pid=52))
    assert link._main(['51', '--readiness']) == 1
    assert json.loads(capsys.readouterr().out)['mumblelink'] == {'status': 'target_mismatch', 'tick': None}


def test_probe_errors_do_not_echo_invalid_values(capsys):
    with pytest.raises(SystemExit) as error:
        link._main(['private-host-path'])
    assert error.value.code == 2
    assert 'private-host-path' not in capsys.readouterr().err


def state(i, heading=0, camera=0, position=(0, 0, 0), mount=0):
    return dict(status='ok', process_id=51, map_id=15, tick=i, observed_at=i, position=position,
                avatar_heading=heading, camera_heading=camera, mount_index=mount, game_focus=True,
                in_combat=False, competitive=False, map_open=False, text_focus=False)


@pytest.mark.parametrize('angle,x,z', [(45, 1, 1), (-45, -1, 1), (90, 1, 0), (-90, -1, 0), (180, 0, -1)])
@pytest.mark.parametrize('mount', [0, 5, 8])
def test_turn_requires_actual_step(angle, x, z, mount):
    assert delta(359, 1) == 2
    a, b, c = state(1, mount=mount), state(2, angle, mount=mount), state(3, angle, position=(x, 0, z), mount=mount)
    assert link.measure_turn(a, b, c, angle)['verified']
    for change in [dict(tick=2), dict(position=(0, 0, 0)), dict(map_id=1), dict(mount_index=7),
                   dict(position=(-x, 0, -z)), dict(in_combat=True)]:
        assert not link.measure_turn(a, b, {**c, **change}, angle)['verified']
    camera = link.measure_turn(a, {**b, 'avatar_heading': 0, 'camera_heading': angle}, c, angle)
    assert not camera['verified'] and camera['camera_only']


def test_turn_diagnoses_translation_without_assuming_key_bindings():
    before = state(1, 90)
    turned = state(2, 90, 45, position=(0, 0, -1.25))
    result = link.measure_turn(before, turned, None, 45)
    assert result['motion'] == 'lateral_drift' and result['lateral_m'] == pytest.approx(1.25)
    assert not result['camera_only'] and not result['verified']
    assert link.measure_turn(before, state(2, 90), None, 45)['motion'] == 'no_rotation'
    assert link.measure_turn(before, state(2, 90, 45), None, 45)['motion'] == 'camera_only'


def test_turn_checks_absolute_course_and_tick_wrap():
    before = {**state(1, 359), 'tick': 0xffffffff}
    turned = {**state(2, 48), 'tick': 0}
    def step(degrees):
        angle = math.radians(degrees)
        return {**state(3, degrees, position=(math.sin(angle), 0, math.cos(angle))), 'tick': 1}

    result = link.measure_turn(before, turned, step(52), 45)
    assert result['target_error_deg'] == pytest.approx(8) and not result['verified']
    assert link.measure_turn(before, turned, step(45), 45)['verified']
    assert link.measure_turn(before, turned, {**step(45), 'tick': 0xfffffffe}, 45)['status'] == 'stale'
    assert link.measure_turn(before, {**turned, 'avatar_heading': 1}, None, 45)['avatar_delta_deg'] == 2


def test_live_call_sequence_returns_crops_without_input(monkeypatch):
    from winact_mcp.tools import gw2
    d = Desktop()
    d.window['process'] = 'Gw2-64.exe'
    d.regions_unoccluded = lambda *_: True
    samples = iter([state(1), state(2, 90), state(3, 90, position=(1, 0, 0)), state(4),
                    state(5, position=(1, 0, 0)), {**state(6), 'map_id': 9}])
    monkeypatch.setattr(gw2, 'read_state', lambda *_: next(samples))

    async def scenario(observe, call):
        trial = None
        for phase in ('before', 'turned', 'stepped'):
            result, blocks = await call('gw2_turn_sample', hwnd=10, pid=51, region=rect(0, 0, 10, 10),
                                        phase=phase, method='mouse', requested_deg=90, camera_mode='action', trial_id=trial)
            assert result['status'] == 'ok' and blocks[0].type == 'image', result
            trial = result['data']['trial_id']
            if phase == 'turned':
                assert result['data']['measurement']['motion'] == 'avatar_turn'
                assert not result['data']['measurement']['verified']
        assert result['data']['measurement']['verified']
        for expected in (None, [1, 0, 0], None):
            result, _ = await call('gw2_state', pid=51)
            assert result['data'].get('displacement_m') == expected
        assert d.events == []
    run(d, scenario, 'gw2')


def test_skyscale_motion_separates_vertical_change_from_course(monkeypatch):
    from winact_mcp.tools import gw2

    samples = iter([state(1), state(2, mount=8), state(3, mount=8, position=(0, 4, 0)),
                    state(4, mount=8, position=(-3, 0, 0)), state(5, mount=8, position=(-3, 0, 0)),
                    state(9, mount=8), {**state(10, mount=8), 'map_open': True}, state(11, mount=8),
                    state(12, mount=8), {**state(13, mount=8), 'map_id': 22}])
    monkeypatch.setattr(gw2, 'read_state', lambda *_: next(samples))

    async def scenario(observe, call):
        async def sample():
            result, _ = await call('gw2_state', pid=51, response_mode='minimal')
            assert result['status'] == 'ok'
            return result['data'].get('skyscale_motion')

        assert await sample() is None
        assert await sample() is None  # mounting is not a climb
        climb = await sample()
        assert climb['motion'] == 'ascending' and climb['rise_m'] == 4 and climb['course_deg'] is None
        travel = await sample()
        assert travel['motion'] == 'moving' and travel['course_deg'] == 270
        assert (travel['rise_m'], travel['horizontal_m'], travel['distance_m']) == (-4, 3, 5)
        stationary = await sample()
        assert stationary['motion'] == 'stationary'
        assert stationary['distance_m'] == 0 and stationary['course_deg'] is None
        assert await sample() is None  # long gap
        assert await sample() is None  # map open
        assert await sample() is None  # first usable sample after closing
        assert await sample() == stationary
        assert await sample() is None  # different map

    run(Desktop(), scenario, 'gw2')


@pytest.mark.parametrize(('start', 'end', 'camera', 'movement', 'motion', 'turn', 'offset'), [
    (25.56959, 332.76959, 213.34665, [0, 0, 0], 'turning', -52.8, None),
    (332.76959, 213.35208, 213.34665, [-4.24, -1.48, -5.57], 'moving', -119.42, 3.93),
    (359, 1, 359, [0, 0, 0], 'turning', 2, None),
    (20, 20, 110, [0, 0, 0], 'stationary', 0, None),
    (1, 1, 110, [0, 0, 0.622], 'moving', 0, -1),
    (20, 20, None, [0.016, -5.784, 0], 'descending', 0, None),
    (20, None, 110, [0, 0, 0], 'unknown', None, None),
])
def test_skyscale_body_rotation_is_not_camera_motion(start, end, camera, movement, motion, turn, offset):
    before = state(1, start, start, mount=8)
    after = dict(state(2, end, camera, position=movement, mount=8), displacement_m=movement)
    measured = link.skyscale_motion(before, after)
    assert measured['motion'] == motion
    assert measured['turn_deg'] == turn and measured['course_offset_deg'] == offset
    assert (measured['course_deg'] is not None) == (motion == 'moving')


def test_minimal_telemetry_keeps_unknown_course_and_focus_flags(monkeypatch):
    async def scenario(observe, call):
        feed(monkeypatch, record(1), record(2, front=(0, 1, 0)))
        result, _ = await call('gw2_state', pid=51, response_mode='minimal')
        data = result['data']
        assert data['avatar_heading'] is None and data['position'] == [1.25, 7, -4]
        assert data['in_combat'] and data['text_focus'] and data['competitive']
        assert 'avatar_front' not in data and 'camera_front' not in data
        feed(monkeypatch, record(3), record(4))
        full, _ = await call('gw2_state', pid=51, response_mode='full')
        assert full['data']['camera_front'] == [1, 0, 0]
        assert full['data']['displacement_m'] == [0, 0, 0]
        feed(monkeypatch, record(5, pid=52))
        failed, _ = await call('gw2_state', pid=51, response_mode='minimal')
        assert failed['error'] == 'target_mismatch' and 'position' not in failed['data']

    run(Desktop(), scenario, 'gw2')


def test_steam_launch_single_attempt(monkeypatch, tmp_path):
    from winact_mcp.tools import gw2
    from winact_mcp.tools.context import ToolContext
    exe = tmp_path / 'Steam.exe'
    exe.touch()
    calls = []
    ctx = ToolContext(config={'launch_app': {'allowed_targets': [str(exe)]}})
    from winact_mcp.runtime import RuntimePolicy
    ctx.policy = RuntimePolicy(input_enabled=True)
    launch = gw2.tool_handlers(ctx)['gw2_launch']
    monkeypatch.setattr(gw2, 'client_running', lambda _: True)
    assert launch().error and launch(True).data['status'] == 'already_running'
    monkeypatch.setattr(gw2, 'client_running', lambda _: False)

    def request(ctx, target, args, force):
        calls.append((target, args, force))
        return structured_result('launch_app', {'launched': True})
    monkeypatch.setattr(gw2.windows, 'launch_app', request)
    assert launch(True).data['ready'] is None
    assert launch(True).error == 'previous_launch_unconfirmed'
    assert calls == [(str(exe), ['-applaunch', '1284210'], True)]
