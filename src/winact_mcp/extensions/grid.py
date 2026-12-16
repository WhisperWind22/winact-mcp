"""Offline planning from caller-confirmed inventory evidence only."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from winact_mcp.schemas import ToolResultEnvelope, envelope_for_tool

if TYPE_CHECKING:
    from winact_mcp.tools.context import ToolContext
    from winact_mcp.tools.contracts import ToolHandler

_MAX_SIZE = 24
_MAX_CELLS = _MAX_SIZE**2
_MAX_PIXEL = 65_536
_Dimension = Annotated[int, Field(ge=1, le=_MAX_SIZE)]
_InstanceId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S+$")]


class _Input(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True)


class Grid(_Input):
    """Square cell count and outer bounds in zero-based frame pixels."""

    size: Literal[12, 24]
    left: int = Field(ge=0, lt=_MAX_PIXEL)
    top: int = Field(ge=0, lt=_MAX_PIXEL)
    width: int = Field(ge=12, le=_MAX_PIXEL)
    height: int = Field(ge=12, le=_MAX_PIXEL)

    @field_validator("size", mode="before")
    @classmethod
    def _integer_size(cls, value: Any) -> int:
        if type(value) is not int:
            raise ValueError("invalid_grid_size")
        return value


class Cell(_Input):
    """One-based position, counted from the top left."""

    column: _Dimension
    row: _Dimension


class Request(_Input):
    """A unique instance identifier and dimensions in cells, without rotation."""

    id: _InstanceId
    width: _Dimension
    height: _Dimension


class Footprint(Request, Cell):
    """A confirmed item anchored at its top-left cell."""


class SortItem(_Input):
    """Sort evidence for one confirmed instance, not an item-level estimate."""

    id: _InstanceId
    item_class: str = Field(max_length=512, pattern=r"\S")
    required_level: Annotated[int, Field(ge=0)] | None


_SortItems = Annotated[list[SortItem], Field(max_length=_MAX_CELLS)]
_Footprints = Annotated[list[Footprint], Field(max_length=_MAX_CELLS)]
_EmptyCells = Annotated[list[Cell], Field(max_length=_MAX_CELLS)]
_Requests = Annotated[list[Request], Field(max_length=_MAX_CELLS)]


class _Plan(_Input):
    grid: Grid
    footprints: _Footprints | None
    empty_cells: _EmptyCells | None
    requests: _Requests | None
    sort_items: _SortItems | None


class _Conflict(Exception):
    """Only constant reason codes leave the planner."""


def _target(grid: Grid, item: Request, x: int, y: int) -> dict[str, Any]:
    # Partition the entire frame rectangle, including fractional cell pitches.
    left = grid.left + x * grid.width // grid.size
    top = grid.top + y * grid.height // grid.size
    right = grid.left + (x + item.width) * grid.width // grid.size
    bottom = grid.top + (y + item.height) * grid.height // grid.size
    return {
        "id": item.id, "column": x + 1, "row": y + 1,
        "width": item.width, "height": item.height,
        "center": {"x": (left + right) // 2, "y": (top + bottom) // 2},
    }


def _reserve(free: list[int], item: Request) -> tuple[int, int] | None:
    # Each row is a bit set of confirmed, still unreserved cells. Intersect
    # vertically, then find the leftmost run wide enough in the common columns.
    for y in range(len(free) - item.height + 1):
        common = free[y]
        for row in range(y + 1, y + item.height):
            common &= free[row]
            if not common:
                break
        starts = common
        for shift in range(1, item.width):
            starts &= common >> shift
            if not starts:
                break
        if starts:
            x = (starts & -starts).bit_length() - 1
            mask = ((1 << item.width) - 1) << x
            for row in range(y, y + item.height):
                free[row] &= ~mask
            return x, y
    return None


_Rank = tuple[str, bool, int]


@dataclass(frozen=True, slots=True)
class _Piece:
    item: Footprint
    rank: _Rank
    start: int
    shape: int  # Flat row-major bit mask at the grid origin; shift to the anchor.

    @property
    def kind(self) -> tuple[_Rank, int]:
        return self.rank, self.shape


@dataclass(slots=True)
class _Layout:
    cost: tuple[int, int]
    previous: _Layout | None
    anchor: int


def _layout(size: int, pieces: list[_Piece], known: int, free: int) -> list[int]:
    """Choose ordered anchors, allowing gaps rather than compacting the grid."""
    originals = {p.start: p.kind for p in pieces}
    area = [0] * (len(pieces) + 1)
    for i in reversed(range(len(pieces))):
        area[i] = area[i + 1] + pieces[i].shape.bit_count()

    # Paths with the same next item and available cells have identical futures.
    # Minimize moves first, then prefer initially empty destinations to break cycles.
    states = {(0, known): _Layout((0, 0), None, -1)}
    best: _Layout | None = None
    for pos in range(size * size):
        bit = 1 << pos
        if not known & bit:
            continue
        following: dict[tuple[int, int], _Layout] = {}
        for (index, available), path in states.items():
            if best is not None and path.cost >= best.cost:
                continue
            if not available & bit or available.bit_count() > area[index]:
                skip = index, available & ~bit
                if skip not in following or path.cost < following[skip].cost:
                    following[skip] = path
            piece = pieces[index]
            mask = piece.shape << pos
            if pos % size + piece.item.width > size or available & mask != mask:
                continue
            cost = path.cost
            if originals.get(pos) != piece.kind:
                # Even a partial overlap with the source requires staging.
                overlap = bool(mask & (piece.shape << piece.start))
                cost = cost[0] + 1 + overlap, cost[1] + bool(mask & ~free)
            if index + 1 == len(pieces):
                if best is None or cost < best.cost:
                    best = _Layout(cost, path, pos)
            else:
                place = index + 1, available ^ mask
                if place not in following or cost < following[place].cost:
                    following[place] = _Layout(cost, path, pos)
        if not following:
            break
        # Tall rectangles can create exponentially many distinct frontiers. Keep
        # both low-move and space-efficient paths; unit cells need no such cap.
        if len(following) > 128 and area[0] > len(pieces):
            cheapest = sorted(following, key=lambda k: (following[k].cost, -k[0]))[:64]
            furthest = sorted(following, key=lambda k: (-k[0], following[k].cost))[:64]
            following = {k: following[k] for k in cheapest + furthest}
        states = following

    if best is None:
        raise _Conflict("no_confirmed_sort_layout")
    anchors = []
    while best.previous is not None:
        anchors.append(best.anchor)
        best = best.previous
    anchors.reverse()
    return anchors


def _assign(pieces: list[_Piece], anchors: list[int]) -> list[_Piece]:
    # A tie is not a reason to move an instance. Reserve every matching resident
    # before assigning the remaining instances of the same rank and dimensions.
    slots = {pos: p.kind for p, pos in zip(pieces, anchors)}
    fixed = {p.start: p for p in pieces if slots.get(p.start) == p.kind}
    others: dict[tuple[_Rank, int], deque[_Piece]] = defaultdict(deque)
    for p in pieces:
        if p.start not in fixed:
            others[p.kind].append(p)
    return [fixed[pos] if pos in fixed else others[p.kind].popleft()
            for p, pos in zip(pieces, anchors)]


def _buffer(size: int, pending: list[tuple[_Piece, int, int]], free: int, goals: int) -> tuple[int, int]:
    if not free:
        raise _Conflict("no_confirmed_buffer")
    # Park a blocker at most once. Stage larger footprints first: a small
    # blocker could otherwise consume the only space that fits a large one.
    blockers = [i for i, (p, source, _) in enumerate(pending)
                if source == p.start and (p.shape << source) & goals]
    blockers.sort(key=lambda i: pending[i][0].shape.bit_count(), reverse=True)
    # Prefer scratch space outside all final footprints. If necessary, use
    # vacant parts of other goals, but never cover the blocker's own goal.
    spare = free & ~goals
    pools = (spare, free) if spare and spare != free else (free,)
    for pool in pools:
        for i in blockers:
            piece, _, goal = pending[i]
            usable = pool & ~(piece.shape << goal)
            if usable.bit_count() < piece.shape.bit_count():
                continue
            rows = [(usable >> (y * size)) & ((1 << size) - 1) for y in range(size)]
            fit = _reserve(rows, piece.item)
            if fit is not None:
                return i, fit[1] * size + fit[0]
    raise _Conflict("no_confirmed_buffer")


def _schedule(grid: Grid, pieces: list[_Piece], anchors: list[int], free: int) -> dict[str, Any]:
    size = grid.size

    def target(piece: _Piece, pos: int) -> dict[str, Any]:
        return _target(grid, piece.item, pos % size, pos // size)

    targets = [target(p, pos) for p, pos in zip(pieces, anchors)]
    pending = [(p, p.start, pos) for p, pos in zip(pieces, anchors) if p.start != pos]
    moved = len(pending)
    goals = sum(p.shape << pos for p, _, pos in pending)
    moves = []
    while pending:
        for i, (piece, source, destination) in enumerate(pending):
            mask = piece.shape << destination
            if free & mask == mask:
                pending.pop(i)
                goals ^= mask
                temporary = False
                break
        else:
            # Even self-overlap must use a disjoint, currently empty buffer.
            i, destination = _buffer(size, pending, free, goals)
            piece, source, goal = pending[i]
            mask = piece.shape << destination
            pending[i] = piece, destination, goal
            temporary = True
        free = (free ^ mask) | (piece.shape << source)
        moves.append({"id": piece.item.id, "source": target(piece, source),
                      "destination": target(piece, destination), "temporary": temporary})
    return {"targets": targets, "moves": moves, "moved_items": moved, "move_count": len(moves)}


def _sort(grid: Grid, items: list[Footprint], metadata: list[SortItem],
          occupied: list[int], free: list[int]) -> dict[str, Any]:
    ranks: dict[str, _Rank] = {}
    for entry in metadata:
        if entry.id in ranks:
            raise _Conflict("duplicate_id")
        level = entry.required_level
        ranks[entry.id] = entry.item_class.strip().casefold(), level is None, level or 0
    if len(items) != len(ranks) or any(item.id not in ranks for item in items):
        raise _Conflict("sort_metadata_mismatch")

    size = grid.size
    pieces = [
        _Piece(item, ranks[item.id], (item.row - 1) * size + item.column - 1,
               sum(((1 << item.width) - 1) << (y * size) for y in range(item.height)))
        for item in items
    ]
    pieces.sort(key=lambda p: p.rank)
    anchors = [p.start for p in pieces]
    vacant = sum(row << (y * size) for y, row in enumerate(free))
    if any(a > b for a, b in zip(anchors, anchors[1:])):
        known = vacant | sum(row << (y * size) for y, row in enumerate(occupied))
        anchors = _layout(size, pieces, known, vacant)
        pieces = _assign(pieces, anchors)
    return _schedule(grid, pieces, anchors, vacant)


def _plan(plan: _Plan) -> dict[str, Any]:
    grid = plan.grid
    size = grid.size
    if (min(grid.width, grid.height) < size or grid.left + grid.width > _MAX_PIXEL
            or grid.top + grid.height > _MAX_PIXEL):
        raise _Conflict("invalid_grid_bounds")

    occupied = [0] * size
    free = [0] * size
    ids: set[str] = set()
    scans = []
    items = sorted(plan.footprints or (), key=lambda f: (f.row, f.column))
    for item in items:
        x, y = item.column - 1, item.row - 1
        if x + item.width > size or y + item.height > size:
            raise _Conflict("footprint_outside_grid")
        if item.id in ids:
            raise _Conflict("duplicate_id")
        ids.add(item.id)
        mask = ((1 << item.width) - 1) << x
        for row in range(y, y + item.height):
            if occupied[row] & mask:
                raise _Conflict("overlapping_footprints")
            occupied[row] |= mask
        scans.append(_target(grid, item, x, y))

    for cell in plan.empty_cells or ():
        if cell.row > size or cell.column > size:
            raise _Conflict("cell_outside_grid")
        y = cell.row - 1
        bit = 1 << (cell.column - 1)
        if occupied[y] & bit:
            raise _Conflict("occupied_empty_conflict")
        if free[y] & bit:
            raise _Conflict("duplicate_empty_cell")
        free[y] |= bit

    unknown = [
        {"column": x + 1, "row": y + 1}
        for y in range(size) for x in range(size)
        if not (occupied[y] | free[y]) & (1 << x)
    ]
    if plan.sort_items is not None and plan.requests:
        raise _Conflict("sort_with_requests")
    placements = []
    unplaced = []
    for request in plan.requests or ():
        if request.id in ids:
            raise _Conflict("duplicate_id")
        ids.add(request.id)
        if max(request.width, request.height) > size:
            raise _Conflict("request_exceeds_grid")
        position = _reserve(free, request)
        if position is None:
            unplaced.append({"id": request.id, "reason": "no_confirmed_fit"})
        else:
            placements.append(_target(grid, request, *position))

    data: dict[str, Any] = {
        "offline": True,
        "grid": grid.model_dump(),
        "counts": {
            "occupied_cells": sum(row.bit_count() for row in occupied),
            "empty_cells": len(plan.empty_cells or ()),
            "unknown_cells": len(unknown),
            "unreserved_empty_cells": sum(row.bit_count() for row in free),
        },
        "scan_targets": scans,
        "unknown_cells": unknown,
        "placements": placements,
        "unplaced": unplaced,
    }
    if plan.sort_items is not None:
        data["sort"] = _sort(grid, items, plan.sort_items, occupied, free)
    return data


def plan_inventory(
    grid: Annotated[Grid, Field(description="Grid size (12 or 24) and zero-based frame pixel bounds.")],
    footprints: Annotated[_Footprints | None, Field(
        description="Confirmed items: unique ID, 1-based top-left column and row, width and height in cells.",
    )] = None,
    empty_cells: Annotated[_EmptyCells | None, Field(
        description="Confirmed empty cells by 1-based column and row. Unreported cells are never free.",
    )] = None,
    requests: Annotated[_Requests | None, Field(
        description="New unique IDs and cell dimensions in placement order. No rotation or backtracking.",
    )] = None,
    sort_items: Annotated[_SortItems | None, Field(
        description="Instead of requests: one id, item_class and required_level (integer or null) per footprint.",
    )] = None,
) -> ToolResultEnvelope:
    """Plan scans and placements offline; never observe a window or send input.

    Supply a 12x12 or 24x24 grid in frame pixels. Confirm occupied rectangles
    by 1-based top-left column and row, and empty cells individually. Use a
    distinct ID per instance across footprints and requests, even for identical
    items. Omitted cells remain unknown. Scan centers are in row-major order.
    Requests reserve confirmed empty cells in input order, first fit row-major,
    without rotation or backtracking. Check unplaced for partial plans.

    Alternatively, sort_items orders confirmed footprints by case-insensitive
    class, then ascending required level (null last), by row-major anchor.
    The planner favors fewer transfers, not compaction; the bounded search is
    not globally optimal. sort.targets is the final layout; sort.moves includes
    temporary transfers in execution order. Failure returns no partial sort.
    Verify each step on a fresh frame; this is cell evidence, not input authority.
    """
    try:
        plan = _Plan.model_validate({
            "grid": grid, "footprints": footprints, "empty_cells": empty_cells, "requests": requests,
            "sort_items": sort_items,
        })
        data = _plan(plan)
    except (ValidationError, _Conflict) as exc:
        code = str(exc) if isinstance(exc, _Conflict) else "invalid_inventory_input"
        return envelope_for_tool("plan_inventory", status="error", text=code, error=code)
    return envelope_for_tool("plan_inventory", text=json.dumps(data, separators=(",", ":")), data=data)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    return {"plan_inventory": plan_inventory}
