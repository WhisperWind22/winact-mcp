"""Opt-in operations on one short-lived, foreground-bound observation per app."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from itertools import combinations
import secrets
from threading import Timer
import time
from typing import Any, Callable, Literal, cast

from mcp.types import CallToolResult, ImageContent
from pydantic import BaseModel, ConfigDict, Field, StrictInt

from winact_mcp.backends.capture import CaptureFrame, CaptureRegion, capture_frame_to_rgb_array
from winact_mcp.core.action_engine import ActionPlan, CaptureObservation, bounded_action_receipt
from winact_mcp.core.display_topology import CoordinateRequest
from winact_mcp.extensions import poe2
from winact_mcp.schemas import ImagePayload, ImageToolResultEnvelope, ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.tools import input as inputs
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.observe import _capture_frame, _json, _png_or_raw_payload

_TTL = 30
_Point = tuple[int, int]


class _Refused(Exception):
    """Only constant public codes cross the tool boundary."""


class Rectangle(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    left: int = Field(ge=0)
    top: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)

    @property
    def center(self) -> _Point:
        return self.left + self.width // 2, self.top + self.height // 2

    def crop(self, pixels: Any) -> Any:
        bottom, right = self.top + self.height, self.left + self.width
        if bottom > pixels.shape[0] or right > pixels.shape[1]:
            raise _Refused("outside_frame")
        return pixels[self.top:bottom, self.left:right]

    def overlaps(self, other: Rectangle) -> bool:
        return (self.left < other.left + other.width and other.left < self.left + self.width
                and self.top < other.top + other.height and other.top < self.top + self.height)


@dataclass(frozen=True)
class _Window:
    hwnd: int
    pid: int
    process: str
    title: str
    bounds: CaptureRegion
    generation: int


@dataclass
class _Frame:
    window: _Window
    region: CaptureRegion
    pixels: Any
    cursor: _Point
    expires: float
    # A pickup continuation is bound to the original lease and exact footprints.
    pending: tuple[str, str, tuple[Rectangle, ...]] | None = None

    def screen(self, point: _Point) -> _Point:
        x, y = point
        if not (0 <= x < self.region.width and 0 <= y < self.region.height):
            raise _Refused("outside_frame")
        return self.region.left + x, self.region.top + y

    def patch(self, x: int, y: int) -> Rectangle:
        self.screen((x, y))
        left, top = max(0, x - 4), max(0, y - 4)
        return Rectangle(left=left, top=top, width=min(x + 5, self.region.width) - left,
                         height=min(y + 5, self.region.height) - top)


def _same(a: Any, b: Any) -> bool:
    import numpy as np

    return bool(np.array_equal(a, b))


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
        if tool == "observe":
            raise _Refused("image_unavailable") from None
        # Never lose the delivery receipt because a diagnostic image was too large.
        result.data["image_unavailable"] = True
        return result
    result.image = ImagePayload(media_type=media, width=width, height=height, bytes=len(payload))
    return cast(ImageToolResultEnvelope, CallToolResult(
        content=[ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mimeType=media)],
        structuredContent=result.model_dump(mode="json"),
    ))


class _Checked:
    def __init__(self, context: ToolContext) -> None:
        self.context = context
        self.backends = context.backends
        self.lease = inputs._lease(context)
        self.frame: _Frame | None = None
        self.frame_id = ""
        self.timer: Timer | None = None

    def _discard(self) -> None:
        if self.timer:
            self.timer.cancel()
            self.timer = None
        self.frame = None
        self.frame_id = ""

    def _store(self, frame: _Frame) -> str:
        self._discard()
        key = secrets.token_hex(16)
        self.frame_id, self.frame = key, frame

        def expire() -> None:
            with self.lease.operation():
                if self.frame_id == key:
                    self._discard()

        self.timer = Timer(max(0, frame.expires - time.monotonic()), expire)
        self.timer.daemon = True
        self.timer.start()
        return key

    def _window(self, hwnd: int) -> _Window:
        row = self.backends["active_window"]()
        if (hwnd <= 0 or row.get("hwnd") != hwnd or not row.get("process_id")
                or not row.get("visible") or row.get("minimized") or not row.get("rect")):
            raise _Refused("target_mismatch")
        topology = self.backends["display_topology"].snapshot()
        return _Window(hwnd, row["process_id"], row.get("process", ""), row["title"],
                       CaptureRegion.from_mapping(row["rect"]), topology.generation)

    def _check(self, frame: _Frame, *points: _Point) -> None:
        if self._window(frame.window.hwnd) != frame.window:
            raise _Refused("window_or_display_changed")
        for point in points:
            hit = self.backends["hit_test"](*point)
            root = hit.get("root_window") or hit.get("window") or {}
            if (root.get("hwnd"), root.get("process_id")) != (frame.window.hwnd, frame.window.pid):
                raise _Refused("target_mismatch")

    def _cursor(self) -> _Point:
        return cast(_Point, self.backends["windows"].cursor_position())

    def _crop(self, frame: _Frame, region: Rectangle) -> Any:
        return self._capture(CaptureRegion(*frame.screen((region.left, region.top)),
                                           region.width, region.height))

    def _capture(self, region: CaptureRegion) -> Any:
        raw = _capture_frame(self.context, region=region.as_monitor())
        if (raw.width, raw.height) != (region.width, region.height):
            raise _Refused("capture_geometry_mismatch")
        return capture_frame_to_rgb_array(raw)

    def observe(self, hwnd: StrictInt, region: Rectangle | None = None) -> ImageToolResultEnvelope:
        with self.lease.operation():
            try:
                if not self.context.check_policy("observe", {}) or not self.context.check_policy("screenshot", {}):
                    raise _Refused("policy_denied")
                self._discard()
                window = self._window(hwnd)
                rect = window.bounds
                vl, vt, vr, vb = self.backends["display_topology"].snapshot().virtual_bounds
                left, top = max(vl, rect.left), max(vt, rect.top)
                right, bottom = min(vr, rect.left + rect.width), min(vb, rect.top + rect.height)
                if region is not None:
                    x, y = rect.left + region.left, rect.top + region.top
                    if x < left or y < top or x + region.width > right or y + region.height > bottom:
                        raise _Refused("outside_window")
                    scope = CaptureRegion(x, y, region.width, region.height)
                else:
                    scope = CaptureRegion(left, top, right - left, bottom - top)
                frame = _Frame(window, scope, self._capture(scope), self._cursor(), time.monotonic() + _TTL)
                self._check(frame)
                data = {
                    "frame_id": self._store(frame), "expires_in_ms": _TTL * 1000,
                    "hwnd": hwnd, "process_id": window.pid, "process": window.process,
                    "title": window.title, "window_rect": rect.as_monitor(), "region": scope.as_monitor(),
                    "topology_generation": window.generation, "scale": 1,
                    "coordinate_space": "virtual_physical_px", "origin": [scope.left, scope.top],
                }
                return _image("observe", data, frame.pixels)
            except Exception as exc:
                self._discard()
                code = str(exc) if isinstance(exc, _Refused) else "observation_unavailable"
                return _image("observe", {}, error=code)

    def _run(self, tool: str, frame_id: str, token: str, timeout: int,
             action: Callable[[_Operation], None], *, place: bool = False) -> ToolResultEnvelope:
        op = _Operation(self, tool, token, timeout)
        with self.lease.operation():
            try:
                if not self.context.check_policy(tool, {}):
                    raise _Refused("policy_denied")
                if not self.lease.validate(token=token)["ok"]:
                    raise _Refused("control_lease_required")
                frame = self.frame
                if not frame or frame_id != self.frame_id or time.monotonic() >= frame.expires:
                    raise _Refused("stale_frame")
                self._discard()  # consume before entering any delivery path, including partial failure
                if place != (frame.pending is not None):
                    raise _Refused("invalid_continuation")
                if not 0 <= timeout <= 5000:
                    raise _Refused("invalid_timeout")
                if any(inputs._registry(self.context).snapshot()["counts"].values()):
                    raise _Refused("held_input")
                op.frame = frame
                action(op)
            except _Refused as exc:
                op.error = str(exc)
            except ControlLeaseExpiredError:
                op.error = "control_lease_expired"
            except Exception:
                op.error = "operation_unavailable"
            if tool == "inspect_item":
                return ToolResultEnvelope(tool=tool, status="error" if op.error else "ok",
                                          data=op.data, text=_json(op.data), error=op.error)
            return _image(tool, op.data, op.last, op.error)

    def act_checked(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                    effect: Rectangle, control_lease_token: str,
                    rgb: tuple[StrictInt, StrictInt, StrictInt] | None = None,
                    timeout_ms: StrictInt = 1000) -> ImageToolResultEnvelope:
        def click(op: _Operation) -> None:
            baseline = effect.crop(op.frame.pixels)
            condition: dict[str, Any] = {"kind": "changed"}
            if rgb is not None:
                if any(not 0 <= channel <= 255 for channel in rgb):
                    raise _Refused("invalid_rgb")
                point = (effect.width // 2, effect.height // 2)
                if _same(baseline[point[1], point[0]], rgb):
                    raise _Refused("already_matched")
                condition = {"kind": "color", "point": point, "rgb": rgb, "tolerance": 0}
            op.data["effect"] = effect.model_dump()
            op.execute("click", (x, y), (guard, op.frame.patch(x, y), effect),
                       baseline=baseline, observe=lambda: self._crop(op.frame, effect), condition=condition)

        return cast(ImageToolResultEnvelope, self._run("act_checked", frame_id, control_lease_token, timeout_ms, click))

    def inspect_item(self, frame_id: str, x: StrictInt, y: StrictInt, guard: Rectangle,
                     control_lease_token: str, timeout_ms: StrictInt = 800) -> ToolResultEnvelope:
        def inspect(op: _Operation) -> None:
            window = op.frame.window
            if not poe2.matches_process(window.process):
                raise _Refused("unsupported_process")
            if not self.context.check_policy("get_clipboard", {}) or not self.context.check_policy("mouse_move_relative", {}):
                raise _Refused("policy_denied")
            op.execute("hotkey", (x, y), (guard, op.frame.patch(x, y)))

        return self._run("inspect_item", frame_id, control_lease_token, timeout_ms, inspect)

    def move_verified(self, frame_id: str, mode: Literal["drag", "pick", "place"],
                      source: Rectangle, destination: Rectangle, empty_reference: Rectangle,
                      guard: Rectangle, control_lease_token: str,
                      timeout_ms: StrictInt = 1000) -> ImageToolResultEnvelope:
        def move(op: _Operation) -> None:
            import numpy as np

            frame = op.frame
            cells = (source, destination, empty_reference)
            regions = (*cells, guard)
            if (len({(r.width, r.height) for r in cells}) != 1
                    or any(a.overlaps(b) for a, b in combinations(regions, 2))):
                raise _Refused("invalid_footprints")
            item, target, empty = (r.crop(frame.pixels) for r in cells)
            if _same(item, empty):
                raise _Refused("source_empty")
            if not _same(target, empty):
                raise _Refused("destination_occupied")
            if frame.pending:
                owner, operation_id, original = frame.pending
                if owner != control_lease_token or original != regions:
                    raise _Refused("invalid_continuation")
                op.data.update(operation_id=operation_id, last_confirmed_step="picked")
            expected = np.hstack((empty, empty if mode == "pick" else item))
            op.data.update(mode=mode, source=source.model_dump(), destination=destination.model_dump(),
                           expected="both_empty" if mode == "pick" else "item_at_destination")

            def sample() -> Any:
                # Source and destination must belong to the same capture.
                pixels = self._capture(frame.region)
                if not _same(guard.crop(pixels), guard.crop(frame.pixels)):
                    raise _Refused("guard_changed")
                start, end = source.crop(pixels), destination.crop(pixels)
                op.data["observed"] = {
                    label: "item" if _same(crop, item) else "empty" if _same(crop, empty) else "unknown"
                    for label, crop in (("source", start), ("destination", end))
                }
                return np.hstack((start, end))

            op.execute("drag" if mode == "drag" else "click",
                       destination.center if mode == "place" else source.center,
                       regions, endpoint=destination.center if mode == "drag" else None,
                       baseline=expected, observe=sample,
                       condition={"kind": "unchanged", "epsilon": 0, "change_threshold": 0})
            if mode == "pick":
                frame.cursor = frame.screen(source.center)
                frame.pending = (control_lease_token, op.data["operation_id"], regions)
                frame.expires = time.monotonic() + _TTL
                op.data.update(last_confirmed_step="picked", continuation_id=self._store(frame))
            else:
                op.data["last_confirmed_step"] = "placed"

        return cast(ImageToolResultEnvelope, self._run("move_verified", frame_id, control_lease_token,
                                                      timeout_ms, move, place=mode == "place"))


class _Operation:
    """One non-replayable input plan. Keep images and clipboard out of engine evidence."""

    def __init__(self, app: _Checked, tool: str, token: str, timeout: int) -> None:
        self.app, self.token, self.timeout = app, token, timeout
        self.frame: _Frame
        self.last: Any = None
        self.error: str | None = None
        self.data: dict[str, Any] = {"operation_id": secrets.token_hex(16), "input_sent": False,
                                     "effect_verified": False, "last_confirmed_step": "none"}
        if tool == "move_verified":
            self.data["cursor_state"] = "unknown"
        if tool == "inspect_item":
            self.data["fresh"] = False

    def _validate(self, regions: tuple[Rectangle, ...], points: tuple[_Point, ...], cursor: _Point) -> None:
        frame = self.frame
        self.app._check(frame, *points)
        current = self.app._capture(frame.region)
        for index, region in enumerate(regions):
            reference = regions[2] if frame.pending and index == 0 else region
            if not _same(region.crop(current), reference.crop(frame.pixels)):
                raise _Refused("guard_changed")
        self.app._check(frame, *points)
        if self.app._cursor() != cursor:
            raise _Refused("cursor_moved")
        if time.monotonic() >= frame.expires:
            raise _Refused("stale_frame")
        self.app.lease.check_expiry()

    def execute(self, primitive: str, point: _Point, regions: tuple[Rectangle, ...], *,
                endpoint: _Point | None = None, baseline: Any = None,
                observe: Callable[[], Any] | None = None,
                condition: dict[str, Any] | None = None) -> None:
        context, frame = self.app.context, self.frame
        start = frame.screen(point)
        end = frame.screen(endpoint) if endpoint else None
        points = (start, end) if end else (start,)
        for region in regions:
            region.crop(frame.pixels)
        keys = ["ctrl", "c"] if primitive == "hotkey" else []
        args: dict[str, Any]
        if keys:
            args = {"keys": keys}
        elif end:
            args = {"button": "left", "start_x": start[0], "start_y": start[1], "end_x": end[0], "end_y": end[1]}
        else:
            args = {"button": "left", "x": start[0], "y": start[1], "clicks": 1, "force": False}
        check = inputs._preflight(context, primitive, args, x=start[0], y=start[1],
                                  expected_hwnd=frame.window.hwnd, fail_on_mismatch=True,
                                  require_control_lease=True, control_lease_token=self.token)
        if isinstance(check, ToolResultEnvelope):
            raise _Refused(check.error or "input_refused")
        prepared = inputs._validated_backend(context, primitive, None, keys=keys, button=None if keys else "left")
        if isinstance(prepared, ToolResultEnvelope):
            raise _Refused(prepared.error or "input_unavailable")
        name, backend = prepared
        coords = tuple(CoordinateRequest("virtual_physical_px", *p) for p in points)
        plan = ActionPlan(tool=primitive, coordinates=coords[0], additional_coordinates=coords[1:],
                          expected_hwnd=frame.window.hwnd, fail_on_mismatch=True,
                          verification_enabled=observe is not None, verification=condition,
                          verification_timeout_ms=self.timeout, idempotent=False, max_retries=0)
        previous = 0

        def deliver(_: Any, held: Any) -> dict[str, Any] | None:
            nonlocal previous
            receipt = None
            try:
                self._validate(regions, points, frame.cursor)
                self.data["last_confirmed_step"] = "preflight" if not frame.pending else "picked"
                if keys:
                    clipboard = self.app.backends["clipboard"]
                    self.data["input_sent"] = None
                    backend.move_to(*start, 0.0)
                    self.data["input_sent"] = True
                    self.data["last_confirmed_step"] = "hovered"
                    inputs._sleep(context, 0.12)
                    self._check_hover(start, regions[0])
                    try:
                        previous = clipboard.sequence_number()
                    except RuntimeError:
                        raise _Refused("clipboard_sequence_unavailable") from None
                    for key in keys:
                        held.key_down(key, name)
                    backend.hotkey(*keys)
                    for key in keys:
                        held.key_up(key, name)
                elif end:
                    self.data["input_sent"] = None
                    receipt = inputs.shared_drag_delivery(
                        backend=backend, registry=held, backend_name=name, start_x=start[0], start_y=start[1],
                        end_x=end[0], end_y=end[1], button="left", duration=0.05, hold_before=0,
                        hold_after=0, move_steps=1, sleep_fn=lambda delay: inputs._sleep(context, delay),
                        before_press=lambda: self._validate(regions, points, start),
                    )
                else:
                    # Moving the pointer can itself open a menu or replace the target.
                    if frame.cursor != start:
                        backend.move_to(*start, 0.0)
                        self.data["pointer_moved"] = True
                        self._validate(regions, points, start)
                    self.data["input_sent"] = None
                    held.mouse_down("left", name)
                    backend.click(None, None, clicks=1, interval=0, button="left")
                    held.mouse_up("left", name)
                self.data.update(input_sent=True, last_confirmed_step="copy_sent" if keys else "input_sent")
                return receipt
            except _Refused as exc:
                self.error = str(exc)
                raise

        def after() -> CaptureObservation:
            assert observe is not None
            try:
                self.app._check(frame)
                sample = observe()
                self.app._check(frame)
                if self.app._cursor() != (end or start):
                    raise _Refused("cursor_moved")
                self.last = sample
                return CaptureObservation(value=self.last, evidence={})
            except _Refused as exc:
                self.error = str(exc)
                raise

        engine = self.app.backends["action_engine"]
        result = engine.execute(plan, deliver_fn=deliver,
                                before_fn=lambda: CaptureObservation(value=baseline, evidence={}),
                                after_fn=after, backend_resolver=lambda _: backend)
        self.data["action_receipt"] = bounded_action_receipt(result)
        if "observation" in result.evidence:
            self.data["observation"] = result.evidence["observation"]
        if result.status != "COMPLETED":
            raise _Refused(self.error or result.status.lower())
        if keys:
            self._read_item(previous, start, regions[0])
        self.data.update(effect_verified=True, last_confirmed_step="verified")

    def _check_hover(self, start: _Point, guard: Rectangle) -> None:
        if not _same(self.app._crop(self.frame, guard), guard.crop(self.frame.pixels)):
            raise _Refused("guard_changed")
        self.app._check(self.frame, start)
        if self.app._cursor() != start:
            raise _Refused("cursor_moved")
        self.app.lease.check_expiry()

    def _read_item(self, previous: int, start: _Point, guard: Rectangle) -> None:
        clipboard = self.app.backends["clipboard"]
        deadline = time.monotonic() + self.timeout / 1000
        for _ in range(1 + (self.timeout + 24) // 25):
            self.app._check(self.frame, start)
            try:
                text = clipboard.read_updated_text(previous, self.frame.window.pid)
            except RuntimeError as exc:
                code = str(exc)
                if code not in {"clipboard_busy", "clipboard_sequence_unavailable", "clipboard_sequence_changed",
                                "clipboard_owner_unavailable", "clipboard_owner_mismatch", "clipboard_text_unavailable"}:
                    code = "clipboard_read_failed"
                raise _Refused(code) from None
            if text is not None:
                self._check_hover(start, guard)
                try:
                    self.data["item"] = poe2.parse_item(text)
                except ValueError:
                    raise _Refused("invalid_item_format") from None
                self.data["fresh"] = True
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            inputs._sleep(self.app.context, min(remaining, 0.025))
        raise _Refused("clipboard_not_updated")


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    app = _Checked(context)
    return {fn.__name__: fn for fn in (app.observe, app.act_checked, app.inspect_item, app.move_verified)}
