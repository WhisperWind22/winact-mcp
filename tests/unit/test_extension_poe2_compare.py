import pytest

from winact_mcp.extensions.poe2_compare import compare_items, compare_loadouts


FLASK = "Item Class: Life Flasks\nRarity: Magic\nHidden Flask\n--------\nItem Level: 42\nCharges: 7/30"
OTHER = FLASK.replace("Hidden", "Other")


@pytest.mark.parametrize(("item", "current", "updated"), [
    (FLASK, "7/30", "0/30"),
    ("Класс предмета: Флаконы маны\nРедкость: Обычный\nФлакон\n--------\nУровень предмета: 42\n"
     "Содержит 12 зарядов", "12", "10"),
])
def test_only_current_charges_are_masked_in_stable_identity(item, current, updated):
    changed = item.replace(current, updated).replace("\n", "\r\n")
    result = compare_items(item, changed)
    data = result.data
    assert data["charge_only_change"] and not data["exact_match"]
    assert data["before_stable_sha256"] == data["after_stable_sha256"]
    assert data["instance_identity"] == "ambiguous"
    assert data["changes"][0]["after"][0]["field"] == "charges"
    assert not compare_items(item, item.replace("\n", "\r\n")).data["charge_only_change"]


@pytest.mark.parametrize(("item", "replacement"), [
    (FLASK, "7/40"), (FLASK, "31/30"), (FLASK, "07/30"),
    (FLASK + "\nCurrently has 5 Charges", "8/30"),
    (FLASK.replace("Life Flasks", "Boots"), "8/30"),
])
def test_ambiguous_invalid_or_unrelated_counts_are_not_masked(item, replacement):
    data = compare_items(item, item.replace("7/30", replacement)).data
    assert not data["stable_match"] and not data["charge_only_change"]
    assert data["before_stable_sha256"] != data["after_stable_sha256"]


@pytest.mark.parametrize(("before", "after"), [
    ("Quality: +10%", "Quality: +11%"),
    ("Rune: Fire", "Rune: Cold"),
    ("+10 to maximum Life", "+11 to maximum Life"),
    ("", "Corrupted"),
    ("Rune: Fire\nQuality: +10%", "Rune: Fire\u2028Quality: +10%"),
])
def test_other_copy_changes_are_not_hidden_even_when_flask_charges_change(before, after):
    old = FLASK + ("\n" + before if before else "")
    new = FLASK.replace("7/30", "6/30") + "\n" + after
    result = compare_items(old, new)
    assert not result.data["stable_match"] and not result.data["charge_only_change"]


@pytest.mark.parametrize("separator", ["\u2028", "\u2029"])
def test_flask_with_unicode_divider_boundaries_compares_without_masking_charges(separator):
    copy = FLASK.replace("\n--------\n", f"{separator}--------{separator}")
    result = compare_items(copy, copy.replace("7/30", "6/30"))
    assert result.status == "ok"
    assert not result.data["stable_match"] and not result.data["charge_only_change"]


def test_identical_rings_kept_at_distinct_observed_positions_without_claiming_a_move():
    ring = "Item Class: Rings\nRarity: Magic\nCopper Ring\n--------\nItem Level: 42"
    first, second = {"area": "stash", "index": 17}, {"area": "stash", "index": 18}
    data = compare_items(ring, ring, first, second, [first, second]).data
    assert data["exact_match"] and data["different_positions"]
    assert data["instance_identity"] == "ambiguous"
    assert [p["index"] for p in data["movement_history"]] == [17, 18]


def test_leading_blank_lines_keep_name_attribution_and_raw_line_number_without_text():
    result = compare_items("\ufeff\n" + FLASK, "\ufeff\n" + OTHER)
    line = result.data["changes"][0]["before"][0]
    assert (line["field"], line["line"]) == ("name", 4)
    assert "Hidden" not in result.model_dump_json() and "Other" not in result.model_dump_json()


def slot(area, index, text=None):
    return {"position": {"area": area, "index": index}, "state": "item" if text else "empty", "text": text}


def exchange():
    before = {"cursor": "empty", "equipped": slot("equipment", 1, FLASK),
              "backpack": slot("backpack", 1, OTHER), "reserved_return": slot("backpack", 2)}
    after = {"cursor": "empty", "equipped": slot("equipment", 1, OTHER),
             "backpack": slot("backpack", 1), "reserved_return": slot("backpack", 2, FLASK.replace("7/30", "6/30"))}
    return before, after


def test_exchange_checks_return_identity_and_keeps_weapon_sets_independent():
    before, after = exchange()
    gem = {"slot": 0, "name": "Hidden Gem", "level": 4, "enabled": True}
    before.update(set_1={"life": 30, "gems": [gem]}, set_2={"life": 25, "mana": 8})
    after.update(set_1={"life": 25, "gems": [dict(gem, name="Other Gem")]}, set_2={"life": 30})
    result = compare_loadouts(before, after)
    data = result.data
    assert data["exchange_verified"] and data["returned_to"] == "reserved_return"
    assert not data["input_sent"] and not data["stats_complete"]
    assert data["set_1"]["changes"]["life"]["delta"] == -5
    assert data["set_1"]["changes"]["gems"][0]["replaced"]
    assert data["set_2"]["changes"]["life"]["delta"] == 5
    assert "mana" in data["set_2"]["unknown"] and "mana" not in data["set_2"]["changes"]
    assert "Hidden" not in result.model_dump_json() and "Other" not in result.model_dump_json()


@pytest.mark.parametrize(("earlier", "later", "reason"), [
    ({}, {"cursor": "unknown"}, "cursor_not_confirmed_empty"),
    ({"backpack": slot("backpack", 1, FLASK.replace("7/30", "3/30"))}, {}, "indistinguishable_items"),
    ({"reserved_return": slot("backpack", 2, FLASK)}, {}, "return_space_not_empty"),
    ({}, {"reserved_return": slot("backpack", 3, FLASK)}, "reserved_return_position_invalid"),
    ({}, {"backpack": slot("backpack", 1, FLASK)}, "returned_item_mismatch"),
    ({}, {"equipped": slot("equipment", 1, OTHER.replace("7/30", "7/40"))}, "equipped_item_mismatch"),
])
def test_ambiguous_or_conflicting_exchange_is_not_verified(earlier, later, reason):
    before, after = exchange()
    result = compare_loadouts(before | earlier, after | later)
    assert not result.data["exchange_verified"] and reason in result.data["reasons"]
