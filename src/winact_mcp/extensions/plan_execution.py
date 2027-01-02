"""One-tab sort execution. A checkpoint describes a layout, never permission to click."""

from __future__ import annotations

import asyncio
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field, replace
from hashlib import sha256
import re
import secrets
import time
from typing import TYPE_CHECKING, Any

from pydantic import StrictBool, StrictInt

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.item_evidence import ocr_session
from winact_mcp.core.scan import read_confirmed
from winact_mcp.core.scan_guard import ScanGuard
from winact_mcp.core.scan_vision import guard_diagnostics, guard_pixels_match
from winact_mcp.extensions.grid import Cell, Footprint, Grid, SortItem, plan_inventory
from winact_mcp.extensions.grid_calibration import calibrate
from winact_mcp.extensions.poe2 import matches_process
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FRAME_TTL, Frame, FrameRefusal, Rectangle
from winact_mcp.state.scan_results import Scan
from winact_mcp.policy import public_json

if TYPE_CHECKING:
    from winact_mcp.tools.checked import CheckedTools

_TOOL = "execute_inventory_plan"
_Coord = tuple[int, int]


@dataclass(slots=True, repr=False)
class _Checkpoint:
    # Index into the caller's original footprints. Never retain a lease, copied
    # description, screenshot or even the caller's instance labels across leases.
    context: bytes
    empty: bytes
    locations: dict[int, _Coord] = field(default_factory=dict)
    key: str = field(default_factory=lambda: secrets.token_hex(16))
    expires: float = 0


@dataclass(frozen=True, slots=True)
class _Move:
    source: Footprint
    destination: Footprint
    temporary: bool
    reference: Rectangle
    probe: Rectangle

    def regions(self, tab: _Tab) -> tuple[Rectangle, ...]:
        # Fractional pitch can give a footprint one extra outer ruling pixel.
        # Keep identical centres and sizes for transfer's joint verification;
        # the board checks the full, untrimmed cells before and after input.
        boxes = (tab.slot(self.source), tab.slot(self.destination), self.probe)
        w = min(box.width for box in boxes)
        h = min(box.height for box in boxes)
        return tuple(box if (box.width, box.height) == (w, h)
                     else Rectangle(left=box.center[0] - w // 2, top=box.center[1] - h // 2,
                                    width=w, height=h) for box in boxes)


def _area(item: Footprint) -> Iterator[_Coord]:
    for y in range(item.row, item.row + item.height):
        for x in range(item.column, item.column + item.width):
            yield x, y


def _empty_digest(crop: Any) -> bytes:
    return sha256(crop[1:-1, 1:-1].tobytes()).digest()


class _Tab:
    """The currently visible board, including cells not offered to the planner."""

    def __init__(self, grid: Grid, frame: Frame, footprints: list[Footprint], reference: Rectangle,
                 guard: Rectangle, state: _Checkpoint | None) -> None:
        self.grid = grid
        self.bounds = Rectangle(left=grid.left, top=grid.top, width=grid.width, height=grid.height)
        self.bounds.crop(frame.pixels)
        if guard.overlaps(self.bounds):
            raise FrameRefusal("guard_overlaps_grid")
        measured, _ = calibrate(frame.pixels, grid.size)
        if measured != self.bounds:
            raise FrameRefusal("grid_changed")
        self.cells = {(x, y): self.box(x, y, 1, 1)
                      for y in range(1, grid.size + 1) for x in range(1, grid.size + 1)}
        self.indices = {item.id: i for i, item in enumerate(footprints)}
        self.current = {item.id: item for item in footprints}
        if state is not None:
            for index, (column, row) in state.locations.items():
                item = footprints[index]
                self.current[item.id] = item.model_copy(update={"column": column, "row": row})
        self.free = set(self.cells)
        for item in self.current.values():
            self.free.difference_update(_area(item))

        # The original reference may itself be a planned destination. On resume
        # re-establish it from a *currently* vacant cell with the same interior.
        if state is None:
            if not any(self.cells[pos] == reference for pos in self.free):
                raise FrameRefusal("invalid_empty_reference")
            self.empty = reference.crop(frame.pixels)
        else:
            for pos in self.free:
                crop = self.cells[pos].crop(frame.pixels)
                if _empty_digest(crop) == state.empty:
                    self.empty = crop
                    break
            else:
                raise FrameRefusal("empty_reference_changed")
        self.art = {key: self.slot(item).crop(frame.pixels) for key, item in self.current.items()}
        self.verify(frame.pixels)

    def box(self, x: int, y: int, width: int, height: int) -> Rectangle:
        grid = self.grid
        left = (x - 1) * grid.width // grid.size
        top = (y - 1) * grid.height // grid.size
        right = (x - 1 + width) * grid.width // grid.size
        bottom = (y - 1 + height) * grid.height // grid.size
        return Rectangle(left=grid.left + left, top=grid.top + top, width=right - left, height=bottom - top)

    def slot(self, item: Footprint) -> Rectangle:
        return self.box(item.column, item.row, item.width, item.height)

    def verify(self, pixels: Any) -> None:
        from winact_mcp.extensions.slot_vision import slot_match

        # Unknown cells may not be ignored: a new item anywhere changes the
        # composition, even when it is far from the next transfer.
        if any(not slot_match(self.cells[pos].crop(pixels), self.empty) for pos in self.free):
            raise FrameRefusal("inventory_changed")
        for key, item in self.current.items():
            if (not slot_match(self.slot(item).crop(pixels), self.art[key])
                    or all(slot_match(self.cells[pos].crop(pixels), self.empty) for pos in _area(item))):
                raise FrameRefusal("inventory_changed")

    def _blanks(self, item: Footprint, free: set[_Coord]) -> Iterator[Rectangle]:
        for y in range(1, self.grid.size + 2 - item.height):
            for x in range(1, self.grid.size + 2 - item.width):
                if all((i, j) in free for j in range(y, y + item.height) for i in range(x, x + item.width)):
                    yield self.box(x, y, item.width, item.height)

    def _support(self, source: Footprint, dest: Footprint, free: set[_Coord]) -> tuple[Rectangle, Rectangle]:
        # Reserve neither forever: a later step may use a previously occupied
        # slot. The double-size quad sprite must not obscure any witness.
        def sprite(slot: Rectangle) -> Rectangle:
            if self.grid.size == 12:
                return slot
            x, y = slot.center
            return Rectangle(left=max(0, x - slot.width), top=max(0, y - slot.height),
                             width=2 * slot.width, height=2 * slot.height)

        placing = sprite(self.slot(dest))
        for probe in self._blanks(source, free):
            cover = sprite(probe)
            if self.grid.size == 24 and (
                cover.left < self.bounds.left or cover.top < self.bounds.top
                or cover.left + cover.width > self.bounds.left + self.bounds.width
                or cover.top + cover.height > self.bounds.top + self.bounds.height
                or probe.overlaps(placing)
                or any(cover.overlaps(box) for pos, box in self.cells.items() if pos not in free)
            ):
                continue
            for pos, reference in self.cells.items():
                if pos in free and not reference.overlaps(cover) and not reference.overlaps(placing):
                    return reference, probe
        raise FrameRefusal("no_verified_probe_space")

    def plan(self, original: list[Footprint], empty_cells: list[Cell] | None,
             metadata: list[SortItem]) -> tuple[dict[str, Any], list[_Move]]:
        allowed = self.free
        if empty_cells is not None:
            # A newly vacated source is eligible; an originally unreported cell
            # is never a destination, even if visually empty on this frame.
            known = {(cell.column, cell.row) for cell in empty_cells}
            for item in original:
                known.update(_area(item))
            allowed = self.free & known
        preview = plan_inventory(self.grid, list(self.current.values()),
                                 [Cell(column=x, row=y) for x, y in allowed], sort_items=metadata)
        if preview.error:
            raise FrameRefusal(preview.error)
        sort = preview.data["sort"]
        positions = self.current.copy()
        free = self.free.copy()
        moves = []
        for move in sort["moves"]:
            key, target = move["id"], move["destination"]
            source = positions[key]
            dest = source.model_copy(update={"column": target["column"], "row": target["row"]})
            free.difference_update(_area(dest))
            reference, probe = self._support(source, dest, free)
            moves.append(_Move(source, dest, move["temporary"], reference, probe))
            free.update(_area(source))
            positions[key] = dest
        return sort, moves

    def advance(self, move: _Move, state: _Checkpoint) -> None:
        item = move.destination
        self.free.update(_area(move.source))
        self.free.difference_update(_area(item))
        self.current[item.id] = item
        state.locations[self.indices[item.id]] = item.column, item.row


def _authorize(app: CheckedTools, token: str, dry_run: bool) -> None:
    app._authorize(_TOOL, token)
    required: tuple[str, ...] = ("observe", "screenshot", "grid_scan", "plan_inventory")
    if not dry_run:
        required += ("inspect_item", "get_clipboard", "move_verified")
    if not all(app.context.check_policy(tool, {}) for tool in required):
        raise FrameRefusal("policy_denied")
    if not app.poe2:
        raise FrameRefusal("poe2_extension_required")
    if any(inputs.registry(app.context).snapshot()["counts"].values()):
        raise FrameRefusal("held_input")


class _Run:
    def __init__(self, app: CheckedTools, op: CheckedAction, guard: Rectangle, controls: tuple[Rectangle, ...],
                 tab: _Tab, data: dict[str, Any]) -> None:
        self.app = app
        self.token = op.token
        self.guard = guard
        self.timeout = op.timeout
        self.tab = tab
        self.frame = op.frame
        self.data = data
        self.controls = controls
        self.initial = op.frame.pixels

    def refresh(self, *, moved: bool = False) -> None:
        # Re-capture the same viewport, never re-bind to a new foreground
        # window, position, monitor generation, cursor or selected tab.
        frame, target = self.frame, self.app.target
        frame.check_age()
        target.check(frame)
        now = time.monotonic()
        pixels = target.capture(frame.region)
        target.check(frame)
        if target.cursor() != frame.cursor:
            raise FrameRefusal("cursor_moved")
        if any(not guard_pixels_match(box.crop(pixels), box.crop(self.initial)) for box in self.controls):
            self.data.update(guard_diagnostics(self.controls, self.initial, pixels))
            raise FrameRefusal("guard_changed")
        bounds = self.tab.bounds
        if moved or not same_pixels(bounds.crop(pixels), bounds.crop(frame.pixels)):
            self.tab.verify(pixels)
        frame.check_age()
        self.app.lease.check_expiry()
        self.frame = replace(frame, pixels=pixels, expires=now + FRAME_TTL)

    def step(self, scan: Scan) -> None:
        _authorize(self.app, self.token, False)
        if scan.cancelled:
            raise FrameRefusal("cancelled")
        self.refresh()

    def _input(self, receipt: dict[str, Any]) -> None:
        sent = receipt.get("input_sent", False)
        if sent is True or (sent is None and self.data["input_sent"] is False):
            self.data["input_sent"] = sent
        if receipt.get("pointer_moved"):
            self.data["pointer_moved"] = True
        if "guard_index" in receipt:
            self.data.update({key: receipt[key] for key in ("guard_index", "changed_pixels", "total_pixels",
                                                             "changed_ratio", "suspected_reason", "recoverable")})

    async def composition(self, scan: Scan, fingerprints: dict[str, str], phase: str) -> None:
        counts: Counter[str] = Counter()
        self.data[phase] = {"instance_count": 0, "fingerprint_counts": counts}
        for key, item in self.tab.current.items():
            await asyncio.sleep(0.01)
            with self.app.lease.operation():
                self.step(scan)
                op = CheckedAction(self.app.context, self.app.target, self.frame, self.token, self.timeout, {})
                try:
                    observed = sha256(read_confirmed(op, self.tab.slot(item).center, self.guard).encode()).hexdigest()
                finally:
                    self._input(op.data)
                self.frame = op.frame
                counts[observed] += 1
                self.data[phase]["instance_count"] += 1
                if observed != fingerprints[key]:
                    raise FrameRefusal("inventory_changed")
        # A change during the last copy must not be hidden by a successful
        # clipboard read, including on an already sorted or empty tab.
        with self.app.lease.operation():
            self.step(scan)
            self.data["last_confirmed_step"] = phase

    def move(self, scan: Scan, move: _Move, fingerprint: str, state: _Checkpoint) -> None:
        from winact_mcp.extensions.inventory import transfer

        source, dest, probe = move.regions(self.tab)
        receipt: dict[str, Any] = {"id": move.source.id, "index": len(scan.rows), "temporary": move.temporary,
                                   "operation_id": secrets.token_hex(16), "input_sent": False,
                                   "cursor_state": "unknown", "effect_verified": False, "last_confirmed_step": "none"}
        op = CheckedAction(self.app.context, self.app.target, self.frame, self.token, self.timeout, receipt)
        verified = False
        try:
            transfer(op, self.app.frames, mode="poe2", source=source, destination=dest,
                     empty_reference=move.reference, guard=self.guard, cursor_probe=probe,
                     expected_fingerprint=fingerprint)
            if not (receipt["effect_verified"] and receipt.get("source_confirmed")
                    and receipt.get("destination_confirmed") and receipt.get("cursor_verified")
                    and receipt["cursor_state"] == "empty" and receipt.get("fingerprint") == fingerprint):
                raise FrameRefusal("move_unverified")
            verified = True
        finally:
            self._input(receipt)
            if not verified:
                self.data["failed_move"] = receipt
                if "continuation_id" in receipt:
                    self.data["recovery"] = {
                        "mode": "recover", "frame_id": receipt["continuation_id"],
                        "source": source.model_dump(), "destination": dest.model_dump(),
                        "cursor_probe": probe.model_dump(), "empty_reference": move.reference.model_dump(),
                        "guard": self.guard.model_dump(), "expected_fingerprint": fingerprint,
                    }
            if verified or receipt["input_sent"] is not False or "continuation_id" in receipt:
                # Even an uncertain click cannot be replayed. Only a fresh scan
                # proving the completed destination may resume this checkpoint.
                self.tab.advance(move, state)
        self.app.move_journal.record(self.token, scan.frame_id, receipt)
        scan.rows.append({key: receipt[key] for key in ("index", "id", "temporary", "operation_id",
                                                       "source", "destination", "fingerprint")})
        self.data["last_confirmed_step"] = "move_verified"
        x, y = receipt["cursor_position"]
        self.frame = replace(self.frame, cursor=self.frame.screen((x, y)))
        self.refresh(moved=True)

    async def execute(self, scan: Scan, moves: list[_Move], fingerprints: dict[str, str], state: _Checkpoint) -> None:
        await self.composition(scan, fingerprints, "composition_before")
        for move in moves:
            await asyncio.sleep(0.01)
            with self.app.lease.operation():
                self.step(scan)
                self.move(scan, move, fingerprints[move.source.id], state)
        await self.composition(scan, fingerprints, "composition_after")
        if self.data["composition_before"] != self.data["composition_after"]:
            raise FrameRefusal("inventory_changed")
        self.data.update(effect_verified=True, composition_verified=True, last_confirmed_step="plan_verified")


class PlanExecutor:
    def __init__(self, app: CheckedTools) -> None:
        self.app = app
        self.checkpoint: _Checkpoint | None = None

    def inventory_move_journal(self, control_lease_token: str, offset: StrictInt = 0) -> ToolResultEnvelope:
        """Page through this lease's verified direct, recovery and planned PoE transfers, oldest first."""
        tool = "inventory_move_journal"
        with self.app.lease.operation():
            try:
                self.app._authorize(tool, control_lease_token)
                data = self.app.move_journal.page(control_lease_token, offset)
                return ToolResultEnvelope(tool=tool, status="ok", text=public_json(data), data=data)
            except FrameRefusal as exc:
                return ToolResultEnvelope(tool=tool, status="error", error=str(exc), text="{}")

    async def execute_inventory_plan(
        self, frame_id: str, grid: Grid, footprints: list[Footprint], sort_items: list[SortItem],
        empty_reference: Rectangle, guard: Rectangle, control_lease_token: str,
        dry_run: StrictBool = True, timeout_ms: StrictInt = 1000, resume_id: str | None = None,
        empty_cells: list[Cell] | None = None,
    ) -> ToolResultEnvelope:
        """Preview by default. Execute one tab only, with a confirmed SHA-256 fingerprint per instance.

        Provide the full original footprints, a known-empty grid cell, and an active-tab guard outside
        the grid. Optional empty_cells restrict destinations. Live mode overwrites the clipboard and
        clicks; cancel by frame_id. Resume with a fresh observation and the original plan arguments.
        A recovery receipt requires separate explicit recovery, never a second pickup.
        """
        app, token = self.app, control_lease_token
        data: dict[str, Any] = {"operation_id": frame_id, "dry_run": dry_run, "input_sent": False,
                                "effect_verified": False, "composition_verified": False,
                                "last_confirmed_step": "none", "replanned": resume_id is not None}
        consumed = False
        scan = None
        error = None
        try:
            with app.lease.operation():
                _authorize(app, token, dry_run)
                app.scans.require_idle()
                if not 0 <= timeout_ms <= 5000:
                    raise FrameRefusal("invalid_timeout")
                frame = app.frames.observation(frame_id)
                if not matches_process(frame.window.process):
                    raise FrameRefusal("unsupported_process")
                if not dry_run:
                    frame = app.frames.consume(frame_id, continuation=False)
                    consumed = True
                validation = plan_inventory(grid, footprints, empty_cells)
                if validation.error:
                    raise FrameRefusal(validation.error)
                fingerprints = {}
                for item in sort_items:
                    if item.fingerprint is None or not re.fullmatch(r"[0-9a-f]{64}", item.fingerprint):
                        raise FrameRefusal("fingerprint_required")
                    fingerprints[item.id] = item.fingerprint
                state = None
                if resume_id is not None:
                    state = self.checkpoint
                    if (state is None or time.monotonic() >= state.expires or not resume_id.isascii()
                            or not secrets.compare_digest(state.key, resume_id)):
                        raise FrameRefusal("plan_context_changed")
                op = CheckedAction(app.context, app.target, frame, token, timeout_ms, {})
                bounds = Rectangle(left=grid.left, top=grid.top, width=grid.width, height=grid.height)
                controls = tuple(box for box in ScanGuard(op, guard).controls if not box.overlaps(bounds))
                # Unlike a read-only scan, our grid is expected to change. Bind
                # the fixed surroundings and re-prove the contents separately.
                context = sha256(repr((frame.window, frame.region, controls, grid, footprints, sort_items,
                                       empty_reference, empty_cells, app._poe2_allow_ownerless)).encode())
                for box in controls:
                    context.update(box.crop(frame.pixels).tobytes())
                if state is not None and state.context != context.digest():
                    raise FrameRefusal("plan_context_changed")
                tab = _Tab(grid, frame, footprints, empty_reference, guard, state)
                run = _Run(app, op, guard, controls, tab, data)
                sort, moves = tab.plan(footprints, empty_cells, sort_items)
                run.refresh()
                data.update(move_count=len(moves), moved_items=sort["moved_items"], last_confirmed_step="grid_checked")
                if dry_run:
                    data["sort"] = sort
                else:
                    state = state or _Checkpoint(context.digest(), _empty_digest(tab.empty))
                    self.checkpoint = state
                    data["resume_id"] = state.key
                    scan = app.scans.begin(frame_id, token, _TOOL, len(moves))
            if scan is not None and state is not None:
                with ocr_session():
                    await run.execute(scan, moves, fingerprints, state)
                self.checkpoint = None
                del data["resume_id"]
        except asyncio.CancelledError:
            error = "cancelled"
            raise
        except FrameRefusal as exc:
            error = str(exc)
        except ControlLeaseExpiredError:
            error = "control_lease_expired"
        except Exception:
            error = "operation_unavailable"
        finally:
            if consumed:
                with app.lease.operation():
                    if scan is not None:
                        if self.checkpoint is not None:
                            self.checkpoint.expires = time.monotonic() + 300
                        data.update(scan.progress())
                        scan.details = {**data, "operation_error": error}
                        app.scans.finish(scan)
                    app.history.record(frame_id, token, _TOOL, data, error)
        return ToolResultEnvelope(tool=_TOOL, status="error" if error else "ok", error=error,
                                  data=data, text=public_json(data))
