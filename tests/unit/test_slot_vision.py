import numpy as np
import pytest

from winact_mcp.extensions.grid_vision import scan_grid
from winact_mcp.extensions.slot_vision import (
    follow_match, held_evidence, locate_sprite, placement_tint, slot_match, tiled_slot_match,
)
from winact_mcp.state.frames import Rectangle


@pytest.mark.parametrize("pitch", [35, 70])
@pytest.mark.parametrize(("width", "height"), [(1, 1), (2, 2), (2, 3), (2, 4)])
def test_outer_ruling_but_not_interior_content_can_change(pitch, width, height):
    empty = np.full((height*pitch, width*pitch, 3), 15, dtype=np.uint8)
    actual = empty.copy()
    actual[0] = 178
    assert slot_match(actual, empty)
    actual[-1] = 129
    actual[:, [0, -1]] = 112
    actual[1:-1, 1:-1] += 1
    assert slot_match(actual, empty)
    actual[pitch//2, pitch//2] = 57
    assert not slot_match(actual, empty)


@pytest.mark.parametrize(("pitch", "rows", "cols"), [(35, 1, 1), (35, 2, 2), (70, 3, 2), (70, 4, 2)])
def test_tiled_empty_reference_ignores_internal_rulings_only(pitch, rows, cols):
    reference = np.full((pitch, pitch, 3), 12, dtype=np.uint8)
    actual = np.tile(reference, (rows, cols, 1))
    actual[::pitch] = 120
    actual[pitch-1::pitch] = 105
    actual[:, ::pitch] = 50
    actual[:, pitch-1::pitch] = 160
    assert tiled_slot_match(actual, reference)
    actual[-2, -2] = 63
    assert not tiled_slot_match(actual, reference)


def test_tiled_fractional_pitch_keeps_last_cell_and_rejects_incomplete_footprints():
    reference = np.zeros((35, 35, 3), dtype=np.uint8)
    actual = np.zeros((103, 71, 3), dtype=np.uint8)
    actual[[34, 68], :] = 128
    actual[:, 35] = 128
    assert tiled_slot_match(actual, reference)
    assert not tiled_slot_match(actual[:, :-5], reference)
    actual[101, 69] = 255
    assert not tiled_slot_match(actual, reference)


def test_fractional_pitch_does_not_hide_evidence_in_extra_strip():
    short = np.zeros((34, 35, 3), dtype=np.uint8)
    tall = np.zeros((35, 34, 3), dtype=np.uint8)
    assert slot_match(short, tall) and slot_match(tall, short)
    tall[-2, 10] = 255
    assert not slot_match(short, tall) and not slot_match(tall, short)
    assert not slot_match(short, short[:-2])


def test_tiny_slots_and_sprites_require_exact_evidence():
    slot = Rectangle(left=0, top=0, width=4, height=4)
    item = np.full((4, 4, 3), 144, dtype=np.uint8)
    assert held_evidence(item, slot, item) == (1, 1.0, None)
    changed = item.copy()
    changed[0, 0, 0] += 1
    assert not slot_match(changed, item)
    assert held_evidence(changed, slot, item)[0] == 0
    assert not follow_match(changed, item)


@pytest.mark.parametrize(("size", "pitch"), [(12, 70), (24, 35)])
def test_scan_reserves_outlined_items_with_empty_interiors_and_partial_strokes(size, pitch):
    side = size*pitch + 1
    pixels = np.zeros((side, side, 3), dtype=np.uint8)
    pixels[0] = 100
    pixels[-1] = 95
    pixels[:, 0] = 55
    pixels[:, -1] = 125
    outline = (190, 205, 170)
    for cell in (pixels[:pitch, :pitch], pixels[:3*pitch, pitch:4*pitch]):
        cell[[0, -1]] = outline
        cell[:, [0, -1]] = outline
    pixels[:pitch-1, 4*pitch] = outline
    pixels[pitch//2, 5*pitch+4] = 127
    box = Rectangle(left=0, top=0, width=side, height=side)
    ref = Rectangle(left=pitch, top=4*pitch, width=pitch, height=pitch)
    result = scan_grid(pixels, box, size, ref, outline)
    assert [(row["id"], row["width"], row["height"]) for row in result["footprints"]] == [
        ("c1r1", 1, 1), ("c2r1", 3, 3),
    ]
    assert result["unknown_cells"] == [{"column": 5, "row": 1}, {"column": 6, "row": 1}]
    assert len(result["empty_cells"]) == size*size - 12
    assert {"column": size, "row": size} in result["empty_cells"]


def _icon(pitch):
    item = np.zeros((pitch, pitch, 3), dtype=np.uint8)
    item[pitch//5:pitch//2, pitch//5:4*pitch//5] = (214, 95, 5)
    item[pitch//2:4*pitch//5, pitch//5:2*pitch//5] = (200, 210, 210)
    return item


@pytest.mark.parametrize(("pitch", "scale"), [(70, 1), (35, 2)])
@pytest.mark.parametrize(("tint", "valid"), [((4, 95, 16), True), ((120, 5, 10), False), ((25, 26, 26), None)])
@pytest.mark.parametrize("overlay", [False, True])
def test_sprite_on_coloured_backing_or_under_tint(pitch, scale, tint, valid, overlay):
    item = _icon(pitch)
    carried = item.repeat(scale, axis=0).repeat(scale, axis=1)
    if overlay:
        carried = (carried * .5 + tint).astype(np.uint8)
    else:
        carried[(carried == 0).all(axis=2)] = tint
    slot = Rectangle(left=pitch-pitch//2, top=pitch-pitch//2, width=pitch, height=pitch)
    pixels = np.zeros((2*pitch, 2*pitch, 3), dtype=np.uint8)
    start = pitch - len(carried)//2
    pixels[start:start+len(carried), start:start+len(carried)] = carried
    actual, confidence, placement = held_evidence(pixels, slot, item)
    assert actual == scale and .90 <= confidence <= 1
    assert placement is valid
    assert not held_evidence(pixels, slot, item[::-1])[0]
    assert not held_evidence(pixels, slot, item[:, :, ::-1])[0]


@pytest.mark.parametrize(("scale", "slot_only"), [(1, True), (2, False), (2, True)])
def test_thin_ring_on_saturated_placement_feedback(scale, slot_only):
    slot = Rectangle(left=18, top=18, width=35, height=35)
    item = np.zeros((35, 35, 3), dtype=np.uint8)
    y, x = np.ogrid[-17:18, -17:18]
    distance = x*x + y*y
    item[(distance >= 70) & (distance <= 122)] = (165, 160, 175)
    item[5:11, 13:20] = (195, 215, 245)
    sprite = item.repeat(scale, axis=0).repeat(scale, axis=1)
    pixels = np.zeros((70, 70, 3), dtype=np.uint8)
    offset = 35 - len(sprite)//2
    pixels[offset:offset+len(sprite), offset:offset+len(sprite)] = sprite
    tinted = slot.crop(pixels) if slot_only else pixels
    tinted[(tinted == 0).all(axis=2)] = (195, 15, 10)
    actual, confidence, valid = held_evidence(pixels, slot, item)
    assert actual == scale and confidence >= .9 and valid is False


def test_held_stack_requires_both_resized_count_and_recentered_art():
    slot = Rectangle(left=0, top=0, width=70, height=70)
    stored = np.full((70, 70, 3), (3, 2, 28), dtype=np.uint8)
    held = np.full_like(stored, (2, 28, 2))
    art = np.random.default_rng(61).integers(40, 170, (34, 34, 3), dtype=np.uint8)
    stored[30:64, 30:64] = held[29:63, 29:63] = art
    for image, size in ((stored, 14), (held, 16)):
        badge = image[8:8+size, 8:8+size]
        badge[:, -3:] = 245
        middle = size // 2
        badge[:3, :middle] = badge[-3:, :middle] = badge[:, middle-3:middle] = 245
    scale, confidence, valid = held_evidence(held, slot, stored)
    assert scale == 1 and confidence >= .90 and valid is True
    wrong_item = held.copy()
    wrong_item[29:63, 29:63] = art[::-1]
    assert not held_evidence(wrong_item, slot, stored)[0]
    held[8:24, 8:24] = (2, 28, 2)
    held[8:24, 8:11] = 245
    assert not held_evidence(held, slot, stored)[0]


def test_recentered_tall_sprite_on_green_probe():
    slot = Rectangle(left=0, top=0, width=140, height=210)
    sprite = np.zeros((210, 140, 3), dtype=np.uint8)
    sprite[16:190:5, 17:113] = (190, 150, 140)
    sprite[15:182, 25:100:7] = (95, 117, 150)
    carried = np.zeros_like(sprite)
    carried[:-2, :-2] = sprite[2:, 2:]
    carried[(carried == 0).all(axis=2)] = (2, 77, 4)
    scale, score, valid = held_evidence(carried, slot, sprite)
    assert scale == 1 and score >= .90 and valid is True
    assert not held_evidence(carried, slot, sprite[::-1])[0]


@pytest.mark.parametrize("length", [1, 35])
def test_a_speck_or_ruling_is_not_a_sprite(length):
    slot = Rectangle(left=0, top=0, width=35, height=35)
    pixels = np.zeros((35, 35, 3), dtype=np.uint8)
    pixels[17, 17-length//2:18+length//2] = 255
    assert not follow_match(pixels, pixels)
    assert not held_evidence(pixels, slot, pixels)[0]


@pytest.mark.parametrize("gem", [False, True])
@pytest.mark.parametrize("plane", [0, 1, 2])
def test_locate_translated_sprite_using_edges_in_one_channel(gem, plane):
    rng = np.random.default_rng(34)
    item = np.zeros((48, 48, 3), dtype=np.uint8)
    item[:, :, plane] = rng.integers(15, 240, (48, 48), dtype=np.uint8)
    nominal = Rectangle(left=21, top=20, width=48, height=48)
    moved = Rectangle(left=27, top=25, width=48, height=48)
    scope = Rectangle(left=16, top=16, width=66, height=66)
    pixels = np.zeros((95, 95, 3), dtype=np.uint8)
    moved.crop(pixels)[:] = item
    assert locate_sprite(pixels, nominal, item, scope, gem=gem) == moved
    # The edge channel nominates the position, but cannot stand in for RGB identity.
    moved.crop(pixels)[:, :, (plane + 1) % 3] = rng.integers(15, 240, (48, 48), dtype=np.uint8)
    moved.crop(pixels)[:, :, (plane + 2) % 3] = rng.integers(15, 240, (48, 48), dtype=np.uint8)
    assert locate_sprite(pixels, nominal, item, scope, gem=gem) is None


@pytest.mark.parametrize("gem", [False, True])
@pytest.mark.parametrize("order", [(0, 1, 2), (0, 2, 1), (2, 1, 0)])
@pytest.mark.parametrize("shifted", [False, True])
def test_locate_sprite_uses_other_channels_when_periodic_edges_disappear(gem, order, shifted):
    item = np.empty((48, 48, 3), dtype=np.uint8)
    item[:, :, 0] = 50
    blocks = np.random.default_rng(93).choice([30, 210], (6, 6))
    item[:, :, 1] = blocks.repeat(8, axis=0).repeat(8, axis=1)
    item[:, :, 2] = np.tile([100, 100, 124, 124], 12)
    observed = item.copy()
    observed[:, :, 2] = 112

    nominal = Rectangle(left=20, top=20, width=48, height=48)
    moved = Rectangle(left=26, top=25, width=48, height=48) if shifted else nominal
    scope = Rectangle(left=16, top=16, width=66, height=66) if shifted else nominal
    pixels = np.zeros((92, 92, 3), dtype=np.uint8)
    moved.crop(pixels)[:] = observed[:, :, order]
    assert locate_sprite(pixels, nominal, item[:, :, order], scope, gem=gem) == moved


@pytest.mark.parametrize("gem", [False, True])
@pytest.mark.parametrize("conflicting_plane", [0, 1, 2])
@pytest.mark.parametrize("shifted", [False, True])
@pytest.mark.parametrize("partial_conflict", [False, True])
def test_locate_sprite_rejects_measurable_channel_conflict(gem, conflicting_plane, shifted, partial_conflict):
    item = np.full((48, 48, 3), 50, dtype=np.uint8)
    item[:, :, conflicting_plane] = np.tile([100, 100, 124, 124], 12)
    blocks = np.indices((6, 6)).sum(axis=0) % 2
    item[:, :, (conflicting_plane + 1) % 3] = 30 + 180 * blocks.repeat(8, axis=0).repeat(8, axis=1)
    observed = item.copy()
    rows = slice(8, 24) if partial_conflict else slice(None)
    observed[rows, :, conflicting_plane] = 224 - observed[rows, :, conflicting_plane]

    nominal = Rectangle(left=20, top=20, width=48, height=48)
    moved = Rectangle(left=26, top=25, width=48, height=48) if shifted else nominal
    scope = Rectangle(left=16, top=16, width=66, height=66) if shifted else nominal
    pixels = np.zeros((92, 92, 3), dtype=np.uint8)
    moved.crop(pixels)[:] = observed
    assert locate_sprite(pixels, nominal, item, scope, gem=gem) is None


@pytest.mark.parametrize("gem", [False, True])
@pytest.mark.parametrize("plane", [0, 1, 2])
@pytest.mark.parametrize("amplitude", [-48, -24, -22, -21, -20, -1, 0, 1, 20, 21, 22, 24, 48])
def test_locate_sprite_preserves_edge_polarity_at_any_nonzero_gain(gem, plane, amplitude):
    item = np.full((48, 48, 3), 50, dtype=np.uint8)
    phase = np.tile([0, 0, 1, 1], 12)
    item[:, :, plane] = 100 + 24 * phase
    blocks = np.indices((6, 6)).sum(axis=0) % 2
    item[:, :, (plane + 1) % 3] = 30 + 180 * blocks.repeat(8, axis=0).repeat(8, axis=1)
    observed = item.copy()
    observed[:, :, plane] = 112 - amplitude // 2 + amplitude * phase
    nominal = Rectangle(left=0, top=0, width=48, height=48)
    assert locate_sprite(observed, nominal, item, nominal, gem=gem) == (nominal if amplitude >= 0 else None)


def test_locate_sprite_rejects_sparse_opposite_edges():
    item = np.full((48, 48, 3), 50, dtype=np.uint8)
    phase = np.tile([0, 0, 1, 1], 12)
    item[:, :, 0] = 100 + 24 * phase
    blocks = np.indices((6, 6)).sum(axis=0) % 2
    item[:, :, 1] = 30 + 180 * blocks.repeat(8, axis=0).repeat(8, axis=1)
    observed = item.copy()
    observed[:, :, 0] = 112
    observed[20, :, 0] = 112 - phase
    nominal = Rectangle(left=0, top=0, width=48, height=48)
    assert locate_sprite(observed, nominal, item, nominal) is None


def test_locate_sprite_keeps_nominal_rgb_fallback_without_measurable_edges():
    item = np.zeros((48, 48, 3), dtype=np.uint8)
    item[:, :, 1] = 2 * np.arange(48)[None, :] + (np.arange(48) % 8 >= 4)[:, None] * 90
    pixels = item + np.uint8(5)
    nominal = Rectangle(left=0, top=0, width=48, height=48)
    assert locate_sprite(pixels, nominal, item, nominal) == nominal
    scope = Rectangle(left=1, top=0, width=47, height=48)
    assert locate_sprite(pixels, nominal, item, scope) is None


def test_locate_sprite_keeps_exact_hits_inside_search_scope():
    item = np.random.default_rng(39).integers(15, 240, (48, 48, 3), dtype=np.uint8)
    pixels = np.zeros((95, 95, 3), dtype=np.uint8)
    nominal = Rectangle(left=27, top=25, width=48, height=48)
    nominal.crop(pixels)[:] = item
    scope = Rectangle(left=0, top=0, width=74, height=73)
    assert locate_sprite(pixels, nominal, item, scope) is None
    assert locate_sprite(pixels, nominal, item, scope.model_copy(update={"width": 75})) == nominal


@pytest.mark.parametrize("gem", [False, True])
@pytest.mark.parametrize("unique_green", [False, True])
def test_secondary_edges_need_rgb_to_distinguish_periodic_matches(gem, unique_green):
    nominal = Rectangle(left=20, top=23, width=48, height=48)
    band = np.empty((48, 64, 3), dtype=np.uint8)
    band[:, :, 0] = 50
    band[:, :, 1] = 60
    band[:, :, 2] = np.tile([55, 55, 185, 185, 185, 185, 55, 55], 8)
    if unique_green:
        detail = np.random.default_rng(44).integers(20, 220, (6, 6), dtype=np.uint8)
        band[:, 8:56, 1] = detail.repeat(8, axis=0).repeat(8, axis=1)
    item = band[:, 8:56].copy()
    pixels = np.zeros((92, 92, 3), dtype=np.uint8)
    pixels[23:71, 12:76] = band + [3, 5, 2]
    assert locate_sprite(pixels, nominal, item, gem=gem) == (nominal if unique_green else None)


@pytest.mark.parametrize("plane", [0, 1, 2])
def test_locate_sprite_refuses_ambiguous_edge_translation(plane):
    item = np.zeros((48, 48, 3), dtype=np.uint8)
    tile = np.random.default_rng(40).integers(15, 240, (48, 8), dtype=np.uint8)
    item[:, :, plane] = np.tile(tile, (1, 6))
    pixels = np.zeros((92, 92, 3), dtype=np.uint8)
    pixels[23:71, 12:76, plane] = np.tile(tile, (1, 8))
    nominal = Rectangle(left=21, top=21, width=48, height=48)
    assert locate_sprite(pixels, nominal, item) is None


def test_follow_checks_artwork_through_tint_changes_and_over_new_neighbours():
    carried = _icon(66)
    moved = carried.copy()
    transparent = (carried == 0).all(axis=2)
    carried[transparent] = (5, 110, 15)
    moved[transparent] = (115, 8, 11)
    assert follow_match(moved, carried)
    assert not follow_match(moved[::-1], carried)
    assert not follow_match(moved[:, :, ::-1], carried)
    neighbours = np.random.default_rng(45).integers(0, 255, carried.shape, dtype=np.uint8)
    neighbours[17:50, 17:50] = carried[17:50, 17:50]
    assert follow_match(neighbours, carried)


@pytest.mark.parametrize(("color", "valid"), [((12, 88, 10), True), ((84, 18, 6), False), ((38, 43, 40), None)])
def test_tint_or_featureless_patch_does_not_prove_held_item(color, valid):
    slot = Rectangle(left=0, top=0, width=35, height=35)
    pixels = np.full((35, 35, 3), color, dtype=np.uint8)
    assert placement_tint(pixels) is valid
    assert held_evidence(pixels, slot, _icon(35))[0] == 0
    assert held_evidence(pixels, slot, pixels)[0] == 0
    assert not follow_match(pixels, pixels)
