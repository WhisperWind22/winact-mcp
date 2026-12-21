"""Live character, skill and passive-tree observations for the PoE 2 profile."""

from collections import Counter
from collections.abc import Sequence
from typing import Any, cast

import numpy as np

from winact_mcp.core.frame_target import same_pixels
from winact_mcp.extensions.poe2_readings import CHARACTER_FIELDS, SKILL_FIELDS, STAT_FIELDS, clean, constraint_outcomes
from winact_mcp.extensions.poe2_snapshot_models import (
    Cell, CharacterField, CharacterLayout, Constraints, PassiveLayout, PlanNode, Scrollbar, SkillRow, SkillsLayout,
    StateSamples, WeaponSet,
)
from winact_mcp.extensions.poe2_snapshot_session import Session, inside, region
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FrameRefusal, Rectangle


def validate_character(run: Session, layout: CharacterLayout) -> None:
    run.validate_cells((layout.title, *layout.fields.values()))


def _set_states(run: Session, layout: CharacterLayout) -> dict[str, bool | None]:
    controls = layout.weapon_set_controls
    if controls is None:
        return {"I": None, "II": None}
    run.validate_cells((controls.i, controls.ii))
    return {"I": run.read("weapon_set_i", controls.i), "II": run.read("weapon_set_ii", controls.ii)}


def _active(states: dict[str, bool | None]) -> WeaponSet | None:
    if states["I"] is True and states["II"] is False:
        return "I"
    if states["II"] is True and states["I"] is False:
        return "II"
    return None


def active_set(run: Session, layout: CharacterLayout) -> WeaponSet:
    run.require_title("character", layout.title)
    active = _active(_set_states(run, layout))
    if active is None:
        raise FrameRefusal("weapon_set_unverified")
    return active


def select_set(run: Session, layout: CharacterLayout, wanted: WeaponSet) -> None:
    if run.weapon_swap_pending:
        raise FrameRefusal("weapon_swap_unverified")
    run.capture()
    if active_set(run, layout) != wanted:
        controls = layout.weapon_set_controls
        assert controls is not None
        indicators = (controls.i.region, controls.ii.region)
        identity = (layout.title, *indicators)
        baseline = run.pixels
        run.weapon_swap_pending = True
        run.key("x", indicators, proof=identity)
        run.require_title("character", layout.title)
        if _active(_set_states(run, layout)) != wanted:
            raise FrameRefusal("weapon_swap_unverified")
        # Gold is shared. The points crop has no separate scope witness:
        # treat it like set-dependent stats rather than reuse the old value.
        stats: dict[str, Cell] = {key: cell for key, cell in layout.fields.items()
                                  if key == "weapon_set_points" or key in STAT_FIELDS and key != "gold"}
        run.settle_weapon_stats(stats, baseline, identity)
        run.weapon_swap_pending = False


def character_values(run: Session, layout: CharacterLayout) -> dict[str, Any]:
    run.require_title("character", layout.title)
    values = {name: run.read(name, cell) if (cell := layout.fields.get(cast(CharacterField, name))) is not None else None
              for name in CHARACTER_FIELDS if name != "active_weapon_set"}
    states = _set_states(run, layout)
    label = layout.fields.get("active_weapon_set")
    return {**values, "active_weapon_set": _active(states), "weapon_set_states": states,
            "reported_weapon_set": run.read("active_weapon_set", label) if label is not None else None}


def character_snapshot(run: Session, layout: CharacterLayout, constraints: Constraints,
                       check_weapon_sets: Sequence[WeaponSet], restore_original_set: bool) -> None:
    validate_character(run, layout)
    sets: dict[str, dict[str, Any]] = {}
    if not check_weapon_sets:
        values = character_values(run, layout)
        active = values["active_weapon_set"]
        key = active or "unknown"
        sets[key] = values
        violations, unknown_constraints = constraint_outcomes(sets, constraints)
        missing = [name for name in CHARACTER_FIELDS if values[name] is None]
        run.data.update(original_weapon_set=active, weapon_sets=sets, original_set_restored=None,
                        violations=violations, unknown_constraints=unknown_constraints, unconfirmed={key: missing},
                        constraints_passed=False if violations else None if unknown_constraints or not active else True,
                        complete=not missing, last_confirmed_step="character_observed")
        return
    run.require_title("character", layout.title)
    initial_states = _set_states(run, layout)
    original = _active(initial_states)
    run.data.update(original_weapon_set=original, original_weapon_set_states=initial_states, weapon_sets=sets,
                    original_set_restored=None)
    if original is None:
        raise FrameRefusal("weapon_set_unverified")
    if len(set(check_weapon_sets)) != len(check_weapon_sets):
        raise FrameRefusal("duplicate_weapon_set")
    swapped = False
    try:
        for wanted in check_weapon_sets:
            if active_set(run, layout) != wanted:
                swapped = True
                select_set(run, layout, wanted)
            values = character_values(run, layout)
            if values["active_weapon_set"] != wanted:
                raise FrameRefusal("weapon_set_unverified")
            sets[wanted] = values
            run.data["last_confirmed_step"] = f"read_set_{wanted}"
    finally:
        if swapped and restore_original_set and run.weapon_swap_pending:
            # The old indicators may still be visible while a delivered X is pending.
            run.data["original_set_restored"] = False
        elif swapped and restore_original_set:
            # Detect the current active set first. A lost window, moved cursor or
            # unreadable indicator must never lead to a speculative second tap.
            try:
                select_set(run, layout, original)
            except (FrameRefusal, ControlLeaseExpiredError):
                run.data["original_set_restored"] = False
            else:
                run.data["original_set_restored"] = True
        elif not swapped:
            run.data["original_set_restored"] = True
    violations, unknown_constraints = constraint_outcomes(sets, constraints)
    unconfirmed = {w: [key for key in CHARACTER_FIELDS if row[key] is None] for w, row in sets.items()}
    run.data.update(violations=violations, unknown_constraints=unknown_constraints, unconfirmed=unconfirmed,
                    constraints_passed=False if violations else None if unknown_constraints else True,
                    complete=not any(unconfirmed.values()) and run.data["original_set_restored"] is not False)
    if run.data["original_set_restored"] is False:
        raise FrameRefusal("original_weapon_set_not_restored")
    run.data["effect_verified"] = bool(swapped)


def validate_skills(run: Session, layout: SkillsLayout) -> None:
    scrolling = layout.scroll_state
    run.validate_cells((layout.title, layout.scroll_target))
    if isinstance(scrolling, Scrollbar):
        run.validate_cells((scrolling.track, scrolling.thumb_sample))
        if not inside(scrolling.thumb_sample, scrolling.track):
            raise FrameRefusal("invalid_scrollbar_sample")
    else:
        run.validate_cells((scrolling,))
    for row in layout.rows:
        if not isinstance(row.fields.get("skill"), Rectangle) or (
            row.tooltip and (row.hover is None or "skill" not in row.tooltip)
        ):
            raise FrameRefusal("skill_name_crop_required")
        run.validate_cells((*row.fields.values(), *row.tooltip.values()))
        if row.occupancy is not None:
            run.validate_cells((row.occupancy,))
        if row.hover is not None:
            run.bound(row.hover)
    names = [region(row.fields["skill"]) for row in layout.rows]
    for a, b in zip(names, names[1:], strict=False):
        if a.top + a.height > b.top:
            raise FrameRefusal("invalid_skill_row_order")
    if layout.viewport is not None:
        run.bound(layout.viewport)
        if any(not inside(name, layout.viewport) for name in names):
            raise FrameRefusal("invalid_skill_viewport")


def _slot_pitch(names: list[Rectangle]) -> int:
    if len(names) > 1:
        pitch = names[1].top - names[0].top
        if all(b.top - a.top == pitch and (a.left, a.width, a.height) == (b.left, b.width, b.height)
               for a, b in zip(names, names[1:], strict=False)):
            return pitch
    return 0


def _viewport(run: Session, layout: SkillsLayout, names: list[Rectangle], pitch: int) -> Rectangle:
    if layout.viewport is not None:
        return layout.viewport
    cells = [region(cell) for row in layout.rows for cell in row.fields.values()]
    cells.extend(row.occupancy.region for row in layout.rows if row.occupancy is not None)
    cells.extend(row.hover for row in layout.rows if row.hover is not None)
    left, right = min(r.left for r in cells), max(r.left + r.width for r in cells)
    # By default, translate within the calibrated strip, with space for a
    # fractional row shift. Explicit viewports can cover more of the clipped edges.
    margin = max(0, (pitch - names[0].height) // 2)
    first, last = min(r.top for r in cells), max(r.top + r.height for r in cells)
    title_end = layout.title.top + layout.title.height
    top = max(0, min(title_end, first), first - margin)
    bottom = min(run.pixels.shape[0], last + margin)
    return Rectangle(left=left, top=top, width=right - left, height=bottom - top)


def _translate(rect: Rectangle, dy: int, viewport: Rectangle) -> Rectangle | None:
    top = rect.top + dy
    if viewport.top <= top and top + rect.height <= viewport.top + viewport.height:
        shifted = rect.model_copy(update={"top": top}) if dy else rect
        if inside(shifted, viewport):
            return shifted
    return None


def _aligned_slots(layout: SkillsLayout, viewport: Rectangle, pitch: int, origin: int,
                   no_hover: tuple[Rectangle, ...]) -> list[tuple[int, SkillRow]]:
    if not pitch:
        return list(enumerate(layout.rows))
    first = region(layout.rows[0].fields["skill"])
    anchor = first.top + origin
    start = -((anchor - viewport.top) // pitch)
    stop = (viewport.top + viewport.height - first.height - anchor) // pitch
    if stop - start + 1 > 24:
        raise FrameRefusal("invalid_skill_viewport")
    slots = []
    for index in range(start, stop + 1):
        top = anchor + index * pitch
        i = min(len(layout.rows) - 1, max(0, (top - first.top + pitch // 2) // pitch))
        spec = layout.rows[i]
        dy = top - region(spec.fields["skill"]).top

        def move(cell: Cell) -> Cell | None:
            rect = _translate(region(cell), dy, viewport)
            return cell.model_copy(update={"region": rect}) if rect and isinstance(cell, StateSamples) else rect

        fields = {key: shifted for key, cell in spec.fields.items() if (shifted := move(cell)) is not None}
        occupied = move(spec.occupancy) if spec.occupancy is not None else None
        hover = _translate(spec.hover, dy, viewport) if spec.hover is not None else None
        if hover and any(hover.overlaps(protected) for protected in no_hover):
            hover = None
        slots.append((index, spec.model_copy(update={"fields": fields, "occupancy": occupied, "hover": hover})))
    return slots


def _resampled_displacement(before: Any, after: Any, names: list[Rectangle], viewport: Rectangle) -> int | None:
    """Corroborate a one-pixel rasterization residual in multiple independent rows."""
    votes: Counter[int] = Counter()
    spans = []
    weak = []
    bottom = viewport.top + viewport.height
    for box in names:
        if min(box.width, box.height) < 8:
            continue
        template = box.crop(before).astype(np.int16)
        plane = template.max(axis=2)
        # Use a bright, locally distinct stroke to bound candidate offsets,
        # then check every channel of the complete crop against each candidate.
        gradient = np.abs(np.diff(plane, axis=1))
        y, x = np.unravel_index(int(gradient.argmax()), gradient.shape)
        if gradient[y, x] < 64:
            contrast = int(np.ptp(template, axis=(0, 1)).max())
            if contrast:
                weak.append((box, template, min(36, contrast // 2)))
            continue
        x += int(plane[y, x+1] > plane[y, x])
        low, high = viewport.top - box.top, bottom - box.top - box.height
        spans.append((low, high))
        column = after[viewport.top + y:bottom - box.height + y + 1, box.left + x]
        for offset in np.flatnonzero((np.abs(column - template[y, x]) <= 36).all(axis=1)):
            top = viewport.top + int(offset)
            sample = after[top:top+box.height, box.left:box.left+box.width]
            delta = np.subtract(template, sample)
            np.abs(delta, out=delta)
            # A changed shape is not scrolling. Retain all original
            # pixels; no masked glyphs, cropped disagreement or majority.
            if delta.max() <= 36 and delta.max(axis=2).mean() <= 4:
                votes[low + int(offset)] += 1
    matches = [dy for dy, count in votes.items()
               if count >= 2 and count == sum(low <= dy <= high for low, high in spans)]
    if len(matches) != 1:
        return None
    dy = matches[0]
    for box, template, tolerance in weak:
        # Faint neighboring strokes cannot anchor a shift, but a candidate
        # anchored by other rows must still explain them.
        if (shifted := _translate(box, dy, viewport)) is not None:
            delta = np.abs(template - shifted.crop(after))
            if delta.max() > tolerance or delta.max(axis=2).mean() > 4:
                return None
    return dy


def _displacement(before: Any, after: Any, names: list[Rectangle], viewport: Rectangle, direction: str) -> int | None:
    """Register the scrolling crops, not their OCR names or a presumed wheel distance."""
    bottom = viewport.top + viewport.height
    votes: Counter[int] = Counter()
    bounds = []
    for name in names:
        left, right = name.left, name.left + name.width
        start, end = name.top, name.top + name.height
        template = before[start:end, left:right]
        if np.all(template == template[0, 0]):
            # A flat cell can only prove motion if it has a visible edge that
            # moves with it. Never use an uninterrupted background as a match.
            start, end = max(viewport.top, start - 1), min(bottom, end + 1)
            template = before[start:end, left:right]
        contrast = np.abs(template.astype(np.int16) - template[0, 0]).sum(axis=2)
        y, x = np.unravel_index(int(contrast.argmax()), contrast.shape)
        if not contrast[y, x]:
            continue
        height = end - start
        low, high = viewport.top - start, bottom - end
        bounds.append((low, high))
        # Filter cheaply on the most distinctive pixel before testing crops.
        column = after[viewport.top + y:bottom - height + y + 1, left + x]
        for offset in np.flatnonzero((column == template[y, x]).all(axis=1)):
            top = viewport.top + int(offset)
            if same_pixels(template, after[top:top + height, left:right]):
                votes[low + int(offset)] += 1
    candidates = [dy for dy, count in votes.items()
                  if count >= 2 and count == sum(low <= dy <= high for low, high in bounds)]
    if len(candidates) > 1:
        return None
    dy = candidates[0] if candidates else _resampled_displacement(before, after, names, viewport)
    return dy if dy is not None and (dy < 0 if direction == "down" else dy > 0) else None


_Rows = dict[int, dict[str, Any] | None]


def _merge_field(row: dict[str, Any], ambiguous: set[str], key: str, value: Any) -> None:
    if value is None or key in ambiguous:
        return
    previous = row.get(key)
    if previous is None:
        row[key] = value
    elif previous != value and not (key == "skill" and clean(previous) == clean(value)):
        row[key] = None
        ambiguous.add(key)


def _page(run: Session, layout: SkillsLayout, slots: list[tuple[int, SkillRow]]) -> _Rows:
    run.require_title("skills", layout.title)
    pixels = run.pixels
    rows: _Rows = {}
    hovered = False
    for i, (index, spec) in enumerate(slots):
        if spec.occupancy is not None and run.state(spec.occupancy, pixels) == "empty":
            rows[index] = None
            continue
        values: dict[str, Any] = {key: run.read(key, cell, pixels) for key, cell in spec.fields.items()}
        skill = values["skill"]
        if skill is False:
            rows[index] = None
            continue
        if spec.hover is not None and spec.tooltip and isinstance(skill, str):
            run.require_title("skills", layout.title)
            hovered = True
            if evidence := run.tooltip(spec.hover, tuple(spec.tooltip.values())):
                baseline, card = evidence
                heading = spec.tooltip["skill"]
                if inside(heading, card) and (name := run.read("skill", heading)) and clean(name) == clean(skill):
                    ambiguous: set[str] = set()
                    for key, crop in spec.tooltip.items():
                        if key != "skill" and inside(crop, card) and not same_pixels(
                            crop.crop(baseline), crop.crop(run.pixels)
                        ):
                            _merge_field(values, ambiguous, key, run.read(key, crop))
                    if ambiguous:
                        values["ambiguous_fields"] = sorted(ambiguous)
        rows[index] = {**values, "visible_slot": i}
    if hovered:
        run.park()
        run.require_title("skills", layout.title)
        # A tooltip or a scroll while inspecting rows cannot silently replace
        # the page from which the skill identities were taken.
        if any(not same_pixels(region(row.fields["skill"]).crop(pixels),
                               region(row.fields["skill"]).crop(run.pixels)) for _, row in slots):
            raise FrameRefusal("skill_page_changed")
    return rows


def _stitch(rows: _Rows, page: _Rows) -> bool:
    shared = rows.keys() & page.keys()
    if not shared or len(rows.keys() | page.keys()) > 120:
        return False
    if any((rows[i] is None) != (page[i] is None) for i in shared):
        return False
    for i, observed in page.items():
        if i not in rows:
            rows[i] = observed
        elif (existing := rows[i]) is not None and observed is not None:
            ambiguous = set(existing.get("ambiguous_fields", ()))
            for key in observed.get("ambiguous_fields", ()):
                existing[key] = None
                ambiguous.add(key)
            for key in SKILL_FIELDS:
                _merge_field(existing, ambiguous, key, observed.get(key))
            if ambiguous:
                existing["ambiguous_fields"] = sorted(ambiguous)
    return True


def skills_values(run: Session, layout: SkillsLayout, *, reserve_ms: int = 0) -> dict[str, Any]:
    run.require_title("skills", layout.title)
    scrolling = layout.scroll_state
    track = scrolling.track if isinstance(scrolling, Scrollbar) else scrolling.region
    # An equipment trial opens the panel itself, so its first open frame is
    # the reference. Ordinary snapshots bind the thumb to the caller's frame.
    reference = run.baseline if same_pixels(layout.title.crop(run.baseline), layout.title.crop(run.pixels)) else run.pixels
    scrollbar = run.scrollbar(scrolling, reference=reference)
    if scrollbar is None:
        raise FrameRefusal("skills_scrollbar_unverified")
    status, thumb = scrollbar
    names = [region(row.fields["skill"]) for row in layout.rows]
    pitch = _slot_pitch(names)
    view = _viewport(run, layout, names, pitch)
    strip_left = min(name.left for name in names)
    strip = Rectangle(left=strip_left, top=view.top, height=view.height,
                      width=max(name.left + name.width for name in names) - strip_left)
    origin = 0
    protected = (run.guard, layout.title, track)
    slots = list(enumerate(layout.rows))
    displacements: list[int] = []

    def wheel(direction: str) -> str | None:
        nonlocal origin, slots, status, thumb
        if not pitch:
            return "skill_row_displacement_unverified"
        run.require_budget(reserve_ms + 1)
        run.require_title("skills", layout.title)
        before = run.pixels
        if not run.scroll(layout.scroll_target, direction, (track, strip), (layout.title, track)):
            status = "unknown"
            return "skills_scroll_unverified"
        run.require_title("skills", layout.title)
        current = run.scrollbar(scrolling)
        if current is None:
            status = "unknown"
            return "skills_scrollbar_unverified"
        status, offset = current
        endpoint = "top" if direction == "down" else "bottom"
        if status in {endpoint, "all"} or (thumb is not None and offset is not None and
                (offset <= thumb if direction == "down" else offset >= thumb)):
            status = "unknown"
            return "skills_scrollbar_unverified"
        thumb = offset
        anchors = [region(row.fields["skill"]) for _, row in slots]
        dy = _displacement(before, run.pixels, anchors, view, direction)
        if dy is None:
            return "skill_row_displacement_unverified"
        origin += dy
        aligned = _aligned_slots(layout, view, pitch, origin, protected)
        if not {index for index, _ in slots}.intersection(index for index, _ in aligned):
            return "skill_page_overlap_unverified"
        slots = aligned
        displacements.append(dy)
        return None

    for _ in range(layout.max_scrolls):
        if status in {"top", "all"}:
            break
        if stop := wheel("up"):
            raise FrameRefusal(stop)
    tracked = _page(run, layout, slots)
    top = status in {"top", "all"}
    skipped_pages: list[list[dict[str, Any]]] = []
    stop = None
    for _ in range(layout.max_scrolls):
        if status in {"bottom", "all"}:
            break
        if stop := wheel("down"):
            break
        page = _page(run, layout, slots)
        if not _stitch(tracked, page):
            skipped_pages.append([row for row in page.values() if row is not None])
            stop = "skill_page_overlap_unverified"
            break
    rows = [row for _, row in sorted(tracked.items()) if row is not None]
    bottom = status in {"bottom", "all"}
    if not stop:
        if not (top and bottom):
            stop = "skill_scroll_limit"
        elif any(row.get("skill") is None for row in rows):
            stop = "skill_row_unreadable"
        elif layout.expected_skills is not None and layout.expected_skills != len(rows):
            stop = "skill_count_mismatch"
        elif status == "all" and layout.expected_skills is None:
            # An all-visible scrollbar says nothing about the caller's row selection.
            stop = "skill_count_unverified"
        elif layout.viewport is None and layout.expected_skills is None:
            stop = "skill_viewport_unverified"
    for row in [*rows, *(r for page in skipped_pages for r in page)]:
        row["unconfirmed"] = [key for key in SKILL_FIELDS if row.get(key) is None]
        row["weapon_sets"] = [w for w in ("I", "II") if row.get(f"weapon_set_{w.lower()}") is True]
    confirmed_nonworking = [i for i, row in enumerate(rows) if row.get("enabled") is False]
    return {"skills": rows, "unmerged_pages": skipped_pages, "coverage_verified": stop is None,
            "scroll_displacements_px": displacements,
            "reached_top": top, "reached_bottom": bottom, "coverage_error": stop,
            "confirmed_nonworking": confirmed_nonworking,
            "nonworking": confirmed_nonworking if stop is None and all(r.get("enabled") is not None for r in rows)
            else None}


def _components(scope: str, nodes: list[dict[str, Any]], edges: list[dict[str, Any]]) -> list[list[str]]:
    neighbors: dict[str, set[str]] = {n["id"]: set() for n in nodes if n["tree"] == scope and n["allocated"] is True}
    for edge in edges:
        a, b = edge["first"], edge["second"]
        if edge["connected"] is True and a in neighbors and b in neighbors:
            neighbors[a].add(b)
            neighbors[b].add(a)
    components: list[list[str]] = []
    while neighbors:
        pending = [next(iter(neighbors))]
        group: list[str] = []
        while pending:
            node = pending.pop()
            if node in neighbors:
                pending.extend(neighbors.pop(node))
                group.append(node)
        components.append(sorted(group))
    return components


def passive_diff(nodes: list[dict[str, Any]], confirmed: dict[str, dict[str, Any]],
                 plan: Sequence[PlanNode]) -> dict[str, Any]:
    expected = {node.id: node.tree for node in plan}
    current = {key: node for key, node in confirmed.items() if node["allocated"]}
    add = [key for key in expected if key in confirmed and (key not in current or current[key]["tree"] != expected[key])]
    remove = [key for key in current if current[key]["tree"] != expected.get(key)]
    unknown = sorted((expected.keys() | {node["id"] for node in nodes}) - confirmed.keys())
    quotes = [current[key].get("refund_cost") for key in remove]
    return {"add": add, "remove": remove, "unknown": unknown,
            "refund_cost": sum(quotes) if not unknown and None not in quotes else None}


def passive_snapshot(run: Session, layout: PassiveLayout, plan: Sequence[PlanNode] | None, query: str | None) -> None:
    ids = {node.id for node in layout.nodes}
    pairs = {frozenset((edge.first, edge.second)) for edge in layout.edges}
    if (len(ids) != len(layout.nodes) or len(pairs) != len(layout.edges)
            or any(len(pair) != 2 or not pair <= ids for pair in pairs)
            or plan is not None and len({p.id for p in plan}) != len(plan)):
        raise FrameRefusal("invalid_passive_graph")
    run.validate_cells((layout.title, *(edge.connection for edge in layout.edges)))
    for spec in layout.nodes:
        run.validate_cells((spec.hit, spec.allocation, spec.tree, spec.name, spec.effects))
        if spec.refund is not None:
            run.bound(spec.refund)
    run.require_title("passives", layout.title)
    pixels = run.pixels
    rows: list[dict[str, Any]] = []
    edges: list[dict[str, Any]] = [{"first": edge.first, "second": edge.second, "connected": None}
                                   for edge in layout.edges]
    run.data.update(nodes=rows, edges=edges, scope="visible_nodes_only")
    for spec in layout.nodes:
        allocated = run.read("allocation", spec.allocation, pixels)
        tree = run.read("tree", spec.tree, pixels)
        row = {"id": spec.id, "allocated": allocated, "tree": tree, "name": None, "effects": None, "refund_cost": None}
        rows.append(row)
        regions = (spec.name, spec.effects) if spec.refund is None else (spec.name, spec.effects, spec.refund)
        if evidence := run.tooltip(spec.hit, regions):
            baseline, card = evidence
            for key, crop in zip(("name", "effects", "refund"), regions, strict=False):
                if inside(crop, card) and not same_pixels(crop.crop(baseline), crop.crop(run.pixels)):
                    row["refund_cost" if key == "refund" else key] = run.read(key, crop)
        run.park()
        if not same_pixels(spec.hit.crop(pixels), spec.hit.crop(run.pixels)):
            raise FrameRefusal("passive_view_changed")
        run.data["last_confirmed_step"] = "node_observed"
    final = run.capture()
    evidence_boxes = (layout.title, *(n.hit for n in layout.nodes),
                      *(region(n.allocation) for n in layout.nodes), *(region(n.tree) for n in layout.nodes),
                      *(region(e.connection) for e in layout.edges))
    if any(not same_pixels(box.crop(final), box.crop(pixels)) for box in evidence_boxes):
        raise FrameRefusal("passive_view_changed")
    export = [row for row in rows if None not in (row["name"], row["effects"], row["allocated"], row["tree"])]
    confirmed = {row["id"]: row for row in export}
    for edge, edge_spec in zip(edges, layout.edges, strict=True):
        if edge["first"] in confirmed and edge["second"] in confirmed:
            edge["connected"] = run.read("connection", edge_spec.connection, final)
    components = {scope: _components(scope, export, edges) for scope in ("general", "ascendancy", "I", "II")}
    run.data.update(connected_components=components, confirmed_nodes=export,
                    unconfirmed=[row["id"] for row in rows if row["id"] not in confirmed])
    if query is not None:
        term = clean(query)
        run.data["matches"] = [row["id"] for row in rows
                               if term and (term in clean(row["name"] or "") or term in clean(row["effects"] or ""))]
    if plan is not None:
        run.data["difference"] = passive_diff(rows, confirmed, plan)
