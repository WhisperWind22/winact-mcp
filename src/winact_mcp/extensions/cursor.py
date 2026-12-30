"""Read-only cursor evidence, bound to the original observation or pending pickup."""

from __future__ import annotations

from base64 import b64decode
from binascii import Error as Base64Error
from collections.abc import Callable
from functools import cache
from hashlib import sha256
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import FrameTarget, same_pixels
from winact_mcp.extensions.equipment_motion import RecoveryIdentity, _Columns, _Rows
from winact_mcp.extensions.gem_socket import SkillReader, SupportSocket, verify_support_target
from winact_mcp.extensions.grid_calibration import calibrate
from winact_mcp.extensions.slot_vision import (
    held_evidence, inventory_cell_art_score, locate_sprite, placement_tint, slot_match, sprite_matches, tiled_slot_match,
)
from winact_mcp.extensions.transfer_identity import character_name_matches, ordered_game_poses
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle


class GemMotion(BaseModel):
    """Caller-supplied archived evidence, never an input or recovery credential."""

    model_config = ConfigDict(strict=True, extra="forbid")
    first_frame_id: str = Field(pattern=r"^[0-9a-f]{32}$", description="First fresh observe under the same lease.")
    source_observation_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$",
                                              description="Optional original observation used by strict inspect_item.")
    source_inspection_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$",
                                             description="Optional strict inspect_item operation on that observation.")
    source_copy: str = Field(min_length=1, max_length=16000, description="Original full Ctrl+C text, not a tooltip.")
    expected_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$", description="Original inspect_item SHA-256.")
    source_art_rgb: str | None = Field(default=None, min_length=9216, max_length=9216, description=(
        "Central 48×48 native RGB as base64 for archive-only diagnostics; omit with a bound strict inspection."
    ))
    probes: list[Rectangle] = Field(min_length=2, max_length=2, description="Two disjoint 1×1 backpack cells under the two poses.")
    empty_row: Rectangle | None = Field(default=None, description="Full recognised empty skills row for a skill gem.")
    support_socket: SupportSocket | None = Field(default=None, description="A specific empty support socket for a support gem.")
    settle: bool = Field(default=False, description="Allow bounded read-only settling of the latest pose.")
    icon_centers: list[Annotated[list[int], Field(min_length=2, max_length=2)]] | None = Field(
        default=None, min_length=2, max_length=2,
        description="Optional frame-local search hints; never override agreement with pointer motion.",
    )


class EquipmentCursorMotion(BaseModel):
    """Two-pose diagnostic only; an archive is not an identity credential."""

    model_config = ConfigDict(extra="forbid")
    first_frame_id: str = Field(pattern=r"^[0-9a-f]{32}$", description="Earlier observe in the current lease.")
    source_art_rgb: str = Field(min_length=39200, max_length=80656, description=(
        "Base64 of the complete native RGB crop of the historically occupied 2×1 or 2×2 source."
    ))
    probes: tuple[Rectangle, Rectangle] = Field(description=(
        "Disjoint equal-footprint native backpack rectangles (2×1 or 2×2), in pose order."
    ))
    columns: _Columns
    rows: _Rows
    identity: RecoveryIdentity


def equipment_cursor_motion_evidence(op: CheckedAction, first: Frame, source: Rectangle,
                                     spec: EquipmentCursorMotion) -> dict[str, Any]:
    import numpy as np

    from winact_mcp.extensions.equipment_motion import _locate_equipment_sprite, _prove_empty
    from winact_mcp.extensions.equipment_templates import empty_equipment_slot, nonweapon_equipment, weapon_set_i_guards
    from winact_mcp.extensions.inventory import _character_anchors

    second, target = op.frame, op.target
    if not ordered_game_poses(first, second):
        raise FrameRefusal("equipment_cursor_frames_mismatch")
    a, b = spec.probes
    xs, ys = spec.columns, spec.rows
    boxes = (source, a, b)
    rows = 1 if a.height <= 71 else 2

    def footprint(box: Rectangle) -> bool:
        return (box.left in xs[:-2] and box.top in ys[:-rows]
                and box.left + box.width == xs[xs.index(box.left)+2]
                and box.top + box.height == ys[ys.index(box.top)+rows])

    # An equipment source is eligible only at a recognized, exactly
    # calibrated non-weapon position of the same item footprint.
    equipped = (nonweapon_equipment(source, xs[0], ys[0]) and source.width == 142
                and source.height == (77 if rows == 1 else 142))
    if (any(t - s not in (70, 71) for edges in (xs, ys) for s, t in zip(edges, edges[1:]))
            or not all(footprint(box) for box in (a, b)) or not (equipped or footprint(source))
            or any(x.overlaps(y) for i, x in enumerate(boxes) for y in boxes[:i])
            or any(frame.cursor != frame.screen(box.center)
                   for frame, box in zip((first, second), spec.probes, strict=True))):
        raise FrameRefusal("equipment_cursor_invalid_layout")
    try:
        art = np.frombuffer(b64decode(spec.source_art_rgb, validate=True), dtype=np.uint8).reshape(
            source.height, source.width, 3)
    except (Base64Error, ValueError) as exc:
        raise FrameRefusal("equipment_cursor_art_unverified") from exc
    if not sprite_matches(art, art):
        raise FrameRefusal("equipment_cursor_art_unverified")
    label = spec.identity.region
    anchors = _character_anchors(first, label)
    _character_anchors(second, label)
    markers = weapon_set_i_guards(xs[0], ys[0], first.pixels)
    weapon_set_i_guards(xs[0], ys[0], second.pixels)
    search = tuple(Rectangle(left=box.left-4, top=box.top-4, width=box.width+8, height=box.height+8)
                   for box in spec.probes)
    if search[0].overlaps(search[1]) or any(zone.overlaps(source) for zone in search):
        raise FrameRefusal("equipment_cursor_invalid_layout")
    checked = tuple(CaptureRegion(*first.screen((r.left, r.top)), r.width, r.height)
                    for r in (source, *search, label, *anchors, *markers))
    if not op.context.check_policy("read_regions", {}):
        raise FrameRefusal("policy_denied")
    if reason := target.regions_unoccluded(second, checked):
        raise FrameRefusal(reason)
    current = target.refresh(second, second.region, second.cursor)
    if not same_pixels(label.crop(first.pixels), label.crop(second.pixels)):
        raise FrameRefusal("equipment_cursor_character_unverified")
    if (not character_name_matches(op, current, label, spec.identity.character, expires=second.expires)
            or not same_pixels(label.crop(first.pixels), label.crop(current.pixels))):
        raise FrameRefusal("equipment_cursor_character_unverified")
    current = target.refresh(second, second.region, second.cursor)
    if reason := target.regions_unoccluded(second, checked):
        raise FrameRefusal(reason)
    if not all(same_pixels(r.crop(first.pixels), r.crop(current.pixels)) for r in (label, *anchors, *markers)):
        raise FrameRefusal("equipment_cursor_character_unverified")
    first.check_age()
    second.check_age()

    result: dict[str, Any] = dict(holding_item=None, sprite_following=False, source_empty=False,
                                  target_empty_when_uncovered=False, source_identity_verified=False,
                                  evidence_source="caller_archive", transfer_authorized=False, input_sent=False,
                                  cursor_positions=[a.center, b.center])
    try:
        for frame, clear in ((first, b), (second, a), (current, a)):
            if equipped:
                if not empty_equipment_slot(source.crop(frame.pixels), (source.left-xs[0], source.top-ys[0]),
                                            held_feedback=True):
                    raise FrameRefusal("equipment_cursor_source_unverified")
                _prove_empty(frame, spec, (), (clear,))
            else:
                _prove_empty(frame, spec, (), (source, clear))
    except FrameRefusal:
        return dict(result, uncertainty_reason="equipment_cursor_background_unverified")
    result.update(source_empty=True, target_empty_when_uncovered=True)
    p = _locate_equipment_sprite(first.pixels, a, art, search[0])
    q = _locate_equipment_sprite(second.pixels, b, art, search[1])
    live = _locate_equipment_sprite(current.pixels, b, art, search[1])
    if p is None or q is None or live is None:
        return dict(result, uncertainty_reason="equipment_cursor_art_unverified")
    offsets = [tuple(x-y for x, y in zip(item.center, box.center, strict=True))
               for item, box in ((p, a), (q, b), (live, b))]
    if (any(max(abs(x-y) for x, y in zip(offsets[0], offset, strict=True)) > 2 for offset in offsets[1:])
            or not same_pixels(a.crop(second.pixels), a.crop(current.pixels))
            or not same_pixels(source.crop(first.pixels), source.crop(current.pixels))):
        return dict(result, uncertainty_reason="equipment_cursor_motion_unverified")
    return dict(result, holding_item=True, sprite_following=True, item_width=2, item_height=rows,
                cursor_offsets=offsets[:2], placement_preview=placement_tint(b.crop(current.pixels)))


class GemMotionUnsettled(FrameRefusal):
    def __init__(self, reads: int, reason: str = "gem_motion_pose_pixels_changed") -> None:
        super().__init__("gem_motion_second_pose_changed")
        self.reads = reads
        self.reason = reason


# Full empty row at native scale, in clean and unobstructed held-item phases.
_EMPTY_GEM_ROW = frozenset({
    "9e90361e22b9c0f4bc36b05ff1f6e45b55aa0411395b76b32b12c8c63ab898b5",  # pragma: allowlist secret -- UI pixel digest
    "8b766e75f01d7b68c3c534dd7075010030aa0ecdf387d6bcc6f065b5ed3f762c",  # pragma: allowlist secret -- UI pixel digest
})
_GEM_ROW_WITHOUT_GLOW = frozenset({
    "df1949093e6d2451c10661f5b139384165f6b86d984ba252ceba3938af476ef5",  # pragma: allowlist secret -- UI pixel digest
    "6cc84c8e4ff39a9db9a860d685d1315a0a0d277784d31c0afaecc2b0a0644c25",  # pragma: allowlist secret -- UI pixel digest
})


# Both independently observed poses preserve this exact socket content.
# The additive glow has a one-level fringe outside the original clip.
_GEM_ROW_FRINGE_CONTENT = "32e70d65168e7b07a806a025cc8179fa838bc5829fa1e2f259ceef1d7dddaad9"  # pragma: allowlist secret -- UI pixel digest


@cache
def _gem_row_stable_pixels(*, fringe: bool = False) -> Any:
    import numpy as np

    y, x = np.ogrid[:170, :751]
    radius_sq = (x-92)**2 + (y-126)**2
    if fringe:
        glow = (radius_sq >= 40**2) & (radius_sq <= 66**2) & (x >= 32) & (x < 154) & (y >= 65)
    else:
        glow = (radius_sq >= 40**2) & (radius_sq <= 64**2) & (x >= 34) & (x < 152) & (y >= 69)
    return ~glow


# Native-scale panel anchors: row button, right frame and header/socket divider.
# Values are 8×8 RGB block means, not screenshots or position-dependent digests.
_GEM_ROW_ANCHORS = (
    ((8, 12, 32, 60), (15, 20, 21, 33, 37, 39, 29, 19, 50, 42, 67, 98, 27, 46, 98, 30, 49, 50)),
    ((680, 60, 728, 92), (20, 24, 22, 16, 12, 16, 18, 19, 17, 14, 12, 13, 7, 4, 4, 4, 4, 4, 4, 7, 5, 10, 11, 8)),
    ((158, 62, 222, 78), (35, 35, 35, 34, 33, 38, 38, 37, 22, 25, 25, 21, 21, 23, 22, 21)),
)
_GEM_ROW_CONTENT = (
    # Header icon, name/level, weapon selector and the main socket's dark centre.
    (75, 13, 119, 55, 65, 28), (140, 15, 505, 51, 61, 45),
    (546, 23, 662, 43, 32, 21), (76, 106, 109, 141, 53, 24),
    # The left flank inside the aperture is dark in both held and idle phases.
    (67, 116, 76, 134, 41, 25),
    # Five distinct support sockets must also be vacant.
    *((x - 22, 101, x + 22, 145, 23, 14) for x in (214, 322, 430, 537, 643)),
)


def _empty_gem_row_layout(pixels: Any) -> bool:
    import numpy as np

    if pixels.shape != (170, 751, 3):
        return False
    # The caller's ROI must include all significant features. Allow a small
    # vertical error after scrolling, with a shared alignment across anchors.
    aligned = []
    for dy in range(-8, 9):
        for (x, y, right, bottom), signature in _GEM_ROW_ANCHORS:
            tile = pixels[y+dy:bottom+dy, x:right]
            means = tile.reshape((bottom-y)//8, 8, (right-x)//8, 8, 3).mean(axis=(1, 3, 4)).ravel()
            delta = np.abs(means - signature)
            if delta.max() > 8 or delta.mean() > 3:
                break
        else:
            aligned.append(dy)
    if not aligned:
        return False
    # Require empty contents at every supported alignment, not just the one
    # that makes an obstructed socket look the darkest.
    for dy in aligned:
        # Cover the entire 50×50 art footprint. The metallic lip can light
        # up, so bound its bright area independently from the dark centre.
        socket = pixels[101+dy:151+dy, 67:117].max(axis=2)
        if np.count_nonzero(socket > 70) > 90 or socket.mean() > 31:
            return False
        for x, y, right, bottom, maximum, average in _GEM_ROW_CONTENT:
            content = pixels[y+dy:bottom+dy, x:right].max(axis=2)
            if np.count_nonzero(content > maximum) > 3 or content.mean() > average:
                return False
    return True


def gem_empty_row_evidence(target: FrameTarget, frame: Frame, row: Rectangle) -> dict[str, Any]:
    from winact_mcp.extensions.poe2 import matches_process

    if not matches_process(frame.window.process):
        raise FrameRefusal("unsupported_process")
    if (row.width, row.height) != (751, 170):
        raise FrameRefusal("gem_motion_invalid_layout")
    before = row.crop(frame.pixels)
    region = CaptureRegion(*frame.screen((row.left, row.top)), row.width, row.height)
    if reason := target.regions_unoccluded(frame, (region,)):
        raise FrameRefusal(reason)
    fresh = target.refresh(frame, region, frame.cursor)
    if reason := target.regions_unoccluded(frame, (region,)):
        raise FrameRefusal(reason)
    frame.check_age()
    empty = all(_empty_gem_row(sample, settle=True) for sample in (before, fresh.pixels))
    return dict(target_empty=True if empty else None, input_sent=False, transfer_authorized=False,
                **({} if empty else {"uncertainty_reason": "gem_motion_target_not_proved_empty"}))


def _empty_gem_row(pixels: Any, *, settle: bool) -> bool:
    if sha256(pixels.tobytes()).hexdigest() in _EMPTY_GEM_ROW:
        return True
    # Exclude only the native glow annulus; the whole remaining row,
    # including the socket centre and support sockets, must match.
    return settle and (
        sha256(pixels[_gem_row_stable_pixels()].tobytes()).hexdigest() in _GEM_ROW_WITHOUT_GLOW
        or sha256(pixels[_gem_row_stable_pixels(fringe=True)].tobytes()).hexdigest() == _GEM_ROW_FRINGE_CONTENT
        or _empty_gem_row_layout(pixels)
    )


def gem_motion_evidence(target: FrameTarget, first: Frame, second: Frame, source: Rectangle,
                         spec: GemMotion, *, original: Any = None,
                        pause: Callable[[], None] | None = None, read_skill: SkillReader | None = None) -> dict[str, Any]:
    import numpy as np

    from winact_mcp.extensions.equipment_templates import empty_backpack_cell
    from winact_mcp.extensions.poe2 import ItemFormatError, parse_item

    if not ordered_game_poses(first, second):
        raise FrameRefusal("gem_motion_frames_mismatch")
    try:
        fingerprint = sha256(spec.source_copy.encode()).hexdigest()
        item = parse_item(spec.source_copy)
        supplied_art = (np.frombuffer(b64decode(spec.source_art_rgb, validate=True), dtype=np.uint8).reshape(48, 48, 3)
                        if spec.source_art_rgb is not None else None)
    except (ItemFormatError, ValueError, Base64Error, UnicodeError) as exc:
        raise FrameRefusal("gem_motion_original_unverified") from exc
    support = spec.support_socket
    if (spec.empty_row is None) == (support is None):
        raise FrameRefusal("invalid_gem_motion_arguments")
    klass = str(item.get("item_class")).casefold()
    correct_class = (klass in ("support gems", "камни поддержки") if support else
                     klass in ("skill gems", "камни умений") and isinstance(item.get("gem_level"), int))
    if (fingerprint != spec.expected_fingerprint or str(item.get("rarity")).casefold() not in ("gem", "камень")
            or not correct_class):
        raise FrameRefusal("gem_motion_original_unverified")
    row = support.row if support else spec.empty_row
    assert row is not None
    a, b = spec.probes
    scopes = (source, a, b, row)
    if (any(not 70 <= size <= 71 for box in (source, a, b) for size in (box.width, box.height))
            or (row.width, row.height) != (751, 170)
            or any(region.overlaps(other) for i, region in enumerate(scopes) for other in scopes[:i])):
        raise FrameRefusal("gem_motion_invalid_layout")
    middle = Rectangle(left=source.center[0]-24, top=source.center[1]-24, width=48, height=48)
    if original is not None:
        if empty_backpack_cell(original):
            raise FrameRefusal("gem_motion_original_art_unverified")
        art = original[source.height//2-24:source.height//2+24, source.width//2-24:source.width//2+24]
        if supplied_art is not None and not same_pixels(art, supplied_art):
            raise FrameRefusal("gem_motion_original_art_unverified")
    else:
        if supplied_art is None:
            raise FrameRefusal("gem_motion_original_art_unverified")
        art = supplied_art
    if not sprite_matches(art, art):
        raise FrameRefusal("gem_motion_original_unverified")
    poses = tuple((f.cursor[0]-f.region.left, f.cursor[1]-f.region.top) for f in (first, second))
    hints = spec.icon_centers or poses
    nominal = []
    for (x, y), (px, py) in zip(hints, poses, strict=True):
        if min(x, y) < 36 or max(abs(x-px), abs(y-py)) > 96:
            raise FrameRefusal("gem_motion_invalid_hint")
        nominal.append(Rectangle(left=x-24, top=y-24, width=48, height=48))
    search = tuple(box.model_copy(update={"left":box.left-8, "top":box.top-8, "width":64, "height":64})
                   for box in nominal)
    checked = tuple(CaptureRegion(*first.screen((r.left, r.top)), r.width, r.height) for r in (*scopes, *search))
    for box in (*scopes, *search):
        box.crop(first.pixels)
    first.check_age()
    second.check_age()
    if reason := target.regions_unoccluded(second, checked):
        raise FrameRefusal(reason)
    current = target.refresh(second, second.region, second.cursor)
    if reason := target.regions_unoccluded(second, checked):
        raise FrameRefusal(reason)

    def locate(frame: Frame, index: int) -> Rectangle | None:
        # The stored gem's outer decoration and the held preview have
        # different backings. Register on the enclosed art and verify the
        # complete candidate with the normal full-art matcher.
        return locate_sprite(frame.pixels, nominal[index], art, search[index], gem=True)

    def target_candidate(frame: Frame) -> bool:
        return _empty_gem_row(row.crop(frame.pixels), settle=spec.settle)

    settle_reads = 0
    if any(not same_pixels(box.crop(current.pixels), box.crop(second.pixels)) for box in (*scopes, *search)):
        if not spec.settle or pause is None:
            raise GemMotionUnsettled(0)
        previous_art = locate(current, 1)
        row_empty = support is not None or target_candidate(current)
        for settle_reads in range(1, 4):
            pause()
            first.check_age()
            second.check_age()
            if reason := target.regions_unoccluded(second, checked):
                raise FrameRefusal(reason)
            follow = target.refresh(second, second.region, second.cursor)
            if reason := target.regions_unoccluded(second, checked):
                raise FrameRefusal(reason)
            new_art = locate(follow, 1)
            new_row_empty = support is not None or target_candidate(follow)
            if new_art is None or new_art != previous_art:
                unsettled_reason = "gem_motion_art_unverified"
            elif not all(empty_backpack_cell(source.crop(frame.pixels)) for frame in (current, follow)):
                unsettled_reason = "gem_motion_source_not_empty"
            elif not all(empty_backpack_cell(a.crop(frame.pixels)) for frame in (current, follow)):
                unsettled_reason = "gem_motion_probe_background_unverified"
            elif not (row_empty and new_row_empty):
                unsettled_reason = "gem_motion_target_not_proved_empty"
            else:
                current = follow
                break
            previous_art, row_empty, current = new_art, new_row_empty, follow
        else:
            raise GemMotionUnsettled(settle_reads, unsettled_reason)
    first.check_age()
    second.check_age()
    identity_verified = original is not None
    result: dict[str, Any] = dict(holding_item=None, sprite_following=None, placement_valid=None, confidence=None,
                                  input_sent=False, transfer_authorized=False, cursor_positions=poses,
                                  archived_copy_fingerprint=fingerprint, source_identity_verified=False,
                                  evidence_source="bound_source_inspection" if identity_verified else "caller_archive",
                                  source_empty=False, target_empty=False)
    if settle_reads:
        result["visual_settle_reads"] = settle_reads
    original_empty = all(empty_backpack_cell(source.crop(f.pixels)) for f in (first, current))
    result["source_empty"] = original_empty
    if not original_empty:
        return dict(result, uncertainty_reason="gem_motion_source_not_empty")
    if sprite_matches(middle.crop(current.pixels), art):
        return dict(result, uncertainty_reason="gem_motion_original_art_unverified")
    p, q = locate(first, 0), locate(current, 1)
    if p is None or q is None:
        return dict(result, uncertainty_reason="gem_motion_art_unverified")
    shifts = tuple((box.center[0]-pos[0], box.center[1]-pos[1]) for box, pos in zip((p, q), poses, strict=True))
    result.update(icon_centers=(p.center, q.center), cursor_offsets=shifts,
                  icon_displacement=(q.center[0]-p.center[0], q.center[1]-p.center[1]))
    if (p.overlaps(q) or max(abs(x-y) for x, y in zip(*shifts, strict=True)) > 3
            or sprite_matches(p.crop(current.pixels), art) or sprite_matches(q.crop(first.pixels), art)):
        return dict(result, uncertainty_reason="gem_motion_did_not_follow")
    if (not (a.left <= p.center[0] < a.left+a.width and a.top <= p.center[1] < a.top+a.height
             and b.left <= q.center[0] < b.left+b.width and b.top <= q.center[1] < b.top+b.height)
            or not empty_backpack_cell(a.crop(current.pixels)) or not empty_backpack_cell(b.crop(first.pixels))):
        return dict(result, uncertainty_reason="gem_motion_probe_background_unverified")
    result["sprite_following"] = True
    clear_row = not (row.overlaps(p) or row.overlaps(q))
    if support is None:
        target_empty = clear_row and target_candidate(first) and target_candidate(current)
    else:
        socket, problem = (verify_support_target(first, current, support, read_skill, second=second)
                           if clear_row else (None, "gem_support_sprite_overlaps_row"))
        first.check_age()
        if reason := target.regions_unoccluded(second, checked):
            raise FrameRefusal(reason)
        target_empty = socket is not None
        if socket is not None:
            result["socket_region"] = socket.model_dump()
        else:
            result["target_reason"] = problem
    result["target_empty"] = target_empty
    if not target_empty:
        result["uncertainty_reason"] = "gem_motion_target_not_proved_empty"
        if support is None:
            return result
    if settle_reads:
        result["visual_settled"] = True
    return dict(result, holding_item=True, item_width=1, item_height=1, source_identity_verified=identity_verified)


def cursor_evidence(target: FrameTarget, frame: Frame, source: Rectangle | None,
                    empty_reference: Rectangle | None) -> dict[str, Any]:
    from winact_mcp.extensions.poe2 import matches_process

    if not matches_process(frame.window.process):
        raise FrameRefusal("unsupported_process")
    positioned = frame.pending.positioned if frame.pending else None
    if frame.pending:
        if len(frame.pending.regions) != 5 or source is not None or empty_reference is not None:
            raise FrameRefusal("invalid_continuation")
        source, destination, probe, empty_reference, guard = frame.pending.regions
    if source is None or empty_reference is None:
        raise FrameRefusal("cursor_reference_required")
    if (source.overlaps(empty_reference) or source.width < empty_reference.width
            or source.height < empty_reference.height):
        raise FrameRefusal("invalid_footprints")
    item, empty = source.crop(frame.pixels), empty_reference.crop(frame.pixels)
    if (same_pixels(item, positioned.source) if positioned else tiled_slot_match(item, empty)):
        raise FrameRefusal("source_empty")
    cursor = target.cursor()
    x, y = cursor[0] - frame.region.left, cursor[1] - frame.region.top
    frame.screen((x, y))
    target.check(frame, cursor)
    scopes: tuple[CaptureRegion, ...] = ()
    edges = positioned.edges if positioned else ()
    if frame.pending and (positioned is not None or all(70 <= n <= 71 for n in (source.width, source.height))):
        hover_scope = positioned.clearance if positioned else probe
        scopes = tuple(CaptureRegion(*frame.screen((r.left, r.top)), r.width, r.height)
                       for r in (source, destination, hover_scope, empty_reference, guard, *edges))
        if issue := target.regions_unoccluded(frame, scopes):
            raise FrameRefusal(issue)
    pixels = target.capture(frame.region)
    target.check(frame, cursor)
    if scopes and (issue := target.regions_unoccluded(frame, scopes)):
        raise FrameRefusal(issue)
    if cursor != target.cursor():
        raise FrameRefusal("cursor_moved")
    frame.check_age()
    data: dict[str, Any] = dict(holding_item=None, item_width=None, item_height=None,
                                placement_valid=None, confidence=0.0, cursor_position=[x, y], input_sent=False,
                                transfer_authorized=False)

    inspect = ("Inspect the cursor and both slots without input. If an item may be held, stop and have the operator "
               "resolve it manually; do not retry the pickup or calibrate an empty cursor.")

    def uncertain(reason: str, next_step: str) -> dict[str, Any]:
        return {**data, "uncertainty_reason": reason, "next_step": next_step}

    if frame.pending:
        from winact_mcp.extensions.equipment_templates import empty_backpack_cell
        from winact_mcp.extensions.inventory import SlotEvidence

        slots = SlotEvidence(item, destination.crop(frame.pixels), empty, positioned)
        data["expected_probe_center"] = list(probe.center)
        if not same_pixels(guard.crop(pixels), guard.crop(frame.pixels)):
            return uncertain("guard_changed", inspect)
        if not same_pixels(empty_reference.crop(pixels), empty):
            return uncertain("empty_reference_changed", inspect)
        if (x, y) != probe.center:
            return uncertain("cursor_probe_center_required", "Inspect the cursor at the registered probe center.")
        if not slots.source_empty(source.crop(pixels)):
            return uncertain("source_not_proved_empty", inspect)
        if not slots.destination_empty(destination.crop(pixels)):
            return uncertain("destination_not_proved_empty", inspect)
        if any(not same_pixels(r.crop(pixels), r.crop(frame.pixels)) for r in edges):
            return uncertain("transfer_footprint_not_proved", inspect)
        if slots.probe_empty(frame.pixels, probe) and not slots.probe_empty(pixels, probe):
            scale, confidence, tint = held_evidence(pixels, probe, item)
            if not scale and not positioned and all(empty_backpack_cell(crop) for crop in (
                probe.crop(frame.pixels), slots.empty, empty,
            )):
                native = probe.crop(pixels)
                confidence = inventory_cell_art_score(native, item)
                if confidence >= .90:
                    scale, tint = 1, placement_tint(native)
            if scale:
                if all(70 <= n <= 71 for n in (source.width, source.height)):
                    return uncertain("inventory_single_pose_inconclusive", inspect)
                return {**data, "holding_item": True, "placement_valid": tint, "confidence": confidence,
                        "held_scale": scale}
        # A pending pickup must not infer emptiness from a missing sprite
        # or clear the recovery barrier; only its held sprite is actionable.
        return uncertain("held_item_unverified", inspect)
    left, top = x - source.width // 2, y - source.height // 2
    if left < 0 or top < 0 or left + source.width > frame.region.width or top + source.height > frame.region.height:
        return uncertain("probe_outside_frame", "Use a fresh crop containing the full probe and both references.")
    slot = source.model_copy(update={"left": left, "top": top})
    if slot.overlaps(empty_reference):
        return uncertain("probe_overlaps_empty_reference", "Use a probe separate from the empty reference.")
    if not slot_match(empty_reference.crop(pixels), empty):
        return uncertain("empty_reference_changed", "Re-observe the panel with a separate known-empty cell.")
    if tiled_slot_match(slot.crop(pixels), empty):
        data.update(holding_item=False, confidence=1.0)
        return data
    # A stationary inventory icon under the pointer is not a carried item.
    if slot.overlaps(source):
        return uncertain("probe_overlaps_source", "Use a probe separate from the item source.")
    if not tiled_slot_match(source.crop(pixels), empty):
        reason = ("probe_changed_since_observation" if tiled_slot_match(slot.crop(frame.pixels), empty)
                  else "probe_empty_reference_mismatch")
        return uncertain(reason, inspect)
    scale, confidence, tint = held_evidence(pixels, slot, item)
    if not scale:
        return uncertain("held_item_unverified", inspect)
    if all(70 <= n <= 71 for n in (source.width, source.height)):
        return uncertain("inventory_single_pose_inconclusive", inspect)
    data.update(holding_item=True, placement_valid=tint, confidence=confidence, held_scale=scale)
    try:
        grid, count = calibrate(frame.pixels)
    except FrameRefusal:
        return data
    width, height = source.width * count / grid.width, source.height * count / grid.height
    if (grid.left <= source.left < grid.left + grid.width and grid.top <= source.top < grid.top + grid.height
            and min(width, height) >= .8 and abs(width - round(width)) <= .2 and abs(height - round(height)) <= .2):
        data.update(item_width=round(width), item_height=round(height))
    return data
