"""Sequential observation of explicit frame-relative points without click or replay."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.clipboard_reader import copy_at
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle
from winact_mcp.state.scan_results import Scan


class ScanPoint(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_.-]{1,32}$")
    x: int = Field(ge=0)
    y: int = Field(ge=0)

    @property
    def point(self) -> Point:
        return self.x, self.y


def validate_scan(frame: Frame, points: list[ScanPoint], guard: Rectangle, delay: int, columns: int) -> None:
    if not 1 <= len(points) <= 20 or len({p.id for p in points}) != len(points):
        raise FrameRefusal("invalid_scan_points")
    if not 0 <= delay <= 1500 or not 1 <= columns <= 5:
        raise FrameRefusal("invalid_scan_options")
    guard.crop(frame.pixels)
    for p in points:
        frame.screen(p.point)


def _sample(op: CheckedAction, point: Point, guard: Rectangle) -> Any:
    target, frame = op.target, op.frame
    cursor = frame.screen(point)
    target.check(frame, cursor)
    pixels = target.capture(frame.region)
    target.check(frame, cursor)
    if not same_pixels(guard.crop(pixels), guard.crop(frame.pixels)):
        raise FrameRefusal("guard_changed")
    if target.cursor() != cursor:
        raise FrameRefusal("cursor_moved")
    inputs.lease(op.context).check_expiry()
    frame.check_age()
    return pixels


def sample_tooltip(op: CheckedAction, point: Point, guard: Rectangle, baseline: Any,
                   delay: int) -> tuple[Rectangle, Any] | None:
    from winact_mcp.core.tooltip import find_tooltip

    deadline = time.monotonic() + op.timeout / 1000
    inputs.sleep(op.context, delay / 1000)
    first = _sample(op, point, guard)
    for _ in range(1 + op.timeout // 60):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        inputs.sleep(op.context, min(remaining, 0.06))
        second = _sample(op, point, guard)
        bounds = find_tooltip(baseline, first, second, point)
        if bounds is not None:
            return bounds, bounds.crop(second)
        first = second
    return None


def scan_point(op: CheckedAction, scan: Scan, p: ScanPoint, guard: Rectangle, *,
               parse: Callable[[str], dict[str, Any]] | None, images: bool, delay: int,
               allow_ownerless: bool = False, retain_properties: bool = False) -> None:
    row: dict[str, Any] = p.model_dump()
    frame = op.frame
    # After point one the previous tooltip may still be visible. Never compare
    # its replacement to the initial frame and mistake a stale card for a new one.
    baseline = op.target.capture(frame.region) if scan.rows else frame.pixels
    update = None
    if parse is None:
        op.execute(p.point, (guard, frame.patch(*p.point)), hover=True)
    else:
        try:
            update = copy_at(op, p.point, guard, allow_ownerless=allow_ownerless)
        except FrameRefusal as exc:
            if str(exc) == "clipboard_owner_unavailable":
                row["status"] = "clipboard_owner_unavailable"
                images = True
            elif str(exc) == "clipboard_not_updated":
                row["status"] = "no_update"
            else:
                raise
        if update is not None:
            try:
                item = parse(update.text)
            except ValueError:
                row["status"] = "invalid_item_format"
                images = images or not update.owner_verified
            else:
                if update.owner_verified:
                    row.update(status="ok", owner_verified=True, text_ref=f"text:{p.id}",
                               fingerprint=sha256(update.text.encode()).hexdigest(),
                               item=item if retain_properties else {k: v for k, v in item.items() if k != "properties"})
                else:
                    row.update(status="owner_unverified", owner_verified=False, item=item)
    image = None
    if images:
        image = sample_tooltip(op, p.point, guard, baseline, delay)
        row["image_status"] = "unverified"
    # Commit only a fully validated point. Never keep a full capture or invalid text.
    if image is not None:
        bounds, crop = image
        if scan.keep_image(f"image:{p.id}", crop):
            row.update(image_status="ok", image_ref=f"image:{p.id}", bounds=bounds.model_dump())
        else:
            row["image_status"] = "image_budget_exceeded"
    if parse is None:
        row["status"] = row["image_status"]
    if update is not None and "text_ref" in row:
        scan.texts[row["text_ref"]] = update.text
    scan.rows.append(row)
    op.frame = replace(frame, cursor=frame.screen(p.point))
