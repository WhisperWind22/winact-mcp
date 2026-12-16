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
    assert evidence._matches(text, item)
    for wrong in (text.replace("+28", "+17"), text.replace("здоровья", "маны"),
                  text.replace("8%", "9%"), text.replace("40", "41")):
        assert not evidence._matches(wrong, item)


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
    assert evidence._matches(text, item)
    assert not evidence._matches(text.replace("3.9", "39"), item)
    assert not evidence._matches(text.replace("20% увеличение длительности\n19%", "39%"), item)


def test_ranges_quality_and_unique_modifiers_require_every_visible_value():
    item = parse_item(_BOOTS + """
{ Unique Modifier — Fire }
Adds 2(1-2) to 5(4-6) Fire Damage
{ Unique Modifier }
No Mana — Unscalable Value
A line of lore.""")
    text = _VISIBLE.replace("+ 10 %", "+100/0") + "\nAdds 2 to 5 Fire Damage\nNo Mana"
    assert evidence._matches(text, item)
    for wrong in (text.replace("2 to 5", "2 to 4"), text.replace("100/0", "110/0"),
                  text.replace("No Mana", "No Life")):
        assert not evidence._matches(wrong, item)


def test_matches_complete_properties_and_omits_hidden_item_level(monkeypatch):
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: _VISIBLE)
    assert evidence.tooltip_matches(_CROP, parse_item(_BOOTS))


@pytest.mark.parametrize("text", [
    "", "Quiet Pace", "Quiet Pace\nLaced Boots\n32 45 10 105 22 5",
    _VISIBLE.replace("QUIET PACE", "QUIET PACER"),
    _VISIBLE.replace("Laced Boots", "Iron Boots"),
    _VISIBLE.replace("105", "1050"),
    _VISIBLE.replace("105", "22").replace("+22", "+105"),
    _VISIBLE.replace("Life", "Mana"),
    _VISIBLE.replace("+22 to maximum Life\n", ""),
    _VISIBLE.replace("−5%", "+5%"),
    _VISIBLE.replace("−5%", "−5"),
    _VISIBLE.replace("45 Dex", "45 Str"),
    _VISIBLE.replace("Level 32", "Level 23"),
    _VISIBLE.replace("Requires: Level 32, 45 Dex", "Item Level: 32"),
    _VISIBLE.replace("Requires: Level 32, 45 Dex", "Level: 32\nDex: 45"),
    _VISIBLE + "\nItem Level: 64",
    _VISIBLE + "\nEvasion Rating: 999",
])
def test_rejects_incomplete_or_contradictory_tooltips(monkeypatch, text):
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: text)
    assert not evidence.tooltip_matches(_CROP, parse_item(_BOOTS))


def test_requirement_heading_can_precede_the_actual_values(monkeypatch):
    text = _VISIBLE.replace("Requires: Level 32, 45 Dex", "Requirements:\nLevel: 32\nDex: 45")
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: text)
    assert evidence.tooltip_matches(_CROP, parse_item(_BOOTS))


def test_one_ocr_line_cannot_prove_two_identical_properties(monkeypatch):
    monkeypatch.setattr(evidence, "_read_crop", lambda *_: _VISIBLE)
    assert not evidence.tooltip_matches(_CROP, parse_item(_BOOTS + "+22 to maximum Life"))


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
    assert not evidence.tooltip_matches(pixels, parse_item(_BOOTS))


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
data = sys.stdin.buffer.read()
if data == struct.pack('<HHB', 80, 60, 0) + bytes([135]) * (80 * 60):
    sys.stdout.buffer.write(b'Ruby Ring\\nRequires: Level 32')
"""
    monkeypatch.setattr(evidence, "_command", lambda: [sys.executable, "-I", "-c", program])
    item = parse_item("Class: Rings\nRarity: Normal\nRuby Ring\n--------\nRequires: Level 32")
    assert evidence.tooltip_matches(crop, item)
    assert np.all(crop == (80, 120, 20))


@pytest.mark.parametrize("program", [
    "import sys; sys.stdin.buffer.read(); sys.stdout.buffer.write(b'\\xff')",
    "import sys; sys.stdin.buffer.read(); print('Ruby Ring\\nRequires: Level 32'); sys.exit(1)",
    "import time; time.sleep(10)",  # Never drains the input pipe.
])
def test_malformed_failed_or_stalled_worker_cannot_confirm(monkeypatch, program):
    monkeypatch.setattr(evidence, "_command", lambda: [sys.executable, "-I", "-c", program])
    monkeypatch.setattr(evidence, "_TIMEOUT", 0.25)
    item = parse_item("Class: Rings\nRarity: Normal\nRuby Ring\n--------\nRequires: Level 32")
    assert not evidence.tooltip_matches(np.zeros((700, 700, 3), np.uint8), item)
