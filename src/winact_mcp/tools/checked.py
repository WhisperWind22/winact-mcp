"""Opt-in operations on one short-lived, foreground-bound observation per app."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import Callable
import secrets
from typing import Any, Literal, cast

from mcp.types import CallToolResult, ImageContent
from pydantic import StrictBool, StrictInt

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.region_capture import NamedRegion, capture_regions
from winact_mcp.core.scan import ScanPoint, layout_digest, scan_point, validate_scan
from winact_mcp.core.scan_guard import ScanGuard
from winact_mcp.schemas import ImagePayload, ImageToolResultEnvelope, ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FRAME_TTL, FrameRefusal, FrameStore, Rectangle
from winact_mcp.state.operation_history import OperationHistory
from winact_mcp.state.scan_results import Checkpoint, Scan, ScanResults
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.observe import _capture_frame, _json, _png_or_raw_payload


def _image(tool: str, data: dict[str, Any], pixels: Any = None,
           error: str | None = None) -> ImageToolResultEnvelope:
    result = ImageToolResultEnvelope(tool=tool, data=data, text=_json(data),
                                     status="error" if error else "ok", error=error)
    if pixels is None:
        return result
    height, width = pixels.shape[:2]
    try:
        media, payload, _ = _png_or_raw_payload(CaptureFrame(
            "mss", width, height, width * 3, "RGB8", pixels.tobytes(),
        ))
        if media != "image/png":
            raise ValueError("png_unavailable")
    except (ValueError, OSError):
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


def _summary(row: dict[str, Any]) -> dict[str, Any]:
    if "item" not in row:
        return row
    item = {k: v for k, v in row["item"].items() if k not in {"properties", "requirements"} and v is not None}
    return {**row, "item": item}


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
        self.checkpoint: Checkpoint | None = None
        self.compact = compact
        self.context = context
        self._poe2_allow_ownerless = not context.config.get("poe2_require_clipboard_owner", False)
        self.lease = inputs.lease(context)
        self.frames = FrameStore(self.lease)
        self.history = OperationHistory()
        self.scans = ScanResults(self.lease)
        self.target = FrameTarget(context.backends, lambda region: _capture_frame(context, region=region.as_monitor()))

    def observe(self, hwnd: StrictInt, region: Rectangle | None = None) -> ImageToolResultEnvelope:
        with self.lease.operation():
            try:
                if not self.context.check_policy("observe", {}) or not self.context.check_policy("screenshot", {}):
                    raise FrameRefusal("policy_denied")
                self.scans.require_idle()
                self.frames.discard()
                frame = self.target.observe(hwnd, region)
                window, scope = frame.window, frame.region
                data = {
                    "frame_id": self.frames.issue(frame), "expires_in_ms": FRAME_TTL * 1000,
                    "hwnd": hwnd, "process_id": window.pid, "process": window.process,
                    "title": window.title, "window_rect": window.bounds.as_monitor(), "region": scope.as_monitor(),
                    "topology_generation": window.generation, "scale": 1,
                    "coordinate_space": "virtual_physical_px", "origin": [scope.left, scope.top],
                }
                return _image("observe", data, frame.pixels)
            except Exception as exc:
                self.frames.discard()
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
                          ref: str | None = None) -> ImageToolResultEnvelope:
        tool = "operation_results"
        with self.lease.operation():
            try:
                self._authorize(tool, control_lease_token)
                scan = self.scans.find(frame_id, control_lease_token)
                if not scan:
                    raise FrameRefusal("scan_not_available")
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
                if scan.texts:
                    self._authorize("get_clipboard", control_lease_token)
                if scan.details is not None and scan.tool == "inspect_item":
                    return _image(tool, scan.details)
                end = min(len(scan.rows), offset + 5)
                return _image(tool, {**(scan.details or scan.progress()), "running": scan.running,
                                    "results": scan.rows[offset:end],
                                    "next_offset": end if end < len(scan.rows) else None})
            except FrameRefusal as exc:
                return _image(tool, {}, error=str(exc))

    async def _scan(self, tool: str, frame_id: str, token: str, points: list[ScanPoint],
                    guard: Rectangle, timeout: int, delay: int, columns: int, images: bool,
                    allow_ownerless: bool = False, start_index: int = 0, guards: list[Rectangle] | None = None,
                    resume_id: str | None = None, retry_only: bool = False) -> ImageToolResultEnvelope:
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
                state = None
                indices: list[int] = []
                if tool == "inspect_many":
                    from winact_mcp.extensions import poe2

                    if not poe2.matches_process(frame.window.process):
                        raise FrameRefusal("unsupported_process")
                    active_guard = ScanGuard(op, guard, guards)
                    layout = layout_digest(frame, points, active_guard.controls)
                    if resume_id is not None:
                        state = self.checkpoint
                        if state is None or state.key != resume_id or state.layout != layout:
                            raise FrameRefusal("scan_context_changed")
                        if start_index not in (0, state.next_index):
                            raise FrameRefusal("invalid_scan_points")
                    elif retry_only:
                        raise FrameRefusal("resume_required")
                    else:
                        state = Checkpoint(layout, start_index)
                    indices = state.page(len(points), retry_only)
                    if not indices:
                        raise FrameRefusal("no_pending_points")
                    start_index = indices[0]
                    page = [points[i] for i in indices]
                    self.checkpoint = state
                data["operation_id"] = frame_id
                scan = self.scans.begin(frame_id, token, tool, len(points))
                scan.start_index = start_index
                scan.checkpoint = state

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
                    scan_point(op, scan, point, active_guard, images=images, delay=delay,
                               allow_ownerless=allow_ownerless)
                    if state is not None and isinstance(active_guard, ScanGuard):
                        row = scan.rows[-1]
                        row["index"] = indices[index]
                        state.advance(indices[index], row["usable"])
                        if (not row.get("owner_verified", False) or
                                (index + 1 == len(page) and state.next_index < len(points))):
                            active_guard.park()
            more = state is not None and state.next_index < len(points)
            data["effect_verified"] = all(row["status"] == "ok" for row in scan.rows)
            data["last_confirmed_step"] = "page_completed" if more else "scan_completed"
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
                    if self.compact:
                        _save_details(scan, data, error)
                    data["results"] = ([_summary(row) for row in scan.rows]
                                       if self.compact and tool == "inspect_many" else scan.rows)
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
                           resume_id: str | None = None, retry_only: StrictBool = False) -> ImageToolResultEnvelope:
        from winact_mcp.core.item_evidence import ocr_session

        with ocr_session():
            return await self._scan("inspect_many", frame_id, control_lease_token, points, guard,
                                    timeout_ms, delay_ms, columns, capture_tooltips,
                                    self._poe2_allow_ownerless and allow_ownerless, start_index,
                                    guards, resume_id, retry_only)

    async def hover_scan(self, frame_id: str, points: list[ScanPoint], guard: Rectangle,
                         control_lease_token: str, timeout_ms: StrictInt = 1500,
                         delay_ms: StrictInt = 250, columns: StrictInt = 3) -> ImageToolResultEnvelope:
        return await self._scan("hover_scan", frame_id, control_lease_token, points, guard,
                                timeout_ms, delay_ms, columns, True)

    def grid_scan(self, frame_id: str, region: Rectangle | None = None, size: StrictInt | None = None,
                  empty_reference: Rectangle | None = None,
                  outline_rgb: tuple[StrictInt, StrictInt, StrictInt] | None = None) -> ToolResultEnvelope:
        from winact_mcp.extensions.grid_calibration import calibrate
        from winact_mcp.extensions.grid_vision import geometry, scan_grid

        tool = "grid_scan"
        with self.lease.operation():
            try:
                if not self.context.check_policy(tool, {}):
                    raise FrameRefusal("policy_denied")
                frame = self.frames.observation(frame_id)
                if region is None:
                    region, size = calibrate(frame.pixels, size)
                elif size not in (12, 24) or min(region.width, region.height) < size * 5:
                    raise FrameRefusal("invalid_grid_size")
                region.crop(frame.pixels)
                if empty_reference is None and outline_rgb is None:
                    data = geometry(region, size)
                elif empty_reference is not None and outline_rgb is not None:
                    data = scan_grid(frame.pixels, region, size, empty_reference, outline_rgb)
                else:
                    raise FrameRefusal("incomplete_grid_evidence")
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
             **initial: Any) -> ImageToolResultEnvelope:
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
                action(op)
            except FrameRefusal as exc:
                error = str(exc)
            except ControlLeaseExpiredError:
                error = "control_lease_expired"
            except Exception:
                error = "operation_unavailable"
            # A stale replay or wrong owner must never overwrite the original receipt.
            if consumed:
                self.history.record(frame_id, token, tool, data, error)
                if tool == "inspect_item":
                    scan = self.scans.begin(frame_id, token, tool, 1)
                    if "text_ref" in data:
                        scan.texts[data["text_ref"]] = data["text"]
                    _save_details(scan, data, error)
                    self.scans.finish(scan)
        show_evidence = not self.compact or error or not data["effect_verified"]
        return _image(tool, data, op.last if op and show_evidence else None, error)

    def act_checked(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                    effect: Rectangle, control_lease_token: str,
                    rgb: tuple[StrictInt, StrictInt, StrictInt] | None = None,
                    timeout_ms: StrictInt = 1000) -> ImageToolResultEnvelope:
        return self._run(
            "act_checked", frame_id, control_lease_token, timeout_ms,
            lambda op: op.click(x, y, guard, effect, rgb),
        )

    def inspect_item(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                     control_lease_token: str, timeout_ms: StrictInt = 800,
                     allow_ownerless: StrictBool = True,
                     guards: list[Rectangle] | None = None) -> ImageToolResultEnvelope:
        def inspect(op: CheckedAction) -> None:
            from winact_mcp.extensions.poe2 import inspect_at

            inspect_at(op, (x, y), guard, allow_ownerless=self._poe2_allow_ownerless and allow_ownerless,
                       guards=guards)

        return self._run("inspect_item", frame_id, control_lease_token, timeout_ms, inspect, fresh=False)

    def move_verified(self, frame_id: str, mode: Literal["drag", "pick", "place", "poe2"],
                      source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
                      guard: Rectangle, control_lease_token: str,
                      timeout_ms: StrictInt = 1000, cursor_probe: Rectangle | None = None,
                      expected_fingerprint: str | None = None) -> ImageToolResultEnvelope:
        def move(op: CheckedAction) -> None:
            from winact_mcp.extensions.inventory import transfer

            if mode == "poe2" and not self.poe2:
                raise FrameRefusal("poe2_extension_required")
            transfer(op, self.frames, mode, source, destination, empty_reference, guard, cursor_probe,
                     expected_fingerprint)

        return self._run(
            "move_verified", frame_id, control_lease_token, timeout_ms, move,
            place=mode == "place", cursor_state="unknown",
        )


def tool_handlers(context: ToolContext, *, compact: bool = False, poe2: bool = False) -> dict[str, ToolHandler]:
    app = _Checked(context, compact=compact, poe2=poe2)
    return {fn.__name__: fn for fn in (
        app.observe, app.act_checked, app.inspect_item, app.move_verified,
        app.observe_regions, app.operation_status, app.operation_history,
        app.inspect_many, app.hover_scan, app.operation_cancel, app.operation_results, app.pan_checked, app.grid_scan,
    )}
