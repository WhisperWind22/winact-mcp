import numpy as np
import pytest

from winact_mcp.core import item_evidence
from winact_mcp.ocr import reading
from winact_mcp.tools.context import ToolContext


@pytest.mark.parametrize(('kind', 'samples', 'expected'), [
    ('number', ('1 448', '1448'), 1448),
    ('fraction', ('1 385 / 1 448', '1385/1448'), {'numerator': 1385, 'denominator': 1448}),
    ('fraction', ('1 38/1448', '138/1448'), None),
    ('fraction', ('477/0', '477/0'), None),
    ('text', ('Умения', 'умения'), 'Умения'),
    ('percent', ('75 %', '75%'), 75),
    ('percent', ('75%', '7596'), None),
    ('percent', ('180/0', '180/0'), None),
    ('percent', ('18%', '19%'), None),
])
def test_native_small_crop_needs_two_matching_readable_renderings(monkeypatch, kind, samples, expected):
    # Native backend contract: simulate the OCR engine's output for each
    # rendering, and leave the native preprocessing and confirmation in play.
    pixels = np.full((29, 51, 3), 19, dtype=np.uint8)
    pixels[9:22, 12:35, 1] = 159
    inputs = []

    def recognize(gray, russian, *, timeout):
        assert russian == (kind != 'percent')
        if len(inputs) < 2:
            assert gray.shape[0] >= 58 and gray.shape[1] >= 102
        inputs.append(gray)
        return samples[len(inputs) - 1] if len(inputs) <= 2 else ''

    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    result = reading.read_crop(ctx, pixels, kind=kind, language='en' if kind == 'percent' else 'ru')
    assert not np.array_equal(*inputs[:2])
    assert result.value == expected
    assert result.status == ('uncertain' if expected is None else 'confirmed')


def test_native_tooltip_does_not_confirm_a_moved_name_property_boundary(monkeypatch):
    responses = iter(('Кольцо\nЗащита +5', 'Кольцо Защита\n+5'))
    monkeypatch.setattr(item_evidence, '_read_crop', lambda *a, **kw: next(responses))
    pixels = np.zeros((80, 130, 3), dtype=np.uint8)
    pixels[10:40, 5:40] = 140

    assert reading._native(pixels, 'ru', 'text', None, preserve_lines=True)['confidence'] < .8


@pytest.mark.parametrize(('russian', 'confirmed'), [('7596', True), ('76%', False)])
def test_native_russian_percent_requires_literals_and_vetoes_conflicts(monkeypatch, russian, confirmed):
    # Russian OCR can read the strokes of '%' as digits. Recover only if a
    # second recognizer reads the literal sign twice, not by rewriting digits.
    def recognize(gray, ru, *, timeout):
        if ru:
            return russian
        return '75%' if gray.shape[0] > 80 else next(english)

    english = iter(('7596', '75%'))
    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    pixels = np.zeros((29, 51, 3), dtype=np.uint8)
    pixels[8:20, 5:40] = 140

    result = reading._native(pixels, 'ru', 'percent', None)
    assert result['text'] == '75%'
    assert (result['confidence'] >= .8) is confirmed


@pytest.mark.parametrize(('symbol', 'expected'), [('percent', 18), ('literal_0/0', None), ('plain', None)])
def test_percent_fallback_proves_unit_from_pixels_without_rewriting_ocr(monkeypatch, symbol, expected):
    pixels = np.full((25, 60, 3), 30, dtype=np.uint8)
    pixels[3:17, 8:11] = 200
    pixels[3:17, 15:23] = 200

    def loop(y, x, h, w):
        pixels[y:y+h, x:x+w] = 200
        pixels[y+1:y+h-1, x+1:x+w-1] = 30

    if symbol == 'percent':
        for y in range(3, 17):
            pixels[y, 31 + (16-y)*2//3] = 200
        loop(3, 30, 5, 5)
        loop(12, 38, 5, 5)
    elif symbol == 'literal_0/0':
        loop(3, 30, 14, 5)
        for y in range(3, 17):
            pixels[y, 37 + (16-y)//3] = 200
        loop(3, 45, 14, 5)

    monkeypatch.setattr(item_evidence, '_read_crop', lambda gray, *a, **kw: '18' if gray.shape[1] < 100 else '180/0')
    ctx = ToolContext(backends={'region_ocr': lambda p, **kw: reading._native(p, deadline=None, **kw)})
    assert reading.read_crop(ctx, pixels, kind='percent', language='ru').value == expected


@pytest.mark.parametrize(('alternate', 'confirmed'), [('Герой', True), ('Терой', False)])
def test_native_corroborates_dark_heading_ink_without_lowering_threshold(monkeypatch, alternate, confirmed):
    pixels = np.full((30, 100, 3), (235, 190, 102), dtype=np.uint8)
    pixels[8:24, 24:74] = (25, 14, 6)
    calls = []

    def recognize(gray, *_a, **_kw):
        if not calls:
            assert gray[27, 75] < gray[27, 36]
        else:
            assert gray[27, 75] > gray[27, 36]
        calls.append(gray)
        return 'Герой' if len(calls) == 1 else alternate

    monkeypatch.setattr(item_evidence, '_read_crop', recognize)
    native = reading._native(pixels, 'ru', 'text', None)
    assert (native['confidence'] >= .8) is confirmed


def test_native_text_does_not_count_identical_large_rasters_twice(monkeypatch):
    monkeypatch.setattr(item_evidence, '_read_crop', lambda *a, **kw: 'Герой')
    pixels = np.zeros((29, 1320, 3), dtype=np.uint8)
    pixels[5:20, 20:90] = 255
    assert reading._native(pixels, 'ru', 'text', None)['confidence'] < .8
