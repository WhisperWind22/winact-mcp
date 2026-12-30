"""Non-numeric Reliquary Keys through parsing, guarded reading, and comparison."""

import pytest

from tests.integration.test_checked_tools import Desktop, run
from winact_mcp.extensions.poe2 import ItemFormatError, parse_item
from winact_mcp.extensions.poe2_compare import compare_items


_RUSSIAN = """Класс предмета: Ключи от хранилищ
Редкость: Валюта
Ключ от Сумеречного Реликвария
--------
Они знали правду, но у них не было выбора
Спустя поколения, быть может, однажды,
появится шанс
--------
Используйте этот предмет в хранилище Реликвария, чтобы открыть портал Реликвария . Можно использовать один раз.
"""
_ENGLISH = """Item Class: Vault Keys
Rarity: Currency
Twilight Reliquary Key
--------
They knew the truth, but had no choice
Generations hence, perhaps, one day,
there would be a chance
--------
Open a Reliquary portal by using this item at The Reliquary Vault. Can only be used once."""
_TITLE = "Ключ от Сумеречного Реликвария"
_OTHER_TITLE = "Ключ от Реликвария Арбитра"
_USAGE = _RUSSIAN.splitlines()[-1]


@pytest.mark.parametrize("text", [_RUSSIAN, _ENGLISH], ids=["ru", "en"])
def test_reliquary_key_parses_in_both_modes_without_inventing_a_level(text):
    lines = text.splitlines()
    expected = {
        "name": lines[2],
        "base_type": None,
        "item_class": lines[0].split(": ", 1)[1],
        "rarity": lines[1].split(": ", 1)[1],
        "required_level": None,
        "item_level": None,
        "requirements": {},
        "properties": [*lines[4:7], lines[-1]],
    }
    assert parse_item(text) == expected
    assert parse_item(text.replace("\n", "\r\n"), standard_only=True) == expected


def test_reliquary_key_guarded_read_preserves_confirmed_clipboard_copy():
    desktop = Desktop()
    desktop.tool_profile = "poe2"
    desktop.response = "normal"
    desktop.copy = _RUSSIAN.replace("\n", "\r\n")

    async def scenario(observe, call):
        args = dict(frame_id=(await observe())["frame_id"], control_lease_token=desktop.token)
        result, _ = await call("inspect_item", x=6, y=10, **args)
        data = result["data"]
        assert result["status"] == "ok"
        assert data["text_status"] == "ok" and data["confirmation"] == "pid_matched"
        assert data["usable"] and data["effect_verified"] and data["owner_verified"]
        assert data["item"]["name"] == _TITLE and data["item"]["item_level"] is None
        raw, _ = await call("operation_results", ref=data["text_ref"], **args)
        assert raw["data"]["text"] == desktop.copy
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


def test_reliquary_key_comparison_keeps_the_title_in_stable_identity():
    live = _RUSSIAN.replace("\n", "\r\n")
    unchanged = compare_items(live, _RUSSIAN)
    assert unchanged.status == "ok" and unchanged.data["stable_match"]
    assert not unchanged.data["exact_match"] and unchanged.data["instance_identity"] == "ambiguous"
    changed = compare_items(live, live.replace(_TITLE, _OTHER_TITLE))
    assert changed.status == "ok" and not changed.data["stable_match"]
    assert changed.data["changes"][0]["after"][0]["field"] == "name"


@pytest.mark.parametrize(("before", "after"), [
    ("Ключи от хранилищ", "Валюта"),
    ("Редкость: Валюта", "Редкость: Уникальный"),
    (_TITLE, "Заметка"),
    (_TITLE, f"{_TITLE}\nДругое название"),
    (_USAGE, "Текст из буфера обмена."),
    (" Можно использовать один раз.", ""),
    ("\n--------\n" + _USAGE, "\n" + _USAGE),
    ("\n".join(_RUSSIAN.splitlines()[4:8]) + "\n", ""),
    (_USAGE, f"{_USAGE}\n{_USAGE}"),
    ("появится шанс", _USAGE),
    ("появится шанс", "Редкость: Валюта"),
    (_USAGE, _USAGE + "\x00записка"),
], ids=["class", "rarity", "title", "two-titles", "arbitrary-body", "truncated-use",
        "missing-divider", "missing-lore", "duplicate-use", "use-in-lore", "duplicate-header", "control-character"])
def test_reliquary_key_rejects_invalid_or_ambiguous_copy(before, after):
    bad = _RUSSIAN.replace(before, after, 1)
    for standard_only in (False, True):
        with pytest.raises(ItemFormatError, match="^invalid_item_format$"):
            parse_item(bad, standard_only=standard_only)
    rejected = compare_items(_RUSSIAN, bad)
    assert rejected.error == "invalid_item_evidence" and not rejected.data
