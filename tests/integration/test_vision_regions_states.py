"""Read-only OCR, visual calibration and guarded sequences on a deterministic desktop."""

import base64
from io import BytesIO

from PIL import Image
import pytest

from tests.integration.test_checked_sequences import Buttons
from tests.integration.test_checked_tools import Desktop, EFFECT, GUARD, rect, run
from winact_mcp.core.vision_state import StableCondition, StateProbe
from winact_mcp.ocr.reading import parse_value
from winact_mcp.state.frames import Rectangle
from winact_mcp.tools.context import ToolContext


def _ocr(text, confidence=.99):
    return dict(available=True, backend='fixture', text=text, confidence=confidence)


@pytest.mark.parametrize(('text', 'kind', 'value'), [
    ('153\u202f270', 'number', 153270), ('0', 'number', 0), ('−12,5 %', 'percent', -12.5),
    ('37 / 54', 'fraction', {'numerator': 37, 'denominator': 54}), ('37/0', 'fraction', None),
    ('O', 'number', None), ('75', 'percent', None), ('12 34', 'number', None),
])
def test_numeric_read_does_not_guess(text, kind, value):
    assert parse_value(text, kind) == value


def test_read_regions_returns_only_uncertain_crop_and_no_action_authorization(monkeypatch):
    original = ToolContext.check_policy
    d = Desktop()

    # Inject through the context's existing test-desktop construction path.
    def policy(context, name, arguments):
        if name == 'read_regions':
            context.backends['region_ocr'] = lambda pixels, **_: (
                _ocr('153\u202f270') if pixels[0, 0, 0] == 144 else _ocr('10', .55)
            )
        return original(context, name, arguments)

    monkeypatch.setattr(ToolContext, 'check_policy', policy)

    async def scenario(observe, call):
        result, blocks = await call('read_regions', hwnd=10, control_lease_token=d.token, regions=[
            dict(id='gold', kind='number', **rect(4, 8)), dict(id='mana', kind='number', **rect(8, 8, 2, 3)),
        ])
        data = result['data']
        gold, mana = data['regions']
        assert gold['value'] == 153270 and 'image_index' not in gold
        assert mana['value'] is None and mana['region'] == rect(8, 8, 2, 3)
        images = [block for block in blocks if block.type == 'image']
        assert len(images) == 1 and mana['image_index'] == 0
        assert Image.open(BytesIO(base64.b64decode(images[0].data))).size == (2, 3)
        assert 'frame_id' not in data and not d.events

    run(d, scenario)


def test_named_region_recalibrates_and_never_reuses_previous_location(monkeypatch):
    original = ToolContext.check_policy
    d = Desktop()
    x = 2
    visible = True

    def policy(context, name, arguments):
        if name == 'read_regions':
            context.backends['region_ocr_layout'] = lambda pixels, **_: (
                [('Gold: 1 244', Rectangle(**rect(x, 3, 8, 3)))] if visible else []
            )
            context.backends['region_ocr'] = lambda pixels, **_: _ocr('Gold: 1 244')
        return original(context, name, arguments)

    monkeypatch.setattr(ToolContext, 'check_policy', policy)

    async def scenario(observe, call):
        nonlocal x, visible

        async def read():
            result, _ = await call('read_regions', hwnd=10, control_lease_token=d.token,
                                   regions=['poe2.inventory.gold'])
            return result['data']['regions'][0]

        first = await read()
        assert first['value'] == 1244 and first['region']['left'] == 1
        x = 20
        d.dpi = 120
        second = await read()
        assert second['value'] == 1244 and second['region']['left'] == 19
        visible = False
        missing = await read()
        assert missing['status'] == 'not_calibrated' and missing['region'] is None and missing['value'] is None

    run(d, scenario)


@pytest.mark.parametrize('cold_text', ['75%', '7596'])
def test_named_resistances_only_confirm_values_in_their_own_cells(monkeypatch, cold_text):
    from winact_mcp.core import vision
    from winact_mcp.core.vision_calibration import NamedRegion

    desktop = Desktop()
    labels = ('fire', 'cold', 'lightning', 'chaos')
    fields = {key: Rectangle(**rect(2 + 4*i, 6, 3, 3)) for i, key in enumerate(labels)}
    location = NamedRegion(Rectangle(**rect(1, 5, 18, 6)), fields)
    monkeypatch.setattr(vision, 'calibrate_named', lambda *_: {'poe2.character.resistances': location})
    for i, field in enumerate(fields.values()):
        desktop.pixels[field.top, field.left, :] = i + 1

    def provider(pixels, *, language, kind):
        assert kind == 'percent'
        return _ocr(('75%', cold_text, '75%', '18%')[int(pixels[0, 0, 0]) - 1])

    desktop.extra_backends = {'region_ocr': provider}

    async def scenario(observe, call):
        result, _ = await call('read_regions', hwnd=10, control_lease_token=desktop.token,
                               regions=['poe2.character.resistances'], include_uncertain_images=False)
        row, = result['data']['regions']
        cold = 75 if cold_text == '75%' else None
        assert {key: value['value'] for key, value in row['fields'].items()} == {
            'fire': 75, 'cold': cold, 'lightning': 75, 'chaos': 18}
        assert row['status'] == ('confirmed' if cold is not None else 'uncertain')
        assert (row['value'] is not None) == (cold is not None)

    run(desktop, scenario)


@pytest.mark.parametrize(('cell', 'row', 'expected'), [
    ('', 'Осталось очков: 0', 0),
    ('2', 'Осталось очков: 0', None),
    ('', 'Набор оружия: 24', None),
    ('', 'Осталось очков: 0 Набор оружия: 24', None),
])
def test_passive_points_require_the_current_numeric_cell_or_exact_label(monkeypatch, cell, row, expected):
    from winact_mcp.core import vision
    from winact_mcp.core.vision_calibration import NamedRegion

    desktop = Desktop()
    location = NamedRegion(Rectangle(**rect(1, 5, 18, 6)), {'points': Rectangle(**rect(13, 6, 3, 3))})
    monkeypatch.setattr(vision, 'calibrate_named', lambda *_: {'poe2.passives.points': location})
    desktop.extra_backends = {'region_ocr': lambda _, *, language, kind: (
        _ocr(cell, .4) if kind == 'number' else _ocr(row))}

    async def scenario(observe, call):
        result, _ = await call('read_regions', hwnd=10, control_lease_token=desktop.token,
                               regions=['poe2.passives.points'], include_uncertain_images=False)
        value, = result['data']['regions']
        assert value['value'] == expected
        assert value['status'] == ('uncertain' if expected is None else 'confirmed')

    run(desktop, scenario)


def _signature(kind, level, box=EFFECT):
    rgb = [level] * 3 if isinstance(level, int) else list(level)
    return {'kind': kind, 'region': box, 'samples': [{'x': x, 'y': x, 'rgb': rgb} for x in (0, 2)]}


@pytest.mark.parametrize('initial, expected, error', [(0, 'ok', None), (30, 'skipped', None), (50, 'error', 'precondition_not_confirmed')])
def test_guarded_checkbox_only_sends_input_when_the_expected_source_state_is_known(initial, expected, error):
    d = Buttons()
    d.pixels[8:12, 24:28] = initial

    async def scenario(observe, call):
        data, _ = await call('action_sequence', **d.args(await observe(), 'strict'), stop_on_error=False, actions=[
            dict(type='click', x=25, y=9, when=_signature('checkbox', 0),
                 verify_state=_signature('checkbox', 30), timeout_ms=0, skip_if_satisfied=True),
        ])
        assert data.get('error') == error
        assert data['data']['steps'][0]['status'] == expected
        assert len(d.events) == (1 if initial == 0 else 0)
        assert (d.pixels[8:12, 24:28] == (30 if initial == 0 else initial)).all()

    run(d, scenario)


def test_satisfied_checkbox_does_not_skip_on_the_wrong_panel():
    d = Buttons()
    d.pixels[8:12, 24:28] = 30

    async def scenario(observe, call):
        frame = await observe()
        d.pixels[0:4, 0:4] = 88
        result, _ = await call('action_sequence', **d.args(frame, 'strict'), guard=GUARD, actions=[
            dict(type='click', x=25, y=9, when=_signature('checkbox', 0),
                 verify_state=_signature('checkbox', 30), timeout_ms=0, skip_if_satisfied=True),
        ])
        assert result['error'] == 'guard_changed'
        assert not result['data']['effect_verified'] and not d.events

    run(d, scenario)


def test_sequence_rejects_over_budget_visual_checks_before_sending_input():
    d = Buttons()

    async def scenario(observe, call):
        result, _ = await call('action_sequence', **d.args(await observe(), 'strict'), actions=[
            dict(type='click', x=25, y=9, effect=EFFECT, timeout_ms=5000),
            dict(type='click', x=25, y=9, verify_state=_signature('checkbox', 30), timeout_ms=5000),
            dict(type='check_state', condition=_signature('panel', 30), timeout_ms=5000),
            dict(type='wait', ms=1),
        ])
        assert result['error'] == 'sequence_too_long' and not d.events

    run(d, scenario)


def test_semantic_mismatch_stops_following_inputs_even_in_continue_mode():
    d = Buttons()

    async def scenario(observe, call):
        result, _ = await call('action_sequence', **d.args(await observe()), stop_on_error=False, actions=[
            dict(type='check_state', condition=_signature('panel', 55)), dict(type='click', x=25, y=9),
        ])
        assert result['error'] == 'state_not_confirmed' and not d.events
        assert result['data']['steps'][0]['state']['state'] == 'mismatch'

    run(d, scenario)


def test_wait_for_state_polls_until_visible_and_timeout_never_sends_input():
    d = Desktop()

    async def scenario(observe, call):
        result, _ = await call('wait_for_state', hwnd=10, condition=_signature('tooltip', (20, 40, 60)),
                               control_lease_token=d.token, timeout_ms=800, poll_ms=50)
        assert result['status'] == 'ok' and result['data']['samples'] == 3 and not d.events
        result, _ = await call('wait_for_state', hwnd=10, condition=_signature('loading', 255),
                               control_lease_token=d.token, timeout_ms=0)
        assert result['error'] == 'state_timeout' and result['data']['samples'] == 1 and not d.events

    run(d, scenario)


def test_stability_timer_resets_after_content_changes():
    d = Desktop()
    probe = StateProbe(StableCondition(kind='stable', region=Rectangle(**EFFECT), stable_ms=150))
    unchanged = d.pixels[8:12, 24:28].copy()
    changed = unchanged + 30
    context = ToolContext()
    assert probe.evaluate(context, unchanged, 0) is False
    assert probe.evaluate(context, changed, .12) is False
    assert probe.evaluate(context, changed, .21) is False
    assert probe.evaluate(context, changed, .30) is True


def test_number_wait_keeps_first_confirmed_baseline_across_uncertain_samples(monkeypatch):
    original = ToolContext.check_policy
    d = Desktop()
    attempts = 0

    def recognize(pixels, **kwargs):
        nonlocal attempts
        attempts += 1
        return (_ocr('24%', .4) if attempts == 2 else _ocr(f'{int(pixels[0, 0, 0])}%'))

    def policy(context, name, arguments):
        if name == 'wait_for_state':
            context.backends['region_ocr'] = recognize
        return original(context, name, arguments)

    monkeypatch.setattr(ToolContext, 'check_policy', policy)

    async def scenario(observe, call):
        if_ready, _ = await call('wait_for_state', hwnd=10, control_lease_token=d.token, timeout_ms=800, poll_ms=50,
                                 condition=dict(kind='number', region=EFFECT, comparison='changed', format='percent'))
        assert if_ready['data']['matched'] and attempts == 3
        assert d.events == []
        result, _ = await call('wait_for_state', hwnd=10, control_lease_token=d.token, timeout_ms=0,
                               condition=dict(kind='number', region=EFFECT, comparison='equals', value=20,
                                              format='percent'))
        assert result['data']['matched']

    run(d, scenario)


def test_sequence_rechecks_visual_evidence_after_pointer_move():
    class HoverChangesPanel(Buttons):
        def move_to(self, x, y, duration):
            super().move_to(x, y, duration)
            self.pixels[8:12, 24:28] = 51

    d = HoverChangesPanel()

    async def scenario(observe, call):
        result, _ = await call('action_sequence', **d.args(await observe(), 'strict'), actions=[
            dict(type='click', x=6, y=9, when=_signature('panel', 0)),
        ])
        assert result['error'] == 'guard_changed'
        assert not result['data']['input_sent'] and not d.events

    run(d, scenario)
