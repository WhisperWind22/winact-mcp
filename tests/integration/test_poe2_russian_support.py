"""Russian support gem clipboard format and its checked MCP read paths."""

import pytest

from tests.integration.test_checked_tools import Desktop, run
from winact_mcp.extensions.poe2 import ItemFormatError, parse_item

_USAGE = (
    "Вставьте в гнездо для камня поддержки в окне умений, чтобы применить эффекты камня к выбранному умению. "
    "Нельзя использовать несколько камней поддержки одной и той же категории на одном умении."
)
_AREA = f"""Класс предмета: Камни поддержки
Редкость: Камень
Увеличенная область II
--------
Поддержка, Область
Категория: Расширенная область действия
Множитель расхода ресурсов: 130%
--------
Требования камней поддержки: +5 Инт
--------
Усиливает любое умение с областью действия, увеличивая её.
--------
45% увеличение области действия усиленных умений
--------
{_USAGE}"""
_FAST = f"""Класс предмета: Камни поддержки
Редкость: Камень
Быстрые атаки I
--------
Поддержка, Атака
Категория: Быстрые атаки
--------
Требования камней поддержки: +5 Ловк
--------
Усиливает атаки. Усиленные умения атакуют быстрее.
--------
Скорость атаки усиленных умений повышена на 15%
--------
{_USAGE}"""
_BAD = _FAST.removesuffix(" на одном умении.")


@pytest.mark.parametrize(("text", "name", "category", "cost"), [
    (_AREA, "Увеличенная область II", "Расширенная область действия", "+5 Инт"),
    (_FAST, "Быстрые атаки I", "Быстрые атаки", "+5 Ловк"),
])
def test_russian_support_preserves_properties_without_fabricating_levels(text, name, category, cost):
    item = parse_item(text)
    assert parse_item(text.replace("\n", "\r\n") + "\r\n", standard_only=True) == item
    assert item["name"] == name and item["item_class"] == "Камни поддержки"
    assert item["required_level"] is None and item["item_level"] is None and "gem_level" not in item
    assert item["requirements"] == {}
    assert f"Категория: {category}" in item["properties"]
    assert f"Требования камней поддержки: {cost}" in item["properties"]
    assert ("Множитель расхода ресурсов: 130%" in item["properties"]) is (text == _AREA)


@pytest.mark.parametrize("text", [
    _BAD,
    _AREA.partition("\nВставьте")[0].removesuffix("\n--------"),
    _AREA.replace("\n--------\nТребования", "\nТребования"),
    _AREA.replace("Категория: Расширенная область действия", "Категория:"),
    _AREA.replace("130%", "130"),
    _AREA.replace("+5 Инт", "+5"),
    _AREA.replace("+5 Инт", "+5 Инт\nТребования камней поддержки: +5 Ловк"),
    _AREA.replace("Усиливает любое умение с областью действия, увеличивая её.", "Уровень: 2"),
    _AREA.replace("Редкость: Камень", "Редкость: Редкий"),
    _AREA.replace("Камни поддержки", "Камни умений"),
    _FAST.replace("Усиливает атаки. Усиленные умения атакуют быстрее.\n", ""),
])
def test_russian_support_rejects_damaged_sections(text):
    for standard_only in (False, True):
        with pytest.raises(ItemFormatError) as error:
            parse_item(text, standard_only=standard_only)
        assert error.value.reason == "ambiguous_structure"


@pytest.mark.parametrize("tool", ["inspect_item", "inspect_many"])
def test_russian_support_read_keeps_freshness_owner_and_confirmation(tool):
    desktop = Desktop()
    hotkey = desktop.hotkey

    async def scenario(observe, call):
        for text, owner, outcome in [
            (_AREA, "normal", "pid_matched"),
            (_FAST, "ownerless", "repeat_copy_confirmed"),
            (_BAD, "normal", "unparsed"),
            (_AREA, "foreign", "clipboard_owner_mismatch"),
            (_FAST, "stale", "no_update"),
            (_AREA, "ownerless", "copy_mismatch"),
        ]:
            desktop.copy, desktop.response = text, owner
            before = len(desktop.events)

            def copy(*keys):
                if owner == "stale":
                    desktop.events.append(keys)
                    return
                if outcome == "copy_mismatch" and len(desktop.events) > before:
                    desktop.copy = _FAST
                hotkey(*keys)

            desktop.hotkey = copy
            point = dict(x=6, y=10)
            args = point if tool == "inspect_item" else dict(points=[dict(id="gem", **point)])
            result, _ = await call(tool, frame_id=(await observe())["frame_id"], timeout_ms=0, **args)
            data = result["data"]
            assert len(desktop.events) - before == (2 if owner == "ownerless" else 1)
            if owner == "foreign":
                assert result["error"] == outcome and not data["effect_verified"]
                assert not data.get("results") and text.splitlines()[2] not in str(result)
                continue
            row = data if tool == "inspect_item" else data["results"][0]
            assert row["fresh"] is (owner not in {"foreign", "stale"})
            if outcome in {"pid_matched", "repeat_copy_confirmed"}:
                assert row["usable"] and row["confirmation"] == outcome
                assert row["owner_verified"] is (owner == "normal")
                assert row["text"] == text and row["item"]["name"] == text.splitlines()[2]
            else:
                assert row["status"] == outcome and not row["usable"]
                assert not {"item", "text", "text_ref", "fingerprint"}.intersection(row)
                if outcome == "unparsed":
                    assert row["failure_reason"] == "ambiguous_structure"

    run(desktop, scenario, "poe2")
