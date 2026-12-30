"""Synthetic clipboard copies exercised through the in-memory MCP server."""

import pytest

from tests.integration.test_checked_tools import Desktop, run
from winact_mcp.core import item_evidence, scan
from winact_mcp.extensions.poe2 import ItemFormatError, parse_item
from winact_mcp.state.frames import Rectangle


SKILL = """Класс предмета: Камни умений
Редкость: Камень
Учебная волна
--------
Атака, Холод
Уровень: 8
Расход ресурсов: 7 маны
--------
Требуется: Уровень 26, 12 Ловк, 15 Инт
Требуется: Боевой посох
--------
Гнезда: G G
--------
Учебное описание.
Вторая строка описания."""
SUPPORT = """Класс предмета: Камни поддержки
Редкость: Камень
Учебная поддержка
--------
Поддержка
Уровень: 1
--------
Требуется: Уровень 9
--------
Усиливает учебное умение."""
UNSUPPORTED = "Future clipboard dialect\nUnrecognized fields"
TRUNCATED = SKILL.partition("Требуется: Боевой посох")[0] + "Требуется: Боевой"
TRUNCATED_COST = SKILL.partition("Расход ресурсов:")[0] + "Расход ресурсов:"
MAX_LEVEL = SKILL.replace("Уровень: 8", "Уровень: 20 (макс.)").replace("Уровень 26", "Уровень 90 (unmet)")


@pytest.mark.parametrize("text, item_class, name, gem_level, required_level", [
    (SKILL, "Камни умений", "Учебная волна", 8, 26),
    (SUPPORT, "Камни поддержки", "Учебная поддержка", 1, 9),
    (MAX_LEVEL, "Камни умений", "Учебная волна", 20, 90),
])
def test_cut_gem_class_and_levels_are_independent_of_newlines(text, item_class, name, gem_level, required_level):
    item = parse_item(text)
    assert parse_item(text.replace("\n", "\r\n")) == item
    assert (item["item_class"], item["name"], item["gem_level"], item["required_level"]) == (
        item_class, name, gem_level, required_level,
    )
    assert item["item_level"] is None
    if text == SKILL:
        assert item["requirements"] == {"level": 26, "dexterity": 12, "intelligence": 15}
        assert item["properties"][-4:] == [
            "Требуется: Боевой посох", "Гнезда: G G", "Учебное описание.", "Вторая строка описания.",
        ]


@pytest.mark.parametrize("text", [
    TRUNCATED,
    TRUNCATED_COST,
    SKILL.partition("Гнезда:")[0] + "Гнезда",
    SKILL.replace("Уровень: 8", "Уровень:"),
    SKILL.replace("Уровень: 8", "Уровень: 8\nУровень: 9"),
    SKILL.replace("Уровень: 8", "Уровень: 20 (макс."),
    SKILL.replace("Уровень: 8", "Уровень: 20 (unmet)"),
    SKILL.replace("Уровень: 8", "Уровень: 20 (макс.)\nУровень: 19"),
    SKILL.replace("Уровень: 8", "Уровень: 0 (макс.)"),
    SKILL.replace("Требуется: Боевой посох", "Требуется: Уровень 42"),
])
def test_cut_gem_rejects_truncated_and_conflicting_fields(text):
    with pytest.raises(ItemFormatError, match="^invalid_item_format$") as error:
        parse_item(text)
    assert error.value.reason == "ambiguous_structure"


def test_scan_compact_and_full_share_outcomes_and_resume_only_transient_reads():
    desktop = Desktop()
    desktop.response = "normal"
    hotkey = desktop.hotkey
    copies = {6: MAX_LEVEL, 7: MAX_LEVEL, 8: UNSUPPORTED, 9: UNSUPPORTED, 10: TRUNCATED_COST, 12: SUPPORT}
    retry = False
    visited = []

    def copy(*keys):
        x = desktop.cursor[0] + 40
        visited.append(x)
        if x == 11 and not retry:
            # Ctrl+C leaves the previous point's clipboard bytes and sequence intact.
            desktop.events.append(keys)
        else:
            desktop.copy = copies.get(x, SUPPORT)
            hotkey(*keys)

    desktop.hotkey = copy

    async def scenario(observe, call):
        nonlocal retry
        points = [dict(id=f"p{x}", x=x, y=10) for x in range(6, 13)]
        opts = dict(points=points, guard_mode="off", limit=6, timeout_ms=0)
        summaries = []
        details = []
        for compact in (False, True):
            key = (await observe())["frame_id"]
            result, _ = await call("inspect_many", frame_id=key, compact=compact, **opts)
            data = result["data"]
            summaries.append(data["read_summary"])
            assert data["retry_indices"] == [5]
            query = dict(frame_id=key, control_lease_token=desktop.token)
            first, _ = await call("operation_results", **query)
            last, _ = await call("operation_results", offset=5, **query)
            assert first["data"]["read_summary"] == last["data"]["read_summary"] == summaries[-1]
            rows = first["data"]["results"] + last["data"]["results"]
            details.append(rows)
            for preview, row in zip(data["results"], rows, strict=True):
                for field in ("status", "fresh", "usable", "failure_stage", "failure_reason", "retryable"):
                    assert preview.get(field) == row.get(field)
            if compact:
                assert all("raw_text" not in row and "text" not in row for row in data["results"])
        assert summaries[0] == summaries[1] == {
            "requested": 7, "visited": 6, "usable": 2, "unparsed": 3, "not_visited": 1,
            "reasons": {"copy": {"clipboard_not_updated": 1},
                        "parse": {"unsupported_format": 2, "ambiguous_structure": 1}},
        }
        assert details[0] == details[1]
        first, duplicate, unknown, identical, broken, stale = details[1]
        assert first["fingerprint"] == duplicate["fingerprint"]
        assert first["text_ref"] != duplicate["text_ref"]
        assert first["item"]["gem_level"] == 20 and first["item"]["required_level"] == 90
        assert "Уровень: 20 (макс.)" in first["item"]["properties"]
        for row in (unknown, identical):
            assert row["fresh"] and not row["usable"] and row["raw_text"] == UNSUPPORTED
            assert "text_ref" not in row
            with pytest.raises(ItemFormatError) as error:
                parse_item(row["raw_text"])
            assert error.value.reason == row["failure_reason"] == "unsupported_format"
        assert broken["status"] == "unparsed" and broken["failure_reason"] == "ambiguous_structure"
        assert not broken["usable"] and "text_ref" not in broken
        assert stale["status"] == "no_update" and not stale["fresh"] and not stale["usable"]
        assert not {"raw_text", "text", "item", "text_ref"}.intersection(stale)

        retry = True
        retried, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], compact=True,
                                resume_id=data["resume_id"], retry_only=True, **opts)
        retried = retried["data"]
        assert retried["retry_indices"] == [] and [r["id"] for r in retried["results"]] == ["p11"]
        assert retried["read_summary"] == {
            "requested": 7, "visited": 6, "usable": 3, "unparsed": 3, "not_visited": 1,
            "reasons": {"parse": {"unsupported_format": 2, "ambiguous_structure": 1}},
        }
        assert visited == list(range(6, 12)) * 2 + [11]
        assert desktop.events == [("ctrl", "c")] * len(visited)

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("owner", ["normal", "ownerless"])
@pytest.mark.parametrize(("title", "level", "category"), [
    ("Другое имя", 1, "title"),
    ("Учебная поддержка", 2, "property_value"),
])
def test_support_card_conflict_survives_scan_and_detail_without_exposing_text(
    monkeypatch, owner, title, level, category, compact,
):
    desktop = Desktop()
    desktop.tool_profile = "poe2" if compact else "full"
    desktop.response = owner
    desktop.copy = SUPPORT
    card = Rectangle(left=24, top=8, width=4, height=4)
    monkeypatch.setattr(scan, "sample_tooltip", lambda *_args, **_kwargs: (card, card.crop(desktop.pixels)))
    reads = []

    def read(_crop, russian):
        reads.append(russian)
        return f"{title}\nПоддержка\nУровень: {level}\nТребуется: Уровень 9\nНе для публикации."

    monkeypatch.setattr(item_evidence, "_read_crop", read)

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        options = dict(capture_tooltips=True, compact=compact, timeout_ms=0)
        args = dict(options=options) if compact else options
        result, blocks = await call("inspect_many", frame_id=key, points=[dict(id="gem", x=6, y=10)],
                                    guard_mode="off", **args)
        detail, _ = await call("operation_results", frame_id=key, control_lease_token=desktop.token)
        for response in (result, detail):
            row, = response["data"]["results"]
            assert row["owner_verified"] is (owner == "normal")
            assert row["fresh"] and not row["usable"] and not row["retryable"]
            assert row["status"] == "tooltip_mismatch" and row["tooltip_conflict"] == category
            assert not {"text", "raw_text", "item", "text_ref", "fingerprint"}.intersection(row)
            assert all(private not in str(response) for private in (title, "Учебная поддержка",
                                                                    "Не для публикации."))
        assert result["data"]["read_summary"]["reasons"] == {"association": {"tooltip_mismatch": 1}}
        assert any(block.type == "image" for block in blocks) is not compact
        assert reads == [True] and desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("after_copy", [False, True])
def test_guard_abort_counts_only_the_point_reached_by_ctrl_c(after_copy):
    desktop = Desktop()
    desktop.response = "normal"
    desktop.copy = SKILL
    hotkey = desktop.hotkey
    move = desktop.move_to

    def copy(*keys):
        hotkey(*keys)
        if after_copy and len(desktop.events) == 2:
            desktop.pixels[0, 0] = 42

    def approach(x, y, duration):
        move(x, y, duration)
        if not after_copy and (x, y) == (-28, 10):
            desktop.pixels[0, 0] = 42

    desktop.hotkey = copy
    desktop.move_to = approach

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        points = [dict(id=str(x), x=x, y=10) for x in (6, 12, 20)]
        result, _ = await call("inspect_many", frame_id=key, points=points, timeout_ms=0, compact=True)
        assert result["error"] == "guard_changed"
        data = result["data"]
        assert data["next_index"] == 1 and data["processed"] == 1 and data["retry_indices"] == []
        assert [row["id"] for row in data["results"]] == ["6"]
        expected = {"requested": 3, "visited": 2 if after_copy else 1, "usable": 1, "unparsed": 0,
                    "not_visited": 1 if after_copy else 2,
                    "reasons": {"guard": {"guard_changed": 1}} if after_copy else {}}
        assert data["read_summary"] == expected
        details, _ = await call("operation_results", frame_id=key, control_lease_token=desktop.token)
        assert details["data"]["read_summary"] == expected
        assert desktop.events == [("ctrl", "c")] * expected["visited"]

        # A deliberate, independently revalidated continuation can finish the
        # interrupted point; it must replace rather than double-count its outcome.
        desktop.pixels[0, 0] = 0
        desktop.hotkey = hotkey
        desktop.move_to = move
        resumed, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], points=points,
                                timeout_ms=0, compact=True, resume_id=data["resume_id"])
        assert resumed["data"]["read_summary"] == {
            "requested": 3, "visited": 3, "usable": 3, "unparsed": 0, "not_visited": 0, "reasons": {},
        }

    run(desktop, scenario, "poe2")


def test_fresh_valid_copies_that_disagree_are_not_usable_or_retryable():
    desktop = Desktop()
    desktop.response = "ownerless"
    hotkey = desktop.hotkey

    def copy(*keys):
        desktop.copy = SKILL if not desktop.events else SUPPORT
        hotkey(*keys)

    desktop.hotkey = copy

    async def scenario(observe, call):
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                               points=[dict(id="gem", x=6, y=10)], timeout_ms=0, guard_mode="off")
        data = result["data"]
        row, = data["results"]
        assert row["fresh"] and row["format_valid"] and not row["usable"]
        assert row["failure_stage"] == "association" and row["failure_reason"] == "copy_mismatch"
        assert not row["retryable"] and data["retry_indices"] == [] and "text_ref" not in row
        assert data["read_summary"]["reasons"] == {"association": {"copy_mismatch": 1}}
        assert desktop.events == [("ctrl", "c")] * 2

    run(desktop, scenario, "poe2")
