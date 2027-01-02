"""PoE 2 equipment moves with independent cursor-follow and placement evidence."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from hashlib import sha256
import time
from typing import Annotated, Any, Literal, NamedTuple, NoReturn, Protocol

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import GuardChanged, same_pixels
from winact_mcp.core.operation_cancel import check_cancelled
from winact_mcp.core.scan_vision import uncovered_parts
from winact_mcp.extensions.equipment_templates import (
    empty_backpack_cell,
    empty_equipment_reference,
    empty_equipment_slot,
    empty_left_ring_slot,
    green_feedback,
    left_ring_companion_rendered,
    left_ring_placement_feedback,
    left_ring_render_witness,
    nonweapon_equipment,
    strict_weapon_feedback,
    weapon_i_selector_feedback,
    weapon_set_i_guards,
)
from winact_mcp.extensions.slot_vision import art_fits, locate_sprite, placement_tint, resize_art, sprite_matches
from winact_mcp.extensions.transfer_background import check_visibility
from winact_mcp.extensions.transfer_delivery import deliver_pickup, input_witness, record_placement, require_witness
from winact_mcp.extensions.transfer_identity import character_name_matches
from winact_mcp.state.control_state import RecoveryPersistenceError
from winact_mcp.state.frames import FRAME_TTL, Continuation, Frame, FrameRefusal, FrameStore, Point, Rectangle
from winact_mcp.state.recovery_journal import RecoveryEntry

_Ref = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
_Columns = Annotated[tuple[StrictInt, ...], Field(min_length=13, max_length=13)]
_Rows = Annotated[tuple[StrictInt, ...], Field(min_length=6, max_length=6)]


class RecoveryIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    character: str = Field(min_length=1, max_length=64, description="Exact visible character name.")
    region: Rectangle = Field(description="Tight crop showing the current character name, visible with inventory open.")


class EquipmentMotion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    dry_run: StrictBool = Field(default=True, description="Validate current geometry and backgrounds without sending input.")
    visual_policy: Literal["strict", "tolerant"] = Field(default="strict", description=(
        "Tolerant handles bounded in-game placement feedback and sprite drift; identity and occupancy remain required."
    ))
    verify_source_read: StrictBool = Field(default=False, description=(
        "With dry_run=false, verify the source Ctrl+C and clean return without a pickup or placement."
    ))

    recovery_identity: RecoveryIdentity | None = Field(default=None, description=(
        "Opt in to fresh-frame recovery after expiry. WinAct must read the current character name on screen "
        "and match this same protected label again before recovery."
    ))

    source_art: Rectangle = Field(description="Complete visible item art inside the source slot; may be the whole slot.")
    destination_art: Rectangle = Field(description="Expected complete item art inside the destination slot.")
    source_point: tuple[StrictInt, StrictInt] | None = Field(default=None, description=(
        "Optional [x,y] inside source_art, away from socket controls. Applies to the source copy and pickup."
    ))
    probes: tuple[Rectangle, Rectangle] = Field(description="Two verified backpack zones; WinAct parks at their centres.")
    probe_art: tuple[Rectangle, Rectangle] | None = Field(default=None, description=(
        "Native sprite crops inside the two zones, with the same offset from their pointer centres. Defaults to the zones."
    ))
    columns: _Columns = Field(description="Thirteen backpack column edges in original frame pixels.")
    rows: _Rows = Field(description="Six backpack row edges in original frame pixels.")
    extra_empty_references: tuple[Rectangle, ...] = Field(default=(), max_length=12, description=(
        "Additional separate, known-empty backpack cells for different grid phases. Never invent their pixels."
    ))
    vacated_frame_id: _Ref | None = Field(default=None, description=(
        "Optional recent positive empty-slot observation after removal from exactly this equipment slot."
    ))


@dataclass(frozen=True, slots=True)
class ReturnReserve:
    probes: tuple[Rectangle, Rectangle]
    anchors: tuple[Rectangle, ...]
    adjacent_to_primary: bool = False


@dataclass(slots=True)
class MotionProof:
    layout: EquipmentMotion
    endpoint: Literal["source", "destination"]
    controls: tuple[Rectangle, ...]
    original: Frame
    parked_source: Any = None
    pickup_delivered: bool = False
    destination_visual_refused: bool = False
    placement_may_have_run: bool = False
    return_backing: Any = None
    reserve: ReturnReserve | None = None
    reserve_witness: tuple[int, int, int, int] | None = None
    reserve_return_sent: bool = False
    reserve_refusal: str | None = None


@dataclass(frozen=True, slots=True)
class EquipmentRecovery:
    proof: MotionProof
    regions: tuple[Rectangle, Rectangle, Rectangle, Rectangle]
    fingerprint: str




def _contains(outer: Rectangle, inner: Rectangle) -> bool:
    return (outer.left <= inner.left and outer.top <= inner.top
            and outer.left + outer.width >= inner.left + inner.width
            and outer.top + outer.height >= inner.top + inner.height)


def _native_art(original: Any, w: int, h: int) -> Any | None:
    """Keep the canvas at native scale when only its outer rounding differs."""
    sh, sw = original.shape[:2]
    dx, dy = sw - w, sh - h
    if not (0 <= dx <= 2 and 0 <= dy <= 2 and (dx or dy)):
        return None
    x, y = dx // 2, dy // 2
    return original[y:y+h, x:x+w]


def _wide_slot_core(original: Any, w: int, h: int) -> tuple[Any, int, int] | None:
    """Match the native interior of a wide one-row slot on either backing."""
    sh, sw = original.shape[:2]
    if not (140 <= min(w, sw) <= max(w, sw) <= 142 and 70 <= min(h, sh) <= max(h, sh) <= 77
            and abs(h-sh) > 2):
        return None
    cw, ch = min(w, sw) - 4, min(h, sh) - 4
    x, y = (sw-cw)//2, (sh-ch)//2
    return original[y:y+ch, x:x+cw], (w-cw)//2, (h-ch)//2


class _SpritePose(NamedTuple):
    footprint: Rectangle
    offset: Point


def _offsets_agree(a: Point, b: Point) -> bool:
    return max(abs(a[0]-b[0]), abs(a[1]-b[1])) <= 2


def _measure_wide_slot(pixels: Any, nominal: Rectangle, original: Any,
                       limit: Rectangle | None) -> _SpritePose | None:
    from winact_mcp.extensions.slot_vision import _score

    model = _wide_slot_core(original, nominal.width, nominal.height)
    if model is None:
        return None
    interior, x, y = model
    core = Rectangle(left=nominal.left+x, top=nominal.top+y,
                     width=int(interior.shape[1]), height=int(interior.shape[0]))
    # Core translation is estimated independently. Native crop excludes only
    # backing trim; all accepted core pixels use the normal art predicates.
    measured = locate_sprite(pixels, core, interior)
    if measured is None:
        return None
    dx, dy = measured.left-core.left, measured.top-core.top
    if max(abs(dx), abs(dy)) > 2:
        return None
    actual = measured.crop(pixels)
    mid = core.width // 2
    if min(_score(actual[:, :mid], interior[:, :mid]), _score(actual[:, mid:], interior[:, mid:])) < .90:
        return None
    if limit == nominal and _contains(nominal, measured):
        # The clipped footprint stays inside the slot; its art can still shift.
        return _SpritePose(nominal, (dx, dy))
    shifted = nominal.model_copy(update={"left": nominal.left+dx, "top": nominal.top+dy})
    if limit is not None and not _contains(limit, shifted):
        return None
    return _SpritePose(shifted, (dx, dy))


def _locate_wide_slot(pixels: Any, nominal: Rectangle, original: Any,
                      limit: Rectangle | None) -> Rectangle | None:
    pose = _measure_wide_slot(pixels, nominal, original, limit)
    return pose.footprint if pose is not None else None


def _measure_equipment_sprite(pixels: Any, nominal: Rectangle, original: Any,
                              limit: Rectangle | None = None) -> _SpritePose | None:
    measured = locate_sprite(pixels, nominal, original, limit)
    if measured is not None:
        return _SpritePose(measured, (measured.left-nominal.left, measured.top-nominal.top))
    # Adjacent grid cells can round their footprints differently. The game
    # can render the same native artwork with a narrower backing, rather
    # than shrink it to fit. Try a centred crop of at most two border pixels
    # per axis, retaining the existing unique edge and full-art checks.
    native = _native_art(original, nominal.width, nominal.height)
    if native is not None:
        measured = locate_sprite(pixels, nominal, native, limit)
        if measured is not None and sprite_matches(measured.crop(pixels), original):
            return _SpritePose(measured, (measured.left-nominal.left, measured.top-nominal.top))
    # A slot-sized canvas cannot move inside itself, even when the artwork
    # has the same size or grows slightly from backpack to equipment. Require
    # the full in-slot match and independently localize an interior inset.
    if (wide := _measure_wide_slot(pixels, nominal, original, limit)) is not None:
        return wide
    h, w = original.shape[:2]
    if (limit != nominal or max(abs(h-nominal.height), abs(w-nominal.width)) > 2
            or not sprite_matches(nominal.crop(pixels), original)):
        return None
    if native is None:
        native = resize_art(original, nominal.width, nominal.height)
    core = Rectangle(left=nominal.left + 2, top=nominal.top + 2,
                     width=nominal.width - 4, height=nominal.height - 4)
    measured = locate_sprite(pixels, core, native[2:-2, 2:-2], limit)
    if measured is not None and max(abs(measured.left-core.left), abs(measured.top-core.top)) <= 2:
        return _SpritePose(nominal, (measured.left-core.left, measured.top-core.top))
    return None


def _locate_equipment_sprite(pixels: Any, nominal: Rectangle, original: Any,
                             limit: Rectangle | None = None) -> Rectangle | None:
    pose = _measure_equipment_sprite(pixels, nominal, original, limit)
    return pose.footprint if pose is not None else None


def _forecast_probe(backing: Any, original: Any, *, bounded: bool = False) -> bool:
    """A render stress check, not evidence that anything is held."""
    import numpy as np

    h, w = backing.shape[:2]
    region = Rectangle(left=0, top=0, width=w, height=h)
    if sprite_matches(backing, original):
        return False

    def tint(pixels: Any) -> Any:
        return np.clip(pixels.astype(np.int16) + (-5, 16, -5), 0, 255).astype(np.uint8)

    variants = [resize_art(original, w, h)]
    native = _native_art(original, w, h)
    if native is not None:
        variants.append(native)
    native_core = _wide_slot_core(original, w, h)
    green = tint(backing)
    if native_core is not None:
        core, x, y = native_core
        ch, cw = core.shape[:2]
        # For different canvas heights require a plausible native-size
        # render, not just a resized synthetic image that the game never uses.
        for ground in (backing, green):
            scene = ground.copy()
            scene[y:y+ch, x:x+cw] = core
            if _locate_wide_slot(scene, region, original, region) is None:
                return False
    # Forecast the same translation search as live recognition, with
    # synthetic padding explicitly outside the proved-empty probe crop.
    nominal = region.model_copy(update={"left": 2, "top": 2})
    shifted = region.model_copy(update={"left": 3, "top": 1})
    for artwork in variants:
        rim = np.concatenate((artwork[2, 2:-2], artwork[-3, 2:-2], artwork[3:-3, 2], artwork[3:-3, -3]))
        colour = np.median(rim, axis=0).astype(np.int16)
        if (np.abs(rim.astype(np.int16) - colour).max(axis=1) <= 18).mean() >= .65:
            # Model transparency only with a coherent sampled rim. Otherwise
            # a median taken through opaque art cuts holes in the item.
            opaque = np.abs(artwork.astype(np.int16) - colour).max(axis=2) > 18
            renders = (np.where(opaque[..., None], artwork, backing), np.where(opaque[..., None], artwork, green))
        else:
            renders = (artwork, tint(artwork))
        for ground, composite in zip((backing, green), renders, strict=True):
            # The real render can be nominal or shifted. A synthetic offset
            # that does not localize is not evidence that the nominal pose
            # fails; report forecast success for a viable render on each backing.
            if _locate_equipment_sprite(composite, region, original, region) is not None:
                continue
            scene = np.pad(ground, ((2, 2), (2, 2), (0, 0)), mode="edge")
            shifted.crop(scene)[:] = composite
            measured = _locate_equipment_sprite(scene, nominal, original, nominal if bounded else None)
            if measured is None or not bounded and max(abs(measured.left-shifted.left), abs(measured.top-shifted.top)) > 2:
                break
        else:
            return True
    return False


def _item_hover(actual: Any, original: Any, *, tolerant: bool = False, framed_header: bool = False) -> bool:
    """Accept a green slot overlay, not a replacement, while the pointer is on the item."""
    import numpy as np

    if same_pixels(actual, original):
        return True
    # Ignore only the inset trim for tint classification; the complete hovered
    # footprint is locked during copying and compared again before pickup.
    edge = 6 if framed_header else 4
    r, g, b = np.moveaxis(actual[edge:-edge, 4:-4].astype(np.int16) - original[edge:-edge, 4:-4], -1, 0)
    unchanged = np.maximum.reduce((abs(r), abs(g), abs(b))) <= 2
    green = ((-24 <= r) & (r <= 1) & (-24 <= b) & (b <= 1)
             & (2 <= g) & (g <= 28) & (abs(r - b) <= 7) & (2*g - r - b >= 5))
    if green.mean() >= .30 and (unchanged | green).mean() >= .985 and sprite_matches(actual, original):
        return True
    # The backpack renderer can exchange green and blue intensity without
    # moving or reshaping the art. Check both invariant channels per pixel.
    if not tolerant:
        return False
    chroma = (abs(r) <= 3) & (abs(g+b) <= 9) & (g >= 2) & (g <= 36) & (b <= 1)
    return bool(not framed_header and chroma.mean() >= .30 and (unchanged | chroma).mean() >= .985)


def _marker_context(marker: Rectangle, pixels: Any) -> Rectangle:
    height, width = pixels.shape[:2]
    left, top = max(0, marker.left-8), max(0, marker.top-8)
    right, bottom = min(width, marker.left+marker.width+8), min(height, marker.top+marker.height+8)
    return Rectangle(left=left, top=top, width=right-left, height=bottom-top)


def _tooltip_darkens_region(region: Rectangle, clean: Any, hovered: Any) -> bool:
    """A card darkens a panel-wide patch, not just its watched crop."""
    import numpy as np

    context = _marker_context(region, clean)
    dark = context.crop(hovered).max(axis=2).astype(np.int16) + 3 < context.crop(clean).max(axis=2)
    x, y = region.left-context.left, region.top-context.top
    core = dark[y:y+region.height, x:x+region.width]
    if core.mean() < .60:
        return False
    borders = (dark[:y], dark[y+region.height:], dark[:, :x], dark[:, x+region.width:])
    return sum(side.size > 0 and side.mean() >= .65 for side in borders) >= 2


def _tooltip_header_over_selectors(markers: tuple[Rectangle, ...], clean: Any, hovered: Any) -> bool:
    """Verify one changed, framed item header covering both selector caps."""
    import numpy as np

    if len(markers) != 2:
        return False
    left, right = sorted(markers, key=lambda r: r.left)
    if left.top != right.top or left.height != right.height:
        return False
    # Both full caps and the bridge must participate in the same overlay.
    # A real I/II change redraws isolated controls, not two continuous rails
    # of a new warm title frame extending through the inventory panel.
    x0, x1 = left.left, right.left + right.width
    y0, y1 = left.top, left.top + left.height
    start, end = max(0, y0 - 48), min(clean.shape[0], y1 + 48)
    old = clean[start:end, x0:x1]
    new = hovered[start:end, x0:x1].astype(np.int16)
    diff = np.abs(new - old).max(axis=2)
    body = diff[y0-start:y1-start]
    if ((body > 4).mean() < .85
            or any(np.count_nonzero(np.any(marker.crop(hovered) != marker.crop(clean), axis=2))
                   < .92 * marker.width * marker.height for marker in markers)):
        return False
    r, g, b = np.moveaxis(new, -1, 0)
    rail = ((r >= 65) & (r-g >= 4) & (r-g <= 60) & (g-b >= 5) & (diff >= 12)).mean(axis=1) >= .90
    return bool(rail[:y0-start].any() and rail[y1-start:].any())


def _static(frame: Frame, pixels: Any, boxes: tuple[Rectangle, ...]) -> bool:
    return all(same_pixels(r.crop(frame.pixels), r.crop(pixels)) for r in boxes)


class _ReadHoverArtChanged(FrameRefusal):
    """The initial item hover failed before any clipboard read."""


class _BackpackGrid(Protocol):
    @property
    def columns(self) -> tuple[int, ...]: ...

    @property
    def rows(self) -> tuple[int, ...]: ...


def _prove_empty(frame: Frame, layout: _BackpackGrid, references: tuple[Rectangle, ...],
                 scopes: tuple[Rectangle, ...]) -> None:
    xs, ys = layout.columns, layout.rows
    steps = [b - a for edges in (xs, ys) for a, b in zip(edges, edges[1:])]
    if min(xs[0], ys[0]) < 0 or min(steps) < 24 or max(steps) - min(steps) > 2:
        raise FrameRefusal("equipment_grid_unverified")
    cells = tuple(Rectangle(left=x, top=y, width=xs[i+1]-x, height=ys[j+1]-y)
                  for i, x in enumerate(xs[:-1]) for j, y in enumerate(ys[:-1]))
    if any(r not in cells or any(r.overlaps(box) for box in scopes) for r in references):
        raise FrameRefusal("equipment_empty_reference_unverified")
    for scope in scopes:
        if (scope.left not in xs or scope.left + scope.width not in xs
                or scope.top not in ys or scope.top + scope.height not in ys):
            raise FrameRefusal("equipment_grid_unverified")
    if any(not empty_backpack_cell(cell.crop(frame.pixels))
           for cell in cells if any(cell.overlaps(box) for box in scopes)):
        raise FrameRefusal("equipment_grid_not_proved_empty")
    if any(not empty_backpack_cell(r.crop(frame.pixels)) for r in references):
        raise FrameRefusal("equipment_empty_reference_unverified")


class EquipmentTransfer:
    def __init__(self, op: CheckedAction, store: FrameStore, source: Rectangle, destination: Rectangle,
                 reference: Rectangle, guard: Rectangle, fingerprint: str, proof: MotionProof,
                 *, fresh_recovery: bool = False, reserved_return: bool = False) -> None:
        self.op, self.store, self.proof = op, store, proof
        self.before, self.layout = proof.original, proof.layout
        self.tolerant = self.layout.visual_policy == "tolerant"
        self.fresh_recovery = fresh_recovery
        self.action_deadline = op.frame.expires if fresh_recovery else self.before.expires
        self.source, self.dest, self.reference, self.guard = source, destination, reference, guard
        self.fingerprint = fingerprint
        self.reserved_return = reserved_return
        reserve = proof.reserve if reserved_return else None
        self.exact_reserve_halos = reserve is not None and reserve.adjacent_to_primary
        self.first, self.second = reserve.probes if reserve else self.layout.probes
        self.probe_art = reserve.probes if reserve else self.layout.probe_art or self.layout.probes
        self.shared = (*proof.controls, *reserve.anchors) if reserve else proof.controls
        self.art = self.layout.source_art.crop(self.before.pixels)
        markers = weapon_set_i_guards(self.layout.columns[0], self.layout.rows[0], self.before.pixels)
        self.equipment = source if proof.endpoint == "source" else destination
        self.ring_witness = left_ring_render_witness(self.equipment, self.layout.columns[0], self.layout.rows[0])
        self.markers = markers
        self.fixed = tuple(dict.fromkeys((*self.shared, *markers)))
        self.rim = uncovered_parts(Rectangle(left=self.equipment.left - 2, top=self.equipment.top - 2,
                                      width=self.equipment.width + 4, height=self.equipment.height + 4),
                            self.equipment)
        self.controls = tuple(dict.fromkeys((*self.fixed, *self.rim)))
        if reserve and proof.endpoint == "destination":
            self.rim = ()
            self.controls = self.fixed
        self.scope = (source, destination, self.first, self.second, *self.controls)
        self.lease = inputs.lease(op.context)
        self.refs = () if reserve else (reference, *self.layout.extra_empty_references)
        self.landmarks = tuple(dict.fromkeys((*self.shared, *self.refs, *markers)))
        scopes = (source, self.halo(self.first), self.halo(self.second), *self.controls) if reserve else self.scope
        self.watch = tuple(dict.fromkeys((*scopes, *self.refs)))
        safe_probe = next((box for box in (self.first, self.second) if not box.overlaps(destination)), None)
        if safe_probe is None:
            raise FrameRefusal("equipment_independent_probe_required")
        self.safe_probe = safe_probe

    def check(self, frame: Frame, cursor: tuple[int, int]) -> None:
        if time.monotonic() >= self.action_deadline:
            raise FrameRefusal("stale_frame")
        frame.check_age()
        self.lease.check_expiry()
        if not self.lease.validate(token=self.op.token)["ok"]:
            raise FrameRefusal("control_lease_required")
        self.op.target.check(frame, cursor)
        check_visibility(self.op, frame, self.watch)
        if self.op.target.cursor() != cursor:
            raise FrameRefusal("cursor_moved")
        check_cancelled()

    def pending(self) -> bool:
        return self.lease.recovery_matches(self.op.token, self.op.data["operation_id"])

    def recovery_record(self) -> EquipmentRecovery:
        return EquipmentRecovery(self.proof, (self.source, self.dest, self.reference, self.guard), self.fingerprint)

    def stage_recovery(self, confirmation: str | None = None) -> None:
        window = self.before.window
        try:
            self.lease.stage_recovery(self.op.token, self.op.data["operation_id"], (window.hwnd, window.pid),
                                      confirmation=confirmation)
        except RecoveryPersistenceError as exc:
            raise FrameRefusal(str(exc)) from exc

    def resolve_recovery(self) -> None:
        try:
            self.lease.resolve_pickup(self.op.token, self.op.data["operation_id"])
        except RecoveryPersistenceError as exc:
            raise FrameRefusal(str(exc)) from exc

    def warn(self, reason: str) -> None:
        warnings = self.op.data.setdefault("visual_warnings", [])
        if reason not in warnings:
            warnings.append(reason)

    def measure_sprite(self, pixels: Any, art: Rectangle, limit: Rectangle | None = None) -> _SpritePose | None:
        if not self.tolerant:
            return _SpritePose(art, (0, 0)) if sprite_matches(art.crop(pixels), self.art) else None
        pose = _measure_equipment_sprite(pixels, art, self.art, limit)
        if pose is not None and pose.offset != (0, 0):
            self.warn("sprite_offset")
        return pose

    def find_sprite(self, pixels: Any, art: Rectangle, limit: Rectangle | None = None) -> Rectangle | None:
        pose = self.measure_sprite(pixels, art, limit)
        return pose.footprint if pose is not None else None

    def framed_selector_tooltip(self, box: Rectangle | None, pixels: Any) -> bool:
        return (self.tolerant and box is not None and box == self.equipment
                and nonweapon_equipment(box, self.layout.columns[0], self.layout.rows[0])
                and not any(control.overlaps(marker) for control in self.shared for marker in self.markers)
                and _tooltip_header_over_selectors(self.markers, self.before.pixels, pixels))

    def copy_hidden_markers(self, box: Rectangle | None, pixels: Any) -> tuple[Rectangle, ...]:
        if (not self.tolerant or box is None or box != self.equipment
                or not nonweapon_equipment(box, self.layout.columns[0], self.layout.rows[0])):
            return ()
        if self.framed_selector_tooltip(box, pixels):
            return self.markers
        return tuple(marker for marker in self.markers
                     if not any(control.overlaps(marker) for control in self.shared)
                     and _tooltip_darkens_region(marker, self.before.pixels, pixels))

    def matches_item_hover(self, box: Rectangle, pixels: Any, clean_item: Any) -> bool:
        actual = box.crop(pixels)
        return (_item_hover(actual, clean_item, tolerant=self.tolerant)
                or self.framed_selector_tooltip(box, pixels)
                and _item_hover(actual, clean_item, tolerant=True, framed_header=True))

    def copy_hidden_references(self, box: Rectangle | None, pixels: Any) -> tuple[Rectangle, ...]:
        import numpy as np

        if not self.tolerant or box not in (self.source, self.dest):
            return ()
        hidden = []
        for ref in self.refs:
            if any(control.overlaps(ref) for control in self.shared):
                continue
            old, new = ref.crop(self.before.pixels), ref.crop(pixels)
            delta = new.astype(np.int16) - old
            # A nearly complete dark layer with a surrounding halo is
            # distinct from a dimmed item thumbnail or a one-cell redraw.
            if (np.any(delta != 0, axis=2).mean() >= .90
                    and np.any(delta > 3, axis=2).mean() <= .01
                    and _tooltip_darkens_region(ref, self.before.pixels, pixels)):
                hidden.append(ref)
        return tuple(hidden)

    def check_landmarks(self, pixels: Any, *, allow_feedback: bool, strict_feedback: bool,
                        copy_box: Rectangle | None = None) -> bool:
        highlighted = False
        hidden_markers = self.copy_hidden_markers(copy_box, pixels)
        hidden_refs = self.copy_hidden_references(copy_box, pixels)
        for index, box in enumerate(self.landmarks):
            if box in hidden_markers:
                self.warn("nonweapon_tooltip_covers_weapon_set")
                continue
            if box in hidden_refs:
                self.warn("item_tooltip_covers_empty_reference")
                continue
            old, new = box.crop(self.before.pixels), box.crop(pixels)
            if not same_pixels(old, new):
                if (box in self.markers and box not in self.proof.controls and (
                    strict_feedback or (allow_feedback and self.tolerant and weapon_i_selector_feedback(new, old))
                )):
                    highlighted = True
                    if self.tolerant:
                        self.warn("weapon_set_feedback")
                    continue
                source = ("equipment_weapon_set" if box in self.markers else
                          "equipment_empty_reference" if box in self.refs else "equipment_landmark")
                error = GuardChanged(self.before, index, box, source, old, new)
                error.detail["guidance"] = (
                    "Recheck this region on the same window. Do not repeat a pickup or replace its evidence."
                )
                raise error
        return highlighted

    def feedback_or_exact(self, baseline: Frame, pixels: Any, boxes: tuple[Rectangle, ...], *,
                          rim: bool = False) -> bool:
        return all(same_pixels(current := box.crop(pixels), clean := box.crop(baseline.pixels))
                   or self.tolerant and green_feedback(current, clean, rim=rim) for box in boxes)

    def refuse_rim(self, pixels: Any, *, feedback: bool = False) -> NoReturn:
        for index, box in enumerate(self.rim):
            old, new = box.crop(self.before.pixels), box.crop(pixels)
            if not same_pixels(old, new) and not (feedback and green_feedback(new, old, rim=True)):
                raise GuardChanged(self.before, index, box, "equipment_rim", old, new)
        raise FrameRefusal("equipment_rim_not_restored")

    def capture(self, cursor: tuple[int, int], *, restore_from: Frame | None = None,
                wait_for_rim: bool = False, require_clean_set: bool = False,
                inspecting_item: bool = False, motion_probe: bool = False,
                copy_box: Rectangle | None = None) -> Frame:
        settling = self.tolerant and motion_probe and self.proof.pickup_delivered
        attempts = min(6, self.op.timeout // 50) if (
            restore_from is not None or wait_for_rim or require_clean_set or settling
        ) else 0
        pending = self.pending()
        # The source hover card can linger after pickup. A same-owner,
        # pointer-only witness need not interpret a partly covered slot rim.
        allow_probe_rim = (self.tolerant and pending and self.proof.pickup_delivered
                           and motion_probe and restore_from is None and not require_clean_set)
        for attempt in range(attempts + 1):
            self.check(self.op.frame, cursor)
            fresh = self.op.target.refresh(self.op.frame, self.op.frame.region, cursor)
            self.check(fresh, cursor)
            strict_feedback = pending and not self.tolerant and strict_weapon_feedback(
                fresh.pixels, self.markers, self.rim, self.equipment, self.layout.columns[0], self.layout.rows[0],
            )
            try:
                highlighted = self.check_landmarks(fresh.pixels, allow_feedback=pending, strict_feedback=strict_feedback,
                                                   copy_box=copy_box)
            except GuardChanged:
                if not (self.tolerant and (restore_from is not None or settling or require_clean_set)
                        and attempt < attempts):
                    raise
                inputs.sleep(self.op.context, .05)
                continue
            rim_exact = _static(self.before, fresh.pixels, self.rim)
            rim_ok = (rim_exact or strict_feedback or cursor == self.before.screen(self.equipment.center)
                      or inspecting_item and self.tolerant or allow_probe_rim
                      or pending and self.feedback_or_exact(self.before, fresh.pixels, self.rim, rim=True))
            if (rim_ok and not (require_clean_set and (highlighted or not rim_exact))
                    and (restore_from is None or _static(restore_from, fresh.pixels, self.watch))):
                if self.tolerant and not rim_exact and cursor != self.before.screen(self.equipment.center):
                    self.warn("held_probe_rim_redraw" if allow_probe_rim else
                              "item_hover_rim_redraw" if inspecting_item else "equipment_rim_feedback")
                if attempt and self.tolerant:
                    self.warn("visual_settled")
                self.op.frame = fresh
                return fresh
            if attempt < attempts:
                inputs.sleep(self.op.context, .05)
        if restore_from is not None:
            raise FrameRefusal("equipment_hover_not_restored")
        if require_clean_set and highlighted:
            raise FrameRefusal("equipment_weapon_set_not_restored")
        self.refuse_rim(fresh.pixels)

    def point(self, box: Rectangle) -> Point:
        return self.layout.source_point if box == self.source and self.layout.source_point is not None else box.center

    def hover(self, box: Rectangle, *, restore_from: Frame | None = None, require_clean_set: bool = False,
              inspecting_item: bool = False, cleanup: bool = False, motion_probe: bool = False,
              copy_read: bool = False, placement: bool = False,
              leaving_tooltip: tuple[Rectangle, ...] = (), read_point: Point | None = None) -> Frame:
        current = self.op.frame
        parking_view = replace(restore_from, cursor=current.cursor) if cleanup and restore_from is not None else current
        child = CheckedAction(self.op.context, self.op.target, parking_view, self.op.token, self.op.timeout, {})
        self.check(child.frame, child.frame.cursor)
        # Once pickup is recorded, the carried sprite and UI feedback can move
        # between captures. Only pointer-only probes may use the fixed controls;
        # the fresh frame after each move must satisfy the equipment checks.
        parking = self.tolerant and (self.pending() or restore_from is not None)
        regions: tuple[Rectangle, ...]
        if cleanup:
            regions = (box,)  # Still prove the safe landing area against its clean capture.
        else:
            regions = (tuple(dict.fromkeys((*self.shared, *(r for r in self.refs if r not in leaving_tooltip))))
                       if parking else self.watch)
        point = read_point if read_point is not None else box.center if placement else self.point(box)
        child.execute(point, regions, hover=True)
        target = self.before.screen(point)
        self.op.frame = replace(current, cursor=target)
        self.op.data["pointer_moved"] = True
        inputs.sleep(self.op.context, min(.08, self.op.timeout / 1000))
        return self.capture(target, restore_from=restore_from,
                            wait_for_rim=child.frame.cursor == self.before.screen(self.equipment.center),
                            require_clean_set=require_clean_set, inspecting_item=inspecting_item,
                            motion_probe=motion_probe, copy_box=box if copy_read else None)

    def item_watch(self, box: Rectangle) -> tuple[Rectangle, ...]:
        return tuple(dict.fromkeys((*self.landmarks, box)))

    def read_hovered(self, box: Rectangle, *, clean_item: Any = None, read_point: Point | None = None,
                     final_landing: bool = False) -> str:
        from winact_mcp.core.scan import read_confirmed

        frame = self.op.frame
        reader = CheckedAction(self.op.context, self.op.target, frame, self.op.token, self.op.timeout, {})
        point = self.point(box) if read_point is None else read_point
        if not self.tolerant or clean_item is None:
            return read_confirmed(reader, point, self.guard, locked_hover=self.watch)

        framed = self.framed_selector_tooltip(box, frame.pixels)
        locked_art = box.crop(frame.pixels) if framed else None
        # During final verification, an independently re-proved art tint can
        # change without changing the item. Only the interior used by the
        # framed classifier may repaint; its excluded trim stays locked.
        trim: tuple[Rectangle, ...] = ()
        if final_landing and framed and box.width > 8 and box.height > 12:
            trim = uncovered_parts(box, Rectangle(left=box.left+4, top=box.top+6,
                                           width=box.width-8, height=box.height-12))

        def check_art(pixels: Any) -> None:
            matches = (same_pixels(box.crop(pixels), locked_art) if locked_art is not None
                       else self.matches_item_hover(box, pixels, clean_item))
            if not matches and trim:
                matches = (self.framed_selector_tooltip(box, pixels)
                           and _static(frame, pixels, trim)
                           and _item_hover(box.crop(pixels), clean_item, tolerant=True, framed_header=True))
                if matches:
                    self.warn("equipment_landing_hover_repaint")
            if not matches:
                if final_landing:
                    self.op.data["landing_read_failure"] = "art_changed_during_copy"
                raise FrameRefusal("equipment_hover_art_changed")

        try:
            hidden = self.copy_hidden_markers(box, frame.pixels)
            hidden_refs = self.copy_hidden_references(box, frame.pixels)
            contexts = tuple(_marker_context(region, frame.pixels) for region in (*hidden_refs, *(hidden if framed else ())))
            locked = tuple(dict.fromkeys((*(region for region in self.landmarks if region not in hidden), *contexts)))
            return read_confirmed(reader, point, self.guard, locked_hover=locked,
                                  locked_item=check_art, expected_fingerprint=self.fingerprint)
        except FrameRefusal:
            for key in ("guard_check", "guard_index", "suspected_reason", "changed_ratio", "max_channel_delta"):
                if key in reader.data:
                    self.op.data[key] = reader.data[key]
            raise

    def copy(self, box: Rectangle, parked: Frame, *, read_point: Point | None = None,
             final_landing: bool = False) -> Frame:
        # In tolerant mode the card can cover other slots, not the item
        # being read or the fixed controls. Nothing covered can certify
        # occupancy; demand exact restoration of the clean view after read.
        untouched = tuple(part for region in self.watch
                          if box != self.equipment or region not in self.rim or region in self.proof.controls
                          for part in uncovered_parts(region, box))
        point = self.point(box) if read_point is None else read_point
        try:
            hovered = self.hover(box, inspecting_item=True, copy_read=True, read_point=point)
            clean = box.crop(parked.pixels)
            matched = self.matches_item_hover(box, hovered.pixels, clean)
            if (final_landing and not matched and self.framed_selector_tooltip(box, hovered.pixels)):
                # The card can become visible before the slot repaint settles.
                # Every candidate must independently pass the existing art
                # check on the parked baseline before issuing the first copy.
                for _ in range(min(3, self.op.timeout // 50)):
                    inputs.sleep(self.op.context, .05)
                    hovered = self.capture(hovered.cursor, inspecting_item=True, copy_box=box)
                    matched = self.matches_item_hover(box, hovered.pixels, clean)
                    if matched:
                        self.warn("equipment_landing_hover_settled")
                        break
            if not matched:
                if final_landing:
                    self.op.data["landing_read_failure"] = "art_unverified_before_copy"
                if self.tolerant:
                    raise _ReadHoverArtChanged("equipment_hover_art_changed")
                raise FrameRefusal("equipment_item_hover_unverified")
            if not _static(parked, hovered.pixels, untouched):
                if not self.tolerant:
                    raise FrameRefusal("equipment_item_hover_unverified")
                self.warn("hover_background_occluded")
            text = self.read_hovered(box, clean_item=clean, read_point=point, final_landing=final_landing)
        except FrameRefusal as refusal:
            # Keep the original error code if parking also fails, but do not
            # make that outcome eligible for another attempt.
            if self.op.frame.cursor == self.before.screen(point):
                try:
                    self.hover(self.safe_probe, restore_from=parked, cleanup=self.tolerant)
                except FrameRefusal as park_error:
                    self.op.data["hover_cleanup_error"] = str(park_error)
                    if isinstance(refusal, _ReadHoverArtChanged):
                        raise FrameRefusal(str(refusal)) from park_error
            raise
        self.hover(self.safe_probe, restore_from=parked)
        if sha256(text.encode()).hexdigest() != self.fingerprint:
            raise FrameRefusal("equipment_description_mismatch")
        return hovered

    def confirm_landing_copy(self, landing: Rectangle, artwork: Rectangle, parked: Frame) -> None:
        preferred = self.point(landing)
        self.op.data["landing_read_attempts"] = 1
        try:
            self.copy(landing, parked, final_landing=True)
            return
        except _ReadHoverArtChanged as exc:
            first_refusal = exc
        # This is only reached after a clean installed sprite was located.
        # Probe two diagonally opposite insets, never the neighboring slots
        # or an unverified part of the landing rectangle. No click is sent.
        margin_x, margin_y = artwork.width // 6, artwork.height // 6
        points = ((artwork.left + margin_x, artwork.top + artwork.height - 1 - margin_y),
                  (artwork.left + artwork.width - 1 - margin_x, artwork.top + margin_y))
        for point in points:
            if point == preferred or any(
                region.left <= point[0] < region.left + region.width
                and region.top <= point[1] < region.top + region.height for region in self.landmarks
            ):
                continue
            cursor = self.before.screen(self.safe_probe.center)
            if self.op.frame.cursor != cursor or not _static(parked, self.op.frame.pixels, self.watch):
                raise first_refusal
            self.op.data["landing_read_attempts"] += 1
            self.op.data.pop("landing_read_failure", None)
            try:
                self.copy(landing, parked, read_point=point, final_landing=True)
            except _ReadHoverArtChanged:
                continue
            self.op.data["destination_read_point"] = list(point)
            self.warn("equipment_confirmation_off_center")
            return
        raise first_refusal

    def verify_ring_companion(self, frame: Frame, *, refresh: bool = False, placing: bool = False) -> None:
        witness = self.ring_witness
        if witness is None:
            return
        if refresh:
            frame = self.op.target.refresh(frame, frame.region, frame.cursor)
            self.check(frame, frame.cursor)
        check_visibility(self.op, frame, (witness,))
        current = witness.crop(frame.pixels)
        if (left_ring_companion_rendered(current)
                and same_pixels(witness.crop(self.before.pixels), current)):
            return
        if not (placing and self.ring_preview_feedback(frame)):
            raise FrameRefusal("equipment_ring_render_witness_changed")

    def ring_preview_feedback(self, frame: Frame) -> bool:
        witness = self.ring_witness
        if (not self.tolerant or witness is None or self.proof.endpoint != "destination"
                or not self.proof.pickup_delivered or not self.pending()
                or frame.cursor != self.before.screen(self.dest.center)):
            return False
        check_visibility(self.op, frame, (witness,))
        return left_ring_placement_feedback(self.before.pixels, frame.pixels, self.rim, witness)

    def placement_rim_matches(self, frame: Frame) -> bool:
        return (self.feedback_or_exact(self.before, frame.pixels, self.rim, rim=True)
                or self.ring_preview_feedback(frame))

    def known_empty_equipment(self, box: Rectangle, frame: Frame, *, held_feedback: bool = False) -> bool:
        x, y = self.layout.columns[0], self.layout.rows[0]
        witness = left_ring_render_witness(box, x, y)
        if witness is not None:
            try:
                check_visibility(self.op, frame, (witness,))
                return empty_left_ring_slot(box.crop(frame.pixels), witness.crop(frame.pixels))
            except FrameRefusal:
                return False
        return empty_equipment_slot(box.crop(frame.pixels), (box.left-x, box.top-y), held_feedback=held_feedback)

    def check_equipment_destination(self, note_copy: Callable[[tuple[int, ...]], None]) -> Frame:
        """The full negative clipboard window corroborates, but never replaces, the silhouette."""
        empty = self.hover(self.dest)
        if not self.known_empty_equipment(self.dest, empty) or not _static(self.before, empty.pixels, self.watch):
            raise FrameRefusal("equipment_destination_background_changed")
        try:
            self.read_hovered(self.dest)
        except FrameRefusal as exc:
            if str(exc) != "no_update":
                raise
        else:
            raise FrameRefusal("equipment_destination_has_item")
        note_copy((4,))
        fresh = self.hover(self.safe_probe, restore_from=self.before)
        # Bracket the missing copy with two verified descriptions of the same
        # known source. A broken clipboard or lost association isn't vacancy.
        confirmed = self.copy(self.source, fresh)
        note_copy((4, 8))
        return confirmed

    def press_regions(self, target: tuple[int, int], trusted: Frame) -> tuple[Rectangle, ...]:
        if self.tolerant and target == self.before.screen(self.point(self.source)):
            hidden = (*self.copy_hidden_markers(self.source, trusted.pixels),
                      *self.copy_hidden_references(self.source, trusted.pixels))
            if hidden:
                return (*self.watch, *(_marker_context(region, trusted.pixels) for region in hidden))
            return self.item_watch(self.source)
        return self.watch

    def rehover_pickup(self, confirmed_hover: Frame) -> None:
        # copy() has verified the full fingerprint and returned to the exact
        # clean view. hover() gates the move against that clean view again.
        # Only repeat an already proven tooltip hover; a new occlusion is
        # not evidence. The final press revalidates the same covered pixels,
        # their surrounding chrome and every other original watched region.
        hidden = (self.copy_hidden_markers(self.source, confirmed_hover.pixels),
                  self.copy_hidden_references(self.source, confirmed_hover.pixels))
        hovered = self.hover(self.source, inspecting_item=True, copy_read=any(hidden))
        target = self.before.screen(self.point(self.source))
        if (hidden != (self.copy_hidden_markers(self.source, hovered.pixels),
                       self.copy_hidden_references(self.source, hovered.pixels))
                or not _static(confirmed_hover, hovered.pixels, self.press_regions(target, confirmed_hover))):
            raise FrameRefusal("equipment_source_changed")

    def press(self, box: Rectangle, action: CheckedAction, *, before_delivery: Callable[[], None] | None = None) -> None:
        point = self.point(box)
        target = self.before.screen(point)
        trusted = action.frame
        self.check(trusted, target)
        action.execute(point, self.press_regions(target, trusted),
                       before_press=lambda: self.validate_press(trusted, target), before_delivery=before_delivery)

    def validate_press(self, frame: Frame, target: tuple[int, int]) -> None:
        self.check(frame, target)
        self.op.target.validate(frame, self.press_regions(target, frame), (target,), target, {})

    def verify_identity(self, frame: Frame) -> None:
        identity = self.layout.recovery_identity
        if identity is None:
            raise FrameRefusal("equipment_recovery_identity_required")
        self.check(frame, frame.cursor)
        label = identity.region
        if any(label.overlaps(box) for box in self.scope[:4]) or label.width * label.height > 65536:
            raise FrameRefusal("invalid_equipment_recovery_identity_region")
        fresh = self.op.target.refresh(frame, frame.region, frame.cursor)
        if not same_pixels(label.crop(fresh.pixels), label.crop(self.before.pixels)):
            raise FrameRefusal("equipment_recovery_character_changed")
        if not self.op.context.check_policy("read_regions", {}):
            raise FrameRefusal("policy_denied")
        if not character_name_matches(self.op, fresh, label, identity.character, expires=self.action_deadline,
                                      recheck=lambda: self.check(frame, frame.cursor)):
            raise FrameRefusal("equipment_recovery_character_unverified")

    def report_return_preflight(self) -> None:
        """Report prerequisites that can be proved before the occupied slot is vacated."""
        if self.proof.endpoint != "source":
            return
        reference = empty_equipment_reference(self.source, self.layout.columns[0], self.layout.rows[0])
        remaining = sum(not probe.overlaps(self.dest) for probe in (self.first, self.second))
        blockers = []
        if not reference:
            blockers.append("equipment_empty_slot_reference_missing")
        if remaining != 2:
            blockers.append("equipment_return_probes_overlap_storage")
        self.op.data["return_preflight"] = {
            "empty_slot_reference_available": reference,
            "planned_probes_after_storage": remaining,
            "blockers": blockers,
            "fresh_vacancy_required": True,
        }

    def halo(self, box: Rectangle) -> Rectangle:
        left, top = max(0, box.left - 1), max(0, box.top - 1)
        right = min(self.before.region.width, box.left + box.width + 1)
        bottom = min(self.before.region.height, box.top + box.height + 1)
        return Rectangle(left=left, top=top, width=right-left, height=bottom-top)

    def plan_return_reserve(self, fresh: Frame) -> None:
        from winact_mcp.extensions.inventory import _character_anchors

        def unavailable(reason: str) -> None:
            self.op.data["return_reserve"] = {"available": False, "reason": reason}

        identity = self.layout.recovery_identity
        if identity is None or not self.tolerant:
            unavailable("equipment_return_reserve_requires_tolerant_identity")
            return
        if self.proof.endpoint == "source" and not empty_equipment_reference(
                self.source, self.layout.columns[0], self.layout.rows[0]):
            unavailable("equipment_empty_slot_reference_missing")
            return
        try:
            anchors = _character_anchors(self.before, identity.region)
            _character_anchors(fresh, identity.region)
            input_witness(self.op)
        except FrameRefusal as exc:
            unavailable(str(exc))
            return
        xs, ys = self.layout.columns, self.layout.rows
        columns = xs.index(self.first.left+self.first.width)-xs.index(self.first.left)
        rows = ys.index(self.first.top+self.first.height)-ys.index(self.first.top)
        blocked = (self.source, self.dest, *self.landmarks, *self.rim, *anchors)
        primary = (self.first, self.second)
        candidates: list[tuple[Rectangle, Rectangle]] = []
        adjacent: list[tuple[Rectangle, Rectangle]] = []

        def consider(box: Rectangle, halo: Rectangle, *, adjacent_to_primary: bool = False) -> bool:
            if (not art_fits((box.height, box.width), self.art.shape[:2])
                    or not _static(self.before, fresh.pixels, (halo,))):
                return False
            try:
                _prove_empty(fresh, self.layout, (), (box,))
            except FrameRefusal:
                return False
            if not _forecast_probe(box.crop(fresh.pixels), self.art, bounded=True):
                return False
            for partner, partner_halo in candidates:
                if not partner_halo.overlaps(halo):
                    self.proof.reserve = ReturnReserve((partner, box), anchors, adjacent_to_primary)
                    self.op.data["return_reserve"] = {
                        "available": True, "probe_regions": [p.model_dump() for p in (partner, box)],
                        "fresh_motion_required": True,
                    }
                    return True
            candidates.append((box, halo))
            return False

        for j, y in enumerate(ys[:-rows]):
            for i, x in enumerate(xs[:-columns]):
                box = Rectangle(left=x, top=y, width=xs[i+columns]-x, height=ys[j+rows]-y)
                halo = self.halo(box)
                if (any(halo.overlaps(region) for region in blocked)
                        or any(box.overlaps(probe) for probe in primary)):
                    continue
                if any(halo.overlaps(probe) for probe in primary):
                    adjacent.append((box, halo))
                elif consider(box, halo):
                    return
        # Primary poses aren't used by an independent return. Their grid
        # rulings may border a reserve, but must return exactly to baseline
        # when the reserved probe is not under the cursor.
        for box, halo in adjacent:
            if consider(box, halo, adjacent_to_primary=True):
                return
        unavailable("equipment_return_reserve_no_independent_pair")

    def check_footprint_halos(self) -> None:
        # Highlight can cross the grid ruling outside the visible art.
        poses = ("source", "destination", "probe_1", "probe_2")
        footprints = tuple(self.halo(box) for box in self.scope[:4])
        conflicts = [(label, box, witness) for label, box in zip(poses, footprints, strict=True)
                     for witness in self.landmarks if box.overlaps(witness)]
        if not conflicts:
            return
        self.op.data["footprint_halo_conflicts"] = [
            {"pose": label, "footprint_with_halo": box.model_dump(), "region": witness.model_dump(),
             "witness": "empty_reference" if witness in self.refs else "guard"}
            for label, box, witness in conflicts
        ]
        if any(witness in self.refs for _, _, witness in conflicts):
            xs, ys = self.layout.columns, self.layout.rows
            candidates = []
            for top, bottom in zip(ys, ys[1:]):
                for left, right in zip(xs, xs[1:]):
                    cell = Rectangle(left=left, top=top, width=right-left, height=bottom-top)
                    if (not any(cell.overlaps(box) for box in (*footprints, *self.fixed))
                            and empty_backpack_cell(cell.crop(self.before.pixels))):
                        candidates.append(cell.model_dump())
            self.op.data["alternative_empty_references"] = candidates[:8]
        raise FrameRefusal("equipment_footprint_halo_conflict")

    def preflight(self) -> None:
        layout, before = self.layout, self.before
        if before.foreground_generation is None:
            raise FrameRefusal("foreground_monitor_unavailable")
        if self.lease.target() != (before.window.hwnd, before.window.pid):
            raise FrameRefusal("control_lease_required")
        if not self.lease.active_generation(self.op.token):
            raise FrameRefusal("control_lease_required")
        if layout.recovery_identity is not None and self.lease.recovery_journal_enabled():
            if (self.first.overlaps(self.second)
                    or any(probe.overlaps(self.halo(self.dest)) for probe in (self.first, self.second))):
                raise FrameRefusal("equipment_durable_confirmation_needs_two_independent_probes")
            if self.proof.endpoint == "source":
                grid_x, grid_y = layout.columns[0], layout.rows[0]
                if not empty_equipment_reference(self.source, grid_x, grid_y):
                    raise FrameRefusal("equipment_durable_source_vacancy_reference_missing")
        self.verify_ring_companion(before)
        x, y = self.point(self.source)
        if layout.source_point is not None and not (
            layout.source_art.left <= x < layout.source_art.left + layout.source_art.width
            and layout.source_art.top <= y < layout.source_art.top + layout.source_art.height
        ):
            raise FrameRefusal("equipment_source_point_outside_art")
        offsets = {tuple(a - b for a, b in zip(art.center, probe.center, strict=True))
                   for art, probe in zip(self.probe_art, layout.probes, strict=True)}
        if (not _contains(self.source, layout.source_art) or not _contains(self.dest, layout.destination_art)
                or len(offsets) != 1
                or any(not _contains(p, art) for p, art in zip(layout.probes, self.probe_art, strict=True))
                or abs(self.probe_art[0].width - self.probe_art[1].width) > 1
                or abs(self.probe_art[0].height - self.probe_art[1].height) > 1
                or self.source.overlaps(self.dest) or any(p.overlaps(self.source) for p in layout.probes)
                or abs(self.first.width - self.second.width) > 1 or abs(self.first.height - self.second.height) > 1
                or (abs(self.first.center[0] - self.second.center[0]) < self.first.width / 4
                    and abs(self.first.center[1] - self.second.center[1]) < self.first.height / 4)
                or not all(uncovered_parts(p, other) for p, other in ((self.first, self.second), (self.second, self.first)))
                or any(c.overlaps(p) for c in self.controls for p in self.scope[:4])
                or any(r.overlaps(box) for r in self.refs for box in self.scope[:4])):
            raise FrameRefusal("invalid_equipment_motion_layout")
        if (not sprite_matches(self.art, self.art)
                or not all(art_fits((p.height, p.width), self.art.shape[:2])
                           for p in (*self.probe_art, layout.destination_art))):
            raise FrameRefusal("equipment_art_geometry_unverified")
        for box in self.watch:
            box.crop(before.pixels)
        backpack = (self.first, self.second, *((self.dest,) if self.proof.endpoint == "source" else ()))
        _prove_empty(before, layout, self.refs, backpack)
        self.op.data["backpack_evidence"] = "known_cell_artwork"
        if self.proof.endpoint == "destination":
            if not self.known_empty_equipment(self.dest, before):
                raise FrameRefusal("equipment_destination_silhouette_unverified")
            if layout.vacated_frame_id is not None:
                generation = self.lease.active_generation(self.op.token)
                vacated = self.store.vacancy(layout.vacated_frame_id, self.dest, generation)
                if (vacated.window != before.window or vacated.region != before.region
                        or vacated.foreground_generation != before.foreground_generation
                        or not _static(vacated, before.pixels, (self.dest, *self.controls))):
                    raise FrameRefusal("equipment_vacated_background_changed")
        elif layout.vacated_frame_id is not None:
            raise FrameRefusal("invalid_equipment_motion_layout")
        fresh = self.capture(before.cursor)
        if not _static(before, fresh.pixels, self.watch):
            raise FrameRefusal("equipment_preflight_changed")
        self.verify_ring_companion(fresh)
        self.report_return_preflight()
        self.plan_return_reserve(fresh)
        self.check_footprint_halos()
        if self.tolerant:
            checks = [_forecast_probe(probe.crop(before.pixels), self.art) for probe in self.probe_art]
            self.op.data["recognition_preflight"] = {
                "kind": "synthetic_probe_render", "passed": all(checks),
                "failed_probes": [index for index, ok in enumerate(checks, 1) if not ok],
                "destination_passed": _forecast_probe(layout.destination_art.crop(before.pixels), self.art,
                                                      bounded=True),
            }
            if not all(checks):
                self.warn("equipment_recognition_forecast_unverified")
                if not layout.dry_run and not layout.verify_source_read:
                    raise FrameRefusal("equipment_recognition_forecast_unverified")

    def no_original(self, fresh: Frame) -> bool:
        return (not sprite_matches(self.layout.source_art.crop(fresh.pixels), self.art)
                and self.feedback_or_exact(self.before, fresh.pixels, uncovered_parts(self.source, self.layout.source_art)))

    def probe_edge(self, probe: Rectangle) -> tuple[Rectangle, ...]:
        if not self.tolerant:
            return ()
        bottom, right = probe.top + probe.height, probe.left + probe.width
        edges = []
        if bottom < self.before.region.height:
            edges.append(probe.model_copy(update={"top": bottom, "height": 1}))
        if right < self.before.region.width:
            edges.append(probe.model_copy(update={"left": right, "width": 1}))
        return tuple(edges)

    def probe_background(self, frame: Frame, boxes: tuple[Rectangle, ...], predicate: str,
                         *, carry: tuple[Rectangle, Rectangle] | None = None) -> bool:
        import numpy as np

        edges = self.probe_edge(carry[0]) if carry is not None else ()
        for box in boxes:
            if _static(self.before, frame.pixels, (box,)):
                continue
            # Only paired motion can explain a full right or lower grid line.
            # Every pixel beyond those observed boundaries must still match.
            remaining: tuple[Rectangle, ...] = (box,)
            for edge in edges:
                if carry is None or edge.overlaps(carry[1]) or not box.overlaps(edge):
                    continue
                left, top = max(box.left, edge.left), max(box.top, edge.top)
                right = min(box.left+box.width, edge.left+edge.width)
                bottom = min(box.top+box.height, edge.top+edge.height)
                strip = Rectangle(left=left, top=top, width=right-left, height=bottom-top)
                new_strip, old_strip = strip.crop(frame.pixels), strip.crop(self.before.pixels)
                delta = np.abs(new_strip.astype(np.int16) - old_strip)
                density = np.count_nonzero(np.any(delta, axis=2)) * 5 >= edge.width * edge.height * 4
                faint = delta.max() <= 16 if edge.height == 1 else (
                    delta.max() <= 24 and green_feedback(new_strip, old_strip, rim=True)
                )
                if density and faint:
                    remaining = tuple(part for area in remaining for part in uncovered_parts(area, strip))
            if _static(self.before, frame.pixels, remaining):
                self.warn("held_probe_edge_feedback")
                continue
            old, new = box.crop(self.before.pixels), box.crop(frame.pixels)
            y, x = np.nonzero(np.any(old != new, axis=2))
            self.op.data["motion_check"] = {
                "predicate": predicate,
                "diff": dict(left=box.left + int(x.min()), top=box.top + int(y.min()),
                             width=int(x.max()-x.min()+1), height=int(y.max()-y.min()+1)),
                "changed_pixels": int(x.size),
            }
            return False
        return True

    def empty_probes(self, frame: Frame, landing: Rectangle, predicate: str) -> bool:
        boxes = tuple(region for probe in (self.first, self.second)
                      for area in ((self.halo(probe),) if self.exact_reserve_halos else (probe, *self.probe_edge(probe)))
                      for region in uncovered_parts(area, landing))
        return self.probe_background(frame, boxes, predicate)

    def require_reserve_witness(self) -> tuple[int, int, int, int]:
        if self.proof.reserve_refusal is not None:
            raise FrameRefusal(self.proof.reserve_refusal)
        if self.op.frame.foreground_generation != self.before.foreground_generation:
            raise FrameRefusal("inventory_input_continuity_lost")
        return require_witness(self.op, self.proof.reserve_witness)

    def sprites(self) -> Any:
        turns = 2 if self.tolerant and self.op.timeout >= 300 else 1
        exclusive = (((self.halo(self.first),), (self.halo(self.second),)) if self.exact_reserve_halos
                     else (uncovered_parts(self.first, self.second), uncovered_parts(self.second, self.first)))
        refusals: dict[str, int] = {}
        for _ in range(turns):
            a = self.hover(self.first, motion_probe=True)
            if self.reserved_return:
                self.require_reserve_witness()
                self.source_vacant(a)
            b = self.hover(self.second, motion_probe=True)
            if self.reserved_return:
                self.require_reserve_witness()
                self.source_vacant(b)
            # The exclusive strips must return to the known backing in the
            # opposite sample. Animations may settle on a second pass, but
            # never keep a partial witness or repeat a click.
            samples = ((a, b), (b, a))
            positions = []
            matches = []
            for index, ((own, other), art, strip) in enumerate(zip(samples, self.probe_art, exclusive, strict=True), 1):
                pose = self.measure_sprite(own.pixels, art, art if self.reserved_return else None)
                if pose is None:
                    predicate, box = "sprite_match", art
                elif not self.no_original(own):
                    predicate, box = "source_departure", self.source
                elif (sprite_matches(pose.footprint.crop(other.pixels), self.art)
                      or self.tolerant and _locate_wide_slot(other.pixels, art, self.art, None) is not None):
                    predicate, box = "sprite_stationary", pose.footprint
                elif _static(self.before, own.pixels, strip):
                    predicate, box = "probe_unchanged", art
                else:
                    positions.append(pose.offset)
                    matches.append(pose.footprint)
                    continue
                self.op.data["motion_check"] = {"predicate": predicate, "probe": index, "region": box.model_dump()}
                break
            if len(positions) == 2:
                slot = self.source.crop(b.pixels)
                if not _offsets_agree(positions[0], positions[1]):
                    self.op.data["motion_check"] = {"predicate": "probe_offset_disagreement", "offsets": positions}
                elif not same_pixels(self.source.crop(a.pixels), slot):
                    self.op.data["motion_check"] = {"predicate": "source_unstable", "region": self.source.model_dump()}
                elif all(self.probe_background(other, strip, "opposite_probe_background",
                                               carry=None if self.exact_reserve_halos else (probe, match))
                         for (_, other), strip, probe, match in
                         zip(samples, exclusive, (self.second, self.first), reversed(matches), strict=True)):
                    self.op.data.pop("motion_check", None)
                    self.op.data.update(original_left_source=True, last_confirmed_step="picked", cursor_state="item",
                                        probe_art_offsets=positions)
                    return slot.copy()
            predicate = self.op.data["motion_check"]["predicate"]
            refusals[predicate] = refusals.get(predicate, 0) + 1
        self.op.data["motion_check"]["refusals"] = refusals
        raise FrameRefusal("equipment_motion_unverified")

    def follows_probe_offsets(self, pose: _SpritePose) -> bool:
        return all(_offsets_agree(pose.offset, offset) for offset in self.op.data["probe_art_offsets"])

    def placement_art(self, frame: Frame) -> _SpritePose | None:
        pose = self.measure_sprite(frame.pixels, self.layout.destination_art, self.dest)
        if pose is None:
            reason = "art_unverified"
        elif not self.follows_probe_offsets(pose):
            reason = "art_offset_changed"
        elif not same_pixels(self.source.crop(frame.pixels), self.proof.parked_source):
            reason = "source_background_changed"
        elif not self.empty_probes(frame, self.dest, "placement_probe_not_clear"):
            reason = "probe_background_changed"
        elif self.tolerant and not self.placement_rim_matches(frame):
            reason = "rim_background_changed"
        elif not self.feedback_or_exact(self.before, frame.pixels, uncovered_parts(self.dest, pose.footprint)):
            reason = "destination_background_changed"
        elif placement_tint(self.dest.crop(frame.pixels)) is False:
            reason = "placement_tint_rejected"
        else:
            self.op.data.pop("placement_reason", None)
            return pose
        self.op.data["placement_reason"] = reason
        return None

    def settled_samples(self, frame: Frame) -> Iterator[Frame]:
        # The caller still requires its full predicate on one fresh frame.
        yield frame
        for _ in range(min(6, self.op.timeout // 50) if self.tolerant else 0):
            self.op.data["visual_settle_reads"] = self.op.data.get("visual_settle_reads", 0) + 1
            inputs.sleep(self.op.context, .05)
            yield self.capture(frame.cursor, motion_probe=True)

    def settle_placement(self, frame: Frame) -> _SpritePose | None:
        for delay, frame in enumerate(self.settled_samples(frame)):
            if (art := self.placement_art(frame)) is not None:
                self.verify_ring_companion(frame, placing=True)
                if delay:
                    self.warn("visual_settled")
                self.op.data.pop("motion_check", None)
                return art
        if self.tolerant:
            if not self.placement_rim_matches(frame):
                self.op.data["placement_reason"] = "rim_background_changed"
                self.refuse_rim(frame.pixels, feedback=True)
            if self.op.data.get("placement_reason") == "art_unverified":
                # Explain an otherwise identifiable sprite outside the drop
                # boundary. This unconstrained result cannot authorize input.
                nominal = self.layout.destination_art
                outside = _locate_equipment_sprite(frame.pixels, nominal, self.art)
                if outside is not None and not _contains(self.dest, outside):
                    self.op.data["placement_reason"] = "art_outside_destination"
        return None

    def prepare_placement(self) -> _SpritePose:
        """Prove the parked state and destination preview without delivering input."""
        op, destination = self.op, self.dest
        op.data.update(transfer_stage="destination_preflight", placement_input_sent=False)
        parked = self.hover(self.safe_probe, motion_probe=True)
        probe_index = self.layout.probes.index(self.safe_probe)
        parked_art = self.probe_art[probe_index]
        empty = False
        for delay, parked in enumerate(self.settled_samples(parked)):
            # Accept only exact empty backing or the bounded feedback on a
            # previously verified equipment destination.
            exact = _static(self.before, parked.pixels, (destination,))
            empty = exact or (self.proof.endpoint == "destination"
                              and self.feedback_or_exact(self.before, parked.pixels, (destination,)))
            pose = self.measure_sprite(parked.pixels, parked_art) if empty else None
            offset = op.data["probe_art_offsets"][probe_index]
            source_unchanged = same_pixels(self.source.crop(parked.pixels), self.proof.parked_source)
            if pose is not None and _offsets_agree(pose.offset, offset) and source_unchanged:
                op.data.pop("motion_check", None)
                if not exact:
                    self.warn("empty_destination_feedback")
                if delay:
                    self.warn("visual_settled")
                break
        else:
            op.data["placement_reason"] = ("destination_background_changed" if not empty else
                                           "art_unverified" if source_unchanged else "source_background_changed")
            op.data["motion_check"] = {"predicate": "parked_sprite_or_source" if empty else "destination_vacancy",
                                       "region": (parked_art if empty else destination).model_dump()}
            raise FrameRefusal("equipment_motion_unverified" if empty else "equipment_destination_not_proved_empty")
        ready = self.hover(destination, motion_probe=True)
        art = self.settle_placement(ready)
        if art is None:
            self.proof.destination_visual_refused = True
            raise FrameRefusal("equipment_placement_unverified")
        return art

    def recheck_placement(self, expected: _SpritePose) -> None:
        current = self.capture(self.before.screen(self.dest.center), motion_probe=True)
        art = self.settle_placement(current)
        if art is None:
            raise FrameRefusal("equipment_placement_unverified")
        if not _offsets_agree(art.offset, expected.offset):
            self.op.data["placement_reason"] = "art_offset_changed"
            raise FrameRefusal("equipment_placement_unverified")

    def source_vacant(self, frame: Frame, *, held_feedback: bool = True) -> None:
        if self.proof.endpoint == "destination":
            _prove_empty(frame, self.layout, self.refs, (self.source,))
        elif not self.known_empty_equipment(self.source, frame, held_feedback=held_feedback):
            raise FrameRefusal("equipment_source_vacancy_unverified")

    def return_source(self) -> None:
        op = self.op
        op.data.update(transfer_stage="return_source", placement_input_sent=False)
        visual_refusal = self.proof.destination_visual_refused
        if not visual_refusal and not self.reserved_return:
            unavailable = self.hover(self.dest)
            if (self.find_sprite(unavailable.pixels, self.layout.destination_art, self.dest) is None
                    or placement_tint(self.dest.crop(unavailable.pixels)) is not False):
                raise FrameRefusal("equipment_destination_refusal_unproved")
        witnessed = visual_refusal or self.reserved_return
        witness = self.require_reserve_witness() if self.reserved_return else input_witness(op) if witnessed else None
        parked = self.hover(self.safe_probe, motion_probe=True)
        self.source_vacant(parked)
        if self.reserved_return:
            probe_index = 0 if self.safe_probe == self.first else 1
            opposite = self.second if probe_index == 0 else self.first
            if self.exact_reserve_halos:
                opposite = self.halo(opposite)
            if (self.find_sprite(parked.pixels, self.probe_art[probe_index], self.safe_probe) is None
                    or not self.probe_background(parked, (opposite,), "return_opposite_probe_not_clear")):
                raise FrameRefusal("equipment_return_motion_lost")
        origin = self.source.crop(parked.pixels)
        # The failed placement preflight already proved the original
        # destination empty. Its held highlight disappears after a return.
        baseline = self.before if visual_refusal else parked
        backing = None if self.reserved_return else self.dest.crop(baseline.pixels)
        point = self.source.center

        def destination_unchanged(frame: Frame) -> bool:
            if self.reserved_return:
                return True
            if visual_refusal and self.proof.endpoint == "destination":
                return self.feedback_or_exact(baseline, frame.pixels, (self.dest,))
            return same_pixels(self.dest.crop(frame.pixels), backing)

        if not destination_unchanged(parked):
            raise FrameRefusal("equipment_return_unverified")

        def validate(current: Frame, expected: _SpritePose | None = None) -> _SpritePose:
            pose = self.measure_sprite(current.pixels, self.layout.source_art, self.source)
            if pose is not None and (not self.follows_probe_offsets(pose)
                                     or expected is not None and not _offsets_agree(pose.offset, expected.offset)):
                op.data["placement_reason"] = "art_offset_changed"
                raise FrameRefusal("equipment_return_unverified")
            if (pose is None or not destination_unchanged(current)
                    or not self.empty_probes(current, self.source, "return_probe_not_clear")
                    or not self.feedback_or_exact(parked, current.pixels, uncovered_parts(self.source, pose.footprint))
                    or not self.feedback_or_exact(self.before, current.pixels, self.rim, rim=True)
                    or placement_tint(self.source.crop(current.pixels)) is False
                    or not same_pixels(origin, self.proof.parked_source)):
                raise FrameRefusal("equipment_return_unverified")
            return pose

        ready = self.hover(self.source, placement=True)
        expected = validate(ready)

        def before_return_press() -> None:
            validate(self.capture(self.before.screen(point)), expected)

        if self.reserved_return:
            self.verify_identity(ready)
        ready_witness = require_witness(op, witness) if witnessed else None
        place = CheckedAction(op.context, op.target, ready, op.token, op.timeout, {})
        witness_error = None
        returned = False

        def final_witness() -> None:
            require_witness(op, ready_witness, quiet=True)
            self.check(ready, self.before.screen(point))

        try:
            place.execute(point, tuple(dict.fromkeys((*self.shared, *self.refs))),
                          before_press=before_return_press,
                          before_delivery=final_witness if witnessed else None)
            returned = True
        finally:
            delivery = record_placement(op, place, self.proof)
            if delivery is not False:
                self.proof.reserve_return_sent = self.reserved_return
                self.proof.return_backing = backing.copy() if backing is not None else None
                if delivery is True:
                    op.data["last_confirmed_step"] = "placement_sent"
                if witnessed:
                    try:
                        actions = (2,) if self.reserved_return and returned else (0, 1, 2)
                        require_witness(op, ready_witness, actions=actions)
                    except FrameRefusal as exc:
                        op.data["delivery_witness_error"] = str(exc)
                        witness_error = exc
        if witness_error is not None:
            raise witness_error
        op.frame = ready
        self.finish(returned=True)

    def confirm_existing(self) -> bool:
        first = self.hover(self.safe_probe, motion_probe=True)
        if (self.find_sprite(first.pixels, self.layout.destination_art, self.dest) is None
                or not self.empty_probes(first, self.dest, "confirmation_probe_not_clear")):
            return False
        other = self.second if self.safe_probe == self.first else self.first
        if other.overlaps(self.dest):
            raise FrameRefusal("equipment_confirmation_needs_two_empty_probes")
        second = self.hover(other, motion_probe=True)
        if (not self.empty_probes(second, self.dest, "confirmation_probe_not_clear")
                or not _static(first, second.pixels, self.watch)):
            raise FrameRefusal("equipment_placement_changed")
        if self.proof.parked_source is None:
            self.source_vacant(second)
            self.proof.parked_source = self.source.crop(second.pixels).copy()
        self.finish()
        self.op.data["already_completed"] = True
        return True

    def finish(self, *, returned: bool = False, confirm_only: bool = False,
               verify_vacancy: bool = False) -> None:
        landing = self.source if returned else self.dest
        hidden_refs: tuple[Rectangle, ...] = ()
        cursor = self.op.frame.cursor
        if self.tolerant and self.refs and cursor == self.before.screen(landing.center):
            frame = self.op.frame
            self.check(frame, cursor)
            fresh = self.op.target.refresh(frame, frame.region, cursor)
            self.check(fresh, cursor)
            hidden_refs = self.copy_hidden_references(landing, fresh.pixels)
        visible = self.hover(self.safe_probe, require_clean_set=True, leaving_tooltip=hidden_refs)
        nominal = self.layout.source_art if returned else self.layout.destination_art
        for sample in self.settled_samples(visible):
            if self.empty_probes(sample, landing, "final_probe_not_clear"):
                visible = sample
                break
        else:
            self.op.data["placement_reason"] = "final_probe_not_clear"
            raise FrameRefusal("equipment_placement_unverified")
        if not self.reserved_return:
            self.verify_ring_companion(visible)
        placed_art = self.find_sprite(visible.pixels, nominal, landing)
        self.op.data.pop("motion_check", None)
        if verify_vacancy:
            self.source_vacant(visible, held_feedback=False)
            original_stable = True
        else:
            original_stable = ((self.reserved_return or same_pixels(self.dest.crop(visible.pixels),
                                                                   self.proof.return_backing)) if returned else
                               same_pixels(self.source.crop(visible.pixels), self.proof.parked_source))
        if not original_stable:
            self.op.data["placement_reason"] = "source_background_changed"
            raise FrameRefusal("equipment_placement_unverified")
        if placed_art is None:
            self.op.data["placement_reason"] = "art_unverified"
            raise FrameRefusal("equipment_placement_unverified")
        if (not returned and (not self.tolerant or self.proof.endpoint == "source")
                and not _static(self.before, visible.pixels, uncovered_parts(self.dest, placed_art))):
            self.op.data["placement_reason"] = "destination_background_changed"
            raise FrameRefusal("equipment_placement_unverified")
        if confirm_only:
            other = self.second if self.safe_probe == self.first else self.first
            if other.overlaps(landing):
                raise FrameRefusal("equipment_confirmation_needs_two_empty_probes")
            extra = self.hover(other, require_clean_set=True)
            if not self.reserved_return:
                self.verify_ring_companion(extra)
            if verify_vacancy:
                self.source_vacant(extra, held_feedback=False)
            watch = self.watch
            if self.tolerant and self.proof.endpoint == "destination" and not returned and not verify_vacancy:
                # Postcondition is the original art and full destination copy;
                # cosmetic contents of the enclosing socket are not identity.
                watch = tuple(dict.fromkeys((*(box for box in self.watch if box != landing), placed_art)))
            if (not self.empty_probes(extra, landing, "confirmation_probe_not_clear")
                    or not _static(visible, extra.pixels, watch)):
                raise FrameRefusal("equipment_placement_changed")
        self.op.data["placement_evidence"] = {
            "matched_art_at_landing": True,
            **({} if returned else {"unchanged_departed_backing": True}),
            "clean_probe_samples": 2 if confirm_only else 1,
            "description_confirmed": False,
        }
        if verify_vacancy:
            self.op.data["transfer_stage"] = "source_vacancy_copy"
            empty = self.hover(self.source)
            self.source_vacant(empty, held_feedback=False)
            if not _static(visible, empty.pixels, self.watch):
                raise FrameRefusal("equipment_source_vacancy_changed")
            try:
                self.read_hovered(self.source)
            except FrameRefusal as exc:
                if str(exc) != "no_update":
                    raise
            else:
                raise FrameRefusal("equipment_source_still_has_item")
            self.hover(self.safe_probe, restore_from=visible)
        self.op.data["transfer_stage"] = "destination_description"
        self.confirm_landing_copy(landing, placed_art, visible)
        self.op.data["placement_evidence"]["description_confirmed"] = True
        self.op.data["transfer_stage"] = "final_cursor"
        stable = self.capture(self.before.screen(self.safe_probe.center), require_clean_set=True)
        if not self.reserved_return:
            self.verify_ring_companion(stable)
        if verify_vacancy:
            self.source_vacant(stable, held_feedback=False)
        if (not self.empty_probes(stable, landing, "final_probe_not_clear")
                or not _static(visible, stable.pixels, self.watch)):
            raise FrameRefusal("equipment_placement_changed")
        if (not returned and self.proof.endpoint == "source" and self.known_empty_equipment(self.source, stable)
                and (left_ring_render_witness(self.source, self.layout.columns[0], self.layout.rows[0]) is None
                     or self.known_empty_equipment(self.source, visible))):
            generation = self.lease.active_generation(self.op.token)
            vacated = replace(stable, vacated_source=self.source, pending=None,
                              expires=min(stable.expires, time.monotonic() + FRAME_TTL))
            self.op.data["vacated_frame_id"] = self.store.issue(
                vacated, actionable=False, capture_lease_generation=generation,
            )
        self.resolve_recovery()
        if confirm_only:
            self.op.data["already_completed"] = True
        self.op.data.update(effect_verified=True, destination_confirmed=not returned, returned_to_source=returned,
                            cursor_verified=True, cursor_state="empty",
                            last_confirmed_step="source_restored" if returned else "destination_confirmed")

    def run(self, *, recover: bool, return_source: bool = False) -> None:
        op, source, destination = self.op, self.source, self.dest
        op.data.update(original_left_source=None, cursor_state="unknown", equipment_endpoint=self.proof.endpoint,
                       source=source.model_dump(), destination=destination.model_dump(),
                       mode="recover" if recover else "poe2", fingerprint=self.fingerprint,
                       dry_run=self.layout.dry_run, transfer_stage="preflight")
        placement_attempted = False
        try:
            if not recover:
                self.preflight()
                if self.layout.dry_run and self.layout.verify_source_read:
                    raise FrameRefusal("equipment_read_requires_dry_run_false")
                if self.layout.dry_run:
                    op.data.update(preflight_verified=True, source_point=list(self.before.screen(self.point(source))),
                                   destination_point=list(self.before.screen(destination.center)),
                                   probe_points=[list(self.before.screen(p.center)) for p in self.layout.probes],
                                   next_step="Re-observe before execution; cursor emptiness, description and motion were not checked.")
                    return
                if self.proof.endpoint == "destination" and op.timeout < 750:
                    raise FrameRefusal("equipment_copy_timeout_too_short")
                if self.layout.recovery_identity is not None:
                    self.verify_identity(op.frame)
                op.data["transfer_stage"] = "empty_cursor"
                for probe in (self.first, self.second):
                    fresh = self.hover(probe)
                    if not _static(self.before, fresh.pixels, self.watch):
                        raise FrameRefusal("equipment_empty_cursor_unverified")
                op.data["transfer_stage"] = "source_description"
                reserve_stamp = None
                reserve = self.proof.reserve
                if reserve is not None:
                    try:
                        regions = tuple(self.halo(p) for p in reserve.probes) + reserve.anchors
                        check_visibility(op, op.frame, regions)
                        if not _static(self.before, op.frame.pixels, regions):
                            raise FrameRefusal("equipment_return_reserve_background_changed")
                        if not self.layout.verify_source_read:
                            reserve_stamp = input_witness(op)
                    except FrameRefusal as exc:
                        self.proof.reserve_refusal = str(exc)
                        op.data["return_reserve"] = {"available": False, "reason": str(exc)}

                def note_copy(actions: tuple[int, ...]) -> None:
                    nonlocal reserve_stamp
                    if reserve_stamp is not None:
                        try:
                            reserve_stamp = require_witness(op, reserve_stamp, actions=actions)
                        except FrameRefusal as exc:
                            self.proof.reserve_refusal = str(exc)
                            reserve_stamp = None

                confirmed_hover = self.copy(source, op.frame)
                note_copy((4, 8))
                if self.layout.verify_source_read:
                    op.data.update(source_confirmed=True, source_read_verified=True, cursor_state="empty",
                                   transfer_stage="source_read_completed")
                    return
                if self.proof.endpoint == "destination":
                    op.data["transfer_stage"] = "equipment_vacancy"
                    confirmed_hover = self.check_equipment_destination(note_copy)
                    op.data["equipment_vacancy_verified"] = True
                op.data["transfer_stage"] = "pickup"
                self.rehover_pickup(confirmed_hover)
                op.data["source_confirmed"] = True

                durable_armed = False

                def before_pickup() -> None:
                    nonlocal durable_armed
                    # No further copy or press is expected after the verified copy.
                    note_copy((0,))
                    self.verify_ring_companion(op.frame, refresh=True)
                    if self.layout.recovery_identity is not None and self.lease.recovery_journal_enabled():
                        self.stage_recovery()
                        durable_armed = True
                        self.validate_press(op.frame, self.before.screen(self.point(source)))
                        self.verify_ring_companion(op.frame, refresh=True)
                        note_copy((0,))

                try:
                    deliver_pickup(op, lambda: self.press(source, op, before_delivery=before_pickup))
                    self.proof.pickup_delivered = True
                    if reserve_stamp is not None:
                        try:
                            self.proof.reserve_witness = require_witness(op, reserve_stamp, actions=(2,))
                        except FrameRefusal as exc:
                            self.proof.reserve_refusal = str(exc)
                    if self.proof.reserve_refusal is not None:
                        op.data["return_reserve"] = {"available": False, "reason": self.proof.reserve_refusal}
                finally:
                    if durable_armed and op.data.get("input_sent", False) is False:
                        self.resolve_recovery()
                    if self.layout.recovery_identity is not None and self.pending():
                        self.lease.transfer_recovery(op.token, op.data["operation_id"], save=self.recovery_record())
                        op.data["recovery_operation_id"] = op.data["operation_id"]
                op.data.update(last_confirmed_step="pickup_sent", pick_receipt=op.data["action_receipt"])
            else:
                op.data.update(resumed=True, source_confirmed=True, last_confirmed_step="pickup_sent")
                if self.fresh_recovery:
                    op.data["recovery_operation_id"] = op.data["operation_id"]
                    if self.reserved_return and return_source:
                        if self.proof.placement_may_have_run:
                            raise FrameRefusal("equipment_return_delivery_possible")
                        if not self.proof.pickup_delivered:
                            raise FrameRefusal("equipment_return_pickup_unverified")
                        self.require_reserve_witness()
                    self.verify_identity(op.frame)
                    self.capture(op.frame.cursor, motion_probe=True)
                if self.proof.placement_may_have_run:
                    placement_attempted = True
                    op.data["placement_input_sent"] = False
                    self.finish(returned=self.proof.reserve_return_sent or self.proof.return_backing is not None,
                                confirm_only=True)
                    return
                if self.fresh_recovery and not self.reserved_return:
                    if self.confirm_existing():
                        return
            # Refresh delivery guards, not evidence: all motion and occupancy
            # predicates below still compare against the original backgrounds.
            op.data.update(transfer_stage="held_motion", placement_input_sent=False)
            hidden_refs = () if recover else self.copy_hidden_references(source, op.frame.pixels)
            hidden_markers = () if recover else self.copy_hidden_markers(source, op.frame.pixels)
            if hidden_refs or hidden_markers:
                # Press just revalidated this precise tooltip. The click can
                # dismiss it or leave it visible until a pointer-only move.
                # Never treat its pixels as empty: capture at the probe must
                # recover every original landmark before motion is accepted.
                self.hover(self.safe_probe, motion_probe=True, leaving_tooltip=hidden_refs)
            else:
                self.capture(op.target.cursor() if recover else self.before.screen(self.point(source)), motion_probe=True)
            self.proof.parked_source = self.sprites()
            if return_source:
                if self.reserved_return:
                    op.data["return_path"] = "independent"
                self.return_source()
                return
            art = self.prepare_placement()
            placement_attempted = True
            op.data.update(transfer_stage="placement", cursor_state="unknown",
                           placement_art_offset=list(art.offset))
            ready = op.frame
            place = CheckedAction(op.context, op.target, ready, op.token, op.timeout, {})
            confirmation = None
            if self.layout.recovery_identity is not None and self.lease.recovery_journal_enabled():
                from winact_mcp.extensions.equipment_recovery_snapshot import encode_confirmation

                confirmation = encode_confirmation(op, self.recovery_record())

            durable_placement_armed = False

            def before_placement() -> None:
                nonlocal durable_placement_armed
                if not self.tolerant:
                    self.verify_ring_companion(ready, refresh=True)
                if confirmation is not None:
                    self.stage_recovery(confirmation)
                    durable_placement_armed = True
                    self.recheck_placement(art)

            try:
                if self.tolerant:
                    place.execute(destination.center, tuple(dict.fromkeys((*self.proof.controls, *self.refs))),
                                  before_press=lambda: self.recheck_placement(art), before_delivery=before_placement)
                else:
                    self.press(destination, place, before_delivery=before_placement)
            except FrameRefusal as exc:
                placement_attempted = place.data.get("input_sent", False) is not False
                if not placement_attempted and str(exc) == "equipment_placement_unverified":
                    self.proof.destination_visual_refused = True
                raise
            finally:
                delivery = record_placement(op, place, self.proof)
                if durable_placement_armed and delivery is False:
                    self.stage_recovery()
            op.data["last_confirmed_step"] = "placement_sent"
            # The immediate post-click tooltip may cross the panel. Park
            # without any click or copy before demanding a clean final view.
            if self.tolerant:
                op.frame = ready
            else:
                self.capture(self.before.screen(destination.center))
            self.finish()
            del op.data["transfer_stage"]
        except FrameRefusal:
            if (not placement_attempted and not self.fresh_recovery and not self.proof.placement_may_have_run
                    and self.lease.recovery_matches(op.token, op.data["operation_id"])
                    and op.frame.foreground_generation == self.before.foreground_generation):
                pending = Continuation(op.token, op.data["operation_id"],
                                       (source, destination, self.reference, self.guard), self.fingerprint,
                                       equipment_motion=self.proof)
                existing = replace(self.before, pending=pending, expires=min(self.before.expires, op.frame.expires))
                if time.monotonic() < existing.expires:
                    op.data["continuation_id"] = self.store.issue(existing)
            raise


def transfer_equipment(op: CheckedAction, store: FrameStore, source: Rectangle, destination: Rectangle,
                       reference: Rectangle, guard: Rectangle, endpoint: Literal["source", "destination"] | None,
                       layout: EquipmentMotion | None, fingerprint: str | None, *, recover: bool,
                       cursor_probe: Rectangle | None) -> None:
    from winact_mcp.extensions.poe2 import matches_process

    frame = op.frame
    if not matches_process(frame.window.process):
        raise FrameRefusal("unsupported_process")
    if not all(op.context.check_policy(tool, {}) for tool in ("inspect_item", "screenshot")):
        raise FrameRefusal("policy_denied")
    manager = inputs.lease(op.context)
    if recover:
        pending = frame.pending
        if (pending is None or pending.equipment_motion is None or pending.fingerprint is None
                or pending.regions != (source, destination, reference, guard) or cursor_probe is not None
                or (fingerprint is not None and fingerprint != pending.fingerprint)):
            raise FrameRefusal("invalid_continuation")
        op.data["operation_id"], fingerprint = pending.operation_id, pending.fingerprint
        proof = pending.equipment_motion
    else:
        if manager.recovery_pending():
            raise FrameRefusal("manual_recovery_required")
        if layout is None or endpoint is None or fingerprint is None:
            raise FrameRefusal("invalid_equipment_motion_arguments")
        if len(fingerprint) != 64 or any(c not in "0123456789abcdef" for c in fingerprint):
            raise FrameRefusal("invalid_fingerprint")
        equipment = source if endpoint == "source" else destination
        if min(equipment.left, equipment.top) < 2:
            raise FrameRefusal("equipment_rim_outside_frame")
        character = (layout.recovery_identity.region,) if layout.recovery_identity is not None else ()
        controls = tuple(dict.fromkeys((guard, *frame.guards[:frame.required_guard_count], *character)))
        proof = MotionProof(layout, endpoint, controls, frame)

    with inputs.pickup_operation(op.data["operation_id"]):
        EquipmentTransfer(op, store, source, destination, reference, guard, fingerprint, proof).run(recover=recover)


def recover_equipment(op: CheckedAction, store: FrameStore, operation_id: str,
                      regions: tuple[Rectangle, Rectangle, Rectangle, Rectangle], *,
                      return_source: bool, confirm_destination: bool = False) -> None:
    manager = inputs.lease(op.context)
    record = manager.transfer_recovery(op.token, operation_id)
    if isinstance(record, RecoveryEntry):
        if not confirm_destination or record.equipment_confirmation is None:
            raise FrameRefusal("equipment_recovery_confirmation_only")
        if (op.frame.window.hwnd, op.frame.window.pid) != record.target:
            raise FrameRefusal("equipment_recovery_process_changed")
        from winact_mcp.extensions.equipment_recovery_snapshot import decode_confirmation

        record = decode_confirmation(op, record.equipment_confirmation)
    if not isinstance(record, EquipmentRecovery) or regions != record.regions:
        raise FrameRefusal("equipment_recovery_unavailable")
    proof, frame = record.proof, op.frame
    if frame.pending is not None or frame.window != proof.original.window or frame.region != proof.original.region:
        raise FrameRefusal("equipment_recovery_geometry_changed")
    if (frame.foreground_generation is None or not manager.active_generation(op.token)
            or manager.target() != (frame.window.hwnd, frame.window.pid)):
        raise FrameRefusal("control_lease_required")
    if not all(op.context.check_policy(tool, {}) for tool in ("inspect_item", "screenshot")):
        raise FrameRefusal("policy_denied")
    op.data["operation_id"] = operation_id
    if confirm_destination:
        if not proof.placement_may_have_run or proof.reserve_return_sent or proof.return_backing is not None:
            raise FrameRefusal("equipment_destination_delivery_unproved")
        with inputs.pickup_operation(operation_id, confirmation_only=True):
            move = EquipmentTransfer(op, store, *regions, record.fingerprint, proof, fresh_recovery=True)
            op.data.update(recovery_operation_id=operation_id, placement_input_sent=False,
                           transfer_stage="confirmation_identity")
            move.verify_identity(frame)
            move.capture(frame.cursor, motion_probe=True)
            op.data["transfer_stage"] = "placement_confirmation"
            move.finish(confirm_only=True, verify_vacancy=True)
        return
    with inputs.pickup_operation(operation_id):
        use_reserve = proof.reserve_return_sent or (return_source and proof.reserve is not None)
        EquipmentTransfer(op, store, *regions, record.fingerprint, proof, fresh_recovery=True,
                          reserved_return=use_reserve).run(
            recover=True, return_source=return_source,
        )


def inspect_equipment_motion(op: CheckedAction, store: FrameStore) -> dict[str, Any]:
    """Read the saved proof only; never move the cursor to repair missing evidence."""
    pending = op.frame.pending
    assert pending is not None and pending.equipment_motion is not None and pending.fingerprint is not None
    source, destination, reference, guard = pending.regions
    op.data["operation_id"] = pending.operation_id
    move = EquipmentTransfer(op, store, source, destination, reference, guard,
                             pending.fingerprint, pending.equipment_motion)
    cursor = op.target.cursor()
    frame = move.capture(cursor)
    probe = next((art for p, art in zip(move.layout.probes, move.probe_art, strict=True)
                  if frame.screen(p.center) == cursor), None)
    left_source = (
        move.proof.parked_source is not None and move.no_original(frame)
        and same_pixels(move.source.crop(frame.pixels), move.proof.parked_source)
    )
    held = left_source and probe is not None and sprite_matches(probe.crop(frame.pixels), move.art)
    return {
        "holding_item": True if held else None,
        "original_left_source": True if left_source else None,
        "placement_valid": None, "input_sent": False, "transfer_authorized": False,
        **({} if held else {"uncertainty_reason": "equipment_motion_unverified"}),
    }
