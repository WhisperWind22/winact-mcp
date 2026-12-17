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

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.core import gestures, input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.effect import EffectSpace, EffectWatch
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.region_capture import NamedRegion, capture_regions
from winact_mcp.core.scan import ScanPoint, layout_digest, revalidate_series, scan_point, validate_scan
from winact_mcp.core.scan_guard import ScanGuard
from winact_mcp.core.sequence import (
    Actions, Button, Direction, Duration, Interval, Method, Position, Steps, Text, execute_sequence,
)
from winact_mcp.schemas import ImagePayload, ImageToolResultEnvelope, ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FRAME_TTL, FrameRefusal, FrameStore, Rectangle
from winact_mcp.state.move_journal import MoveJournal
from winact_mcp.state.operation_history import OperationHistory
from winact_mcp.state.scan_results import Checkpoint, Scan, ScanResults
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.observe import _MAX_BINARY_BYTES, _MAX_FRAME_PIXELS, _capture_frame, _json, _png_or_raw_payload

Lifetime = Annotated[StrictInt, Field(ge=1, le=120)]
Quality = Annotated[StrictInt, Field(ge=1, le=100)]
PageLimit = Annotated[StrictInt, Field(ge=1, le=50)]
ImageFormat = Literal["png", "jpeg"]


def _image(tool: str, data: dict[str, Any], pixels: Any = None,
           error: str | None = None, *, image_format: ImageFormat = "png",
           jpeg_quality: int = 85) -> ImageToolResultEnvelope:
    result = ImageToolResultEnvelope(tool=tool, data=data, text=_json(data),
                                     status="error" if error else "ok", error=error)
    if pixels is None:
        return result
    height, width = pixels.shape[:2]
    try:
        if image_format == "jpeg":
            from io import BytesIO
            from PIL import Image

            if width * height > _MAX_FRAME_PIXELS:
                raise ValueError("frame_dimensions_too_large")
            buffer = BytesIO()
            Image.fromarray(pixels).save(buffer, "JPEG", quality=jpeg_quality)
            if buffer.tell() > _MAX_BINARY_BYTES:
                raise ValueError("payload_too_large")
            media, payload = "image/jpeg", buffer.getvalue()
        else:
            media, payload, _ = _png_or_raw_payload(CaptureFrame(
                "mss", width, height, width * 3, "RGB8", pixels.tobytes(),
            ))
            if media != "image/png":
                raise ValueError("png_unavailable")
    except (ImportError, ValueError, OSError):
        if tool in {"observe", "observe_regions"}:
            raise FrameRefusal("image_unavailable") from None
        # Never lose the delivery receipt because a diagnostic image was too large.
        result.data["image_unavailable"] = True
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
    if receipt and not error and receipt["status"] == "COMPLETED":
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
        self.grid_changes: Any = None
        self.history = OperationHistory()
        self.move_journal = MoveJournal()
        self.scans = ScanResults(self.lease)
        self.target = FrameTarget(context.backends, lambda region: _capture_frame(context, region=region.as_monitor()))

    def observe(self, hwnd: StrictInt, region: Rectangle | None = None, ttl_seconds: Lifetime = FRAME_TTL,
                image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                compact: StrictBool = False) -> ImageToolResultEnvelope:
        with self.lease.operation():
            key = None
            try:
                if not self.context.check_policy("observe", {}) or not self.context.check_policy("screenshot", {}):
                    raise FrameRefusal("policy_denied")
                self.scans.require_idle()
                frame = self.target.observe(hwnd, region, ttl_seconds=ttl_seconds)
                window, scope = frame.window, frame.region
                key = self.frames.issue(frame)
                data = {
                    "frame_id": key, "expires_in_ms": ttl_seconds * 1000,
                    "hwnd": hwnd, "process_id": window.pid, "process": window.process,
                    "title": window.title, "window_rect": window.bounds.as_monitor(), "region": scope.as_monitor(),
                    "topology_generation": window.generation, "scale": 1,
                    "coordinate_space": "virtual_physical_px", "origin": [scope.left, scope.top],
                }
                return _image("observe", data, None if compact else frame.pixels,
                              image_format=image_format, jpeg_quality=jpeg_quality)
            except Exception as exc:
                # Fail closed on an untrusted capture; encoding failure only loses its own ID.
                self.frames.discard(key)
                code = str(exc) if isinstance(exc, FrameRefusal) else "observation_unavailable"
                return _image("observe", {}, error=code)

    def observe_regions(self, hwnd: StrictInt, regions: list[NamedRegion]) -> ImageToolResultEnvelope:
        with self.lease.operation():
            try:
                if not all(self.context.check_policy(name, {}) for name in ("observe_regions", "observe", "screenshot")):
                    raise FrameRefusal("policy_denied")
                data, sheet = capture_regions(self.target, hwnd, regions)
                return _image("observe_regions", data, sheet)
            except Exception as exc:
                code = str(exc) if isinstance(exc, FrameRefusal) else "observation_unavailable"
                return _image("observe_regions", {}, error=code)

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

    def operation_results(self, frame_id: str, control_lease_token: str, offset: StrictInt = 0,
                          ref: str | None = None, refs: list[str] | None = None) -> ImageToolResultEnvelope:
        tool = "operation_results"
        with self.lease.operation():
            try:
                self._authorize(tool, control_lease_token)
                scan = self.scans.find(frame_id, control_lease_token)
                if not scan:
                    raise FrameRefusal("scan_not_available")
                if refs is not None:
                    if ref is not None or offset or not 1 <= len(refs) <= 20 or len(set(refs)) != len(refs):
                        raise FrameRefusal("invalid_references")
                    self._authorize("get_clipboard", control_lease_token)
                    if any(key not in scan.texts for key in refs):
                        raise FrameRefusal("unknown_reference")
                    return _image(tool, {"results": [{"text_ref": key, "text": scan.texts[key]} for key in refs]})
                if ref is not None:
                    if ref in scan.images:
                        self._authorize("screenshot", control_lease_token)
                        return _image(tool, {"image_ref": ref}, scan.images[ref])
                    if ref in scan.texts:
                        self._authorize("get_clipboard", control_lease_token)
                        return _image(tool, {"text_ref": ref, "text": scan.texts[ref]})
                    raise FrameRefusal("unknown_reference")
                if not 0 <= offset <= len(scan.rows):
                    raise FrameRefusal("invalid_offset")
                if scan.tool in {"inspect_item", "inspect_many"}:
                    self._authorize("get_clipboard", control_lease_token)
                if scan.details is not None and scan.tool == "inspect_item":
                    return _image(tool, scan.details)
                end = min(len(scan.rows), offset + 5)
                details = scan.details or {**scan.progress(), **scan.series()}
                return _image(tool, {**details, "running": scan.running,
                                    "results": scan.rows[offset:end],
                                    "next_offset": end if end < len(scan.rows) else None})
            except FrameRefusal as exc:
                return _image(tool, {}, error=str(exc))

    async def _scan(self, tool: str, frame_id: str, token: str, points: list[ScanPoint],
                    guard: Rectangle, timeout: int, delay: int, columns: int, images: bool,
                    allow_ownerless: bool = False, start_index: int = 0, guards: list[Rectangle] | None = None,
                    resume_id: str | None = None, retry_only: bool = False,
                    compact: bool = False, guard_mode: GuardMode = "strict",
                    require_tooltip_match: bool = True, limit: int = 20) -> ImageToolResultEnvelope:
        scan: Scan | None = None
        error = None
        sheet = None
        data: dict[str, Any] = {"input_sent": False,
                                "last_confirmed_step": "none", "effect_verified": False}
        try:
            with self.lease.operation():
                self._authorize(tool, token)
                self.scans.require_idle()
                frame = self.frames.consume(frame_id, continuation=False)
                validate_scan(frame, points, guard, delay, columns,
                              limit=576 if tool == "inspect_many" else 20, start_index=start_index)
                page = points
                if not 0 <= timeout <= 5000:
                    raise FrameRefusal("invalid_timeout")
                op = CheckedAction(self.context, self.target, frame, token, timeout, data)
                active_guard: Rectangle | ScanGuard = guard
                if tool == "hover_scan":
                    data["guard_mode"] = guard_mode
                state = None
                indices: list[int] = []
                if tool == "inspect_many":
                    from winact_mcp.extensions import poe2

                    if not poe2.matches_process(frame.window.process):
                        raise FrameRefusal("unsupported_process")
                    self._authorize("screenshot", token)
                    self._authorize("get_clipboard", token)
                    data["guard_mode"] = guard_mode
                    active_guard = ScanGuard(op, guard, guards, guard_mode=guard_mode,
                                             require_tooltip_match=require_tooltip_match)
                    layout = layout_digest(frame, points, active_guard, allow_ownerless)
                    if resume_id is not None:
                        state = self.scans.resume(resume_id, layout)
                        if start_index not in (0, state.next_index):
                            raise FrameRefusal("invalid_scan_points")
                        revalidate_series(op, points, active_guard, allow_ownerless, layout)
                    elif retry_only:
                        raise FrameRefusal("resume_required")
                    else:
                        state = Checkpoint(layout, start_index)
                    indices = state.page(len(points), retry_only, limit)
                    if not indices and (retry_only or not state.confirmed):
                        raise FrameRefusal("no_pending_points")
                    # A completed series can be rebound to a replacement lease
                    # without hovering or replaying any confirmed point.
                    start_index = indices[0] if indices else state.next_index
                    page = [points[i] for i in indices]
                data["operation_id"] = frame_id
                scan = self.scans.begin(frame_id, token, tool, len(points))
                scan.start_index = start_index
                scan.checkpoint = state
                if state is not None:
                    scan.texts = state.texts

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
                    if (index and state is not None and isinstance(active_guard, ScanGuard)
                            and active_guard.grid is not None and op.frame.expires - time.monotonic() < 10):
                        # A long page needs fresh visual evidence. Never extend
                        # the public single-use ID or adopt a changed layout.
                        revalidate_series(op, points, active_guard, allow_ownerless, state.layout)
                        op.frame = replace(op.frame, expires=time.monotonic() + FRAME_TTL)
                    scan_point(op, scan, point, active_guard, images=images, delay=delay,
                               allow_ownerless=allow_ownerless, compact=compact, guard_mode=guard_mode)
                    if state is not None:
                        row = scan.rows[-1]
                        row["index"] = indices[index]
                        state.advance(indices[index], row)
            more = state is not None and state.next_index < len(points)
            data["effect_verified"] = bool(scan.rows) and all(row["status"] == "ok" for row in scan.rows)
            data["last_confirmed_step"] = ("page_completed" if more else "scan_completed") if page else "layout_verified"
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
            if scan:
                with self.lease.operation():
                    data.update(scan.progress())
                    data.update(scan.series())
                    if self.compact or compact:
                        _save_details(scan, data, error)
                    data["results"] = ([_summary(row, omit_text=compact) for row in scan.rows]
                                       if (self.compact or compact) and tool == "inspect_many" else scan.rows)
                    self.scans.finish(scan)
                    self.history.record(frame_id, token, tool, data, error)
        if scan and scan.rows and (images or scan.images):
            from winact_mcp.core.tooltip import contact_sheet

            sheet = contact_sheet([(p.id, scan.images.get(f"image:{p.id}")) for p in page], columns)
        return _image(tool, data, sheet, error)

    async def inspect_many(self, frame_id: str, points: list[ScanPoint], guard: Rectangle,
                           control_lease_token: str, timeout_ms: StrictInt = 800,
                           capture_tooltips: StrictBool = False, delay_ms: StrictInt = 250,
                           columns: StrictInt = 3, allow_ownerless: StrictBool = True,
                           start_index: StrictInt = 0, guards: list[Rectangle] | None = None,
                           resume_id: str | None = None, retry_only: StrictBool = False,
                           compact: StrictBool = False, guard_mode: GuardMode = "strict",
                           require_tooltip_match: StrictBool = True, limit: PageLimit = 20) -> ImageToolResultEnvelope:
        from winact_mcp.core.item_evidence import ocr_session

        with ocr_session():
            return await self._scan("inspect_many", frame_id, control_lease_token, points, guard,
                                    timeout_ms, delay_ms, columns, capture_tooltips and not compact,
                                    self._poe2_allow_ownerless and allow_ownerless, start_index,
                                    guards, resume_id, retry_only, compact, guard_mode, require_tooltip_match, limit)

    async def hover_scan(self, frame_id: str, points: list[ScanPoint], guard: Rectangle,
                         control_lease_token: str, timeout_ms: StrictInt = 1500,
                         delay_ms: StrictInt = 250, columns: StrictInt = 3,
                         guard_mode: GuardMode = "strict") -> ImageToolResultEnvelope:
        return await self._scan("hover_scan", frame_id, control_lease_token, points, guard,
                                timeout_ms, delay_ms, columns, True, guard_mode=guard_mode)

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
                return ToolResultEnvelope(tool=tool, status="error", error=str(exc), text="{}")

    def pan_checked(self, frame_id: str, start: tuple[StrictInt, StrictInt], end: tuple[StrictInt, StrictInt],
                    guard: Rectangle, landmarks: list[Rectangle], control_lease_token: str,
                    timeout_ms: StrictInt = 1000) -> ImageToolResultEnvelope:
        from winact_mcp.core.pan import pan

        return self._run(
            "pan_checked", frame_id, control_lease_token, timeout_ms,
            lambda op: pan(op, self.frames, start, end, guard, landmarks),
        )

    def _run(self, tool: str, frame_id: str, token: str, timeout: int,
             action: Callable[[CheckedAction], None], *, place: bool = False,
             return_frame: bool = False, compact: bool = False, image_format: ImageFormat = "png",
             jpeg_quality: int = 85, **initial: Any) -> ImageToolResultEnvelope:
        data = {"operation_id": secrets.token_hex(16), "input_sent": False,
                "effect_verified": False, "last_confirmed_step": "none", **initial}
        error = None
        op = None
        consumed = False
        with self.lease.operation():
            try:
                self._authorize(tool, token)
                self.scans.require_idle()
                frame = self.frames.consume(frame_id, continuation=place)
                consumed = True
                if not 0 <= timeout <= 5000:
                    raise FrameRefusal("invalid_timeout")
                if any(inputs.registry(self.context).snapshot()["counts"].values()):
                    raise FrameRefusal("held_input")
                op = CheckedAction(self.context, self.target, frame, token, timeout, data)
                if return_frame:
                    self._authorize("observe", token)
                    self._authorize("screenshot", token)
                action(op)
                if return_frame:
                    self.lease.check_expiry()
                    self.target.check(frame)
                    pixels = self.target.capture(frame.region)
                    cursor = self.target.cursor()
                    self.target.check(frame)
                    self.lease.check_expiry()
                    fresh = replace(frame, pixels=pixels, cursor=cursor, expires=time.monotonic() + FRAME_TTL)
                    data.update(frame_id=self.frames.issue(fresh), expires_in_ms=FRAME_TTL * 1000,
                                region=frame.region.as_monitor(), hwnd=frame.window.hwnd)
                    op.last = pixels
            except FrameRefusal as exc:
                error = str(exc)
            except ControlLeaseExpiredError:
                error = "control_lease_expired"
            except Exception:
                error = "operation_unavailable"
            # A stale replay or wrong owner must never overwrite the original receipt.
            if consumed:
                self.history.record(frame_id, token, tool, data, error)
                if tool == "move_verified" and not error and data.get("mode") in ("poe2", "recover"):
                    self.move_journal.record(token, frame_id, data)
                if tool == "inspect_item":
                    scan = self.scans.begin(frame_id, token, tool, 1)
                    if "text_ref" in data:
                        scan.texts[data["text_ref"]] = data["text"]
                    _save_details(scan, data, error)
                    self.scans.finish(scan)
        show_evidence = not compact and (return_frame or not self.compact or error or not data["effect_verified"])
        if compact:
            data = _summary(data, omit_text=True)
            data.pop("action_receipt", None)
            for step in data.get("steps", []):
                step.pop("action_receipt", None)
        return _image(tool, data, op.last if op and show_evidence else None, error,
                      image_format=image_format, jpeg_quality=jpeg_quality)

    def act_checked(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                    effect: Rectangle, control_lease_token: str,
                    rgb: tuple[StrictInt, StrictInt, StrictInt] | None = None,
                    timeout_ms: StrictInt = 1000, guard_mode: GuardMode = "strict",
                    ctrl: StrictBool = False, button: Button = "left", shift: StrictBool = False,
                    alt: StrictBool = False, return_frame: StrictBool = False, compact: StrictBool = False,
                    image_format: ImageFormat = "png", jpeg_quality: Quality = 85,
                    duration_ms: Duration = 0, effect_space: EffectSpace = "frame") -> ImageToolResultEnvelope:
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
            guard_mode=guard_mode, ctrl=ctrl, button=button, shift=shift, alt=alt,
            return_frame=return_frame, compact=compact, image_format=image_format, jpeg_quality=jpeg_quality,
        )

    def scroll_checked(self, frame_id: str, x: StrictInt, y: StrictInt, direction: Direction,
                       control_lease_token: str, steps: Steps = 1, interval_ms: Interval = 60,
                       ctrl: StrictBool = False, shift: StrictBool = False,
                       guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                       return_frame: StrictBool = False, compact: StrictBool = False,
                       image_format: ImageFormat = "png", jpeg_quality: Quality = 85) -> ImageToolResultEnvelope:
        return self._run(
            "scroll_checked", frame_id, control_lease_token, 0,
            lambda op: gestures.scroll(op, (x, y), direction, steps, interval_ms, ctrl, shift, guard, guard_mode),
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
        )

    def keypress_checked(self, frame_id: str, key: str, control_lease_token: str,
                         modifiers: list[str] | None = None, duration_ms: Duration = 60,
                         guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                         return_frame: StrictBool = False, compact: StrictBool = False,
                         image_format: ImageFormat = "png", jpeg_quality: Quality = 85) -> ImageToolResultEnvelope:
        return self._run(
            "keypress_checked", frame_id, control_lease_token, 0,
            lambda op: gestures.keypress(op, key, modifiers or (), duration_ms, guard, guard_mode),
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
        )

    def type_text_checked(self, frame_id: str, text: Text, control_lease_token: str,
                          method: Method = "unicode", clear_first: StrictBool = False, force: StrictBool = False,
                          guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                          return_frame: StrictBool = False, compact: StrictBool = False,
                          image_format: ImageFormat = "png", jpeg_quality: Quality = 85) -> ImageToolResultEnvelope:
        return self._run(
            "type_text_checked", frame_id, control_lease_token, 0,
            lambda op: gestures.type_text(op, text, method, clear_first, guard, guard_mode, force=force),
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
        )

    def drag_checked(self, frame_id: str, start: Position, end: Position, control_lease_token: str,
                     button: Button = "left", duration_ms: Duration = 400,
                     guard: Rectangle | None = None, guard_mode: GuardMode = "strict",
                     return_frame: StrictBool = False, compact: StrictBool = False,
                     image_format: ImageFormat = "png", jpeg_quality: Quality = 85) -> ImageToolResultEnvelope:
        return self._run(
            "drag_checked", frame_id, control_lease_token, 0,
            lambda op: gestures.drag(op, start.point, end.point, button, duration_ms, guard, guard_mode),
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
        )

    def action_sequence(self, frame_id: str, actions: Actions, control_lease_token: str,
                        stop_on_error: StrictBool = True, guard: Rectangle | None = None,
                        require_effect: StrictBool = False,
                        guard_mode: GuardMode = "strict", timeout_ms: StrictInt = 1000,
                        return_frame: StrictBool = False, compact: StrictBool = False,
                        image_format: ImageFormat = "png", jpeg_quality: Quality = 85) -> ImageToolResultEnvelope:
        return self._run(
            "action_sequence", frame_id, control_lease_token, timeout_ms,
            lambda op: execute_sequence(op, actions, guard, guard_mode, stop_on_error, require_effect),
            guard_mode=guard_mode, return_frame=return_frame, compact=compact,
            image_format=image_format, jpeg_quality=jpeg_quality,
        )

    def inspect_item(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                     control_lease_token: str, timeout_ms: StrictInt = 800,
                     allow_ownerless: StrictBool = True,
                     guards: list[Rectangle] | None = None, guard_mode: GuardMode = "strict",
                     require_tooltip_match: StrictBool = True, compact: StrictBool = False,
                     return_frame: StrictBool = False, image_format: ImageFormat = "png",
                     jpeg_quality: Quality = 85) -> ImageToolResultEnvelope:
        def inspect(op: CheckedAction) -> None:
            from winact_mcp.extensions.poe2 import inspect_at

            inspect_at(op, (x, y), guard, allow_ownerless=self._poe2_allow_ownerless and allow_ownerless,
                       guards=guards, guard_mode=guard_mode, require_tooltip_match=require_tooltip_match)

        return self._run("inspect_item", frame_id, control_lease_token, timeout_ms, inspect, fresh=False,
                         guard_mode=guard_mode, compact=compact, return_frame=return_frame,
                         image_format=image_format, jpeg_quality=jpeg_quality)

    def cursor_state(self, frame_id: str, control_lease_token: str, source: Rectangle | None = None,
                     empty_reference: Rectangle | None = None) -> ToolResultEnvelope:
        from winact_mcp.extensions.cursor import cursor_evidence

        tool = "cursor_state"
        with self.lease.operation():
            try:
                self._authorize(tool, control_lease_token)
                if not self.context.check_policy("screenshot", {}):
                    raise FrameRefusal("policy_denied")
                frame = self.frames.inspect(frame_id, control_lease_token)
                data = cursor_evidence(self.target, frame, source, empty_reference)
                self.lease.check_expiry()
                return ToolResultEnvelope(tool=tool, status="ok", text=_json(data), data=data)
            except (FrameRefusal, ControlLeaseExpiredError) as exc:
                reason = str(exc) if isinstance(exc, FrameRefusal) else "control_lease_expired"
                return ToolResultEnvelope(tool=tool, status="error", error=reason, text="{}")

    def move_verified(self, frame_id: str, mode: Literal["drag", "pick", "place", "poe2", "recover"],
                      source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
                      guard: Rectangle, control_lease_token: str,
                      timeout_ms: StrictInt = 1000, cursor_probe: Rectangle | None = None,
                      expected_fingerprint: str | None = None) -> ImageToolResultEnvelope:
        def move(op: CheckedAction) -> None:
            from winact_mcp.extensions.inventory import transfer

            if mode in ("poe2", "recover") and not self.poe2:
                raise FrameRefusal("poe2_extension_required")
            transfer(op, self.frames, mode, source, destination, empty_reference, guard, cursor_probe,
                     expected_fingerprint)

        return self._run(
            "move_verified", frame_id, control_lease_token, timeout_ms, move,
            place=mode in ("place", "recover"), cursor_state="unknown",
        )


def tool_handlers(context: ToolContext, *, compact: bool = False, poe2: bool = False) -> dict[str, ToolHandler]:
    app = _Checked(context, compact=compact, poe2=poe2)
    handlers: dict[str, ToolHandler] = {fn.__name__: fn for fn in (
        app.observe, app.act_checked, app.inspect_item, app.move_verified, app.cursor_state,
        app.scroll_checked, app.keypress_checked, app.type_text_checked, app.drag_checked, app.action_sequence,
        app.observe_regions, app.operation_status, app.operation_history,
        app.inspect_many, app.hover_scan, app.operation_cancel, app.operation_results, app.pan_checked, app.grid_scan,
    )}
    if poe2:
        from winact_mcp.extensions.plan_execution import PlanExecutor

        executor = PlanExecutor(app)
        handlers.update(execute_inventory_plan=executor.execute_inventory_plan,
                        inventory_move_journal=executor.inventory_move_journal)
    return handlers
