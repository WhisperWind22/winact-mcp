"""Geometry backed by positive PoE2 panel evidence, not guessed click points."""

from dataclasses import dataclass
from time import monotonic
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.scan_vision import is_textured
from winact_mcp.extensions.equipment_templates import empty_backpack_cell
from winact_mcp.extensions.grid_calibration import calibrate
from winact_mcp.extensions.poe2 import matches_process
from winact_mcp.extensions.transfer_background import check_visibility
from winact_mcp.ocr.reading import normalize_text, read_crop
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle

# Native 2560x1440 backpack grid, including on partial frame observations.
_BACKPACK_X = (1694, 1764, 1835, 1905, 1975, 2046, 2116, 2186, 2256, 2326, 2397, 2467, 2537)
_BACKPACK_Y = (787, 857, 927, 997, 1067, 1138)


def backpack_cells(frame: Frame) -> tuple[tuple[int, int, Rectangle], ...]:
    window, scope = frame.window.bounds, frame.region
    if (window.width, window.height) != (2560, 1440) or not matches_process(frame.window.process):
        return ()
    dx, dy = window.left - scope.left, window.top - scope.top
    return tuple((row, col, Rectangle(left=x + dx, top=y + dy, width=x1 - x, height=y1 - y))
                 for row, (y, y1) in enumerate(zip(_BACKPACK_Y, _BACKPACK_Y[1:]), 1)
                 for col, (x, x1) in enumerate(zip(_BACKPACK_X, _BACKPACK_X[1:]), 1)
                 if x + dx >= 0 and y + dy >= 0 and x1 + dx <= scope.width and y1 + dy <= scope.height)


def empty_backpack_cells(frame: Frame, cells: tuple[tuple[int, int, Rectangle], ...],
                         source: Rectangle, exclude: tuple[Rectangle, ...] = ()) -> tuple[tuple[int, int, Rectangle], ...]:
    # Low rows tend to leave enough vertical space for a tall hover card.
    return tuple((row, col, box) for row, col, box in reversed(cells)
                 if not box.overlaps(source) and not any(box.overlaps(other) for other in exclude)
                 and empty_backpack_cell(box.crop(frame.pixels)))


class StashCell(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    size: Literal[12, 24] = Field(description="Grid size, 12 for a normal tab or 24 for a quad tab.")
    row: int = Field(ge=1, le=24, description="One-based row in the currently active stash tab.")
    column: int = Field(ge=1, le=24, description="One-based column in the currently active stash tab.")
    rows: int = Field(default=1, ge=1, le=24, description="Height of the full footprint in cells.")
    columns: int = Field(default=1, ge=1, le=24, description="Width of the full footprint in cells.")


class StashBinding(StashCell):
    endpoint: Literal["source", "destination"] = Field(description="Which move_verified endpoint to rebind.")


@dataclass(frozen=True, slots=True)
class BoundStash:
    cell: Rectangle
    title: Rectangle
    tabs: Rectangle

    @property
    def witnesses(self) -> tuple[Rectangle, Rectangle]:
        return (self.title, self.tabs)


def _stash_geometry(frame: Frame, cell: StashCell) -> BoundStash:
    window, scope = frame.window.bounds, frame.region
    # Never calibrate the inventory side, even if it contains a better lattice.
    limit = min(scope.width, window.left + window.width // 2 - scope.left)
    if limit < 84:
        raise FrameRefusal("stash_panel_unverified")
    try:
        grid, _ = calibrate(frame.pixels[:, :limit], cell.size)
    except FrameRefusal as exc:
        raise FrameRefusal("stash_panel_unverified") from exc
    right = grid.left + grid.width
    if right > limit or grid.left + scope.left - window.left > grid.width // 6:
        raise FrameRefusal("stash_panel_unverified")
    # Design-space offsets are only nominations; OCR confirms the title.
    sx, sy = grid.width / 840, grid.height / 840
    title_left = grid.left + round(320 * sx)
    title_top = grid.top - round(96 * sy)
    tabs_top = grid.top - round(38 * sy)
    if min(title_left, title_top, tabs_top) < 0:
        raise FrameRefusal("stash_landmarks_missing")
    title = Rectangle(left=title_left, top=title_top, width=round(200 * sx), height=round(48 * sy))
    tabs = Rectangle(left=grid.left, top=tabs_top, width=grid.width, height=round(36 * sy))
    x0, y0 = cell.column - 1, cell.row - 1
    x1, y1 = x0 + cell.columns, y0 + cell.rows
    if x1 > cell.size or y1 > cell.size:
        raise FrameRefusal("stash_cell_outside_grid")
    left, top = grid.left + x0 * grid.width // cell.size, grid.top + y0 * grid.height // cell.size
    box = Rectangle(left=left, top=top, width=grid.left + x1 * grid.width // cell.size - left,
                    height=grid.top + y1 * grid.height // cell.size - top)
    return BoundStash(box, title, tabs)


def bind_stash(op: CheckedAction, cell: StashCell) -> BoundStash:
    """Bind a logical footprint in a fresh observation; never renew old geometry."""
    frame = op.frame
    if not matches_process(frame.window.process):
        raise FrameRefusal("unsupported_process")
    if frame.foreground_generation is None:
        raise FrameRefusal("foreground_monitor_unavailable")
    if not op.context.check_policy("read_regions", {}) or not op.context.check_policy("screenshot", {}):
        raise FrameRefusal("policy_denied")
    expected = _stash_geometry(frame, cell)
    regions = (*expected.witnesses, expected.cell)
    check_visibility(op, frame, regions)
    fresh = op.target.refresh(frame, frame.region, frame.cursor)
    if _stash_geometry(fresh, cell) != expected:
        raise FrameRefusal("stash_binding_changed")
    if any(not same_pixels(box.crop(fresh.pixels), box.crop(frame.pixels)) for box in regions):
        raise FrameRefusal("stash_binding_changed")
    if not is_textured(expected.tabs.crop(fresh.pixels)):
        raise FrameRefusal("stash_tab_unverified")
    reading = read_crop(op.context, expected.title.crop(fresh.pixels),
                        deadline=min(frame.expires, monotonic() + 1.0))
    if (reading.status != "confirmed" or not isinstance(reading.value, str)
            or normalize_text(reading.value) not in {"stash", "сундук", "тайник", "хранилище"}):
        raise FrameRefusal("stash_title_unverified")
    recheck_stash(op, expected)
    op.data.update(stash_region=expected.cell.model_dump(), stash_title_region=expected.title.model_dump())
    return expected


def recheck_stash(op: CheckedAction, binding: BoundStash, cursor: Point | None = None) -> None:
    frame = op.frame
    regions = (*binding.witnesses, binding.cell)
    check_visibility(op, frame, regions)
    op.target.validate(frame, regions, (frame.screen(binding.cell.center),),
                       frame.cursor if cursor is None else cursor, {})
    inputs.lease(op.context).check_expiry()
