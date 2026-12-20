"""Read-only inventory reconciliation of grid evidence and verified copies."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
import re
import secrets
import time
from typing import Any

from winact_mcp.extensions.grid_vision import geometry, scan_grid
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.state.scan_results import Scan

_MAX_SNAPSHOTS = 24
_TTL = 24 * 60 * 60
_STACK = re.compile(r"(?:stack size|размер стопки|размер пачки):\s*([0-9]{1,9})\s*/\s*([0-9]{1,9})", re.I)


@dataclass(frozen=True, slots=True)
class CopyEvidence:
    fingerprint: str
    identity: str
    count: int | None
    stable_sha256: str | None


def _copy(row: dict[str, Any]) -> CopyEvidence:
    from winact_mcp.extensions.poe2 import _validated_copy

    text = row["text"]
    lines = text.splitlines()
    matches = [(i, match) for i, line in enumerate(lines) if (match := _STACK.fullmatch(line.strip()))]
    count = None
    if len(matches) == 1:
        index, match = matches[0]
        value, capacity = map(int, match.groups())
        if 0 < value <= capacity:
            count = value
            lines[index] = f"stack capacity: {capacity}"
    try:
        stable_sha256 = sha256("\n".join(_validated_copy(text).stable).encode()).hexdigest()
    except ValueError:
        stable_sha256 = None
    return CopyEvidence(row["fingerprint"], sha256("\n".join(lines).encode()).hexdigest(), count, stable_sha256)


@dataclass(frozen=True, slots=True)
class Entry:
    id: str
    point: tuple[int, int]
    footprint: Rectangle
    bounds: Rectangle
    visual: str

    def cells(self) -> set[tuple[int, int]]:
        box = self.footprint
        return {(x, y) for y in range(box.top, box.top + box.height) for x in range(box.left, box.left + box.width)}

    def target(self) -> dict[str, Any]:
        return {"id": self.id, "x": self.point[0], "y": self.point[1]}


@dataclass(frozen=True, slots=True)
class CellProbe:
    id: str
    point: tuple[int, int]
    bounds: Rectangle
    visual: str

    def target(self) -> dict[str, Any]:
        return {"id": self.id, "x": self.point[0], "y": self.point[1]}


@dataclass(slots=True)
class Snapshot:
    id: str
    frame_id: str
    binding: tuple[Any, ...]
    tab_guard: Rectangle
    entries: dict[str, Entry]
    empty: set[tuple[int, int]]
    unknown: list[dict[str, int]]
    probes: dict[str, CellProbe]
    previous_id: str | None
    expires: float
    copies: dict[str, CopyEvidence] = field(default_factory=dict)
    carried: dict[str, CopyEvidence] = field(default_factory=dict)


def _digest(pixels: Any) -> str:
    import numpy as np

    return sha256(np.ascontiguousarray(pixels).data).hexdigest()


def _snapshot(frame_id: str, frame: Frame, grid: Rectangle, size: int, rows: int | None,
              empty: Rectangle, outline_rgb: tuple[int, int, int] | None,
              tab_guard: Rectangle, previous_id: str | None) -> Snapshot:
    if tab_guard.overlaps(grid):
        raise FrameRefusal("tab_guard_overlaps_grid")
    tab = tab_guard.crop(frame.pixels)
    if min(tab.shape[:2]) < 5 or not bool((tab != tab[0, 0]).any()):
        raise FrameRefusal("invalid_tab_guard")
    frame.check_age()
    data = scan_grid(frame.pixels, grid, size, empty, outline_rgb, rows)
    layout = geometry(grid, size, rows)
    xs, ys = layout["x_edges"], layout["y_edges"]
    entries = {}
    for box, point in zip(data["footprints"], data["points"], strict=True):
        x, y, w, h = box["column"] - 1, box["row"] - 1, box["width"], box["height"]
        # Exclude the cell outline, but keep quantity overlays and the full item footprint.
        pixels = frame.pixels[ys[y]+1:ys[y+h]-1, xs[x]+1:xs[x+w]-1]
        bounds = Rectangle(left=xs[x], top=ys[y], width=xs[x+w]-xs[x], height=ys[y+h]-ys[y])
        entry = Entry(box["id"], (point["x"], point["y"]), Rectangle(left=x, top=y, width=w, height=h),
                      bounds, _digest(pixels))
        entries[entry.id] = entry
    # Unknown cells are independent read targets, not item footprints. Even
    # matching clipboard copies cannot establish their size or unique identity.
    occupied = {cell for entry in entries.values() for cell in entry.cells()}
    free = {(cell["column"]-1, cell["row"]-1) for cell in data["empty_cells"]}
    unknown = []
    probes = {}
    for index, target in enumerate(layout["cell_centers"]):
        y, x = divmod(index, size)
        if (x, y) in free or (x, y) in occupied:
            continue
        unknown.append({"column": x+1, "row": y+1})
        bounds = Rectangle(left=xs[x], top=ys[y], width=xs[x+1]-xs[x], height=ys[y+1]-ys[y])
        key = target["id"]
        probes[key] = CellProbe(key, (target["x"], target["y"]), bounds, _digest(bounds.crop(frame.pixels)))
    binding = (frame.window, frame.region, grid, size, len(ys) - 1, tab_guard, _digest(tab), empty, outline_rgb)
    return Snapshot(secrets.token_hex(16), frame_id, binding, tab_guard, entries,
                    free, unknown, probes, previous_id, time.monotonic() + _TTL)


def compare_snapshots(before: Snapshot | None, after: Snapshot) -> dict[str, Any]:
    """Match locations first; ambiguous equal sprites are never guessed as moves."""
    old = before.entries if before else {}
    new = after.entries
    removed, added, moved, replaced, stacks, unchanged = [], [], [], [], [], []
    # Copy only changed or previously unread footprints. Visual equality can
    # reuse historical data but never establishes that hidden properties match.
    inspection: dict[str, Entry | CellProbe] = {}
    old_pending = dict(old)
    new_pending = dict(new)
    previous_copies = {**before.carried, **before.copies} if before else {}
    after.carried.clear()

    def stack_change(key: str, prior: str, earlier: CopyEvidence, later: CopyEvidence) -> None:
        if earlier.count is not None and later.count is not None and earlier.count != later.count:
            stacks.append({"id": key, "before": earlier.count, "after": later.count,
                           "before_fresh": before is not None and prior in before.copies})

    for key, current in new.items():
        previous = old.get(key)
        if previous is None or previous.footprint != current.footprint:
            continue
        prior, copied = previous_copies.get(key), after.copies.get(key)
        if prior is not None and copied is not None:
            if prior.identity != copied.identity:
                continue
            stack_change(key, key, prior, copied)
            if prior.count == copied.count:
                unchanged.append(key)
        elif previous.visual == current.visual:
            unchanged.append(key)
            if copied is None:
                if prior is not None:
                    after.carried[key] = prior
                else:
                    inspection[key] = current
        else:
            continue
        del old_pending[key], new_pending[key]

    def signatures(entry: Entry, copies: dict[str, CopyEvidence]) -> tuple[tuple[Any, ...], ...]:
        shape = entry.footprint.width, entry.footprint.height
        copy = copies.get(entry.id)
        visual = ("visual_candidate", *shape, entry.visual)
        return (("copy", *shape, copy.identity), visual) if copy else (visual,)

    old_counts = Counter(sig for entry in old.values() for sig in signatures(entry, previous_copies))
    new_counts = Counter(sig for entry in new.values() for sig in signatures(entry, after.copies))
    old_unique = {sig: entry for entry in old_pending.values() for sig in signatures(entry, previous_copies)
                  if old_counts[sig] == 1}
    old_known = {cell for entry in old.values() for cell in entry.cells()} | (before.empty if before else set())
    new_known = {cell for entry in new.values() for cell in entry.cells()} | after.empty
    for key, current in list(new_pending.items()):
        for signature in signatures(current, after.copies):
            prior_entry = old_unique.get(signature)
            if (prior_entry is None or prior_entry.id not in old_pending or prior_entry.id == key
                    or new_counts[signature] != 1 or not prior_entry.cells() <= new_known
                    or not current.cells() <= old_known):
                continue
            earlier, later = previous_copies.get(prior_entry.id), after.copies.get(key)
            if earlier is not None and later is not None and earlier.identity != later.identity:
                continue
            moved.append({"from": prior_entry.id, "to": key, "evidence": signature[0]})
            if earlier is not None and later is not None:
                stack_change(key, prior_entry.id, earlier, later)
            if later is None:
                inspection[key] = current
            del old_pending[prior_entry.id], new_pending[key]
            break

    old_by_signature: dict[tuple[Any, ...], list[str]] = {}
    for entry in old_pending.values():
        for signature in signatures(entry, previous_copies):
            old_by_signature.setdefault(signature, []).append(entry.id)
    ambiguous: dict[str, list[str]] = {}
    for key, entry in new_pending.items():
        candidates = {prior for signature in signatures(entry, after.copies)
                      for prior in old_by_signature.get(signature, ()) if prior != key}
        if candidates:
            ambiguous[key] = sorted(candidates)
    ambiguous_old = {prior for ids in ambiguous.values() for prior in ids}
    if before:
        for entry in old_pending.values():
            if entry.id not in ambiguous_old and entry.cells() <= after.empty:
                removed.append(entry.id)
    for key, entry in new_pending.items():
        if key not in ambiguous:
            if before is None or entry.cells() <= before.empty:
                added.append(key)
            else:
                replaced.append(key)
        if key not in after.copies:
            inspection[key] = entry
    for key, probe in after.probes.items():
        if key in after.copies:
            continue
        prior_probe = before.probes.get(key) if before else None
        if prior_probe is None or prior_probe.visual != probe.visual:
            inspection[key] = probe
        elif (prior := previous_copies.get(key)) is not None:
            after.carried[key] = prior

    evidence: dict[str, dict[str, Any]] = {}
    cell_evidence: dict[str, dict[str, Any]] = {}
    for key in (*after.carried, *after.copies):
        fresh = key in after.copies
        copied = after.copies[key] if fresh else after.carried[key]
        destination = evidence if key in new else cell_evidence
        destination[key] = {"fresh": fresh, "fingerprint": copied.fingerprint,
                            "stack_size": copied.count, "stable_sha256": copied.stable_sha256}
    return {"snapshot_id": after.id, "previous_id": after.previous_id,
            "added": len(added), "removed": len(removed), "moved": len(moved), "unchanged": len(unchanged),
            "unknown": len(after.unknown), "inspect_required": len(inspection), "changed_stacks": len(stacks),
            "added_ids": added, "removed_ids": removed, "moves": moved, "stack_changes": stacks,
            "changed_ids": replaced, "ambiguous_moves": ambiguous, "unknown_cells": after.unknown,
            "inspect_points": [entry.target() for entry in inspection.values()], "item_evidence": evidence,
            **({"cell_evidence": cell_evidence} if cell_evidence else {}),
            "visual_equality_verifies_properties": False}


class InventoryDiff:
    """Bounded application-local snapshots. No snapshot is an input capability."""

    def __init__(self) -> None:
        self._snapshots: dict[str, Snapshot] = {}

    def _get(self, key: str) -> Snapshot:
        snapshot = self._snapshots.get(key)
        if snapshot is None or snapshot.expires <= time.monotonic():
            raise FrameRefusal("inventory_snapshot_not_available")
        return snapshot

    def capture(self, frame_id: str, frame: Frame, region: Rectangle, size: int, rows: int | None,
                empty_reference: Rectangle, outline_rgb: tuple[int, int, int] | None,
                tab_guard: Rectangle, previous_id: str | None) -> dict[str, Any]:
        before = self._get(previous_id) if previous_id is not None else None
        current = _snapshot(frame_id, frame, region, size, rows, empty_reference, outline_rgb, tab_guard, previous_id)
        if before is not None and before.binding != current.binding:
            raise FrameRefusal("inventory_context_changed")
        frame.check_age()
        if len(self._snapshots) >= _MAX_SNAPSHOTS:
            self._snapshots.pop(next(iter(self._snapshots)))
        self._snapshots[current.id] = current
        return compare_snapshots(before, current)

    def attach(self, snapshot_id: str, scan: Scan) -> dict[str, Any]:
        snapshot = self._get(snapshot_id)
        if (scan.running or not scan.strict or scan.tool != "inspect_many" or scan.frame_id != snapshot.frame_id
                or snapshot.tab_guard not in scan.controls):
            raise FrameRefusal("inventory_inspection_mismatch")
        before = self._get(snapshot.previous_id) if snapshot.previous_id is not None else None
        # Match the action's verified coordinates and ID, not caller-supplied text.
        # Never bind a later valid copy to a hash of the previous overlay.
        targets: dict[str, Entry | CellProbe] = {**snapshot.entries, **snapshot.probes}
        copies = {row["id"]: _copy(row) for row in scan.rows if row.get("usable") and row.get("confirmation") in
                  {"pid_matched", "tooltip_confirmed", "repeat_copy_confirmed"} and row["id"] in targets
                  and targets[row["id"]].point == (row["x"], row["y"])
                  and not any(targets[row["id"]].bounds.overlaps(card) for card in scan.initial_occlusions)}
        if not copies:
            raise FrameRefusal("no_verified_inventory_copies")
        snapshot.copies.update(copies)
        return compare_snapshots(before, snapshot)
