"""Offline planning from caller-confirmed inventory evidence only."""

from __future__ import annotations

import json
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

    id: str = Field(min_length=1, max_length=64, pattern=r"^\S+$")
    width: _Dimension
    height: _Dimension


class Footprint(Request, Cell):
    """A confirmed item anchored at its top-left cell."""


_Footprints = Annotated[list[Footprint], Field(max_length=_MAX_CELLS)]
_EmptyCells = Annotated[list[Cell], Field(max_length=_MAX_CELLS)]
_Requests = Annotated[list[Request], Field(max_length=_MAX_CELLS)]


class _Plan(_Input):
    grid: Grid
    footprints: _Footprints | None
    empty_cells: _EmptyCells | None
    requests: _Requests | None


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
    for item in sorted(plan.footprints or (), key=lambda f: (f.row, f.column)):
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

    return {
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
) -> ToolResultEnvelope:
    """Plan scans and placements offline; never observe a window or send input.

    Supply a 12x12 or 24x24 grid in frame pixels. Confirm occupied rectangles
    by 1-based top-left column and row, and empty cells individually. Use a
    distinct ID per instance across footprints and requests, even for identical
    items. Omitted cells remain unknown. Scan centers are in row-major order.
    Requests reserve confirmed empty cells in input order, first fit row-major,
    without rotation or backtracking. Check unplaced for partial plans.
    """
    try:
        plan = _Plan.model_validate({
            "grid": grid, "footprints": footprints, "empty_cells": empty_cells, "requests": requests,
        })
        data = _plan(plan)
    except (ValidationError, _Conflict) as exc:
        code = str(exc) if isinstance(exc, _Conflict) else "invalid_inventory_input"
        return envelope_for_tool("plan_inventory", status="error", text=code, error=code)
    return envelope_for_tool("plan_inventory", text=json.dumps(data, separators=(",", ":")), data=data)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    return {"plan_inventory": plan_inventory}
