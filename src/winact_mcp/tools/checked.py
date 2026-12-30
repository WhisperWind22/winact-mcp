"""Opt-in operations on short-lived, foreground-bound observations."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
from dataclasses import replace
import secrets
import time
from typing import Annotated, Any, Literal, cast

from mcp.types import CallToolResult, ImageContent
from pydantic import Field, StrictBool, StrictInt

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.core import gestures, input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.effect import EffectSpace, EffectWatch
from winact_mcp.core.frame_images import comparison_sheet, crop_sheet, delta_regions, overview, validate_named_regions
from winact_mcp.core.frame_target import FrameTarget, GuardChanged, same_pixels
from winact_mcp.core.multi_window_capture import WindowTargets, capture_window_targets
from winact_mcp.core.region_capture import NamedRegion, RegionComparisons, capture_regions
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
from winact_mcp.extensions.transfer_background import EmptyPositions
from winact_mcp.schemas import ImagePayload, ImageToolResultEnvelope, ToolResultEnvelope, full_response
from winact_mcp.state.control_state import ControlLeaseExpiredError, LeaseActivity
from winact_mcp.state.frames import FRAME_TTL, Frame, FrameRefusal, FrameStore, Rectangle
from winact_mcp.state.move_journal import MoveJournal
from winact_mcp.state.operation_history import OperationHistory
from winact_mcp.state.scan_archive import ScanArchive
from winact_mcp.state.scan_results import Checkpoint, Scan, ScanResults
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.focus import tile_bounds
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.inventory_diff import InventoryDiff
from winact_mcp.tools.observe import _MAX_BINARY_BYTES, _MAX_FRAME_PIXELS, _capture_frame, _json, _region_in_window

ModifierDwell = Annotated[StrictInt, Field(ge=0, le=gestures.MAX_MODIFIER_DWELL_MS)]
Lifetime = Annotated[StrictInt, Field(ge=1, le=120)]
Quality = Annotated[StrictInt, Field(ge=1, le=100)]
PageLimit = Annotated[StrictInt, Field(ge=1, le=50)]
AutoLease = Annotated[StrictBool, Field(description=(
    "Renew this lease while the checked scan remains active, and release it on success, cancellation or refusal."
))]
ResumeHover = Annotated[str, Field(description="Resume a hover scan with a fresh frame from the same unchanged layout.")]
RetryHover = Annotated[StrictBool, Field(description="With resume_id, hover only previously unconfirmed points.")]
HistoryId = Annotated[str, Field(description="Opaque operation ID; stored results are available without a control lease.")]
ExportScan = Annotated[StrictBool, Field(description="Return the approved archival results as one checksummed JSON export.")]
ImageFormat = Annotated[Literal["png", "jpeg", "webp"], Field(description=(
    "PNG preserves text and fine detail; select JPEG or WebP for overviews only when the client supports it."
))]
CaptureMode = Annotated[Literal["full", "overview", "delta", "id_only"], Field(description=(
    "Full native pixels, a read-only downscaled overview, changed native crops, or just an action frame ID."
))]
BaselineFrame = Annotated[str, Field(description=(
    "Image reference to compare in delta mode; defaults to the latest matching capture."
))]
Deduplicate = Annotated[StrictBool, Field(description=(
    "Skip an exactly repeated full image. Overview and delta modes already skip duplicate imagery."
))]
Padding = Annotated[StrictInt, Field(ge=0, le=128, description="Native pixels of context around each delta crop.")]
MaxRegions = Annotated[StrictInt, Field(ge=1, le=16, description="Above this many delta crops, return the original region.")]
GuardRegions = Annotated[list[Rectangle], Field(max_length=16, description=(
    "Frame-relative landmarks that must still match before input. ID-only defaults to guarding the captured area."
))]
IgnoreRegions = Annotated[list[Rectangle], Field(max_length=16, description=(
    "Frame-relative animated or cursor-art areas excluded from delta detection, not from action guards."
))]
OriginalRef = Annotated[str, Field(description="Retrieve native PNG by image_ref without capturing or issuing another action ID.")]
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

_TARGET_FAILURES = frozenset({"target_mismatch", "window_or_display_changed", "display_topology_unavailable"})


def _frame_remaining_ms(frame: Frame) -> int:
    return max(0, int((frame.expires - time.monotonic()) * 1000))


def _capture_metadata(frame: Frame) -> dict[str, Any]:
    window, scope = frame.window, frame.region
    return {
        "expires_in_ms": _frame_remaining_ms(frame),
        "hwnd": window.hwnd, "process_id": window.pid, "process": window.process,
        "title": window.title, "window_rect": window.bounds.as_monitor(), "region": scope.as_monitor(),
        "region_in_window": _region_in_window(scope, window.bounds),
        "topology_generation": window.generation, "scale": 1,
        "coordinate_space": "virtual_physical_px", "origin": [scope.left, scope.top],
    }


def _whole_frame(frame: Frame) -> Rectangle:
    return Rectangle(left=0, top=0, width=frame.region.width, height=frame.region.height)


def _image(tool: str, data: dict[str, Any], pixels: Any = None,
           error: str | None = None, *, image_format: ImageFormat = "png",
           jpeg_quality: int = 85) -> ImageToolResultEnvelope:
    result = ImageToolResultEnvelope(tool=tool, data=data, text=_json(data),
                                     status="error" if error else "ok", error=error)
    if pixels is None:
        return result
    height, width = pixels.shape[:2]
    try:
        from io import BytesIO
        from PIL import Image

        if width * height > _MAX_FRAME_PIXELS:
            raise ValueError("frame_dimensions_too_large")
        buffer = BytesIO()
        image = Image.fromarray(pixels)
        if image_format == "png":
            image.save(buffer, "PNG")
        else:
            image.save(buffer, image_format.upper(), quality=jpeg_quality)
        if buffer.tell() > _MAX_BINARY_BYTES:
            raise ValueError("payload_too_large")
        media, payload = f"image/{image_format}", buffer.getvalue()
    except (ImportError, ValueError, OSError):
        if tool in {"observe", "observe_regions"}:
            raise FrameRefusal("image_unavailable") from None
        # Never lose the delivery receipt because a diagnostic image was too large.
        result.data["image_unavailable"] = True
        if result.data.get("evidence_pair", {}).get("status") == "captured":
            result.data["evidence_pair"] = {
                "operation_id": result.data["operation_id"], "status": "unavailable", "reason": "image_unavailable",
            }
        result.text = _json(result.data)
        return result
    result.image = ImagePayload(media_type=media, width=width, height=height, bytes=len(payload))
    return cast(ImageToolResultEnvelope, CallToolResult(
        content=[ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mimeType=media)],
        structuredContent=result.model_dump(mode="json"),
    ))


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


class _Checked:
    def __init__(self, context: ToolContext, *, compact: bool, poe2: bool = False) -> None:
        self.poe2 = poe2
        self.compact = compact
        self.context = context
        self._poe2_allow_ownerless = not context.config.get("poe2_require_clipboard_owner", False)
        self.lease = inputs.lease(context)
        self.frames = FrameStore(self.lease)
        if "_region_comparisons" not in context.backends:
            context.backends["_region_comparisons"] = RegionComparisons()
        self.region_comparisons: RegionComparisons = context.backends["_region_comparisons"]
        self.grid_changes: Any = None
        self.history = OperationHistory()
        self.move_journal = MoveJournal()
        self.scans = ScanResults(self.lease)
        self.archive = ScanArchive(context.config)
        self.inventory = InventoryDiff()
        self.target = FrameTarget(context.backends, lambda region: _capture_frame(context, region=region.as_monitor()))
        self.cursor_calibrations = CursorCalibrations(self.frames, self.target, self.lease)

    def observe(self, hwnd: StrictInt, region: Rectangle | None = None, ttl_seconds: Lifetime = FRAME_TTL,
                image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                compact: StrictBool = False, capture_mode: CaptureMode = "full",
                baseline_frame_id: BaselineFrame | None = None, padding: Padding = 24, max_regions: MaxRegions = 6,
                ignore_regions: IgnoreRegions | None = None, guard_regions: GuardRegions | None = None,
                original_ref: OriginalRef | None = None, deduplicate: Deduplicate = False) -> ImageToolResultEnvelope:
        with self.lease.operation():
            key = None
            recovery = self.context.backends.get("_focus_recovery")
            scope = recovery.preview_for(hwnd) if recovery is not None else None
            if scope is None:
                recovery = None
            try:
                if recovery is not None and (
                    capture_mode != "overview" or region != scope or original_ref or image_format != "png"
                ):
                    return _image("observe", {}, error="focus_preview_requires_exact_png")
                if not self.context.check_policy("observe", {}) or not self.context.check_policy("screenshot", {}):
                    raise FrameRefusal("policy_denied")
                self.scans.require_idle()
                if original_ref is not None:
                    frame = self.frames.image_reference(original_ref)
                    if hwnd != frame.window.hwnd:
                        raise FrameRefusal("image_reference_mismatch")
                    self.target.check(replace(frame, foreground_generation=None))
                    data = _capture_metadata(frame)
                    del data["expires_in_ms"]
                    return _image("observe", {**data, "image_ref": original_ref, "historical": True,
                                              "actionable": False}, frame.pixels)
                if capture_mode != "delta" and (baseline_frame_id is not None or ignore_regions):
                    raise FrameRefusal("delta_options_require_delta")
                actionable = capture_mode != "overview"
                capture_lease = self.lease.active_generation() if actionable else None
                visible = (tile_bounds(scope),) if scope is not None else ()
                if recovery is not None:
                    recovery.verify_preview()
                frame = self.target.observe(hwnd, region, ttl_seconds=ttl_seconds, actionable=actionable,
                                            visible_regions=visible)
                if recovery is not None:
                    recovery.verify_preview(frame)
                pixels = frame.pixels
                delta_data: dict[str, Any] = {}
                view = None
                if capture_mode == "delta":
                    pixels, frame, delta_data = self._delta(frame, ttl_seconds, baseline_frame_id, padding,
                                                            max_regions, ignore_regions or [])
                    # Pixel evidence, particularly text, must not be degraded by a lossy change crop.
                    image_format = "png"
                elif capture_mode == "id_only" or (capture_mode == "full" and compact):
                    pixels = None
                guards = tuple(guard_regions or ())
                if capture_mode == "id_only" and not guards:
                    guards = (_whole_frame(frame),)
                for guard in guards:
                    guard.crop(frame.pixels)
                if guards:
                    frame = replace(frame, guards=guards, required_guard_count=len(guard_regions or ()))
                if capture_mode in {"full", "overview"} and pixels is not None:
                    view = (capture_mode, image_format, jpeg_quality if image_format != "png" else 0)
                    previous = self.frames.latest(frame, view=view) if (
                        recovery is None and (deduplicate or capture_mode == "overview")
                    ) else None
                    if previous is not None and same_pixels(previous[1].pixels, frame.pixels):
                        pixels = None
                        view = None
                        delta_data["same_as"] = previous[0]
                if capture_lease is not None and capture_lease != self.lease.active_generation():
                    capture_lease = None
                key = self.frames.issue(frame, retain_image=True, actionable=actionable,
                                        capture_lease_generation=capture_lease)
                data = {**_capture_metadata(frame), "image_ref": self.frames.image_ref(key), **delta_data}
                if capture_mode == "overview":
                    # Evidence only, including when another HWND owns the lease.
                    data["actionable"] = False
                    if pixels is not None:
                        pixels = overview(pixels)
                        data.update(image_scale_x=pixels.shape[1] / frame.region.width,
                                    image_scale_y=pixels.shape[0] / frame.region.height)
                else:
                    data["frame_id"] = key
                result = _image("observe", data, pixels, image_format=image_format, jpeg_quality=jpeg_quality)
                if view is not None:
                    self.frames.mark_view(key, view)
                if recovery is not None and pixels is not None:
                    recovery.remember_preview(frame, data["image_ref"])
                return result
            except Exception as exc:
                if recovery is not None:
                    recovery.close()
                code = str(exc) if isinstance(exc, FrameRefusal) else "observation_unavailable"
                if code in _TARGET_FAILURES or key is not None:
                    self.frames.discard(None if code in _TARGET_FAILURES else key, reason=code)
                return _image("observe", {}, error=code)

    def _delta(self, frame: Frame, ttl: int, baseline_id: str | None, padding: int, max_regions: int,
               ignore: list[Rectangle]) -> tuple[Any, Frame, dict[str, Any]]:
        for region in ignore:
            region.crop(frame.pixels)
        if baseline_id is None:
            prior = self.frames.latest(frame)
            if prior is None:
                return frame.pixels, frame, {"delta_status": "baseline_unavailable"}
            baseline_id, baseline = prior
        else:
            try:
                if baseline_id.startswith("image:"):
                    baseline = self.frames.image_reference(baseline_id)
                else:
                    baseline = self.frames.reference(baseline_id)
                    baseline_id = self.frames.image_ref(baseline_id)
            except FrameRefusal:
                return frame.pixels, frame, {"delta_status": "baseline_unavailable"}
            if baseline.window != frame.window or baseline.region != frame.region:
                return frame.pixels, frame, {"delta_status": "baseline_mismatch"}
        # DWM/GDI screen captures do not include the hardware cursor. A second
        # sample filters brief flicker and software animation; callers can mask
        # persistent animated areas explicitly.
        inputs.sleep(self.context, 0.05)
        current = self.target.refresh(frame, frame.region, self.target.cursor(), ttl_seconds=ttl)
        change = delta_regions(baseline, frame, current, padding=padding, max_regions=max_regions, ignore=ignore)
        data: dict[str, Any] = {"delta_status": change.status, "baseline_frame_id": baseline_id}
        if change.motion_filtered:
            data["motion_filtered"] = True
        if change.cursor_filtered:
            data["cursor_filtered"] = True
        if change.regions:
            data["regions"], pixels = crop_sheet(current, [(str(i), r) for i, r in enumerate(change.regions, 1)])
        else:
            pixels = current.pixels if change.status.startswith("ambiguous_") else None
        return pixels, current, data

    def observe_regions(self, hwnd: StrictInt | None = None, regions: list[NamedRegion] | None = None,
                        targets: WindowTargets | None = None,
                        landmarks: Annotated[list[str], Field(min_length=1, max_length=16)] | None = None,
                        compare_to: Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")] | None = None
                        ) -> ImageToolResultEnvelope:
        tracked = landmarks is not None or compare_to is not None
        with self.lease.operation():
            try:
                if not all(self.context.check_policy(name, {}) for name in ("observe_regions", "observe", "screenshot")):
                    raise FrameRefusal("policy_denied")
                if targets is not None:
                    if hwnd is not None or regions is not None or tracked:
                        raise FrameRefusal("conflicting_capture_targets")
                    self.scans.require_idle()
                    data, sheet = capture_window_targets(self.context.backends, targets)
                elif hwnd is None or (regions is None and compare_to is None):
                    raise FrameRefusal("hwnd_and_regions_required")
                elif compare_to is not None:
                    if landmarks is not None:
                        raise FrameRefusal("conflicting_comparison_options")
                    self.scans.require_idle()
                    data, sheet = self.region_comparisons.compare(self.target, hwnd, compare_to, regions)
                elif landmarks is not None:
                    assert regions is not None
                    self.scans.require_idle()
                    data, sheet, baseline = self.region_comparisons.prepare(self.target, hwnd, regions, landmarks)
                    result = _image("observe_regions", data, sheet)
                    self.region_comparisons.remember(data["capture_id"], baseline)
                    return result
                else:
                    assert regions is not None
                    data, sheet = capture_regions(self.target, hwnd, regions)
                return _image("observe_regions", data, sheet)
            except Exception as exc:
                if compare_to is not None and isinstance(exc, FrameRefusal) and str(exc) == "image_unavailable":
                    self.region_comparisons.discard(compare_to)
                code = str(exc) if isinstance(exc, FrameRefusal) else "observation_unavailable"
                data = {"comparison": "unknown", "visual_required": True, "actionable": False} if tracked else {}
                return _image("observe_regions", data, error=code)

    def _receipts(self, tool: str, token: str, frame_id: str | None = None) -> ToolResultEnvelope:
        with self.lease.operation():
            if not self.context.check_policy(tool, {}):
                return ToolResultEnvelope(tool=tool, status="policy_denied", error="policy_denied", text="{}")
            if not token.isascii() or not self.lease.validate(token=token)["ok"]:
                return ToolResultEnvelope(tool=tool, status="error", error="control_lease_required", text="{}")
            scan = self.scans.find(frame_id, token) if frame_id is not None else None
            if scan and scan.running:
                data = {**scan.progress(), "state": "sending"}
            elif frame_id is not None:
                data = self.history.lookup(token, frame_id)
            else:
                data = {"operations": self.history.recent(token)}
        return ToolResultEnvelope(tool=tool, status="ok", data=data, text=_json(data))

    def operation_status(self, frame_id: str, control_lease_token: str) -> ToolResultEnvelope:
        return self._receipts("operation_status", control_lease_token, frame_id)

    def operation_history(self, control_lease_token: str) -> ToolResultEnvelope:
        return self._receipts("operation_history", control_lease_token)

    def _authorize(self, tool: str, token: str) -> None:
        if not self.context.check_policy(tool, {}):
            raise FrameRefusal("policy_denied")
        if not token.isascii() or not self.lease.validate(token=token)["ok"]:
            raise FrameRefusal("control_lease_required")

    def operation_cancel(self, frame_id: str, control_lease_token: str) -> ToolResultEnvelope:
        tool = "operation_cancel"
        with self.lease.operation():
            try:
                self._authorize(tool, control_lease_token)
                scan = self.scans.find(frame_id, control_lease_token)
                if not scan or not scan.running:
                    raise FrameRefusal("scan_not_running")
                scan.cancelled = True
                data = {**scan.progress(), "cancel_requested": True}
                return ToolResultEnvelope(tool=tool, status="ok", text=_json(data), data=data)
            except FrameRefusal as exc:
                return ToolResultEnvelope(tool=tool, status="error", error=str(exc), text="{}")

    def operation_results(self, frame_id: str | None = None, control_lease_token: str | None = None,
                          offset: StrictInt = 0, ref: str | None = None, refs: list[str] | None = None,
                          operation_id: HistoryId | None = None,
                          export_json: ExportScan = False) -> ImageToolResultEnvelope:
        tool = "operation_results"
        if not self.context.check_policy(tool, {}):
            return _image(tool, {}, error="policy_denied")
        if (frame_id is None) == (operation_id is None):
            return _image(tool, {}, error="invalid_result_identifier")
        key = frame_id if frame_id is not None else cast(str, operation_id)
        with self.lease.operation():
            try:
                scan = None
                if not export_json and control_lease_token is not None and self.lease.validate(
                    token=control_lease_token
                )["ok"]:
                    scan = self.scans.find(key, control_lease_token)
                if scan is None:
                    if operation_id is None:
                        self._authorize(tool, control_lease_token or "")
                        raise FrameRefusal("scan_not_available")
                    return self._archived_results(operation_id, offset, ref, refs, export_json)
                assert control_lease_token is not None
                if refs is not None:
                    if ref is not None or offset or not 1 <= len(refs) <= 20 or len(set(refs)) != len(refs):
                        raise FrameRefusal("invalid_references")
                    if scan.tool == "hover_scan":
                        self._authorize("screenshot", control_lease_token)
                        if any(key not in scan.observations for key in refs):
                            raise FrameRefusal("unknown_reference")
                        return _image(tool, {"historical": False, "results": [scan.observations[key] for key in refs]})
                    self._authorize("get_clipboard", control_lease_token)
                    if any(key not in scan.texts for key in refs):
                        raise FrameRefusal("unknown_reference")
                    return _image(tool, {"historical": False,
                                         "results": [{"text_ref": key, "text": scan.texts[key]} for key in refs]})
                if ref is not None:
                    if ref in scan.images:
                        self._authorize("screenshot", control_lease_token)
                        return _image(tool, {"image_ref": ref}, scan.images[ref])
                    if ref in scan.texts:
                        self._authorize("get_clipboard", control_lease_token)
                        return _image(tool, {"historical": False, "text_ref": ref, "text": scan.texts[ref]})
                    if ref in scan.observations:
                        self._authorize("screenshot", control_lease_token)
                        return _image(tool, {"historical": False, **scan.observations[ref]})
                    raise FrameRefusal("unknown_reference")
                if not 0 <= offset <= len(scan.rows):
                    raise FrameRefusal("invalid_offset")
                if scan.tool in {"inspect_item", "inspect_many"}:
                    self._authorize("get_clipboard", control_lease_token)
                else:
                    self._authorize("screenshot", control_lease_token)
                if scan.details is not None and scan.tool == "inspect_item":
                    return _image(tool, {**scan.details, "historical": False})
                end = min(len(scan.rows), offset + 5)
                details = scan.details or {**scan.progress(), **scan.series()}
                return _image(tool, {**details, "running": scan.running, "historical": False,
                                    "results": scan.rows[offset:end],
                                    "next_offset": end if end < len(scan.rows) else None})
            except FrameRefusal as exc:
                return _image(tool, {}, error=str(exc))

    def _archived_results(self, operation_id: str, offset: int, ref: str | None,
                          refs: list[str] | None, export_json: bool) -> ImageToolResultEnvelope:
        from hashlib import sha256
        import json

        def allowed(source: str) -> bool:
            primitive = "screenshot" if source == "hover_scan" else "get_clipboard"
            return self.context.check_policy(source, {}) and self.context.check_policy(primitive, {})

        data = self.archive.get(operation_id, allowed)
        results = data["results"]
        if export_json:
            if offset or ref is not None or refs is not None:
                raise FrameRefusal("invalid_references")
            exported = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            return _image("operation_results", {"operation_id": operation_id, "historical": True, "fresh": False,
                                                "json": exported,
                                                "export_sha256": sha256(exported.encode()).hexdigest()})
        if ref is not None or refs is not None:
            selected = [ref] if refs is None else refs
            if offset or (ref is not None and refs is not None) or not 1 <= len(selected) <= 20:
                raise FrameRefusal("invalid_references")
            by_ref = {row["ref"]: row for row in results}
            if len(set(selected)) != len(selected) or any(key not in by_ref for key in selected):
                raise FrameRefusal("unknown_reference")
            data["results"] = [by_ref[key] for key in selected]
        else:
            if not 0 <= offset <= len(results):
                raise FrameRefusal("invalid_offset")
            data["results"] = results[offset:offset+5]
            data["next_offset"] = offset + 5 if offset + 5 < len(results) else None
        return _image("operation_results", data)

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
                self.target.check_state(frame, pixel_guards=guard_mode != "off")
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
                pixel_guards = data.get("guard_mode") != "off"
                resuming = continuation is not None and candidate is not None and candidate.pending is not None
                if resuming and candidate is not None:
                    # Recover re-establishes present cursor evidence. Explicit
                    # place still requires the pointer saved at pickup.
                    checked = replace(candidate, cursor=self.target.cursor()) if continuation == "recover" else candidate
                    op = CheckedAction(self.context, self.target, checked, token, timeout, data)
                    self.target.check_state(checked, pixel_guards=pixel_guards)
                if tool == "inspect_item" and pixel_guards:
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
                    self.target.check_state(frame, pixel_guards=pixel_guards)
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
            if return_frame and error is not None:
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
        return _image(tool, data, op.last if op and show_evidence else None, error,
                      image_format="png" if return_regions else image_format, jpeg_quality=jpeg_quality)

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
                    compare_regions: CompareRegions = False) -> ImageToolResultEnvelope:
        def click(op: CheckedAction) -> None:
            watch = EffectWatch(op, effect, effect_space, rgb) if effect_space == "window" else None
            cursor = op.frame.screen((x, y))
            op.point_input((x, y), guard, guard_mode, effect=None if watch else effect, rgb=rgb, ctrl=ctrl,
                           button=button, shift=shift, alt=alt, click=True, duration_ms=duration_ms,
                           before_press=(lambda: watch.begin(cursor)) if watch else None)
            if watch:
                watch.verify(cursor)

        return self._run(
            "act_checked", frame_id, control_lease_token, timeout_ms, click,
            expected_transition=verify_transition, compare_regions=compare_regions, guard_mode=guard_mode, ctrl=ctrl,
            button=button, shift=shift, alt=alt,
            return_frame=return_frame, compact=compact, image_format=image_format, jpeg_quality=jpeg_quality,
            return_regions=return_regions, settle_ms=settle_ms, id_only=id_only, panel_guard=guard,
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
            transfer(op, self.frames, mode, source, destination, empty_reference, guard, cursor_probe,
                     expected_fingerprint, empty_positions, equipment_endpoint=equipment_endpoint,
                     recovery_identity=inventory_recovery_identity)

        return self._run(
            "move_verified", frame_id, control_lease_token, timeout_ms, move,
            continuation=mode if mode in ("place", "recover") else None, cursor_state="unknown",
            require_lease_observation=(mode == "recover_pending" or
                                       mode == "poe2" and (empty_positions is not None or equipment_motion is not None
                                                           or inventory_recovery_identity is not None)),
            argument_error=argument_error,
            before_consume=check_continuation if mode in ("place", "recover") else None,
        )


def tool_handlers(context: ToolContext, *, compact: bool = False, poe2: bool = False) -> dict[str, ToolHandler]:
    app = _Checked(context, compact=compact, poe2=poe2)
    handlers: dict[str, ToolHandler] = {fn.__name__: fn for fn in (
        app.observe, app.act_checked, app.inspect_item, app.move_verified, app.cursor_state,
        app.scroll_checked, app.keypress_checked, app.type_text_checked, app.drag_checked, app.action_sequence,
        app.observe_regions, app.operation_status, app.operation_history,
        app.inspect_many, app.hover_scan, app.operation_cancel, app.operation_results, app.pan_checked, app.grid_scan,
        app.inventory_diff,
    )}
    if poe2:
        from winact_mcp.extensions.plan_execution import PlanExecutor
        from winact_mcp.extensions.poe2_listing import COMPOSITION_KEY
        from winact_mcp.tools.poe2_snapshots import tool_handlers as snapshot_handlers

        listing = context.backends.pop(COMPOSITION_KEY, None)
        if listing is not None:
            listing.checked = app
        handlers.update(snapshot_handlers(context, checked=app))
        executor = PlanExecutor(app)
        handlers.update(execute_inventory_plan=executor.execute_inventory_plan,
                        inventory_move_journal=executor.inventory_move_journal)
    return handlers
