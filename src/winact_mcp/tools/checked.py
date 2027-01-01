"""Opt-in operations on short-lived, foreground-bound observations."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
import secrets
import time
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool, StrictInt

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core import gestures, input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.effect import EffectSpace, EffectWatch
from winact_mcp.core.frame_images import comparison_sheet, crop_sheet, validate_named_regions
from winact_mcp.core.frame_target import GuardChanged, same_pixels
from winact_mcp.core.region_capture import NamedRegion
from winact_mcp.core.scan import (
    ScanPoint, clear_hover, hover_layout, layout_digest, revalidate_hover, revalidate_series, scan_point, validate_scan,
)
from winact_mcp.core.scan_guard import ScanGuard, clear_initial_card
from winact_mcp.core.sequence import (
    Actions, Button, Direction, Duration, ExpectedTransition, Interval, Method, Position, Steps, Text, execute_sequence,
)
from winact_mcp.extensions.cursor import EquipmentCursorMotion, GemMotion
from winact_mcp.extensions.cursor_calibration import CursorCalibrations, EmptyCursorCalibration, EmptyCursorCheck
from winact_mcp.extensions.gem_socket import SupportSocket, skill_reader, support_socket_evidence
from winact_mcp.extensions.equipment_motion import EquipmentMotion, RecoveryIdentity
from winact_mcp.extensions.inventory_panel import StashBinding, StashCell, bind_stash, recheck_stash
from winact_mcp.extensions.transfer_background import EmptyPositions
from winact_mcp.schemas import ImageToolResultEnvelope, ToolResultEnvelope, full_response
from winact_mcp.state.control_state import ControlLeaseExpiredError, LeaseActivity
from winact_mcp.state.frames import FRAME_TTL, Frame, FrameRefusal, Rectangle
from winact_mcp.state.move_journal import MoveJournal
from winact_mcp.state.scan_results import Checkpoint, Scan
from winact_mcp.tools.checked_images import (
    ImageFormat, Quality, _TARGET_FAILURES, _capture_metadata, _frame_remaining_ms, _image, _whole_frame,
)
from winact_mcp.tools.checked_observation import ObservationTools
from winact_mcp.tools.checked_operations import OperationTools
from winact_mcp.tools.checked_session import CheckedSession
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.inventory_diff import InventoryDiff
from winact_mcp.tools.observe import _json

ModifierDwell = Annotated[StrictInt, Field(ge=0, le=gestures.MAX_MODIFIER_DWELL_MS)]
PageLimit = Annotated[StrictInt, Field(ge=1, le=50)]
AutoLease = Annotated[StrictBool, Field(description=(
    "Renew this lease while the checked scan remains active, and release it on success, cancellation or refusal."
))]
ResumeHover = Annotated[str, Field(description="Resume a hover scan with a fresh frame from the same unchanged layout.")]
RetryHover = Annotated[StrictBool, Field(description="With resume_id, hover only previously unconfirmed points.")]
ReturnRegions = Annotated[list[NamedRegion], Field(min_length=1, max_length=16, description=(
    "Named window-relative result crops to transmit after input. Implies return_frame."
))]
CompareRegions = Annotated[StrictBool, Field(description=(
    "Return a side-by-side before/after comparison for return_regions; before uses the original observed frame."
))]
Settle = Annotated[StrictInt, Field(ge=0, le=5000, description=(
    "Milliseconds to wait after input before collecting a result frame; the target and cursor must remain stable."
))]
IdOnly = Annotated[StrictBool, Field(description="Issue a fresh guarded result frame ID without transmitting pixels.")]


def _summary(row: dict[str, Any], *, omit_text: bool) -> dict[str, Any]:
    if "item" not in row:
        if omit_text and "raw_text" in row:
            return {k: v for k, v in row.items() if k != "raw_text"}
        return row
    item = {k: v for k, v in row["item"].items() if k not in {"properties", "requirements"} and v is not None}
    summary = {**row, "item": item}
    if omit_text:
        summary.pop("text", None)
    return summary


def _save_details(scan: Scan, data: dict[str, Any], error: str | None) -> None:
    # Keep the full receipt in the same expiring slot as the rows, not in operation history.
    scan.details = {**data, "frame_id": scan.frame_id, "tool": scan.tool, "operation_error": error}
    receipt = data.get("action_receipt")
    if receipt and not error and receipt["status"] == "COMPLETED" and not full_response.get():
        cleanup = receipt["cleanup"]
        if cleanup.get("status") == "ok" and not cleanup["remaining_count"]:
            data["action_receipt"] = {**receipt, "cleanup": {"status": "ok", "remaining_count": 0}}
            del data["action_receipt"]["cadence"]


class _Checked(CheckedSession):
    def __init__(self, context: ToolContext, *, compact: bool, poe2: bool = False) -> None:
        super().__init__(context)
        self.poe2 = poe2
        self.compact = compact
        self._poe2_allow_ownerless = not context.config.get("poe2_require_clipboard_owner", False)
        self.grid_changes: Any = None
        self.move_journal = MoveJournal()
        self.inventory = InventoryDiff()
        self.cursor_calibrations = CursorCalibrations(self.frames, self.target, self.lease)

    async def _scan(self, tool: str, frame_id: str, token: str, points: list[ScanPoint],
                    guard: Rectangle, timeout: int, delay: int, columns: int, images: bool,
                    allow_ownerless: bool = False, start_index: int = 0, guards: list[Rectangle] | None = None,
                    resume_id: str | None = None, retry_only: bool = False,
                    compact: bool = False, guard_mode: GuardMode = "strict",
                    require_tooltip_match: bool = True, limit: int = 20,
                    auto_lease: bool = False, reuse_points: bool = False) -> ImageToolResultEnvelope:
        scan: Scan | None = None
        op: CheckedAction | None = None
        activity: LeaseActivity | None = None
        error = None
        sheet = None
        data: dict[str, Any] = {"input_sent": False, "guard_mode": guard_mode,
                                "last_confirmed_step": "none", "effect_verified": False}
        try:
            with self.lease.operation():
                self._authorize(tool, token)
                self.scans.require_idle()
                frame = self.frames.consume(frame_id, continuation=False)
                self._authorize("screenshot", token)
                op = CheckedAction(self.context, self.target, frame, token, timeout, data)
                op.check_frame_state()
                if reuse_points:
                    if points or not resume_id or guard_mode != "strict":
                        raise FrameRefusal("invalid_scan_options")
                    points = self.scans.saved_points(resume_id, token)
                elif tool == "inspect_many" and not points and resume_id:
                    data.update(reason="missing_reuse_points", guidance=(
                        "Use the full point list or reuse_points=true with strict guards and the same lease. "
                        "If already supplied, reconnect and refresh tools/list. Observe a fresh frame."
                    ))
                    raise FrameRefusal("invalid_scan_points")
                validate_scan(frame, points, guard, delay, columns,
                              limit=576 if tool == "inspect_many" else 20, start_index=start_index)
                if not 0 <= timeout <= 5000:
                    raise FrameRefusal("invalid_timeout")
                active_guard: Rectangle | ScanGuard = guard
                if retry_only and resume_id is None:
                    raise FrameRefusal("resume_required")
                if tool == "inspect_many":
                    from winact_mcp.extensions import poe2

                    if not poe2.matches_process(frame.window.process):
                        raise FrameRefusal("unsupported_process")
                    self._authorize("get_clipboard", token)
                    active_guard = ScanGuard(op, guard, guards, guard_mode=guard_mode,
                                             require_tooltip_match=require_tooltip_match)
                initial_occlusions: tuple[Rectangle, ...] = ()
                if guard_mode == "strict" and resume_id is None:
                    if any(inputs.registry(self.context).snapshot()["counts"].values()):
                        raise FrameRefusal("held_input")
                    tracker = active_guard if isinstance(active_guard, ScanGuard) else None
                    initial_occlusions = clear_initial_card(op, tracker.explicit if tracker else (guard,),
                                                            tuple(p.point for p in points), tracker)
                    if initial_occlusions:
                        data["initial_tooltip_cleared"] = True
                        if isinstance(active_guard, ScanGuard):
                            active_guard = ScanGuard(op, guard, guards, guard_mode=guard_mode,
                                                     require_tooltip_match=require_tooltip_match)
                if isinstance(active_guard, ScanGuard):
                    layout = layout_digest(op.frame, points, active_guard, allow_ownerless)
                else:
                    layout = hover_layout(op.frame, points, guard, guard_mode, token)
                if resume_id is not None:
                    if tool == "hover_scan" and guard_mode != "strict":
                        raise FrameRefusal("strict_guard_required")
                    state = self.scans.resume(resume_id, layout)
                    if start_index not in (0, state.next_index):
                        raise FrameRefusal("invalid_scan_points")
                    if isinstance(active_guard, ScanGuard):
                        revalidate_series(op, points, active_guard, allow_ownerless, layout)
                    else:
                        revalidate_hover(op, points, guard, guard_mode, layout)
                else:
                    state = Checkpoint(layout, start_index)
                indices = state.page(len(points), retry_only, limit)
                if not indices and (retry_only or not state.confirmed):
                    raise FrameRefusal("no_pending_points")
                page = [points[i] for i in indices]
                transfer_targets = {}
                same_frame_targets = {}
                if guard_mode == "strict" and isinstance(active_guard, ScanGuard):
                    transfer_targets = self.inventory.inspection_targets(
                        self.target, op.frame, token, points, active_guard.explicit,
                    )
                    same_frame_targets = self.inventory.same_frame_inspection_targets(
                        frame_id, page, active_guard.explicit,
                    )
                    if same_frame_targets:
                        active_guard.inventory_reference = frame.pixels
                if auto_lease and page:
                    if any(inputs.registry(self.context).snapshot()["counts"].values()):
                        raise FrameRefusal("held_input")
                    current = op.frame
                    self.target.validate(current, (), (current.screen(page[0].point),), current.cursor, {})
                    activity = self.lease.begin_activity(token)
                    data.update(self.lease.pulse_activity(activity))
                scan = self.scans.begin(frame_id, token, tool, len(points))
                scan.start_index = indices[0] if indices else state.next_index
                scan.checkpoint = state
                scan.texts = state.texts
                scan.observations = state.observations
                scan.strict = guard_mode == "strict"
                if scan.strict and tool == "inspect_many":
                    scan.points = points
                scan.controls = active_guard.explicit if isinstance(active_guard, ScanGuard) else (guard,)
                scan.initial_occlusions = initial_occlusions

            for index, point in enumerate(page):
                # No thread-affine capture backend or held input crosses a worker boundary.
                if index:
                    await asyncio.sleep(0.01)
                with self.lease.operation():
                    self._authorize(tool, token)
                    self._authorize("screenshot", token)
                    if scan.cancelled:
                        raise FrameRefusal("cancelled")
                    if any(inputs.registry(self.context).snapshot()["counts"].values()):
                        raise FrameRefusal("held_input")
                    op.frame.check_age()
                    if activity is not None:
                        self.target.validate(op.frame, (), (op.frame.screen(point.point),), op.frame.cursor, {})
                        warning = data.get("lease_warning", False)
                        data.update(self.lease.pulse_activity(activity))
                        data["lease_warning"] |= warning
                    elif 0 < self.lease.remaining_ms() <= 5000:
                        data["lease_warning"] = True
                    if index and op.frame.expires - time.monotonic() < 10:
                        # Refresh only private, already-consumed evidence.
                        if isinstance(active_guard, ScanGuard):
                            active_guard.park()
                            revalidate_series(op, points, active_guard, allow_ownerless, layout)
                        else:
                            clear_hover(op, scan, guard, guard_mode)
                            revalidate_hover(op, points, guard, guard_mode, layout)
                        op.frame = replace(op.frame, expires=time.monotonic() + FRAME_TTL)
                    transfer_target = transfer_targets.get(point.id)
                    candidates = same_frame_targets.get(point.id)
                    if isinstance(active_guard, ScanGuard):
                        active_guard.inventory_footprint = transfer_target[1] if transfer_target else None
                        active_guard.inventory_candidates = candidates
                    scan_point(op, scan, point, active_guard, point_index=indices[index], images=images, delay=delay,
                               allow_ownerless=allow_ownerless, compact=compact, guard_mode=guard_mode)
                    row = scan.rows[-1]
                    row["index"] = indices[index]
                    state.advance(indices[index], row)
                    if row["usable"] and (transfer_target or candidates):
                        linked = {key for ids in (candidates or {}).values() for key in ids}
                        if transfer_target is not None:
                            linked.add(transfer_target[0])
                        scan.inventory_evidence[point.id] = linked
            more = state.next_index < len(points)
            data["effect_verified"] = bool(scan.rows) and all(row["status"] == "ok" for row in scan.rows)
            data["last_confirmed_step"] = ("page_completed" if more else "scan_completed") if page else "layout_verified"
        except asyncio.CancelledError:
            error = "cancelled"
            raise
        except FrameRefusal as exc:
            error = str(exc)
            if op is not None:
                op.record_target_change(exc, op.delivery_stage())
        except ControlLeaseExpiredError:
            error = "control_lease_expired"
        except Exception:
            error = "operation_unavailable"
        finally:
            with self.lease.operation():
                if error == "stale_frame" and "frame_invalid_reason" not in data:
                    data["frame_invalid_reason"] = self.frames.invalid_reason(frame_id)
                if error in _TARGET_FAILURES:
                    self.frames.discard(reason=error)
                if activity is not None:
                    data.update(self.lease.finish_activity(activity))
                    if data["lease_released"]:
                        data["lease_ms"] = 0
                    elif error is None and data.get("lease_release_reason") == "cleanup_incomplete":
                        error = "control_lease_not_released"
                if scan:
                    if scan.strict and self.archive.root is not None:
                        data["archive_status"] = self.archive.save(scan, frame, error=error)
                    data.update(scan.progress())
                    data.update(scan.series())
                    if self.compact or compact:
                        _save_details(scan, data, error)
                    summarize = compact or (self.compact and not full_response.get())
                    data["results"] = ([_summary(row, omit_text=compact) for row in scan.rows]
                                       if summarize and tool == "inspect_many" else scan.rows)
                    self.scans.finish(scan)
                    self.history.record(frame_id, token, tool, data, error)
        if scan and tool == "inspect_many" and scan.rows and not compact and (images or scan.images):
            from winact_mcp.core.tooltip import contact_sheet

            sheet = contact_sheet([(point.id, scan.images.get(f"image:{point.id}")) for point in page], columns)
        elif scan and scan.images:
            # Confirmed OCR rows already have their answer. Only unresolved
            # rows need visual evidence, including gaps for missing cards.
            entries = [(row["id"], scan.images.get(row.get("image_ref", "")))
                       for row in scan.rows if not row["usable"] or "image_ref" in row]
            if len(entries) == 1:
                sheet = entries[0][1]
            else:
                from winact_mcp.core.tooltip import contact_sheet

                sheet = contact_sheet(entries, columns)
        return _image(tool, data, sheet, error)

    async def inspect_many(self, frame_id: str, points: list[ScanPoint], guard: Rectangle,
                           control_lease_token: str, timeout_ms: StrictInt = 800,
                           capture_tooltips: StrictBool = False, delay_ms: StrictInt = 250,
                           columns: StrictInt = 3, allow_ownerless: StrictBool = True,
                           start_index: StrictInt = 0, guards: list[Rectangle] | None = None,
                           resume_id: str | None = None, retry_only: StrictBool = False,
                           compact: StrictBool = False, guard_mode: GuardMode = "strict",
                           require_tooltip_match: StrictBool = True, limit: PageLimit = 20,
                           auto_lease: AutoLease = False,
                           reuse_points: Annotated[StrictBool, Field(description=(
                               "With points=[] and resume_id, reuse the ordered points under the same lease and strict guards."
                           ))] = False) -> ImageToolResultEnvelope:
        from winact_mcp.core.item_evidence import ocr_session

        with ocr_session():
            return await self._scan("inspect_many", frame_id, control_lease_token, points, guard,
                                    timeout_ms, delay_ms, columns, capture_tooltips,
                                    self._poe2_allow_ownerless and allow_ownerless, start_index,
                                    guards, resume_id, retry_only, compact, guard_mode, require_tooltip_match, limit,
                                    auto_lease, reuse_points)

    async def hover_scan(self, frame_id: str, points: list[ScanPoint], guard: Rectangle,
                         control_lease_token: str, timeout_ms: StrictInt = 1500,
                         delay_ms: StrictInt = 250, columns: StrictInt = 3,
                         guard_mode: GuardMode = "strict", resume_id: ResumeHover | None = None,
                         retry_only: RetryHover = False, auto_lease: AutoLease = False) -> ImageToolResultEnvelope:
        from winact_mcp.core.item_evidence import ocr_session

        with ocr_session():
            return await self._scan("hover_scan", frame_id, control_lease_token, points, guard,
                                    timeout_ms, delay_ms, columns, True, guard_mode=guard_mode,
                                    resume_id=resume_id, retry_only=retry_only, auto_lease=auto_lease)

    def grid_scan(self, frame_id: str, region: Rectangle | None = None, size: StrictInt | None = None,
                  empty_reference: Rectangle | None = None,
                  outline_rgb: tuple[StrictInt, StrictInt, StrictInt] | None = None,
                  rows: StrictInt | None = None, track_changes: StrictBool = False,
                  since_id: str | None = None) -> ToolResultEnvelope:
        from winact_mcp.extensions.grid_calibration import calibrate
        from winact_mcp.extensions.grid_vision import GridChanges, geometry, scan_grid

        tool = "grid_scan"
        with self.lease.operation():
            try:
                if not self.context.check_policy(tool, {}):
                    raise FrameRefusal("policy_denied")
                frame = self.frames.observation(frame_id)
                self.target.check_state(frame)
                if region is None:
                    if rows is not None:
                        raise FrameRefusal("invalid_grid_size")
                    region, size = calibrate(frame.pixels, size)
                elif size is None:
                    raise FrameRefusal("invalid_grid_size")
                region.crop(frame.pixels)
                if empty_reference is None and outline_rgb is None:
                    data = geometry(region, size, rows)
                elif empty_reference is not None:
                    data = scan_grid(frame.pixels, region, size, empty_reference, outline_rgb, rows)
                else:
                    raise FrameRefusal("incomplete_grid_evidence")
                if track_changes or since_id is not None:
                    if self.grid_changes is None:
                        self.grid_changes = GridChanges()
                    self.grid_changes.compare(frame, region, size, rows, data, since_id)
                frame.check_age()
                return ToolResultEnvelope(tool=tool, status="ok", text=_json(data), data=data)
            except FrameRefusal as exc:
                data = {"guard_check": exc.detail} if isinstance(exc, GuardChanged) else {}
                return ToolResultEnvelope(tool=tool, status="error", error=str(exc), text=_json(data), data=data)

    def inventory_diff(
        self,
        frame_id: Annotated[str, Field(description="Current unused observation; observes only, never sends input.")] | None = None,
        region: Annotated[Rectangle, Field(description="Frame-relative grid; omit to calibrate a square stash.")] | None = None,
        size: Annotated[StrictInt, Field(description="Number of grid columns.")] | None = None,
        rows: Annotated[StrictInt, Field(description="Number of grid rows; defaults to size.")] | None = None,
        empty_reference: Annotated[Rectangle, Field(description="Verified empty cell of this grid.")] | None = None,
        outline_rgb: Annotated[tuple[StrictInt, StrictInt, StrictInt], Field(
            description="Color of complete item outlines used to distinguish individual footprints.")] | None = None,
        tab_guard: Annotated[Rectangle, Field(description="Stable evidence of the selected tab, outside its grid.")] | None = None,
        previous_id: Annotated[str, Field(description="Earlier inventory snapshot ID for this tab.")] | None = None,
        snapshot_id: Annotated[str, Field(description="Current snapshot ID when attaching a finished inspect_many scan.")] | None = None,
        inspection_operation_id: Annotated[str, Field(
            description="Live inspect_many operation using this frame, inspect_points and tab_guard as a guard.")] | None = None,
        control_lease_token: Annotated[str, Field(description="Current lease token for attaching copies or transfer evidence.")] | None = None,
        bind_transfer: Annotated[StrictBool, Field(
            description="Bind this capture to the current lease for transfer reconciliation.")] = False,
        transfer: Annotated[InventoryDiff.Transfer, Field(
            description="Read-only reconciliation of two lease-bound snapshots per panel and a live cursor check.")] | None = None,
        summary: Annotated[StrictBool, Field(
            description="Return compact visual counts, changes and inspect points. Use on capture and attachment; not for transfer.")] = False,
    ) -> ToolResultEnvelope:
        from winact_mcp.extensions.grid_calibration import calibrate

        tool = "inventory_diff"
        with self.lease.operation():
            try:
                if not all(self.context.check_policy(name, {}) for name in (tool, "grid_scan", "screenshot")):
                    raise FrameRefusal("policy_denied")
                if summary and (bind_transfer or transfer is not None):
                    raise FrameRefusal("invalid_inventory_evidence")
                if transfer is not None:
                    if bind_transfer or any(value is not None for value in (
                            frame_id, region, size, rows, empty_reference, outline_rgb, tab_guard, previous_id,
                            snapshot_id, inspection_operation_id)):
                        raise FrameRefusal("invalid_inventory_evidence")
                    token = control_lease_token or ""
                    self._authorize(tool, token)
                    self._authorize("get_clipboard", token)
                    data = self.inventory.reconcile(transfer, token, self.target)
                    self.lease.check_expiry()
                elif snapshot_id is not None:
                    if (bind_transfer or any(value is not None for value in (
                            frame_id, region, size, rows, empty_reference, outline_rgb, tab_guard, previous_id))
                            or inspection_operation_id is None):
                        raise FrameRefusal("invalid_inventory_evidence")
                    token = control_lease_token or ""
                    self._authorize(tool, token)
                    self._authorize("inspect_many", token)
                    self._authorize("get_clipboard", token)
                    scan = self.scans.find(inspection_operation_id, token)
                    if scan is None:
                        raise FrameRefusal("scan_not_available")
                    data = self.inventory.attach(snapshot_id, scan, summary=summary)
                else:
                    if frame_id is None or empty_reference is None or tab_guard is None or inspection_operation_id is not None:
                        raise FrameRefusal("incomplete_grid_evidence")
                    frame = self.frames.observation(frame_id)
                    self.target.check_state(frame)
                    if region is None:
                        if rows is not None:
                            raise FrameRefusal("invalid_grid_size")
                        region, size = calibrate(frame.pixels, size)
                    elif size is None:
                        raise FrameRefusal("invalid_grid_size")
                    token = None
                    if bind_transfer:
                        token = control_lease_token or ""
                        self._authorize(tool, token)
                        self.target.validate(frame, (region, tab_guard, empty_reference), (), frame.cursor, {})
                        self.lease.check_expiry()
                    data = self.inventory.capture(frame_id, frame, region, size, rows, empty_reference, outline_rgb,
                                                  tab_guard, previous_id, token=token, summary=summary)
                return ToolResultEnvelope(tool=tool, status="ok", text=_json(data), data=data)
            except (FrameRefusal, ControlLeaseExpiredError) as exc:
                reason = str(exc) if isinstance(exc, FrameRefusal) else "control_lease_expired"
                data = {"guard_check": exc.detail} if isinstance(exc, GuardChanged) else {}
                return ToolResultEnvelope(tool=tool, status="error", error=reason, text=_json(data), data=data)

    def pan_checked(self, frame_id: str, start: tuple[StrictInt, StrictInt], end: tuple[StrictInt, StrictInt],
                    guard: Rectangle, landmarks: list[Rectangle], control_lease_token: str,
                    timeout_ms: StrictInt = 1000) -> ImageToolResultEnvelope:
        from winact_mcp.core.pan import pan

        return self._run(
            "pan_checked", frame_id, control_lease_token, timeout_ms,
            lambda op: pan(op, self.frames, start, end, guard, landmarks),
        )

    def _run(self, tool: str, frame_id: str, token: str, timeout: int,
             action: Callable[[CheckedAction], None], *, continuation: Literal["place", "recover"] | None = None,
             return_frame: bool = False, compact: bool = False, image_format: ImageFormat = "png",
             jpeg_quality: int = 85, return_regions: list[NamedRegion] | None = None,
             settle_ms: int = 0, id_only: bool = False, panel_guard: Rectangle | None = None,
             expected_transition: ExpectedTransition | None = None, compare_regions: bool = False,
             require_lease_observation: bool = False, argument_error: str | None = None,
             before_consume: Callable[[Frame], None] | None = None,
             **initial: Any) -> ImageToolResultEnvelope:
        data = {"operation_id": secrets.token_hex(16), "input_sent": False,
                "effect_verified": False, "last_confirmed_step": "none", **initial}
        error = None
        op = None
        consumed = False
        inspection_generation = None
        if compare_regions:
            data["evidence_pair"] = {
                "operation_id": data["operation_id"], "status": "unavailable", "reason": "after_unavailable",
            }
        return_frame = return_frame or return_regions is not None or id_only or settle_ms > 0
        with self.lease.operation():
            try:
                self._authorize(tool, token)
                self.scans.require_idle()
                if argument_error is not None:
                    raise FrameRefusal(argument_error)
                if require_lease_observation:
                    generation = self.lease.active_generation(token)
                    if generation is None:
                        raise FrameRefusal("control_lease_required")
                    try:
                        self.frames.observation(frame_id, lease_generation=generation)
                    except FrameRefusal as exc:
                        if str(exc) == "cursor_calibration_frame_lease_mismatch":
                            raise FrameRefusal("transfer_background_lease_mismatch") from exc
                        raise
                candidate = self.frames.inspect(frame_id, token) if before_consume is not None else None
                if before_consume is not None and candidate is not None:
                    before_consume(candidate)
                if not 0 <= timeout <= 5000:
                    raise FrameRefusal("invalid_timeout")
                if any(inputs.registry(self.context).snapshot()["counts"].values()):
                    raise FrameRefusal("held_input")
                resuming = continuation is not None and candidate is not None and candidate.pending is not None
                if resuming and candidate is not None:
                    # Recover re-establishes present cursor evidence. Explicit
                    # place still requires the pointer saved at pickup.
                    checked = replace(candidate, cursor=self.target.cursor()) if continuation == "recover" else candidate
                    op = CheckedAction(self.context, self.target, checked, token, timeout, data)
                    op.check_frame_state()
                if tool == "inspect_item" and data.get("guard_mode") != "off":
                    generation = self.lease.active_generation(token)
                    if generation is not None:
                        try:
                            self.frames.observation(frame_id, lease_generation=generation)
                        except FrameRefusal:
                            pass  # Ordinary inspect stays available, without a motion binding.
                        else:
                            inspection_generation = generation
                frame = self.frames.consume(frame_id, continuation=continuation is not None, token=token)
                consumed = True
                if op is None:
                    op = CheckedAction(self.context, self.target, frame, token, timeout, data)
                if expected_transition is not None and data.get("guard_mode") == "off":
                    raise FrameRefusal("transition_requires_guard")
                if compare_regions and (not return_regions or id_only):
                    raise FrameRefusal("comparison_requires_return_regions")
                scope = frame.region
                crops: list[tuple[str, Rectangle]] = []
                if return_frame:
                    self._authorize("observe", token)
                    self._authorize("screenshot", token)
                    scope, crops = self._result_scope(frame, return_regions, paired=compare_regions)
                if not resuming:
                    op.check_frame_state()
                before_failure = self._pair_before(frame, scope, crops) if compare_regions else None
                action(op)
                if expected_transition is not None:
                    raise FrameRefusal("target_transition_not_observed")
                if return_frame:
                    self._attach_result_frame(op, frame, scope, crops, settle_ms, id_only or compact, panel_guard,
                                              compare_regions=compare_regions, before_failure=before_failure)
            except FrameRefusal as exc:
                error = str(exc)
                if op is not None:
                    op.record_target_change(exc, op.delivery_stage())
            except ControlLeaseExpiredError:
                error = "control_lease_expired"
            except Exception:
                error = "operation_unavailable"
            if op is not None and expected_transition is not None:
                expected_transition.verify(op)
                data["task_result"] = (data["transition_verification"]["status"]
                                       if data["input_sent"] is not False else "not_checked")
                if data["task_result"] == "verified":
                    data["transition_outcome"] = "expected_destination_verified"
            if error is not None:
                if data.get("target_transition", {}).get("focus_lost"):
                    data.setdefault("transition_outcome", "focus_lost")
                data.setdefault("stopped_at", op.delivery_stage() if op is not None else "preflight")
                if data["input_sent"] is not False or data.get("clipboard_written"):
                    data["retry_guidance"] = "observe_outcome_before_any_further_input"
                else:
                    data["retry_guidance"] = "reobserve_and_revalidate_target"
                if return_frame:
                    data["result_frame_status"] = "not_captured"
            if error == "stale_frame" and "frame_invalid_reason" not in data:
                data["frame_invalid_reason"] = "expired" if consumed else self.frames.invalid_reason(frame_id)
                if data["frame_invalid_reason"] == "expired":
                    data["source_expires_in_ms"] = 0
            if error in _TARGET_FAILURES:
                self.frames.discard(reason=error)
            # A stale replay or wrong owner must never overwrite the original receipt.
            if consumed:
                data["source_expires_in_ms"] = _frame_remaining_ms(frame)
                self.history.record(frame_id, token, tool, data, error)
                if tool == "move_verified" and not error and data.get("mode") in ("poe2", "recover"):
                    self.move_journal.record(token, frame_id, data)
                if tool == "inspect_item":
                    scan = self.scans.begin(frame_id, token, tool, 1)
                    scan.operation_id = data["operation_id"]
                    if "text_ref" in data:
                        if error is None and inspection_generation is not None:
                            self.scans.keep_inspection(frame_id, inspection_generation, frame, data)
                        scan.texts[data["text_ref"]] = data["text"]
                        scan.rows.append(data.copy())
                        if data["guard_mode"] == "strict" and self.archive.root is not None:
                            data["archive_status"] = self.archive.save(scan, frame, error=error)
                            if "history_ref" in scan.rows[0]:
                                data["history_ref"] = scan.rows[0]["history_ref"]
                    _save_details(scan, data, error)
                    self.scans.finish(scan)
        show_evidence = (data.get("evidence_pair", {}).get("status") == "captured"
                         or (not compact and (return_frame or not self.compact or error or not data["effect_verified"])
                             and (not id_only or error is not None)))
        if compact:
            data = _summary(data, omit_text=True)
            data.pop("action_receipt", None)
            for step in data.get("steps", []):
                step.pop("action_receipt", None)
        thumbnail = op.guard_image() if op and error == "guard_changed" else None
        pixels = thumbnail if thumbnail is not None else op.last if op and show_evidence else None
        return _image(tool, data, pixels, error,
                      image_format="png" if thumbnail is not None or return_regions else image_format,
                      jpeg_quality=jpeg_quality)

    def _result_scope(self, frame: Frame, regions: list[NamedRegion] | None, *, paired: bool
                      ) -> tuple[CaptureRegion, list[tuple[str, Rectangle]]]:
        if regions is None:
            return frame.region, []
        validate_named_regions(regions, paired=paired)
        scope = self.target.result_scope(frame, list(regions))
        dx = frame.window.bounds.left - scope.left
        dy = frame.window.bounds.top - scope.top
        crops = [(r.id, Rectangle(left=r.left + dx, top=r.top + dy, width=r.width, height=r.height)) for r in regions]
        return scope, crops

    @staticmethod
    def _pair_bounds(scope: CaptureRegion, crops: list[tuple[str, Rectangle]]) -> tuple[CaptureRegion, ...]:
        return tuple(CaptureRegion(scope.left + r.left, scope.top + r.top, r.width, r.height) for _, r in crops)

    def _pair_before(self, frame: Frame, scope: CaptureRegion, crops: list[tuple[str, Rectangle]]) -> str | None:
        regions = self._pair_bounds(scope, crops)
        old = frame.region
        left, top = min(r.left for r in regions), min(r.top for r in regions)
        right = max(r.left + r.width for r in regions)
        bottom = max(r.top + r.height for r in regions)
        if (left < old.left or top < old.top or right > old.left + old.width or bottom > old.top + old.height):
            return "before_not_comparable"
        failure = self.target.regions_unoccluded(frame, regions)
        if failure is not None:
            return f"before_{failure}"
        # Check the original observation against a newly ownership-checked
        # capture. A clear Z-order now cannot certify old foreign pixels.
        try:
            current = self.target.capture(CaptureRegion(left, top, right - left, bottom - top))
        except (OSError, FrameRefusal):
            return "before_capture_unavailable"
        failure = self.target.regions_unoccluded(frame, regions)
        if failure is not None:
            return f"before_{failure}"
        frame.check_age()
        self.lease.check_expiry()
        for r in regions:
            x, y = r.left - left, r.top - top
            original_x, original_y = r.left - old.left, r.top - old.top
            if not same_pixels(
                current[y:y + r.height, x:x + r.width],
                frame.pixels[original_y:original_y + r.height, original_x:original_x + r.width],
            ):
                return "before_changed"
        return None

    def _attach_result_frame(self, op: CheckedAction, original: Frame, scope: CaptureRegion,
                             crops: list[tuple[str, Rectangle]], settle_ms: int, hide: bool,
                             panel_guard: Rectangle | None, *, compare_regions: bool,
                             before_failure: str | None) -> None:
        try:
            regions = tuple(r for _, r in crops)
            failure = before_failure
            check_pair = compare_regions and failure is None and op.data["input_sent"] is True
            projected = self._pair_bounds(scope, crops) if check_pair else ()

            def check_evidence() -> None:
                nonlocal failure
                if failure is None:
                    reason = self.target.regions_unoccluded(original, projected)
                    if reason is not None:
                        failure = f"after_{reason}"

            fresh = op.result_frame(scope, settle_ms, regions, check_evidence=check_evidence if check_pair else None)
            guards = original.guards + ((panel_guard,) if panel_guard is not None else ())
            dx, dy = original.region.left - scope.left, original.region.top - scope.top
            if guards and (dx or dy):
                guards = tuple(Rectangle(left=r.left + dx, top=r.top + dy, width=r.width, height=r.height)
                               for r in guards)
            fresh = replace(fresh, guards=guards or regions or (_whole_frame(fresh),),
                            required_guard_count=original.required_guard_count)
            details = _capture_metadata(fresh)
            pixels = None
            comparison = None
            if check_pair and failure is None:
                comparison = comparison_sheet(original, fresh, crops)
            if comparison is not None:
                pairs, pixels = comparison
                details["evidence_pair"] = {
                    "operation_id": op.data["operation_id"], "status": "captured", "actionable": False,
                    "regions": pairs,
                }
            else:
                if compare_regions:
                    op.data["evidence_pair"]["reason"] = (
                        failure or "before_not_comparable" if op.data["input_sent"] is True else "input_not_sent"
                    )
                if not hide:
                    if crops:
                        details["regions"], pixels = crop_sheet(fresh, crops)
                    else:
                        pixels = fresh.pixels
            key = self.frames.issue(fresh, retain_image=not crops)
            if not crops:
                details["image_ref"] = self.frames.image_ref(key)
            op.data.update(details, frame_id=key, result_frame_status="captured")
            op.last = pixels
        except ControlLeaseExpiredError:
            op.data["result_frame_status"] = "control_lease_expired"
        except FrameRefusal as exc:
            if str(exc) in _TARGET_FAILURES:
                self.frames.discard(reason=str(exc))
            op.data["result_frame_status"] = str(exc)
        except Exception:
            op.data["result_frame_status"] = "capture_unavailable"

    def act_checked(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                    effect: Rectangle, control_lease_token: str,
                    rgb: tuple[StrictInt, StrictInt, StrictInt] | None = None,
                    timeout_ms: StrictInt = 1000, guard_mode: GuardMode = "strict",
                    ctrl: StrictBool = False, button: Button = "left", shift: StrictBool = False,
                    alt: StrictBool = False, return_frame: StrictBool = False, compact: StrictBool = False,
                    image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                    duration_ms: Duration = 0, effect_space: EffectSpace = "frame",
                    return_regions: ReturnRegions | None = None, settle_ms: Settle = 0,
                    id_only: IdOnly = False,
                    verify_transition: ExpectedTransition | None = None,
                    compare_regions: CompareRegions = False,
                    poe2_stash_source: Annotated[StashCell | None, Field(description=(
                        "Strict PoE2 Ctrl-left transfer from a fresh, identified stash. This logical footprint "
                        "replaces the supplied x, y, guard and effect coordinates."
                    ))] = None) -> ImageToolResultEnvelope:
        def click(op: CheckedAction) -> None:
            if poe2_stash_source is not None:
                if not self.poe2:
                    raise FrameRefusal("poe2_extension_required")
                if (not ctrl or button != "left" or shift or alt or duration_ms or guard_mode != "strict"
                        or effect_space != "frame" or rgb is not None or verify_transition is not None):
                    raise FrameRefusal("invalid_stash_source_action")
                binding = bind_stash(op, poe2_stash_source)
                point = binding.cell.center
                cursor = op.frame.screen(point)
                op.point_input(point, binding.title, "strict", effect=binding.cell, ctrl=True, click=True,
                               before_press=lambda: recheck_stash(op, binding, cursor))
                return
            watch = EffectWatch(op, effect, effect_space, rgb) if effect_space == "window" else None
            cursor = op.frame.screen((x, y))
            op.point_input((x, y), guard, guard_mode, effect=None if watch else effect, rgb=rgb, ctrl=ctrl,
                           button=button, shift=shift, alt=alt, click=True, duration_ms=duration_ms,
                           before_press=(lambda: watch.begin(cursor)) if watch else None)
            if watch:
                watch.verify(cursor)

        return self._run(
            "act_checked", frame_id, control_lease_token, timeout_ms, click,
            require_lease_observation=poe2_stash_source is not None,
            expected_transition=verify_transition, compare_regions=compare_regions, guard_mode=guard_mode, ctrl=ctrl,
            button=button, shift=shift, alt=alt,
            return_frame=return_frame, compact=compact, image_format=image_format, jpeg_quality=jpeg_quality,
            return_regions=return_regions, settle_ms=settle_ms, id_only=id_only,
            panel_guard=guard if poe2_stash_source is None else None,
        )

    def scroll_checked(self, frame_id: str, x: StrictInt, y: StrictInt, direction: Direction,
                       control_lease_token: str, steps: Steps = 1, interval_ms: Interval = 60,
                       ctrl: StrictBool = False, shift: StrictBool = False,
                       guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                       return_frame: StrictBool = False, compact: StrictBool = False,
                       image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                       return_regions: ReturnRegions | None = None, settle_ms: Settle = 0,
                        id_only: IdOnly = False) -> ImageToolResultEnvelope:
        def scroll(op: CheckedAction) -> None:
            op.record_point_geometry((x, y))
            gestures.scroll(op, (x, y), direction, steps, interval_ms, ctrl, shift, guard, guard_mode)

        return self._run(
            "scroll_checked", frame_id, control_lease_token, 0, scroll,
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
            return_regions=return_regions, settle_ms=settle_ms, id_only=id_only, panel_guard=guard,
        )

    def keypress_checked(self, frame_id: str, key: str, control_lease_token: str,
                         modifiers: list[str] | None = None, duration_ms: Duration = 60,
                         guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                         return_frame: StrictBool = False, compact: StrictBool = False,
                         image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                         return_regions: ReturnRegions | None = None, settle_ms: Settle = 0,
                         id_only: IdOnly = False,
                         verify_transition: ExpectedTransition | None = None,
                         compare_regions: CompareRegions = False) -> ImageToolResultEnvelope:
        return self._run(
            "keypress_checked", frame_id, control_lease_token, 0,
            lambda op: gestures.keypress(op, key, modifiers or (), duration_ms, guard, guard_mode),
            expected_transition=verify_transition, compare_regions=compare_regions,
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
            return_regions=return_regions, settle_ms=settle_ms, id_only=id_only, panel_guard=guard,
        )

    def type_text_checked(self, frame_id: str, text: Text, control_lease_token: str,
                          method: Method = "unicode", clear_first: StrictBool = False, force: StrictBool = False,
                          guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                          return_frame: StrictBool = False, compact: StrictBool = False,
                          image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                          return_regions: ReturnRegions | None = None, settle_ms: Settle = 0,
                          id_only: IdOnly = False) -> ImageToolResultEnvelope:
        return self._run(
            "type_text_checked", frame_id, control_lease_token, 0,
            lambda op: gestures.type_text(op, text, method, clear_first, guard, guard_mode, force=force),
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
            return_regions=return_regions, settle_ms=settle_ms, id_only=id_only, panel_guard=guard,
        )

    def drag_checked(self, frame_id: str, start: Position, end: Position, control_lease_token: str,
                     button: Button = "left", duration_ms: Duration = 400,
                     motion: Literal["absolute", "relative"] = "absolute",
                     guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                     return_frame: StrictBool = False, compact: StrictBool = False,
                     image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                     return_regions: ReturnRegions | None = None, settle_ms: Settle = 0,
                     id_only: IdOnly = False, modifiers: list[str] | None = None,
                     modifier_lead_ms: ModifierDwell = gestures.DEFAULT_MODIFIER_DWELL_MS,
                     modifier_tail_ms: ModifierDwell = gestures.DEFAULT_MODIFIER_DWELL_MS) -> ImageToolResultEnvelope:
        def drag(op: CheckedAction) -> None:
            op.record_point_geometry(start.point, endpoint=end.point)
            gestures.drag(op, start.point, end.point, button, duration_ms, guard, guard_mode,
                          motion=motion,
                          modifiers=modifiers or (), modifier_lead_ms=modifier_lead_ms,
                          modifier_tail_ms=modifier_tail_ms)

        return self._run(
            "drag_checked", frame_id, control_lease_token, 0, drag,
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
            return_regions=return_regions, settle_ms=settle_ms, id_only=id_only, panel_guard=guard,
        )

    def action_sequence(self, frame_id: str, actions: Actions, control_lease_token: str,
                        stop_on_error: StrictBool = True, guard: Rectangle | None = None,
                        require_effect: StrictBool = False,
                        guard_mode: GuardMode = "strict", timeout_ms: StrictInt = 1000,
                        return_frame: StrictBool = False, compact: StrictBool = False,
                        image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                        return_regions: ReturnRegions | None = None, settle_ms: Settle = 0,
                        id_only: IdOnly = False, compare_regions: CompareRegions = False) -> ImageToolResultEnvelope:
        return self._run(
            "action_sequence", frame_id, control_lease_token, timeout_ms,
            lambda op: execute_sequence(op, actions, guard, guard_mode, stop_on_error, require_effect),
            task_result="not_checked", guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            compare_regions=compare_regions,
            image_format=image_format, jpeg_quality=jpeg_quality,
            return_regions=return_regions, settle_ms=settle_ms, id_only=id_only, panel_guard=guard,
        )

    def inspect_item(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                     control_lease_token: str, timeout_ms: StrictInt = 800,
                     allow_ownerless: StrictBool = True,
                     guards: list[Rectangle] | None = None, guard_mode: GuardMode = "strict",
                     require_tooltip_match: StrictBool = True, compact: StrictBool = False,
                     return_frame: StrictBool = False, image_format: ImageFormat = "png",
                     jpeg_quality: Quality = 85, return_regions: ReturnRegions | None = None,
                     settle_ms: Settle = 0, id_only: IdOnly = False) -> ImageToolResultEnvelope:
        def inspect(op: CheckedAction) -> None:
            from winact_mcp.extensions.poe2 import inspect_at

            op.data.update(x=x, y=y)
            inspect_at(op, (x, y), guard, allow_ownerless=self._poe2_allow_ownerless and allow_ownerless,
                       guards=guards, guard_mode=guard_mode, require_tooltip_match=require_tooltip_match)

        return self._run("inspect_item", frame_id, control_lease_token, timeout_ms, inspect, fresh=False,
                         guard_mode=guard_mode, compact=compact, return_frame=return_frame,
                         image_format=image_format, jpeg_quality=jpeg_quality, return_regions=return_regions,
                         settle_ms=settle_ms, id_only=id_only, panel_guard=guard)

    def _cursor_lease_generation(self, token: str) -> str:
        generation = self.lease.active_generation(token)
        if generation is None:
            raise FrameRefusal("control_lease_required")
        return generation

    def _check_cursor_frame(self, frame: Frame, *, require_target: bool = False) -> None:
        if require_target and self.lease.target() != (frame.window.hwnd, frame.window.pid):
            raise FrameRefusal("control_lease_required")
        if reason := self.lease.frame_error(frame.window.hwnd, frame.window.pid, frame.captured_at):
            raise FrameRefusal(reason)

    def _cursor_observation(self, frame_id: str, generation: str, *, require_target: bool = False) -> Frame:
        frame = self.frames.observation(frame_id, lease_generation=generation)
        self._check_cursor_frame(frame, require_target=require_target)
        return frame

    def cursor_state(self, frame_id: str, control_lease_token: str, source: Rectangle | None = None,
                     empty_reference: Rectangle | None = None, calibrate_empty: EmptyCursorCalibration | None = None,
                     verify_empty: EmptyCursorCheck | None = None,
                     gem_motion: Annotated[GemMotion | None, Field(description=(
                         "Diagnose a 1×1 PoE2 gem from two fresh observations and archived pre-pickup evidence. "
                         "Never sends or authorizes input."
                     ))] = None,
                     equipment_cursor_motion: Annotated[EquipmentCursorMotion | None, Field(description=(
                         "Diagnose archived 2×2 equipment art in two fresh PoE2 backpack poses. "
                         "This does not establish exact identity or authorize input."
                     ))] = None,
                     gem_empty_row: Annotated[Rectangle | None, Field(description=(
                         "Read-only check of a native-scale PoE2 skills row before pickup."
                     ))] = None,
                     gem_support_socket: Annotated[SupportSocket | None, Field(description=(
                         "Read-only check of one unlocked empty support socket in a named PoE2 skill row."
                     ))] = None,
                     keep_socket_diagnostic: StrictBool = False,
                     recovery_operation_id: Annotated[str | None, Field(pattern=r"^[0-9a-f]{32}$", description=(
                         "Read-only diagnostics for an owned pending inventory transfer, with a fresh observe. "
                         "A candidate at one probe does not establish holding or authorize input."
                     ))] = None) -> ToolResultEnvelope:
        from winact_mcp.extensions.cursor import (
            GemMotionUnsettled, cursor_evidence, equipment_cursor_motion_evidence,
            gem_empty_row_evidence, gem_motion_evidence,
        )

        tool = "cursor_state"
        with self.lease.operation():
            try:
                baseline = None
                generation = None
                if keep_socket_diagnostic and gem_support_socket is None:
                    raise FrameRefusal("socket_diagnostic_requires_socket")
                if recovery_operation_id is not None and any(value is not None for value in
                        (source, empty_reference, calibrate_empty, verify_empty, gem_motion, gem_empty_row,
                         gem_support_socket, equipment_cursor_motion)):
                    raise FrameRefusal("invalid_cursor_calibration_arguments")
                if equipment_cursor_motion is not None and (source is None or any(value is not None for value in
                        (empty_reference, calibrate_empty, verify_empty, gem_motion, gem_empty_row, gem_support_socket))):
                    raise FrameRefusal("invalid_equipment_cursor_arguments")
                if gem_motion is not None and (source is None or empty_reference is not None
                                               or calibrate_empty is not None or verify_empty is not None):
                    raise FrameRefusal("invalid_gem_motion_arguments")
                if ((gem_empty_row is not None or gem_support_socket is not None)
                        and (any(value is not None for value in
                                 (source, empty_reference, calibrate_empty, verify_empty, gem_motion))
                             or (gem_empty_row is not None and gem_support_socket is not None))):
                    raise FrameRefusal("invalid_gem_motion_arguments")
                if verify_empty is not None:
                    generation = self._cursor_lease_generation(control_lease_token)
                    # Spend the owner's attempt before policy, frame or argument checks can refuse it.
                    baseline = self.cursor_calibrations.take(verify_empty.calibration_id, generation)
                    if not self.context.check_policy(tool, {}):
                        raise FrameRefusal("policy_denied")
                else:
                    self._authorize(tool, control_lease_token)
                if not self.context.check_policy("screenshot", {}):
                    raise FrameRefusal("policy_denied")
                motion = gem_motion or equipment_cursor_motion
                if motion is not None:
                    self.scans.require_idle()
                    generation = self._cursor_lease_generation(control_lease_token)
                    if self.lease.recovery_pending() or any(inputs.registry(self.context).snapshot()["counts"].values()):
                        raise FrameRefusal("manual_recovery_required")
                    try:
                        first = self.frames.observation(motion.first_frame_id, lease_generation=generation)
                        second = self.frames.observation(frame_id, lease_generation=generation)
                    except FrameRefusal as exc:
                        if str(exc) == "cursor_calibration_frame_lease_mismatch":
                            code = ("equipment_cursor_frame_lease_mismatch" if equipment_cursor_motion is not None
                                    else "gem_motion_frame_lease_mismatch")
                            raise FrameRefusal(code) from exc
                        raise
                    if self.lease.target() != (second.window.hwnd, second.window.pid):
                        raise FrameRefusal("control_lease_required")
                    self._check_cursor_frame(first)
                    self._check_cursor_frame(second)
                    assert source is not None
                    if equipment_cursor_motion is not None:
                        data = equipment_cursor_motion_evidence(
                            CheckedAction(self.context, self.target, second, control_lease_token, 0, {}),
                            first, source, equipment_cursor_motion,
                        )
                        self.lease.check_expiry()
                        return ToolResultEnvelope(tool=tool, status="ok", text=_json(data), data=data)
                    assert gem_motion is not None
                    original = None
                    if gem_motion.source_observation_id is not None or gem_motion.source_inspection_id is not None:
                        source_id, inspection_id = gem_motion.source_observation_id, gem_motion.source_inspection_id
                        if source_id is None or inspection_id is None:
                            raise FrameRefusal("invalid_gem_motion_arguments")
                        original = self.scans.inspection_pixels(source_id, inspection_id, generation, first,
                                                                source, gem_motion.source_copy,
                                                                gem_motion.expected_fingerprint)
                    read_skill = (skill_reader(CheckedAction(self.context, self.target, second,
                                                             control_lease_token, 0, {}), held=gem_motion.support_socket)
                                  if gem_motion.support_socket is not None else None)
                    data = gem_motion_evidence(self.target, first, second, source, gem_motion, original=original,
                                               pause=lambda: inputs.sleep(self.context, .05), read_skill=read_skill)
                elif gem_empty_row is not None or gem_support_socket is not None:
                    self.scans.require_idle()
                    generation = self._cursor_lease_generation(control_lease_token)
                    if self.lease.recovery_pending() or any(inputs.registry(self.context).snapshot()["counts"].values()):
                        raise FrameRefusal("manual_recovery_required")
                    frame = self._cursor_observation(frame_id, generation, require_target=True)
                    if gem_support_socket is not None:
                        data = support_socket_evidence(
                            CheckedAction(self.context, self.target, frame, control_lease_token, 0, {}),
                            gem_support_socket,
                        )
                        if keep_socket_diagnostic and data.get("socket_effect_region"):
                            self._authorize("screenshot", control_lease_token)
                            interior = Rectangle.model_validate(data["socket_effect_region"])
                            ref = secrets.token_hex(16)
                            scan = self.scans.begin(frame_id, control_lease_token, tool, 1)
                            try:
                                if scan.keep_image(ref, interior.crop(frame.pixels)):
                                    data.update(diagnostic_ref=ref, diagnostic_ttl_seconds=60)
                            finally:
                                self.scans.finish(scan)
                    else:
                        assert gem_empty_row is not None
                        data = gem_empty_row_evidence(self.target, frame, gem_empty_row)
                elif recovery_operation_id is not None:
                    from winact_mcp.extensions.inventory import inspect_inventory_recovery

                    self.scans.require_idle()
                    generation = self._cursor_lease_generation(control_lease_token)
                    frame = self._cursor_observation(frame_id, generation)
                    data = inspect_inventory_recovery(
                        CheckedAction(self.context, self.target, frame, control_lease_token, 0, {}),
                        recovery_operation_id,
                    )
                elif calibrate_empty is None and verify_empty is None:
                    frame = self.frames.inspect(frame_id, control_lease_token)
                    if frame.pending is not None and frame.pending.equipment_motion is not None:
                        from winact_mcp.extensions.equipment_motion import inspect_equipment_motion

                        if source is not None or empty_reference is not None:
                            raise FrameRefusal("invalid_continuation")
                        data = inspect_equipment_motion(
                            CheckedAction(self.context, self.target, frame, control_lease_token, 0, {}),
                            self.frames,
                        )
                    else:
                        data = cursor_evidence(self.target, frame, source, empty_reference)
                else:
                    if source is not None or empty_reference is not None or (calibrate_empty and verify_empty):
                        raise FrameRefusal("invalid_cursor_calibration_arguments")
                    self.scans.require_idle()
                    if self.lease.recovery_pending():
                        raise FrameRefusal("manual_recovery_required")
                    if any(inputs.registry(self.context).snapshot()["counts"].values()):
                        raise FrameRefusal("held_input")
                    generation = generation or self._cursor_lease_generation(control_lease_token)
                    frame = self._cursor_observation(frame_id, generation)
                    if calibrate_empty is not None:
                        data = self.cursor_calibrations.register(frame_id, frame, generation, calibrate_empty)
                    else:
                        assert baseline is not None and verify_empty is not None
                        data = self.cursor_calibrations.verify(frame, baseline, verify_empty)
                self.lease.check_expiry()
                return ToolResultEnvelope(tool=tool, status="ok", text=_json(data), data=data)
            except (FrameRefusal, ControlLeaseExpiredError) as exc:
                reason = str(exc) if isinstance(exc, FrameRefusal) else "control_lease_expired"
                detail: dict[str, Any] = {"guard_check": exc.detail} if isinstance(exc, GuardChanged) else {}
                if isinstance(exc, GemMotionUnsettled):
                    detail.update(visual_settle_reads=exc.reads, reason=exc.reason)
                return ToolResultEnvelope(tool=tool, status="error", error=reason, text=_json(detail), data=detail)

    def move_verified(self, frame_id: str, mode: Literal["drag", "pick", "place", "poe2", "recover", "recover_pending"],
                      source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
                      guard: Rectangle, control_lease_token: str,
                      timeout_ms: StrictInt = 1000, cursor_probe: Rectangle | None = None,
                      expected_fingerprint: str | None = None,
                      empty_positions: EmptyPositions | None = None,
                      stash_binding: Annotated[StashBinding | None, Field(description=(
                          "Rebind one endpoint to a logical cell footprint in the current PoE2 stash. "
                          "Requires mode=poe2, expected_fingerprint and cursor_probe."
                      ))] = None,
                      equipment_endpoint: Annotated[Literal["source", "destination"] | None, Field(description=(
                          "Declare an equipment endpoint with mode=poe2. Supply exact empty_positions or the "
                          "separate equipment_motion protocol. Omit on recovery."
                      ))] = None,
                      equipment_motion: Annotated[EquipmentMotion | None, Field(description=(
                          "Equipment art, inventory probes, and optional character-bound recovery evidence; "
                          "use only for a new mode=poe2 move."
                      ))] = None,
                      inventory_recovery_identity: Annotated[RecoveryIdentity | None, Field(description=(
                          "Opt in to new-frame recovery for a verified native 1×1 PoE2 backpack move; "
                          "requires supported Character+Inventory framing, SendInput, and an unbroken input witness."
                      ))] = None,
                      recovery_operation_id: Annotated[str | None, Field(pattern=r"^[0-9a-f]{32}$", description=(
                          "Original interrupted transfer operation ID; use only with recover_pending and a fresh observe."
                      ))] = None,
                      recovery_action: Annotated[Literal["destination", "return_source", "confirm_destination"], Field(description=(
                          "With recover_pending, complete the original destination, request a verified return, "
                          "or verify an equipment placement without any click and without reusing the held-source background."
                      ))] = "destination") -> ImageToolResultEnvelope:
        from winact_mcp.extensions.equipment_motion import recover_equipment, transfer_equipment
        from winact_mcp.extensions.inventory import recover_inventory, transfer, transfer_option_error

        argument_error = None
        if ((mode == "recover_pending") != (recovery_operation_id is not None)
                or mode != "recover_pending" and recovery_action != "destination"
                or mode == "recover_pending" and (any(value is not None for value in (
                    equipment_motion, equipment_endpoint, expected_fingerprint, empty_positions, inventory_recovery_identity,
                )) or cursor_probe is not None and recovery_action != "destination")):
            argument_error = "invalid_equipment_recovery_arguments"
        elif inventory_recovery_identity is not None and (
            mode != "poe2" or cursor_probe is None or expected_fingerprint is None
            or any(value is not None for value in (equipment_motion, equipment_endpoint, empty_positions))
        ):
            argument_error = "invalid_inventory_recovery_arguments"
        elif equipment_motion is not None and (
            mode != "poe2" or equipment_endpoint is None or expected_fingerprint is None
            or empty_positions is not None or cursor_probe is not None
        ):
            argument_error = "invalid_equipment_motion_arguments"
        elif stash_binding is not None and (
            mode != "poe2" or expected_fingerprint is None or cursor_probe is None
            or any(value is not None for value in (equipment_endpoint, equipment_motion, empty_positions,
                                                   inventory_recovery_identity))
        ):
            argument_error = "invalid_stash_binding_arguments"
        elif mode == "recover":
            argument_error = transfer_option_error(mode, equipment_endpoint, empty_positions, expected_fingerprint)

        def check_continuation(frame: Frame) -> None:
            pending = frame.pending
            if pending is not None and pending.equipment_motion is not None and (
                mode != "recover" or pending.regions != (source, destination, empty_reference, guard)
                or cursor_probe is not None
                or (expected_fingerprint is not None and expected_fingerprint != pending.fingerprint)
            ):
                raise FrameRefusal("invalid_continuation")

        def move(op: CheckedAction) -> None:
            if mode in ("poe2", "recover", "recover_pending") and not self.poe2:
                raise FrameRefusal("poe2_extension_required")
            if mode == "recover_pending":
                assert recovery_operation_id is not None
                if cursor_probe is not None:
                    recover_inventory(op, self.frames, recovery_operation_id,
                                      (source, destination, cursor_probe, empty_reference, guard))
                else:
                    recover_equipment(op, self.frames, recovery_operation_id, (source, destination, empty_reference, guard),
                                      return_source=recovery_action == "return_source",
                                      confirm_destination=recovery_action == "confirm_destination")
                return
            pending = op.frame.pending
            if equipment_motion is not None or (pending is not None and pending.equipment_motion is not None):
                transfer_equipment(op, self.frames, source, destination, empty_reference, guard, equipment_endpoint,
                                   equipment_motion, expected_fingerprint, recover=mode == "recover",
                                   cursor_probe=cursor_probe)
                return
            bound_source, bound_destination = source, destination
            witnesses: tuple[Rectangle, ...] = ()
            if stash_binding is not None:
                binding = bind_stash(op, stash_binding)
                if stash_binding.endpoint == "source":
                    bound_source = binding.cell
                else:
                    bound_destination = binding.cell
                witnesses = binding.witnesses
            transfer(op, self.frames, mode, bound_source, bound_destination, empty_reference, guard, cursor_probe,
                     expected_fingerprint, empty_positions, equipment_endpoint=equipment_endpoint,
                     recovery_identity=inventory_recovery_identity, unchanged=witnesses,
                     require_visibility=stash_binding is not None)

        return self._run(
            "move_verified", frame_id, control_lease_token, timeout_ms, move,
            continuation=mode if mode in ("place", "recover") else None, cursor_state="unknown",
            require_lease_observation=(mode == "recover_pending" or
                                       mode == "poe2" and (empty_positions is not None or equipment_motion is not None
                                                           or inventory_recovery_identity is not None
                                                           or stash_binding is not None)),
            argument_error=argument_error,
            before_consume=check_continuation if mode in ("place", "recover") else None,
        )


def tool_handlers(context: ToolContext, *, compact: bool = False, poe2: bool = False) -> dict[str, ToolHandler]:
    app = _Checked(context, compact=compact, poe2=poe2)
    observations = ObservationTools(app)
    operations = OperationTools(app)
    handlers: dict[str, ToolHandler] = {fn.__name__: fn for fn in (
        observations.observe, app.act_checked, app.inspect_item, app.move_verified, app.cursor_state,
        app.scroll_checked, app.keypress_checked, app.type_text_checked, app.drag_checked, app.action_sequence,
        observations.observe_regions, operations.operation_status, operations.operation_history,
        app.inspect_many, app.hover_scan, operations.operation_cancel, operations.operation_results, app.pan_checked, app.grid_scan,
        app.inventory_diff,
    )}
    if poe2:
        from winact_mcp.extensions.plan_execution import PlanExecutor
        from winact_mcp.extensions.poe2_listing import COMPOSITION_KEY
        from winact_mcp.tools.poe2_snapshots import tool_handlers as snapshot_handlers
        from winact_mcp.tools.poe2_currency import CurrencyReview

        listing = context.backends.pop(COMPOSITION_KEY, None)
        if listing is not None:
            listing.checked = app
        handlers.update(snapshot_handlers(context, checked=app))
        handlers["poe2_currency_status"] = CurrencyReview(app).poe2_currency_status
        executor = PlanExecutor(app)
        handlers.update(execute_inventory_plan=executor.execute_inventory_plan,
                        inventory_move_journal=executor.inventory_move_journal)
    return handlers
