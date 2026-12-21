"""Read-only inventory reconciliation of grid evidence and verified copies."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from hashlib import sha256
import re
import secrets
import time
from typing import TYPE_CHECKING, Annotated, Any

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.core.frame_target import FrameTarget, same_pixels
from winact_mcp.extensions.grid_vision import geometry, scan_grid
from winact_mcp.extensions.inventory_reconciliation import currency_type, observe_cursor, reconcile_panels
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.state.scan_results import Scan

if TYPE_CHECKING:
    from winact_mcp.core.scan import ScanPoint

_MAX_SNAPSHOTS = 24
_MAX_EVIDENCE_BYTES = 64 * 1024 * 1024
_TTL = 24 * 60 * 60
_TRANSFER_TTL = 120  # Read evidence only. It never lives in FrameStore or authorizes input.
_STACK = re.compile(r"(?:stack size|размер стопки|размер пачки):\s*([0-9]{1,9})\s*/\s*([0-9]{1,9})", re.I)
_SnapshotId = Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
_FootprintId = Annotated[str, Field(pattern=r"^c[1-9][0-9]?r[1-9][0-9]?$")]


@dataclass(frozen=True, slots=True)
class CopyEvidence:
    fingerprint: str
    identity: str
    count: int | None
    stable_sha256: str | None
    currency: str | None = None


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
    kind = currency_type(row.get("item", {})) if count is not None and stable_sha256 is not None else None
    return CopyEvidence(row["fingerprint"], sha256("\n".join(lines).encode()).hexdigest(), count, stable_sha256, kind)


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

    def detail(self) -> dict[str, Any]:
        box = self.footprint
        return {"id": self.id, "read_point": {"x": self.point[0], "y": self.point[1]},
                "footprint": {"column": box.left + 1, "row": box.top + 1,
                              "width": box.width, "height": box.height}}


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
    grid: Rectangle
    copies: dict[str, CopyEvidence] = field(default_factory=dict)
    carried: dict[str, CopyEvidence] = field(default_factory=dict)
    owner: bytes | None = None
    observed_at: float = 0
    grid_pixels: Any = field(default=None, repr=False)
    grid_digest: str = ""
    empty_pixels: Any = field(default=None, repr=False)
    guarded_copies: dict[str, tuple[Rectangle, ...]] = field(default_factory=dict)

    def matches(self, frame: Frame) -> bool:
        return ((frame.window, frame.region) == self.binding[:2]
                and _digest(self.grid.crop(frame.pixels)) == self.grid_digest
                and _digest(self.tab_guard.crop(frame.pixels)) == self.binding[6])

    @property
    def evidence_bytes(self) -> int:
        return 0 if self.grid_pixels is None else int(self.grid_pixels.nbytes + self.empty_pixels.nbytes)

    def scan_target(self, entry: Entry | CellProbe) -> dict[str, Any]:
        point = entry.target()
        if self.owner is not None:
            # A single strict scan can contain the same cell label on both panels.
            point["id"] = f"{self.id[:20]}-{entry.id}"
        return point


def _digest(pixels: Any) -> str:
    import numpy as np

    return sha256(np.ascontiguousarray(pixels).data).hexdigest()


def _snapshot(frame_id: str, frame: Frame, grid: Rectangle, size: int, rows: int | None,
              empty: Rectangle, outline_rgb: tuple[int, int, int] | None,
              tab_guard: Rectangle, previous_id: str | None, owner: bytes | None,
              previous_empty: Any = None) -> Snapshot:
    if tab_guard.overlaps(grid):
        raise FrameRefusal("tab_guard_overlaps_grid")
    tab = tab_guard.crop(frame.pixels)
    if min(tab.shape[:2]) < 5 or not bool((tab != tab[0, 0]).any()):
        raise FrameRefusal("invalid_tab_guard")
    frame.check_age()
    layout = geometry(grid, size, rows)
    xs, ys = layout["x_edges"], layout["y_edges"]
    sample: Rectangle | None = empty
    if previous_empty is not None and not same_pixels(empty.crop(frame.pixels), previous_empty):
        # The original empty cell may now be occupied. Use only a current
        # exact match to the immutable template, never the new item pixels.
        height, width = previous_empty.shape[:2]
        sample = next((
            Rectangle(left=xs[x], top=ys[y], width=width, height=height)
            for y in range(len(ys) - 1) for x in range(size)
            if ys[y+1] - ys[y] == height and xs[x+1] - xs[x] == width
            and same_pixels(frame.pixels[ys[y]:ys[y+1], xs[x]:xs[x+1]], previous_empty)
        ), None)
    data = scan_grid(frame.pixels, grid, size, sample or empty, outline_rgb, rows)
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
    free = {(cell["column"]-1, cell["row"]-1) for cell in data["empty_cells"]} if sample is not None else set()
    if owner is not None and previous_empty is None:
        # Reconciliation cannot use an arbitrary crop as proof of an empty cursor or cell.
        if not any(empty.left == xs[x] and empty.top == ys[y]
                   and empty.width == xs[x + 1] - xs[x] and empty.height == ys[y + 1] - ys[y] for x, y in free):
            raise FrameRefusal("inventory_empty_reference_unverified")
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
    binding = (frame.window, frame.region, grid, size, len(ys) - 1, tab_guard, _digest(tab),
               empty if owner is None else None, outline_rgb)
    now = time.monotonic()
    grid_pixels = empty_pixels = None
    if owner is not None:
        view = grid.crop(frame.pixels)
        empty_pixels = empty.crop(frame.pixels).copy() if previous_empty is None else previous_empty
        if view.nbytes + empty_pixels.nbytes > _MAX_EVIDENCE_BYTES:
            raise FrameRefusal("inventory_evidence_too_large")
        grid_pixels = view.copy()
    return Snapshot(secrets.token_hex(16), frame_id, binding, tab_guard, entries, free, unknown, probes,
                    previous_id, now + (_TTL if owner is None else _TRANSFER_TTL), grid, owner=owner,
                    observed_at=now, grid_pixels=grid_pixels,
                    grid_digest=_digest(grid_pixels) if grid_pixels is not None else "", empty_pixels=empty_pixels)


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
            "inspect_points": [after.scan_target(entry) for entry in inspection.values()], "item_evidence": evidence,
            **({"footprints": [{**entry.detail(), "scan_point": after.scan_target(entry)}
                               for entry in new.values()]} if after.owner is not None else {}),
            **({"cell_evidence": cell_evidence} if cell_evidence else {}),
            "visual_equality_verifies_properties": False}


class InventoryDiff:
    """Bounded application-local snapshots. No snapshot is an input capability."""

    class Transfer(BaseModel):
        model_config = ConfigDict(extra="forbid", strict=True)
        source_before: _SnapshotId
        source_after: _SnapshotId
        destination_before: _SnapshotId
        destination_after: _SnapshotId
        source_id: _FootprintId
        destination_id: _FootprintId | None = None

    def __init__(self) -> None:
        self._snapshots: dict[str, Snapshot] = {}

    def _get(self, key: str) -> Snapshot:
        snapshot = self._snapshots.get(key)
        if snapshot is None or snapshot.expires <= time.monotonic():
            raise FrameRefusal("inventory_snapshot_not_available")
        return snapshot

    def capture(self, frame_id: str, frame: Frame, region: Rectangle, size: int, rows: int | None,
                empty_reference: Rectangle, outline_rgb: tuple[int, int, int] | None,
                tab_guard: Rectangle, previous_id: str | None, *, token: str | None = None) -> dict[str, Any]:
        before = self._get(previous_id) if previous_id is not None else None
        owner = sha256(token.encode()).digest() if token is not None else None
        if before is not None and before.owner != owner:
            raise FrameRefusal("inventory_context_changed")
        current = _snapshot(frame_id, frame, region, size, rows, empty_reference, outline_rgb, tab_guard, previous_id,
                            owner, before.empty_pixels if before is not None else None)
        if before is not None and before.binding != current.binding:
            raise FrameRefusal("inventory_context_changed")
        frame.check_age()
        for key in tuple(key for key, snapshot in self._snapshots.items() if snapshot.expires <= current.observed_at):
            del self._snapshots[key]
        total = current.evidence_bytes + sum(snapshot.evidence_bytes for snapshot in self._snapshots.values())
        while len(self._snapshots) >= _MAX_SNAPSHOTS or total > _MAX_EVIDENCE_BYTES:
            total -= self._snapshots.pop(next(iter(self._snapshots))).evidence_bytes
        self._snapshots[current.id] = current
        return compare_snapshots(before, current)

    def inspection_targets(self, target: FrameTarget, frame: Frame, token: str, points: list[ScanPoint],
                           guards: tuple[Rectangle, ...]) -> dict[str, tuple[str, Rectangle]]:
        """Match server-issued point IDs against the current lease and pixels, never a frame capability."""
        snapshots = {s.id[:20]: s for s in self._snapshots.values() if s.owner is not None}
        if not snapshots:
            return {}
        selected: dict[str, tuple[str, Rectangle]] = {}
        checked: set[str] = set()
        controls: dict[Rectangle, None] = {}
        owner = sha256(token.encode()).digest()
        for point in points:
            prefix, _, key = point.id.partition("-")
            if (snapshot := snapshots.get(prefix)) is None:
                continue
            entry: Entry | CellProbe | None = snapshot.entries.get(key)
            if entry is None:
                entry = snapshot.probes.get(key)
            if (snapshot.owner != owner or snapshot.tab_guard not in guards
                    or entry is None or entry.point != point.point):
                raise FrameRefusal("inventory_inspection_mismatch")
            if snapshot.id not in checked:
                self._get(snapshot.id)
                if not snapshot.matches(frame):
                    raise FrameRefusal("inventory_inspection_changed")
                checked.add(snapshot.id)
                controls.update(dict.fromkeys((snapshot.grid, snapshot.tab_guard)))
            selected[point.id] = snapshot.id, entry.bounds
        if controls:
            try:
                target.validate(frame, tuple(controls), (), frame.cursor, {})
            except FrameRefusal as exc:
                if str(exc) == "guard_changed":
                    raise FrameRefusal("inventory_inspection_changed") from exc
                raise
        return selected

    def attach(self, snapshot_id: str, scan: Scan) -> dict[str, Any]:
        snapshot = self._get(snapshot_id)
        if (scan.running or not scan.strict or scan.tool != "inspect_many" or snapshot.tab_guard not in scan.controls
                or (scan.frame_id != snapshot.frame_id if snapshot.owner is None else snapshot.owner != scan.owner)):
            raise FrameRefusal("inventory_inspection_mismatch")
        before = self._get(snapshot.previous_id) if snapshot.previous_id is not None else None
        # Match the action's verified coordinates and ID, not caller-supplied text.
        # Never bind a later valid copy to a hash of the previous overlay.
        entries: dict[str, Entry | CellProbe] = {**snapshot.entries, **snapshot.probes}
        targets = {snapshot.scan_target(entry)["id"]: entry for entry in entries.values()}
        copies = {entry.id: _copy(row) for row in scan.rows if row.get("usable") and row.get("confirmation") in
                  {"pid_matched", "tooltip_confirmed", "repeat_copy_confirmed"}
                  and (entry := targets.get(row["id"])) is not None and entry.point == (row["x"], row["y"])
                  and (snapshot.owner is None or scan.inventory_evidence.get(row["id"]) == snapshot.id)
                  and not any(entry.bounds.overlaps(card) for card in scan.initial_occlusions)}
        if not copies:
            raise FrameRefusal("no_verified_inventory_copies")
        snapshot.copies.update(copies)
        if snapshot.owner is not None:
            snapshot.guarded_copies.update(dict.fromkeys(copies, scan.controls))
        return compare_snapshots(before, snapshot)

    def reconcile(self, transfer: Transfer, token: str, target: FrameTarget) -> dict[str, Any]:
        def unknown(reason: str) -> dict[str, Any]:
            return {"task_result": "unknown", "kind": "unknown", "reason": reason, "input_sent": False,
                    "replay_authorized": False, "holding_item": None}

        owner = sha256(token.encode()).digest()
        try:
            src0, src1, dst0, dst1 = (self._get(key) for key in
                                      (transfer.source_before, transfer.source_after,
                                       transfer.destination_before, transfer.destination_after))
            if any(snapshot.owner != owner for snapshot in (src0, src1, dst0, dst1)):
                return unknown("inventory_snapshot_not_available")
            if (src1.previous_id != src0.id or dst1.previous_id != dst0.id
                    or src0.frame_id != dst0.frame_id or src1.frame_id != dst1.frame_id or src0.frame_id == src1.frame_id
                    or max(src0.observed_at, dst0.observed_at) >= min(src1.observed_at, dst1.observed_at)
                    or src0.binding != src1.binding or dst0.binding != dst1.binding or src0.binding[:2] != dst0.binding[:2]):
                return unknown("inventory_evidence_not_linked")
            if (src0.grid.overlaps(dst0.grid) or src0.grid.overlaps(dst0.tab_guard)
                    or dst0.grid.overlaps(src0.tab_guard) or src0.tab_guard.overlaps(dst0.tab_guard)):
                return unknown("inventory_panels_overlap")
            source = src0.entries.get(transfer.source_id)
            if source is None or transfer.source_id not in src0.copies:
                return unknown("source_footprint_or_copy_missing")
            controls = (src0.grid, dst0.grid, src0.tab_guard, dst0.tab_guard)
            panel_guards = {src0.tab_guard, dst0.tab_guard}
            for snapshot in (src0, src1, dst0, dst1):
                if any(not panel_guards.issubset(guards) for guards in snapshot.guarded_copies.values()):
                    return unknown("inventory_inspection_guard_incomplete")
            window, scope = src1.binding[:2]
            fresh = target.observe(window.hwnd, Rectangle(
                left=scope.left - window.bounds.left, top=scope.top - window.bounds.top,
                width=scope.width, height=scope.height,
            ))
            if fresh.window != window or fresh.region != scope:
                return unknown("window_or_display_changed")
            target.check(fresh, fresh.cursor)
            if target.cursor() != fresh.cursor:
                return unknown("cursor_moved")
            if not src1.matches(fresh) or not dst1.matches(fresh):
                return unknown("inventory_changed_since_observation")
            box, grid = source.bounds, src0.grid
            sprite = src0.grid_pixels[box.top-grid.top:box.top-grid.top+box.height,
                                      box.left-grid.left:box.left-grid.left+box.width]
            relative = (fresh.cursor[0] - scope.left, fresh.cursor[1] - scope.top)
            holding = observe_cursor(fresh.pixels, relative, sprite, src0.empty_pixels, controls)
            return reconcile_panels(src0, src1, dst0, dst1, transfer.source_id, transfer.destination_id, holding)
        except FrameRefusal as exc:
            return unknown(str(exc))
