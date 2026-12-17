from __future__ import annotations

import pytest

from winact_mcp.extensions.poe2 import matches_process, parse_item


@pytest.mark.parametrize(
    "name",
    [
        "PathOfExile.EXE",
        "pathofexilesteam.exe",
        "PathOfExile_x64.exe",
        "PathOfExile_x64Steam.exe",
        "PathOfExile2.exe",
        "PathOfExile2Steam.exe",
    ],
)
def test_matches_client_basename_case_insensitively(name: str) -> None:
    assert matches_process(name)


@pytest.mark.parametrize(
    "name",
    [
        "",
        "Path of Exile 2",
        "PathOfExile2.exe.bak",
        "FakePathOfExile2.exe",
        "PathOfExile2.exe --option",
        r"C:\Games\PathOfExile2.exe",
    ],
)
def test_rejects_titles_paths_and_partial_matches(name: str) -> None:
    assert not matches_process(name)


def test_english_inline_requirements_and_modifiers() -> None:
    text = """Item Class: Boots
Rarity: Rare
Quiet Pace
Laced Boots
--------
Quality: +10% (augmented)
Evasion Rating: 105
--------
Requires: Level 32, 45 (unmet) Dex, 10 (augmented) Int
--------
Item Level: 68
--------
+22 to maximum Life
Grants Skill: Level 4 Sprint
"""
    assert parse_item(text.replace("\n", "\r\n")) == {
        "name": "Quiet Pace",
        "base_type": "Laced Boots",
        "item_class": "Boots",
        "rarity": "Rare",
        "required_level": 32,
        "item_level": 68,
        "requirements": {"level": 32, "dexterity": 45, "intelligence": 10},
        "properties": [
            "Quality: +10% (augmented)",
            "Evasion Rating: 105",
            "+22 to maximum Life",
            "Grants Skill: Level 4 Sprint",
        ],
    }


def test_russian_inline_attributes_and_distinct_item_level() -> None:
    item = parse_item("""Класс предмета: Перчатки
Редкость: Редкий
Северный ветер
Кожаные перчатки
--------
Уклонение: 32
--------
Требуется: Уровень 18, 17 (augmented) Сила, 23 (unmet) Ловк, 9 Инт
--------
Гнезда: S S
--------
Уровень предмета: 42
--------
+10 к максимуму здоровья
""")
    assert item["name"] == "Северный ветер"
    assert item["item_class"] == "Перчатки"
    assert item["rarity"] == "Редкий"
    assert item["required_level"] == 18
    assert item["item_level"] == 42
    assert item["requirements"] == {
        "level": 18, "strength": 17, "dexterity": 23, "intelligence": 9,
    }
    assert item["properties"] == ["Уклонение: 32", "Гнезда: S S", "+10 к максимуму здоровья"]


@pytest.mark.parametrize(
    "header,block",
    [
        ("Class: Rings\nRarity: Magic\nSapphire Ring", "Requirements:\nLevel: 20\nInt: 7 (unmet)"),
        ("Класс: Кольца\nРедкость: Волшебный\nКольцо", "Требования:\nУровень: 20\nИнтеллект: 7"),
    ],
)
def test_multiline_requirements_do_not_consume_other_properties(header: str, block: str) -> None:
    item = parse_item(f"{header}\n--------\n{block}\n--------\n+15%")
    assert item["base_type"] is None
    assert item["requirements"] == {"level": 20, "intelligence": 7}
    assert item["required_level"] == 20
    assert item["item_level"] is None
    assert item["properties"] == ["+15%"]


def test_no_inference_from_item_level_or_another_level_property() -> None:
    item = parse_item("""Item Class: Helmets
Rarity: Normal
Simple Hood
--------
Level: 5
--------
Requires: 25 Intelligence
--------
Item Level: 16
""")
    assert item["required_level"] is None
    assert item["item_level"] == 16
    assert item["requirements"] == {"intelligence": 25}
    assert item["properties"] == ["Level: 5"]


def test_explicit_level_field_is_not_the_item_level() -> None:
    item = parse_item("Class: Boots\nRarity: Normal\nBoots\n--------\nRequired Level: 15\nItem Level: 46")
    assert item["required_level"] == 15
    assert item["item_level"] == 46


def test_currency_does_not_need_equipment_levels() -> None:
    item = parse_item("Класс предмета: Валюта\nРедкость: Валюта\nСфера\n--------\nРазмер стопки: 2/10")
    assert item["required_level"] is None
    assert item["item_level"] is None
    assert item["requirements"] == {}
    assert item["properties"] == ["Размер стопки: 2/10"]


@pytest.mark.parametrize(("header", "name", "stats"), [
    ("", "Uncut Skill Gem", "Level: 7"),
    ("", "Uncut Support Gem", "Right click to engrave a Support Gem."),
    ("", "Необработанный камень духа", "Уровень 9"),
    ("", "Необработанный камень умения", "Уровень: 6"),
    ("Rarity: Gem\n", "Uncut Spirit Gem (Level 14)", "Right click to engrave a Spirit Gem."),
    ("Класс предмета: Камни поддержки\n", "Необработанный камень поддержки II", "Выберите камень."),
])
def test_uncut_gems_do_not_require_both_header_labels(header: str, name: str, stats: str) -> None:
    text = f"{header}{name}\n--------\n{stats}"
    item = parse_item(text)
    assert item["name"] == name and item["properties"] == [stats]
    assert item["required_level"] is item["item_level"] is None
    if not header:
        assert item["item_class"] is item["rarity"] is None
    with pytest.raises(ValueError, match="invalid_item_format"):
        parse_item(text, standard_only=True)


_HEADER = "Item Class: Gloves\nRarity: Normal\nGloves\n--------\n"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "private clipboard contents",
        "Uncut Skill Gem\n--------\nprivate note",
        "Rarity: Unknown\nUncut Skill Gem\n--------\nLevel: 2",
        "Uncut Skill Gem\n--------\nLevel: 2\nRarity: Rare",
        "Uncut Skill Gem imitation\n--------\nLevel: 4",
        "Rarity: Rare\nGloves\n--------\nItem Level: 3",
        "Item Class: Gloves\nRarity: Unknown\nGloves\n--------\nItem Level: 4",
        "Item Class: Gloves\nRarity: Normal\n--------\nItem Level: 4",
        "Item Class: Gloves\nRarity: Normal\nGloves\nItem Level: 4",
        _HEADER,
        _HEADER + "unrelated note",
        _HEADER + "Item Level: 10\n" + _HEADER + "Item Level: 20",
        _HEADER + "Item Level: 8\nItem Level: 11",
        _HEADER + "Item Level: 8\n--------\nRequirements:",
        _HEADER + "Requires: Level 5, Level 30",
        _HEADER + "Requires: Level:: 30",
        _HEADER + "Requires: Level private\n--------\nItem Level: 8",
        _HEADER + "Item Level: 0",
        _HEADER + "Item Level: 101",
        _HEADER + "Item Level: 4\x00private",
        _HEADER + "Item Level: 4\n" + "x" * 513,
        _HEADER + "Item Level: 4\n" + "x\n" * 128,
        _HEADER + "Item Level: 4\n" + ("x" * 500 + "\n") * 35,
    ],
)
def test_invalid_or_oversized_input_does_not_echo_clipboard_text(text: str) -> None:
    with pytest.raises(ValueError, match="^invalid_item_format$"):
        parse_item(text)
