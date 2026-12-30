from __future__ import annotations

import sys

import numpy as np
import pytest

from winact_mcp.core import item_evidence as evidence
from winact_mcp.extensions.poe2 import parse_item


_BOOTS = """Item Class: Boots
Rarity: Rare
Quiet Pace
Laced Boots
--------
Quality: +10% (augmented)
Evasion Rating: 105
--------
Requires: Level 32, 45 (unmet) Dex
Item Level: 68
--------
+22 to maximum Life
-5% to Cold Resistance
"""
_VISIBLE = """QUIET PACE
Laced Boots
Quality: + 10 %
Evasion Rating: 105
Requires: Level 32, 45 Dex
+22 to maximum Life
−5% to Cold Resistance"""
_CROP = np.zeros((120, 280, 3), dtype=np.uint8)


def test_advanced_rolls_require_the_exact_visible_sum_and_stat_label():
    item = parse_item("""Класс: Шлемы
Редкость: Редкий
Каменная стена
Шлем
--------
Броня: 40 (augmented)
Требуется: Уровень 10
{ Префикс "Крепкий" (Уровень: 1) — Здоровье }
+17(10-19) к максимуму здоровья
{ Префикс "Прочный" (Уровень: 3) — Здоровье }
+11(10-18) к максимуму здоровья
8(6-10)% повышение редкости""")
    text = "Каменная стена\nШлем\nБроня:\n40\nТребуется: Уровень 10\n+28 к максимуму здоровья\n8% повышение редкости"
    assert evidence._verdict(text, item) == "match"
    for wrong in (text.replace("+28", "+17"), text.replace("8%", "9%"), text.replace("40", "41")):
        assert evidence._verdict(wrong, item) == "property_value"
    assert evidence._verdict(text.replace("здоровья", "маны"), item) == "property_label"


def test_decimal_roll_and_implicit_property_are_not_merged_into_explicit_bonus():
    item = parse_item("""Класс: Пояса
Редкость: Редкий
Лунный пояс
--------
Требуется: Уровень 36
{ Собственное свойство — Оберег }
20(15-20)% увеличение длительности
{ Префикс "Долгий" (Уровень: 3) — Оберег }
19(16-21)% увеличение длительности
Регенерация 3.9(3.1-4) здоровья в секунду""")
    text = """Лунный пояс
Требуется: Уровень 36
20% увеличение длительности
19% увеличение длительности
Регенерация 3.9 здоровья в секунду"""
    assert evidence._verdict(text, item) == "match"
    assert evidence._verdict(text.replace("3.9", "39"), item) == "property_value"
    merged = text.replace("20% увеличение длительности\n19%", "39%")
    assert evidence._verdict(merged, item) == "property_value"


def test_ranges_quality_and_unique_modifiers_require_every_visible_value():
    item = parse_item(_BOOTS + """
{ Unique Modifier — Fire }
Adds 2(1-2) to 5(4-6) Fire Damage
{ Unique Modifier }
No Mana — Unscalable Value
A line of lore.""")
    text = _VISIBLE.replace("+ 10 %", "+100/0") + "\nAdds 2 to 5 Fire Damage\nNo Mana"
    assert evidence._verdict(text, item) == "match"
    for wrong in (text.replace("2 to 5", "2 to 4"), text.replace("100/0", "110/0")):
        assert evidence._verdict(wrong, item) == "property_value"
    assert evidence._verdict(text.replace("No Mana", "No Life"), item) == "property_label"


def test_matches_complete_properties_and_omits_hidden_item_level(monkeypatch):
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: _VISIBLE)
    assert evidence.tooltip_matches(_CROP, parse_item(_BOOTS))


@pytest.mark.parametrize("text", [
    "", "Quiet Pace", "Quiet Pace\nLaced Boots\n32 45 10 105 22 5",
    "Another Item", "??\n!!!", "Quiet Pace\nLaced Boots\nEvasion Rating: ???",
    "Quiet Pace\nEvasion Rating:\n???\nRequires: Level 32",
    "Requirements:\nLevel: 32\nDex: 45",
    "Required Level\nEvasion Rating: 105",
    "Требуемый уровень\nEvasion Rating: 105",
    _VISIBLE.replace("QUIET PACE", "QUIET"),
    _VISIBLE.replace("Laced Boots", "L4ced B00ts"),
    _VISIBLE.replace("Laced Boots\n", ""),
    _VISIBLE.replace("105", "1O5"),
    _VISIBLE.replace("+22 to maximum Life\n", ""),
    _VISIBLE.replace("−5%", "−5"),
    _VISIBLE.replace("45 Dex", "?? Dex"),
    _VISIBLE.replace("Requires: Level 32, 45 Dex", "Level: 32\nDex: 45"),
])
def test_incomplete_or_unreadable_is_not_a_veto(monkeypatch, text):
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: text)
    item = parse_item(_BOOTS)
    assert evidence.tooltip_verdict(_CROP, item) == "unknown"
    assert not evidence.tooltip_matches(_CROP, item)


@pytest.mark.parametrize(("text", "category"), [
    (_VISIBLE.replace("QUIET PACE", "QUIET PACER"), "title"),
    (_VISIBLE.replace("QUIET PACE\nLaced Boots", "Silent Step\nIron Boots"), "title"),
    (_VISIBLE.replace("Laced Boots", "Iron Boots"), "base_type"),
    (_VISIBLE.replace("105", "1050"), "property_value"),
    (_VISIBLE.replace("105", "22").replace("+22", "+105"), "property_value"),
    (_VISIBLE.replace("Life", "Mana"), "property_label"),
    (_VISIBLE.replace("−5%", "+5%"), "property_value"),
    (_VISIBLE.replace("45 Dex", "45 Str"), "requirements"),
    (_VISIBLE.replace("Level 32", "Level 23"), "requirements"),
    (_VISIBLE.replace("Requires: Level 32, 45 Dex", "Item Level: 32"), "item_level"),
    (_VISIBLE + "\nItem Level: 64", "item_level"),
    (_VISIBLE + "\nEvasion Rating: 999", "property_value"),
    ("Quiet Pace\nLaced Boots\nEvasion Rating: 999", "property_value"),
    ("Quiet Pace\nLaced Boots\nQuality: ??\nRequirements:\nDex: 99", "requirements"),
])
def test_recognized_conflict_vetoes_even_if_another_pass_would_match(monkeypatch, text, category):
    passes = iter((text, _VISIBLE))
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: next(passes))
    assert evidence.tooltip_verdict(_CROP, parse_item(_BOOTS)) == category
    assert next(passes) == _VISIBLE


@pytest.mark.parametrize(("second", "verdict"), [
    (_VISIBLE, "match"),
    (_VISIBLE.replace("105", "106"), "property_value"),
    (_VISIBLE.replace("Evasion Rating: 105\n", ""), "unknown"),
])
def test_alternate_pass_must_stand_on_its_own(monkeypatch, second, verdict):
    passes = iter(("Quiet Pace\nLaced Boots\nEvasion Rating: 105", second))
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: next(passes))
    assert evidence.tooltip_verdict(_CROP, parse_item(_BOOTS)) == verdict


def test_one_line_title_conflict_requires_an_item_anchor(monkeypatch):
    item = parse_item("Class: Rings\nRarity: Normal\nRuby Ring\n--------\nRequires: Level 32")
    text = "Iron Ring"
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: text)
    assert evidence.tooltip_verdict(_CROP, item) == "unknown"
    text += "\nRequires: Level 32"
    assert evidence.tooltip_verdict(_CROP, item) == "title"
    text = "Iron Ring\nArmour: 90"
    assert evidence.tooltip_verdict(_CROP, item) == "title"


def test_requirement_heading_can_precede_the_actual_values(monkeypatch):
    text = _VISIBLE.replace("Requires: Level 32, 45 Dex", "Requirements:\nLevel: 32\nDex: 45")
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: text)
    assert evidence.tooltip_matches(_CROP, parse_item(_BOOTS))


def test_one_ocr_line_cannot_prove_two_identical_properties(monkeypatch):
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: _VISIBLE)
    assert evidence.tooltip_verdict(_CROP, parse_item(_BOOTS + "+22 to maximum Life")) == "unknown"


def test_item_level_and_unlabelled_value_are_not_sufficient(monkeypatch):
    item = parse_item("Class: Rings\nRarity: Normal\nRuby Ring\n--------\nItem Level: 50\n+15%")
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: "Ruby Ring\nItem Level: 50\n+15%")
    assert not evidence.tooltip_matches(_CROP, item)


def test_cyrillic_tooltip_with_numeric_range_decimal_and_abbreviations(monkeypatch):
    item = parse_item("""Класс: Посохи
Редкость: Редкий
Северный ветер
Посох
--------
Физический урон: 10-23
Атак в секунду: 1,45
Гнёзда: S S
Требуется: Уровень 18, 17 Сила, 9 Инт
Уровень предмета: 42""")
    visible = """СЕВЕРНЫЙ ВЕТЕР Посох
Физический урон: 10 – 23
Атак в секунду: 1.45
Требуется: Ур. 18, 17 Сил., 9 Интеллект
Уровень предмета: 42"""
    monkeypatch.setattr(evidence, "_read_crop", lambda _, russian: visible if russian else "")
    assert evidence.tooltip_matches(_CROP, item)
    visible = visible.replace("1.45", "145")
    assert not evidence.tooltip_matches(_CROP, item)


@pytest.mark.parametrize("pixels", [
    None, np.zeros((20, 20), np.uint8), np.zeros((20, 20, 4), np.uint8),
    np.zeros((20, 20, 3)), np.zeros((0, 1, 3), np.uint8), np.zeros((1537, 1, 3), np.uint8),
])
def test_rejects_invalid_rgb_before_starting_ocr(monkeypatch, pixels):
    monkeypatch.setattr(evidence, "_command", lambda: pytest.fail("unexpected process"))
    assert evidence.tooltip_verdict(pixels, parse_item(_BOOTS)) == "unknown"


def test_spaced_card_separates_ink_without_including_decorations_or_changing_original():
    gray = np.zeros((180, 320), np.uint8)
    gray[:3] = 200
    gray[:28, :15] = 210
    gray[14:33, 100:210:2] = 211
    gray[66:68] = 180
    gray[88:104, 60:220:3] = 145
    gray[117:136, 80:240:2] = 194
    before = gray.copy()
    spaced = evidence._spaced_card(gray)
    lines = list(evidence._runs(spaced[:, :, 0].max(axis=1) > 50, 6))
    assert len(lines) == 3
    assert all(b[0] - a[1] >= 32 for a, b in zip(lines, lines[1:]))
    assert not spaced[:, :12].any()
    assert all(spaced[a:b, 14:24].any() for a, b in lines)
    assert np.array_equal(before, gray)


def test_only_selected_noncontiguous_crop_goes_to_worker(monkeypatch):
    frame = np.full((120, 280, 3), 255, np.uint8)
    crop = frame[20:80, 15:95]
    crop[:] = (80, 120, 20)
    # A real pipe round-trip, without PowerShell or the Windows OCR language pack.
    program = """
import struct, sys
data = sys.stdin.buffer.read(9 + 80 * 60)
if data == struct.pack('<IHHB', 1, 80, 60, 0) + bytes([135]) * (80 * 60):
    text = b'Ruby Ring\\nRequires: Level 32'
    sys.stdout.buffer.write(struct.pack('<II', 1, len(text)) + text)
    sys.stdout.buffer.flush()
"""
    monkeypatch.setattr(evidence, "_command", lambda: [sys.executable, "-I", "-c", program])
    item = parse_item("Class: Rings\nRarity: Normal\nRuby Ring\n--------\nRequires: Level 32")
    assert evidence.tooltip_matches(crop, item)
    assert np.all(crop == (80, 120, 20))


def test_scan_reuses_worker_but_not_previous_text_or_language(monkeypatch):
    program = """
import struct, sys
for n in (1, 2, 3):
    serial, w, h, russian = struct.unpack('<IHHB', sys.stdin.buffer.read(9))
    assert serial == n and russian == (n == 2)
    sys.stdin.buffer.read(w*h)
    text = [b'Ruby Ring\\nRequires: Level 32', b'', b'Ruby Ring\\nRequires: Level 33'][n-1]
    sys.stdout.buffer.write(struct.pack('<II', n, len(text)) + text)
    sys.stdout.buffer.flush()
"""
    monkeypatch.setattr(evidence, "_command", lambda: [sys.executable, "-I", "-c", program])
    ring = parse_item("Class: Rings\nRarity: Normal\nRuby Ring\n--------\nRequires: Level 32")
    other = parse_item("Класс: Кольца\nРедкость: Обычный\nКольцо\n--------\nТребуется: Уровень 32")
    with evidence.ocr_session():
        assert evidence.tooltip_verdict(_CROP, ring) == "match"
        assert evidence.tooltip_verdict(_CROP, other) == "unknown"
        assert evidence.tooltip_verdict(_CROP, ring) == "requirements"
    assert evidence.tooltip_verdict(_CROP, ring) == "match"


@pytest.mark.parametrize("reply", [
    "sys.stdout.buffer.write(struct.pack('<II', 1, 1) + b'\\xff')",
    "sys.stdout.buffer.write(struct.pack('<II', 1, len(text) + 1) + text)",
    "sys.stdout.buffer.write(struct.pack('<II', 1, 2**32 - 1))",
    "sys.stdout.buffer.write(struct.pack('<II', 0, len(text)) + text)",
    "print('Ruby Ring\\nRequires: Level 32'); sys.exit(1)",
    "import time; time.sleep(10)",  # Never sends the response.
])
def test_malformed_failed_or_stalled_worker_cannot_confirm(monkeypatch, reply):
    program = """
import struct, sys
sys.stdin.buffer.read(9 + 120 * 280)
text = b'Ruby Ring\\nRequires: Level 32'
""" + reply
    monkeypatch.setattr(evidence, "_command", lambda: [sys.executable, "-I", "-c", program])
    monkeypatch.setattr(evidence, "_TIMEOUT", 0.25)
    item = parse_item("Class: Rings\nRarity: Normal\nRuby Ring\n--------\nRequires: Level 32")
    assert evidence.tooltip_verdict(_CROP, item) == "unknown"


def test_timeout_also_covers_a_blocked_input_pipe(monkeypatch):
    monkeypatch.setattr(evidence, "_command", lambda: [sys.executable, "-I", "-c", "import time; time.sleep(10)"])
    monkeypatch.setattr(evidence, "_TIMEOUT", 0.25)
    assert evidence.tooltip_verdict(np.zeros((700, 700, 3), np.uint8), parse_item(_BOOTS)) == "unknown"
