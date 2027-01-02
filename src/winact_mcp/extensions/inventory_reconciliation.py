"""Explain a transfer from independently verified inventory and cursor evidence; never deliver input."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from winact_mcp.extensions.slot_vision import held_evidence, tiled_slot_match
from winact_mcp.state.frames import Point, Rectangle

if TYPE_CHECKING:
    from winact_mcp.tools.inventory_diff import CopyEvidence, Entry, Snapshot


_CURRENCY = {
    "transmutation shard": "transmutation_shard", "осколок превращения": "transmutation_shard",
    "orb of transmutation": "transmutation_orb", "сфера превращения": "transmutation_orb",
}
TRANSMUTATION_VALUES = {"transmutation_shard": 1, "transmutation_orb": 10}


def currency_type(item: dict[str, Any]) -> str | None:
    if ((item.get("item_class") or "").casefold() in {"currency", "валюта"}
            and (item.get("rarity") or "").casefold() in {"currency", "валюта"} and not item.get("base_type")):
        return _CURRENCY.get(item["name"].casefold())
    return None


def observe_cursor(pixels: Any, cursor: Point, sprite: Any, empty: Any,
                   controls: tuple[Rectangle, ...]) -> bool | None:
    """Check a cursor in the same already-validated capture as both panels."""
    x, y = cursor
    h, w = sprite.shape[:2]
    height, width = pixels.shape[:2]
    # Do not evaluate a sprite on top of another item, next to a clipped
    # edge, or against a tab or grid that it may partly occlude.
    if x < w or y < h or x + w > width or y + h > height:
        return None
    vicinity = Rectangle(left=x - w, top=y - h, width=2 * w, height=2 * h)
    if any(vicinity.overlaps(r) for r in controls):
        return None
    slot = Rectangle(left=x - w // 2, top=y - h // 2, width=w, height=h)
    scale, _, _ = held_evidence(pixels, slot, sprite)
    if scale:
        return True
    return False if tiled_slot_match(vicinity.crop(pixels), empty) else None


def _changes(before: Snapshot, after: Snapshot) -> tuple[set[str], set[str]]:
    entries = set(before.entries) ^ set(after.entries)
    for key in before.entries.keys() & after.entries.keys():
        old, new = before.entries[key], after.entries[key]
        a, b = before.copies.get(key), after.copies.get(key)
        if (old.footprint != new.footprint or old.visual != new.visual
                or (a is not None and b is not None and (a.identity, a.count) != (b.identity, b.count))):
            entries.add(key)
    unknown = set(before.probes) ^ set(after.probes)
    unknown.update(key for key in before.probes.keys() & after.probes.keys()
                   if before.probes[key].visual != after.probes[key].visual)
    return entries, unknown


def _coverage(snapshot: Snapshot, entry: Entry) -> str:
    cells = entry.cells()
    if cells <= snapshot.empty:
        return "empty"
    if any(f"c{x+1}r{y+1}" in snapshot.probes for x, y in cells):
        return "unresolved"
    return "occupied"


def _other_matches(source: Entry, copied: CopyEvidence, snapshot: Snapshot,
                   excluded: set[str] | None) -> dict[str, str]:
    matches = {}
    for key, entry in snapshot.entries.items():
        if excluded is not None and key in excluded:
            continue
        other = snapshot.copies.get(key)
        if other is not None:
            if (other.identity, other.count) == (copied.identity, copied.count):
                matches[key] = "matching_copy"
        elif entry.visual == source.visual:
            matches[key] = "matching_visual_only"
    return matches


def _space(panel: Snapshot, source: Entry, destination_id: str | None) -> str:
    box = source.footprint
    if destination_id is not None:
        column, row = destination_id[1:].split("r")
        origins = [(int(column) - 1, int(row) - 1)]
    else:
        origins = [(x, y) for x, y in panel.empty]
    if any(all((x + dx, y + dy) in panel.empty for dx in range(box.width) for dy in range(box.height))
           for x, y in origins):
        return "fits"
    if panel.unknown:
        return "unknown"
    if destination_id is not None:
        return "destination_not_empty"
    return "fragmented" if len(panel.empty) >= box.width * box.height else "insufficient_space"


def _conversion(before: Snapshot, after: Snapshot, changes: set[str], source_count: int) -> dict[str, int] | None:
    previous = {kind: 0 for kind in TRANSMUTATION_VALUES}
    current = previous.copy()
    for key in changes:
        for snapshot, counts in ((before, previous), (after, current)):
            entry = snapshot.entries.get(key)
            if entry is None:
                continue
            copy = snapshot.copies.get(key)
            if copy is None or copy.count is None or copy.currency not in TRANSMUTATION_VALUES:
                return None
            if entry.footprint.width != 1 or entry.footprint.height != 1:
                return None
            counts[copy.currency] += copy.count
    before_units = sum(previous[kind] * value for kind, value in TRANSMUTATION_VALUES.items())
    after_units = sum(current[kind] * value for kind, value in TRANSMUTATION_VALUES.items())
    orb_delta = current["transmutation_orb"] - previous["transmutation_orb"]
    if orb_delta <= 0 or before_units + source_count != after_units:
        return None
    return {"shard_delta": current["transmutation_shard"] - previous["transmutation_shard"], "orb_delta": orb_delta,
            "source_shards": source_count, "before_shard_equivalents": before_units, "after_shard_equivalents": after_units}


def reconcile_panels(source_before: Snapshot, source_after: Snapshot, dest_before: Snapshot, dest_after: Snapshot,
                     source_id: str, destination_id: str | None, holding: bool | None) -> dict[str, Any]:
    result: dict[str, Any] = {"task_result": "unknown", "kind": "unknown", "input_sent": False,
                              "replay_authorized": False, "holding_item": holding,
                              "visual_equality_verifies_properties": False, "instance_identity_verified": False}

    def finish(reason: str, status: str = "unknown", kind: str = "unknown", **details: Any) -> dict[str, Any]:
        return {**result, "task_result": status, "kind": kind, "reason": reason, **details}

    source = source_before.entries.get(source_id)
    copied = source_before.copies.get(source_id)
    if source is None or copied is None:
        return finish("source_footprint_or_copy_missing")
    result["source"] = source.detail()
    result["destination_space_before"] = _space(dest_before, source, destination_id)
    old, old_unknown = _changes(source_before, source_after)
    new, new_unknown = _changes(dest_before, dest_after)
    result.update(source_changed_ids=sorted(old | old_unknown), destination_changed_ids=sorted(new | new_unknown))
    source_coverage = _coverage(source_after, source)
    source_size = source.footprint.width, source.footprint.height
    destination_observations = {}
    for key in sorted(new & dest_after.entries.keys()):
        entry = dest_after.entries[key]
        prior_copy = dest_before.copies.get(key) if key in dest_before.entries else None
        later = dest_after.copies.get(key)
        destination_observations[key] = {
            "before_coverage": _coverage(dest_before, entry),
            "same_size_as_source": (entry.footprint.width, entry.footprint.height) == source_size,
            "same_visual_as_source": entry.visual == source.visual,
            "fresh_description_matches_source": None if later is None else later.identity == copied.identity,
            "stack_size_before": prior_copy.count if prior_copy is not None else None,
            "stack_size_after": later.count if later is not None else None,
            "fresh_copy_before": prior_copy is not None,
        }
    snapshots = {
        "source_before": source_before, "source_after": source_after,
        "destination_before": dest_before, "destination_after": dest_after,
    }
    # Changed destination footprints are reported separately, never assumed to
    # be the arrival just because they match the selected source.
    exclusions = {"source_before": {source_id}, "source_after": {source_id}, "destination_after": new}
    other_matches = {role: matches for role, snapshot in snapshots.items()
                     if (matches := _other_matches(source, copied, snapshot, exclusions.get(role)))}
    result["panel_evidence"] = {
        "source_after_coverage": source_coverage,
        "source_after_fresh_copy": source_id in source_after.entries and source_id in source_after.copies,
        "source_stack_size_before": copied.count,
        "destination_observations": destination_observations,
        "other_matching_footprints": other_matches,
        "unresolved_cell_counts": {role: len(snapshot.probes) for role, snapshot in snapshots.items() if snapshot.probes},
        "changed_unresolved_cell_ids": {"source": sorted(old_unknown), "destination": sorted(new_unknown)},
    }
    if old_unknown or new_unknown:
        return finish("changed_unresolved_cells")
    if old - {source_id}:
        return finish("unrelated_source_change")
    if holding is None:
        return finish("cursor_unverified")
    cleared = source_coverage == "empty"
    if holding:
        if cleared and not new:
            return finish("source_on_cursor", kind="pickup_only")
        return finish("cursor_and_panels_disagree")
    if not cleared:
        current = source_after.copies.get(source_id)
        if not old and not new and current and (current.identity, current.count) == (copied.identity, copied.count):
            space = result["destination_space_before"]
            reason = space if copied.count is None and space not in {"fits", "unknown"} else "source_still_present"
            return finish(reason, "mismatch", "not_moved")
        return finish("source_not_proved_empty")
    # Without observed continuity, duplicate copies cannot name an instance.
    if copied.count is None and other_matches:
        return finish("duplicate_item")
    if not new:
        return finish("destination_change_missing")
    if copied.currency == "transmutation_shard" and copied.count is not None and destination_id is None:
        conversion = _conversion(dest_before, dest_after, new, copied.count)
        if conversion is not None:
            return finish("stack_balance_verified", "verified", "conversion", balance=conversion,
                          destinations=[dest_after.entries[key].detail() for key in sorted(new & dest_after.entries.keys())])
    if len(new) != 1:
        return finish("unrelated_destination_change")
    key, = new
    if destination_id is not None and key != destination_id:
        return finish("different_destination")
    destination = dest_after.entries.get(key)
    later = dest_after.copies.get(key)
    if destination is None or later is None:
        return finish("destination_footprint_or_copy_missing")
    result["destination"] = destination.detail()
    if (destination.footprint.width, destination.footprint.height) != source_size:
        return finish("destination_footprint_mismatch")
    if copied.identity != later.identity:
        return finish("destination_identity_mismatch")
    prior = dest_before.entries.get(key)
    if prior is None and destination_observations[key]["before_coverage"] == "empty" and later.count == copied.count:
        if other_matches:
            return finish("duplicate_item")
        return finish("both_panels_and_cursor_verified", "verified", "move")
    if prior is not None and prior.footprint == destination.footprint and copied.count is not None:
        earlier = dest_before.copies.get(key)
        if (earlier is not None and earlier.identity == copied.identity and earlier.count is not None
                and later.count == earlier.count + copied.count):
            return finish("stack_balance_verified", "verified", "merge",
                          balance={"before": earlier.count, "source": copied.count, "after": later.count})
    return finish("destination_balance_unverified")
