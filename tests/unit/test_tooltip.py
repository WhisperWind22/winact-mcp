"""Deterministic hover evidence in observation pixels, without a desktop."""

import numpy as np
import pytest

from winact_mcp.core.tooltip import contact_sheet, find_tooltip
from winact_mcp.state.frames import Rectangle


@pytest.mark.parametrize("left,point", [(0, (55, 40)), (132, (123, 40))])
def test_edge_panel_uses_both_samples_not_the_animated_background(left, point):
    before = np.full((96, 180, 3), 250, dtype=np.uint8)
    first = np.full_like(before, 120)
    second = np.full_like(before, 180)
    panel = Rectangle(left=left, top=18, width=48, height=60)
    for sample in first, second:
        crop = panel.crop(sample)
        crop[:] = (4, 6, 8)
        crop[10:13, 8:-8] = 250  # text matching the baseline leaves holes
        crop[20:24, 8:-8] = (230, 180, 20)
    assert find_tooltip(before, first, second, point) == panel


@pytest.mark.parametrize("y", [9, 90])
def test_panel_directly_above_or_below_cursor(y):
    before = np.zeros((100, 160, 3), dtype=np.uint8)
    after = before.copy()
    after[20:70, 30:100] = 240
    assert find_tooltip(before, after, after, (65, y)) == Rectangle(
        left=30, top=20, width=70, height=50,
    )


def test_overlapping_translucent_cards_with_decorated_header_and_dark_footer():
    before = np.full((360, 480, 3), 60, dtype=np.uint8)
    before[40:210, 100:340] = 10
    before[40, 100:340] = (200, 160, 90)
    after = np.full_like(before, 60)
    after[40:210, 180:420] //= 5
    after[40, 180:420] = (200, 160, 90)
    after[41:70, 180:420:2] = (90, 60, 30)
    after[84, 202:398] = (180, 120, 50)
    after[110:190:4, 220:380:3] = 185
    point = (306, 322)
    assert find_tooltip(before, after, after, point) == Rectangle(
        left=180, top=40, width=240, height=170,
    )
    assert find_tooltip(after, after, after, point) is None
    assert find_tooltip(before, before, after, point) is None
    assert find_tooltip(after, before, before, point) is None


def test_side_card_over_a_bright_tab_ends_where_grid_returns():
    before = np.full((400, 600, 3), 65, dtype=np.uint8)
    before[130:148] = 210
    after = before.copy()
    after[:240, 50:380] //= 5
    after[0, 50:380] = 220
    after[10:20, 140:240] = 180
    after[80:230:5, 100:330:3] = 175
    assert find_tooltip(before, after, after, (400, 205)) == Rectangle(
        left=50, top=0, width=330, height=240,
    )


@pytest.mark.parametrize("side", ["left", "right"])
def test_bright_scenery_touching_title_does_not_enlarge_card(side):
    before = np.full((320, 560, 3), 70, np.uint8)
    first = before.copy()
    card = Rectangle(left=100, top=20, width=360, height=164)
    pixels = card.crop(first)
    pixels[:] = 8
    pixels[0] = 210
    pixels[15:30, 90:260:2] = 190
    pixels[78:145:4, 40:320:3] = 175
    second = first.copy()
    edge = slice(82, 100) if side == "left" else slice(460, 478)
    second[20:160, edge] = 150
    assert find_tooltip(before, first, second, (280, 216)) == card


@pytest.mark.parametrize("width", [590, 1098])
def test_wide_side_card_ends_at_restored_pixels_not_a_bright_text_line(width):
    before = np.full((720, 1600, 3), 65, dtype=np.uint8)
    after = before.copy()
    bounds = Rectangle(left=160, top=0, width=width, height=325)
    card = bounds.crop(after)
    card[:] = 8
    card[0] = 220
    card[10:20, 140:240] = 180
    card[80:225:5, 100:-100:3] = 175
    card[240:250, ::2] = 180
    card[270:310:4, 60:-60:3] = 145
    assert find_tooltip(before, after, after, (124, 200)) == bounds


def test_card_above_item_does_not_end_at_a_bright_interior_rule():
    before = np.full((720, 800, 3), 65, dtype=np.uint8)
    after = before.copy()
    bounds = Rectangle(left=40, top=30, width=480, height=342)
    card = bounds.crop(after)
    card[:] = 8
    card[0] = 220
    card[10:20, 140:240] = 180
    card[80:210:5, 100:380:3] = 175
    card[225:231, :300] = 180
    card[270:320:4, 50:430:3] = 145
    assert find_tooltip(before, after, after, (120, 410)) == bounds


def test_side_card_ends_even_with_half_the_footer_obscured_by_shortcuts():
    before = np.full((400, 600, 3), 65, dtype=np.uint8)
    after = before.copy()
    after[:240, 50:380] = 8
    after[0, 50:380] = 220
    after[10:20, 140:240] = 180
    after[80:230:5, 100:330:3] = 175
    after[130, 50:380] = 200
    after[240:300, 215:380] = 12
    assert find_tooltip(before, after, after, (400, 205)) == Rectangle(
        left=50, top=0, width=330, height=240,
    )


def test_stat_underline_cannot_borrow_a_grid_edge_below_the_card():
    before = np.full((540, 640, 3), 60, dtype=np.uint8)
    before[220:400, 180:360] = 8
    before[270:350:3, 190:350:2] = 180
    after = before.copy()
    after[10:220, 30:450] = 5
    after[10, 30:450] = 210
    after[24:40, 160:340:2] = 170
    after[90:200:3, 95:375:2] = 180
    after[205, 185:345] = 185
    after[230:250, 215:312:3] = 145
    assert find_tooltip(before, after, after, (174, 240)) == Rectangle(
        left=30, top=10, width=420, height=210,
    )


def test_card_stability_allows_only_sparse_dark_animation_not_glyph_changes():
    from winact_mcp.core.scan_vision import same_card

    before = np.zeros((100, 150, 3), np.uint8)
    before[20:29, 40:60] = 175
    after = before.copy()
    after[60:65, 12:20] = 30
    assert same_card(before, after)
    after[20, 40] = 165  # Translucent lettering over an animated background.
    assert same_card(before, after)
    after[20, 40] = 0
    assert not same_card(before, after)
    assert not same_card(after, before)
    after[:] = 30
    assert not same_card(np.zeros_like(after), after)


def test_grid_stroke_above_rounded_panel_is_not_a_second_header():
    before = np.full((360, 480, 3), 60, dtype=np.uint8)
    after = before.copy()
    after[30:48, 30:270] = 145
    after[50:220, 48:296] = 5
    after[50, 52:292] = 210
    after[60:68, 100:210:2] = 185
    after[130:200:4, 80:260:3] = 200
    assert find_tooltip(before, after, after, (160, 245)) == Rectangle(
        left=52, top=50, width=240, height=170,
    )


@pytest.mark.parametrize("line", [30, 54])
def test_unchanged_tab_underline_above_card_does_not_borrow_its_footer(line):
    before = np.full((360, 480, 3), 60, dtype=np.uint8)
    before[line, 35:310] = 210
    after = before.copy()
    after[55:220, 48:296] = 5
    after[55, 48:296] = 210
    after[65:73, 100:210:2] = 185
    after[130:200:4, 80:260:3] = 200
    assert find_tooltip(before, after, after, (160, 245)) == Rectangle(
        left=48, top=55, width=248, height=165,
    )


def test_successive_items_share_card_position_but_not_title_and_stats():
    before = np.full((300, 460, 3), 60, dtype=np.uint8)
    box = Rectangle(left=150, top=30, width=260, height=160)
    card = box.crop(before)
    card[:] = 9
    card[0] = (185, 144, 82)
    card[15:23, 70:150:2] = 230
    card[80:135:4, 22:220:4] = 165
    after = before.copy()
    updated = box.crop(after)
    updated[15:23, 70:150:2] = 9
    updated[15:23, 71:151:2] = 230
    point = (292, 225)
    assert find_tooltip(before, after, after, point) is None
    updated[84:92, 88:127:3] = 240
    assert find_tooltip(before, after, after, point) == box
    assert find_tooltip(before, before, after, point) is None
    assert find_tooltip(after, after, after, point) is None


def test_result_is_in_observe_space_even_when_search_is_local():
    before = np.zeros((60, 2400, 3), dtype=np.uint8)
    after = before.copy()
    after[10:42, 2250:2340, 2] = 255
    after[15:47, 30:120] = 255  # unrelated distant notification
    assert find_tooltip(before, after, after, (2220, 45)) == Rectangle(
        left=2250, top=10, width=90, height=32,
    )


def test_removed_panel_does_not_compete_with_new_panel():
    before = np.zeros((96, 180, 3), dtype=np.uint8)
    before[10:70, 5:65] = 220
    after = np.zeros_like(before)
    after[10:70, 110:170] = 220
    assert find_tooltip(before, after, after, (88, 45)) == Rectangle(
        left=110, top=10, width=60, height=60,
    )


def test_stale_disappearing_or_recolored_panel_is_not_new():
    before = np.zeros((96, 180, 3), dtype=np.uint8)
    before[10:70, 5:65] = 220
    for color in (220, 0, 100):
        after = before.copy()
        after[10:70, 5:65] = color
        assert find_tooltip(before, after, after, (88, 45)) is None


def test_late_moving_and_ambiguous_panels_are_unverified():
    before = np.zeros((96, 180, 3), dtype=np.uint8)
    first = before.copy()
    first[10:70, 5:65] = 220
    point = (88, 45)
    assert find_tooltip(before, before, first, point) is None
    assert find_tooltip(before, first, np.roll(first, 1, axis=1), point) is None
    first[10:70, 110:170] = 180
    assert find_tooltip(before, first, first, point) is None


def test_scene_change_noise_and_hover_highlight_do_not_qualify():
    before = np.zeros((96, 360, 3), dtype=np.uint8)
    point = (100, 45)
    scene = np.full_like(before, 200)
    highlight = before.copy()
    highlight[32:56, 90:114] = 190
    distant = before.copy()
    distant[20:60, 300:340] = 190
    noise = before.copy()
    noise[10:70:2, 120:180:2] = 200
    for after in scene, highlight, distant, noise:
        assert find_tooltip(before, after, after, point) is None


def test_three_slots_keep_ids_and_gap_without_exposing_surroundings():
    frame = np.zeros((40, 100, 3), dtype=np.uint8)
    frame[:] = (0, 255, 0)
    frame[4:12, 2:20] = (255, 0, 0)
    frame[4:12, 82:] = (0, 0, 255)
    sheet = contact_sheet([("A", frame[4:12, 2:20]), ("B", None), ("C", frame[4:12, 82:])], 3)
    assert sheet.dtype == np.uint8 and sheet.shape[2] == 3
    left, gap, right = np.split(sheet, 3, axis=1)
    assert np.count_nonzero(np.all(left == (255, 0, 0), axis=2)) == 8 * 18
    assert np.count_nonzero(np.all(right == (0, 0, 255), axis=2)) == 8 * 18
    assert not np.any(np.all(sheet == (0, 255, 0), axis=2))
    assert np.all(gap[..., 0] == gap[..., 1]) and np.all(gap[..., 1] == gap[..., 2])
    relabelled = contact_sheet([("A", frame[4:12, 2:20]), ("Z", None), ("C", frame[4:12, 82:])], 3)
    assert not np.array_equal(gap, np.split(relabelled, 3, axis=1)[1])


def test_sheet_shrinks_large_crops_proportionally_and_keeps_last_slot():
    crop = np.zeros((1200, 600, 3), dtype=np.uint8)
    crop[..., 0] = 255
    sheet = contact_sheet([(str(i), None) for i in range(19)] + [("W" * 32, crop)], 1)
    assert sheet.shape[0] <= 4096 and sheet.shape[1] <= 2000
    red = np.all(sheet == (255, 0, 0), axis=2)
    ys, xs = np.nonzero(red)
    assert ys.min() >= 19 * sheet.shape[0] // 20
    assert abs((ys.max() - ys.min() + 1) - 2 * (xs.max() - xs.min() + 1)) <= 1


@pytest.mark.parametrize("label", ["", "x" * 33, "line\nbreak", "é"])
def test_sheet_rejects_invalid_labels(label):
    with pytest.raises(ValueError):
        contact_sheet([(label, None)], 1)


@pytest.mark.parametrize("count,columns", [(0, 1), (51, 1), (1, 0), (1, 6)])
def test_sheet_rejects_out_of_bounds_layout(count, columns):
    with pytest.raises(ValueError):
        contact_sheet([(str(i), None) for i in range(count)], columns)
