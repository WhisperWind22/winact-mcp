"""Live character, skill and passive-tree observations for the PoE 2 profile."""

from collections.abc import Mapping, Sequence
from typing import Any, cast

from winact_mcp.core.frame_target import same_pixels
from winact_mcp.extensions.poe2_readings import CHARACTER_FIELDS, SKILL_FIELDS, clean, constraint_outcomes
from winact_mcp.extensions.poe2_snapshot_models import (
    CharacterField, CharacterLayout, Constraints, PassiveLayout, PlanNode, Scrollbar, SkillsLayout, WeaponSet,
)
from winact_mcp.extensions.poe2_snapshot_session import Session, inside, region
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FrameRefusal, Rectangle


def validate_character(run: Session, layout: CharacterLayout) -> None:
    run.validate_cells((layout.title, *layout.fields.values()))


def active_set(run: Session, layout: CharacterLayout) -> WeaponSet:
    run.require_title("character", layout.title)
    cell = layout.fields.get("active_weapon_set")
    value = run.read("active_weapon_set", cell) if cell is not None else None
    if value not in {"I", "II"}:
        raise FrameRefusal("weapon_set_unverified")
    return cast(WeaponSet, value)


def select_set(run: Session, layout: CharacterLayout, wanted: WeaponSet) -> None:
    run.capture()
    if active_set(run, layout) != wanted:
        indicator = region(layout.fields["active_weapon_set"])
        run.key("x", (indicator,), proof=(layout.title, indicator))
        if active_set(run, layout) != wanted:
            raise FrameRefusal("weapon_swap_unverified")


def character_values(run: Session, layout: CharacterLayout) -> dict[str, Any]:
    run.require_title("character", layout.title)
    return {name: run.read(name, cell) if (cell := layout.fields.get(cast(CharacterField, name))) is not None else None
            for name in CHARACTER_FIELDS}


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
        missing = [name for name, value in values.items() if value is None]
        run.data.update(original_weapon_set=active, weapon_sets=sets, original_set_restored=None,
                        violations=violations, unknown_constraints=unknown_constraints, unconfirmed={key: missing},
                        constraints_passed=False if violations else None if unknown_constraints or not active else True,
                        complete=not missing, last_confirmed_step="character_observed")
        return
    original = active_set(run, layout)
    run.data.update(original_weapon_set=original, weapon_sets=sets, original_set_restored=None)
    if len(set(check_weapon_sets)) != len(check_weapon_sets):
        raise FrameRefusal("duplicate_weapon_set")
    swapped = False
    try:
        for wanted in check_weapon_sets:
            if active_set(run, layout) != wanted:
                swapped = True
                select_set(run, layout, wanted)
            sets[wanted] = character_values(run, layout)
            run.data["last_confirmed_step"] = f"read_set_{wanted}"
    finally:
        if swapped and restore_original_set:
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
    unconfirmed = {w: [key for key, value in row.items() if value is None] for w, row in sets.items()}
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


def _page(run: Session, layout: SkillsLayout) -> tuple[list[dict[str, Any]], bool]:
    run.require_title("skills", layout.title)
    pixels = run.pixels
    rows: list[dict[str, Any]] = []
    unresolved = False
    for i, spec in enumerate(layout.rows):
        if spec.occupancy is not None and run.state(spec.occupancy, pixels) == "empty":
            continue
        values: dict[str, Any] = {key: run.read(key, cell, pixels) for key, cell in spec.fields.items()}
        skill = values["skill"]
        if skill is False:
            continue
        if skill is None:
            unresolved = True
        if spec.hover is not None and spec.tooltip and isinstance(skill, str):
            if evidence := run.tooltip(spec.hover, tuple(spec.tooltip.values())):
                baseline, card = evidence
                heading = spec.tooltip["skill"]
                if inside(heading, card) and (name := run.read("skill", heading)) and clean(name) == clean(skill):
                    for key, crop in spec.tooltip.items():
                        if key != "skill" and inside(crop, card) and not same_pixels(
                            crop.crop(baseline), crop.crop(run.pixels)
                        ):
                            value = run.read(key, crop)
                            observed = values.get(key)
                            values[key] = value if observed is None or observed == value else None
        rows.append({**values, "visible_slot": i})
    if any(row.tooltip for row in layout.rows):
        run.park()
        # A tooltip or a scroll while inspecting rows cannot silently replace
        # the page from which the skill identities were taken.
        if any(not same_pixels(region(row.fields["skill"]).crop(pixels),
                               region(row.fields["skill"]).crop(run.pixels)) for row in layout.rows):
            raise FrameRefusal("skill_page_changed")
    return rows, unresolved


def _identity(row: Mapping[str, Any]) -> tuple[str, Any] | None:
    name = row.get("skill")
    return (clean(name), row.get("level")) if isinstance(name, str) else None


def stitch(rows: list[dict[str, Any]], page: list[dict[str, Any]]) -> bool:
    """Only a uniquely matched suffix/prefix can prove coverage across a scroll."""
    left, right = tuple(map(_identity, rows)), tuple(map(_identity, page))
    candidates = [n for n in range(1, min(len(left), len(right)) + 1)
                  if None not in right[:n] and left[-n:] == right[:n]]
    if len(candidates) != 1 or candidates[0] == len(right):
        return False
    shared = candidates[0]
    for existing, observed in zip(rows[-shared:], page[:shared], strict=True):
        ambiguous = set(existing.get("ambiguous_fields", []))
        for key in SKILL_FIELDS:
            value = observed.get(key)
            if value is not None and key not in ambiguous:
                if existing.get(key) is None:
                    existing[key] = value
                elif existing[key] != value:
                    existing[key] = None
                    ambiguous.add(key)
        if ambiguous:
            existing["ambiguous_fields"] = sorted(ambiguous)
    rows.extend(page[shared:])
    return True


def skills_values(run: Session, layout: SkillsLayout, *, reserve_ms: int = 0) -> dict[str, Any]:
    run.require_title("skills", layout.title)
    scrolling = layout.scroll_state
    track = scrolling.track if isinstance(scrolling, Scrollbar) else scrolling.region
    changes = (track, *(region(r.fields["skill"]) for r in layout.rows))
    status = run.scrollbar(scrolling)
    if status is None:
        raise FrameRefusal("skills_scrollbar_unverified")
    for _ in range(layout.max_scrolls):
        if status in {"top", "all"}:
            break
        run.require_budget(reserve_ms + 1)
        run.require_title("skills", layout.title)
        if not run.scroll(layout.scroll_target, "up", changes, (layout.title, track)):
            raise FrameRefusal("skills_scroll_unverified")
        status = run.scrollbar(scrolling)
        if status is None:
            raise FrameRefusal("skills_scrollbar_unverified")
    rows, unresolved = _page(run, layout)
    top = status in {"top", "all"}
    skipped_pages: list[list[dict[str, Any]]] = []
    stop = None
    for _ in range(layout.max_scrolls):
        if status in {"bottom", "all"}:
            break
        run.require_budget(reserve_ms + 1)
        run.require_title("skills", layout.title)
        if not run.scroll(layout.scroll_target, "down", changes, (layout.title, track)):
            stop = "skills_scroll_unverified"
            break
        status = run.scrollbar(scrolling)
        if status is None:
            stop = "skills_scrollbar_unverified"
            break
        page, gap = _page(run, layout)
        unresolved |= gap
        if len(rows) + len(page) > 120 or not stitch(rows, page):
            skipped_pages.append(page)
            stop = "skill_page_overlap_unverified"
            break
    complete = top and status in {"bottom", "all"} and not (stop or unresolved)
    if layout.expected_skills is not None and layout.expected_skills != len(rows):
        complete = False
        stop = stop or "skill_count_mismatch"
    for row in [*rows, *(r for page in skipped_pages for r in page)]:
        row["unconfirmed"] = [key for key in SKILL_FIELDS if row.get(key) is None]
        row["weapon_sets"] = [w for w in ("I", "II") if row.get(f"weapon_set_{w.lower()}") is True]
    return {"skills": rows, "unmerged_pages": skipped_pages, "coverage_verified": complete,
            "reached_top": top, "reached_bottom": status in {"bottom", "all"}, "coverage_error": stop,
            "nonworking": [i for i, row in enumerate(rows) if row.get("enabled") is False]}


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


def passive_diff(nodes: list[dict[str, Any]], plan: Sequence[PlanNode]) -> dict[str, Any]:
    confirmed = {node["id"]: node for node in nodes if node["allocated"] is not None and node["tree"] is not None}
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
    edges = [{"first": edge.first, "second": edge.second, "connected": run.read("connection", edge.connection, pixels)}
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
    components = {scope: _components(scope, rows, edges) for scope in ("general", "ascendancy", "I", "II")}
    export = [row for row in rows if None not in (row["name"], row["effects"], row["allocated"], row["tree"])]
    run.data.update(connected_components=components, confirmed_nodes=export,
                    unconfirmed=[row["id"] for row in rows if row not in export])
    if query is not None:
        term = clean(query)
        run.data["matches"] = [row["id"] for row in rows
                               if term and (term in clean(row["name"] or "") or term in clean(row["effects"] or ""))]
    if plan is not None:
        run.data["difference"] = passive_diff(rows, plan)
