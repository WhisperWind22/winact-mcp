"""Sequential observation of explicit frame-relative points without click or replay."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
import re
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.core import input_service as inputs
from winact_mcp.core.checked_action import CheckedAction, GuardMode
from winact_mcp.core.clipboard_reader import OwnerRefusal, copy_at
from winact_mcp.core.frame_target import same_pixels
from winact_mcp.core.scan_guard import ScanGuard, _card_present, _delivery_match, guard_diagnostics
from winact_mcp.state.control_state import ControlLeaseExpiredError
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


def validate_scan(frame: Frame, points: list[ScanPoint], guard: Rectangle, delay: int, columns: int,
                  *, limit: int, start_index: int) -> None:
    if not 0 <= start_index < len(points) <= limit or len({p.id for p in points}) != len(points):
        raise FrameRefusal("invalid_scan_points")
    if not 0 <= delay <= 1500 or not 1 <= columns <= 5:
        raise FrameRefusal("invalid_scan_options")
    guard.crop(frame.pixels)
    for p in points:
        frame.screen(p.point)


def layout_digest(frame: Frame, points: list[ScanPoint], guard: ScanGuard, allow_ownerless: bool) -> bytes:
    """Bind a series to the policy, controls, calibrated lattice and ordered points."""
    import numpy as np

    strict = guard.guard_mode == "strict"
    digest = sha256(repr((frame.window, frame.region, allow_ownerless, guard.require_tooltip_match,
                          guard.guard_mode, guard.explicit)).encode())
    if strict:
        digest.update(repr((guard.controls, guard.grid)).encode())
        for region in guard.controls:
            digest.update(np.ascontiguousarray(region.crop(frame.pixels)).data)
        if guard.grid is not None:
            digest.update(np.ascontiguousarray(guard.grid.crop(frame.pixels)).data)
    else:
        # Without visual proof never rebind previous descriptions to a new lease.
        digest.update(sha256(guard.op.token.encode()).digest())
    for point in points:
        digest.update(point.model_dump_json().encode())
        if strict:
            digest.update(np.ascontiguousarray(frame.patch(*point.point).crop(frame.pixels)).data)
    return digest.digest()


def revalidate_series(op: CheckedAction, points: list[ScanPoint], guard: ScanGuard,
                      allow_ownerless: bool, layout: bytes) -> None:
    """A fresh observation is necessary but not sufficient to release prior text."""
    frame = op.frame
    target = op.target
    point = frame.screen(points[0].point)
    if guard.guard_mode == "strict":
        target.check(frame, point)
        current = target.capture(frame.region)
        target.check(frame, point)
        if target.cursor() != frame.cursor:
            raise FrameRefusal("cursor_moved")
        if layout_digest(replace(frame, pixels=current), points, guard, allow_ownerless) != layout:
            raise FrameRefusal("scan_context_changed")
    else:
        target.validate(frame, (), (point,), frame.cursor, {})
    inputs.lease(op.context).check_expiry()
    frame.check_age()


def hover_layout(frame: Frame, points: list[ScanPoint], guard: Rectangle, mode: GuardMode, token: str) -> bytes:
    """Require the same controls and point patches on continuation."""
    import numpy as np

    digest = sha256(repr((frame.window, frame.region, guard, mode, tuple(points))).encode())
    if mode != "strict":
        digest.update(sha256(token.encode()).digest())
    else:
        for region in (guard, *(frame.patch(*p.point) for p in points)):
            digest.update(np.ascontiguousarray(region.crop(frame.pixels)).data)
    return digest.digest()


def revalidate_hover(op: CheckedAction, points: list[ScanPoint], guard: Rectangle,
                     mode: GuardMode, layout: bytes) -> None:
    frame = op.frame
    op.target.check(frame, frame.cursor)
    pixels = op.target.capture(frame.region)
    op.target.check(frame, frame.cursor)
    if op.target.cursor() != frame.cursor:
        raise FrameRefusal("cursor_moved")
    if hover_layout(replace(frame, pixels=pixels), points, guard, mode, op.token) != layout:
        raise FrameRefusal("scan_context_changed")
    inputs.lease(op.context).check_expiry()
    frame.check_age()


def _sample(op: CheckedAction, point: Point, guard: Rectangle | ScanGuard | None) -> Any:
    if isinstance(guard, ScanGuard):
        return guard.sample(point, tooltip=True)
    target, frame = op.target, op.frame
    cursor = frame.screen(point)
    target.check(frame, cursor)
    pixels = target.capture(frame.region)
    target.check(frame, cursor)
    if guard is not None and not same_pixels(guard.crop(pixels), guard.crop(frame.pixels)):
        op.data.update(guard_diagnostics((guard,), frame.pixels, pixels), region=guard.model_dump())
        raise FrameRefusal("guard_changed")
    if target.cursor() != cursor:
        raise FrameRefusal("cursor_moved")
    inputs.lease(op.context).check_expiry()
    frame.check_age()
    return pixels


def sample_tooltip(op: CheckedAction, point: Point, guard: Rectangle | ScanGuard | None, baseline: Any,
                   delay: int, *, adaptive: bool = False) -> tuple[Rectangle, Any] | None:
    from winact_mcp.core.tooltip import find_tooltip

    if isinstance(guard, ScanGuard) and guard.card is not None:
        return guard.card
    deadline = time.monotonic() + op.timeout / 1000
    interval = 0.05 if adaptive else 0.06
    initial = min(delay, 60) if adaptive else delay
    dark_rim = adaptive and op.frame.window.process.lower() == "gw2-64.exe"
    inputs.sleep(op.context, initial / 1000)
    first = _sample(op, point, guard)
    for _ in range(1 + int(op.timeout / (interval * 1000))):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        inputs.sleep(op.context, min(remaining, interval))
        second = _sample(op, point, guard)
        bounds = find_tooltip(baseline, first, second, point, dark_rim=dark_rim)
        if bounds is not None:
            crop = bounds.crop(second)
            if not adaptive or _same_card(bounds.crop(first), crop):
                return bounds, crop
        first = second
    return None


_LOCAL_FAILURES = {
    "clipboard_not_updated": "no_update",
    "clipboard_busy": "clipboard_busy",
    "clipboard_text_unavailable": "clipboard_text_unavailable",
    "clipboard_sequence_changed": "clipboard_sequence_changed",
    "clipboard_sequence_unavailable": "clipboard_sequence_unavailable",
    "clipboard_read_failed": "clipboard_read_failed",
}


def _same_card(before: Any, after: Any) -> bool:
    """Allow low-contrast animation without accepting changed text strokes."""
    import numpy as np
    from winact_mcp.core.tooltip import _changed

    if same_pixels(before, after):
        return True
    # Translucent glyphs also pick up background animation. A change to
    # even one high-contrast stroke must still invalidate the sample.
    changed = _changed(before, after, 24)
    if changed.mean() > 0.01:
        return False
    # Rounded gold trim is translucent over the animated world. Restrict
    # the glyph check to the interior, retaining the global change limit.
    if min(changed.shape) >= 96:
        changed[:, :5] = changed[:, -5:] = False
    return not (np.any(before[changed] >= 70) or np.any(after[changed] >= 70))


def corroborate(op: CheckedAction, point: Point, guard: ScanGuard, text: str,
                hovered: Any, image: tuple[Rectangle, Any] | None, *, tooltip_match: bool) -> str:
    def stable() -> bool:
        if guard.guard_mode == "off":
            return True
        pixels = guard.sample(point)
        return guard.stable(hovered, op.frame.patch(*point).crop(pixels)) and (
            not tooltip_match or image is not None and guard.stable(
                image[1], image[0].crop(pixels), "tooltip_changed"
            )
        )

    if tooltip_match:
        return "tooltip_confirmed" if stable() else "item_position_changed"
    # The repeat revalidates the hovered patch just before its hotkey.
    try:
        repeated, _ = copy_at(op, point, guard, allow_ownerless=True, expected_hover=hovered)
    except FrameRefusal as exc:
        code = str(exc)
        if code in _LOCAL_FAILURES or code in {"clipboard_owner_unavailable", "item_position_changed"}:
            return code
        raise
    if repeated.text != text:
        return "copy_mismatch"
    if not stable():
        return "item_position_changed"
    return "repeat_copy_confirmed"


def inspect_point(op: CheckedAction, point: Point, guard: ScanGuard, *, allow_ownerless: bool,
                  images: bool, delay: int, ref: str,
                  capture_fallback: bool = True, transfer: bool = False,
                  on_copy: Callable[[], None] | None = None,
                  expected_fingerprint: str | None = None) -> tuple[dict[str, Any], tuple[Rectangle, Any] | None]:
    from winact_mcp.extensions.poe2 import _MAX_CHARS, ItemFormatError, parse_item

    baseline = guard.begin(point)
    row: dict[str, Any] = {"usable": False, "fresh": False}
    image = None
    previous_receipt = op.data.get("action_receipt")
    try:
        try:
            update, hovered = copy_at(op, point, guard, allow_ownerless=allow_ownerless)
        finally:
            if on_copy is not None and op.data.get("last_confirmed_step") == "copy_sent":
                receipt = op.data.get("action_receipt")
                if receipt is not None and receipt is not previous_receipt and receipt["status"] == "COMPLETED":
                    on_copy()
    except OwnerRefusal as exc:
        row.update(status=str(exc), owner_verified=False, owner_status=exc.reason,
                   failure_stage="association", failure_reason=str(exc),
                   retryable=exc.reason in {"owner_lookup_failed", "pid_unavailable", "freshness_expired"})
    except FrameRefusal as exc:
        code = str(exc)
        if code == "clipboard_owner_unavailable":
            row.update(status=code, owner_verified=False, owner_status="unavailable",
                       failure_stage="association", failure_reason=code, retryable=False)
        elif code in _LOCAL_FAILURES:
            row.update(status=_LOCAL_FAILURES[code], failure_stage="copy",
                       failure_reason=code, retryable=True)
        else:
            raise
    else:
        row.update(fresh=True, clipboard_changed=True, freshness=update.freshness,
                   owner_verified=update.owner_verified,
                   owner_status=update.owner_status or ("pid_matched" if update.owner_verified else "null_owner"))
        try:
            item = parse_item(update.text, standard_only=transfer)
        except ItemFormatError as exc:
            row.update(format_valid=False, failure_stage="parse", failure_reason=exc.reason, retryable=False)
            if transfer:
                row["status"] = "invalid_item_format"
            else:
                row.update(status="unparsed", raw_text=update.text[:_MAX_CHARS])
                if len(update.text) > _MAX_CHARS:
                    row["raw_text_truncated"] = True
        else:
            row["format_valid"] = True
            fingerprint = sha256(update.text.encode()).hexdigest()
            if images or (expected_fingerprint is None and guard.require_tooltip_match
                          and not update.owner_verified and op.timeout > delay):
                image = sample_tooltip(op, point, guard, baseline, delay)
            if expected_fingerprint is not None:
                # An exact expected description with a verified locked hover
                # is stronger than an OCR guess about the tooltip title.
                if fingerprint != expected_fingerprint:
                    confirmation = "equipment_description_mismatch"
                elif update.owner_verified:
                    confirmation = "pid_matched"
                else:
                    confirmation = corroborate(op, point, guard, update.text, hovered, None, tooltip_match=False)
            elif not guard.require_tooltip_match:
                confirmation = "pid_matched" if update.owner_verified else "fresh_copy"
            else:
                from winact_mcp.core.item_evidence import tooltip_verdict

                verdict = tooltip_verdict(image[1], item) if image else "unknown"
                if verdict not in {"match", "unknown"}:
                    confirmation = "tooltip_mismatch"
                    row["tooltip_conflict"] = verdict
                elif update.owner_verified:
                    confirmation = "pid_matched"
                else:
                    confirmation = corroborate(op, point, guard, update.text, hovered, image,
                                               tooltip_match=verdict == "match")
            row["confirmation"] = confirmation
            if confirmation in {"pid_matched", "fresh_copy", "tooltip_confirmed", "repeat_copy_confirmed"}:
                row.update(status="ok", usable=True, item=item, text=update.text, text_ref=ref,
                           fingerprint=fingerprint)
            else:
                row.update(failure_stage="association", failure_reason=confirmation, retryable=confirmation in _LOCAL_FAILURES)
                if confirmation in {"copy_mismatch", "tooltip_mismatch", "item_position_changed",
                                    "equipment_description_mismatch"}:
                    row["status"] = confirmation
                else:
                    row.update(status="unconfirmed", item=item)
    if capture_fallback and row["status"] == "clipboard_owner_unavailable" and op.context.check_policy("screenshot", {}):
        image = sample_tooltip(op, point, guard, baseline, delay)
    guard.finish(point, image)
    return row, image


def read_confirmed(op: CheckedAction, point: Point, guard: Rectangle, *, footprint: Rectangle | None = None,
                   locked_hover: tuple[Rectangle, ...] = (), expected_fingerprint: str | None = None,
                   locked_item: Callable[[Any], None] | None = None, inventory_source: bool = False) -> str:
    """Return a verified description; a locked hover must be restored by its caller."""
    if (expected_fingerprint is not None and not locked_hover
            or locked_item is not None and expected_fingerprint is None):
        raise ValueError("Known descriptions require a locked hover")
    tracker = ScanGuard(op, guard, locked_hover=locked_hover, locked_item=locked_item)
    if inventory_source:
        tracker.bind_inventory_source(point, footprint=footprint)
    tracker.inventory_footprint = footprint
    row, _ = inspect_point(op, point, tracker, images=False, delay=0,
                           allow_ownerless=not op.context.config.get("poe2_require_clipboard_owner", False),
                           ref="text:item", transfer=True, expected_fingerprint=expected_fingerprint)
    if not row["usable"]:
        raise FrameRefusal(row["status"])
    return str(row["text"])


def park_cursor(op: CheckedAction, guard: Rectangle, mode: GuardMode) -> None:
    # The parking point still requires target, cursor and lease checks in off
    # mode, but its pixels need not match the original frame.
    if mode == "off":
        op.execute(guard.center, (), hover=True)
    else:
        op.execute(guard.center, (guard,), hover=True, pixel_match=_delivery_match(op, (guard,), (guard,), exact=True))
    op.frame = replace(op.frame, cursor=op.frame.screen(guard.center))
    inputs.sleep(op.context, 0.12)


def clear_hover(op: CheckedAction, scan: Scan, guard: Rectangle, mode: GuardMode) -> None:
    """Do not let a previous card's fade be attributed to the next point."""
    if scan.last_hover is None:
        return
    bounds, previous, original = scan.last_hover
    # Park away from both points, then require the old panel's pixels to clear.
    park_cursor(op, guard, mode)
    for _ in range(8):
        frame = op.frame
        op.target.check(frame, frame.cursor)
        pixels = op.target.capture(frame.region)
        op.target.check(frame, frame.cursor)
        if op.target.cursor() != frame.cursor:
            raise FrameRefusal("cursor_moved")
        inputs.lease(op.context).check_expiry()
        frame.check_age()
        current = bounds.crop(pixels)
        if not _same_card(previous, current) and not _card_present(original, previous, current):
            scan.last_hover = None
            return
        inputs.sleep(op.context, 0.05)
    raise FrameRefusal("tooltip_not_cleared")


_NUMBER = re.compile(r"(?<![\w.])[+−-]?\d+(?:[.,]\d+)?(?![\w.])")


def _hover_reading(op: CheckedAction, point: Point, bounds: Rectangle, crop: Any,
                   guard: Rectangle | None) -> dict[str, Any] | None:
    import numpy as np

    from winact_mcp.core.item_evidence import _spaced_card
    from winact_mcp.ocr.reading import normalize_text, read_crop

    card_center = op.frame.screen(bounds.center)
    op.target.check(op.frame, card_center)
    pixels = crop
    if min(crop.shape[:2]) >= 96 and crop.shape[1] >= 128:
        # Decorative rules otherwise join glyph rows; keep the original RGB
        # crop for both delivery evidence and the uncertain-result fallback.
        spaced = _spaced_card(crop.max(axis=2), scale=1.25)
        if spaced is not None:
            pixels = np.broadcast_to(spaced, (*spaced.shape[:2], 3))
    deadline = min(op.frame.expires, time.monotonic() + 4.0)
    reading = read_crop(op.context, pixels, language="auto", kind="text", preserve_lines=True, deadline=deadline)
    heading = None
    if pixels is not crop and reading.status == "confirmed":
        # Row separation can omit faint lines. Only a corroborating name
        # from the original header can identify the first detached line.
        height = round(crop.shape[1] * .105)
        trim = round(crop.shape[1] * .09)
        heading = read_crop(op.context, crop[8:height, trim:-trim], deadline=deadline)
    op.target.check(op.frame, card_center)
    if not _same_card(crop, bounds.crop(_sample(op, point, guard))):
        raise FrameRefusal("tooltip_changed")
    if reading.status != "confirmed" or not reading.text:
        return None
    lines = [line.strip() for line in reading.text.splitlines() if line.strip()]
    if not lines or not any(char.isalpha() for char in lines[0]):
        return None
    name = lines[0]
    if pixels is not crop and (heading is None or heading.status != "confirmed" or not heading.text
                              or normalize_text(heading.text) != normalize_text(name)):
        return None
    result: dict[str, Any] = {"name": name, "properties": lines[1:], "confidence": reading.confidence}
    numbers = _NUMBER.findall(" ".join(lines))
    if len(numbers) == 1:
        number = numbers[0].replace("−", "-").replace(",", ".")
        if len(number) <= 15:
            result["value"] = float(number) if "." in number else int(number)
    return result


def _hover(op: CheckedAction, scan: Scan, p: ScanPoint, guard: Rectangle,
           delay: int, mode: GuardMode) -> tuple[Rectangle, Any] | None:
    clear_hover(op, scan, guard, mode)
    frame = op.frame
    baseline = frame.pixels
    if scan.rows:
        patch = frame.patch(*p.point)
        baseline = op.target.capture(frame.region)
        if mode == "strict" and (not same_pixels(patch.crop(baseline), patch.crop(frame.pixels))
                                 or not same_pixels(guard.crop(baseline), guard.crop(frame.pixels))):
            if frame.cursor != frame.screen(guard.center):
                park_cursor(op, guard, mode)
                frame = op.frame
                baseline = op.target.capture(frame.region)
            # Already parked: wait without further input while a fading card
            # covers either region. Never replace the observed reference.
            for _ in range(min(op.timeout // 50, 8)):
                if (same_pixels(patch.crop(baseline), patch.crop(frame.pixels))
                        and same_pixels(guard.crop(baseline), guard.crop(frame.pixels))):
                    break
                op.target.check(frame, frame.cursor)
                if op.target.cursor() != frame.cursor:
                    raise FrameRefusal("cursor_moved")
                inputs.lease(op.context).check_expiry()
                frame.check_age()
                inputs.sleep(op.context, 0.05)
                baseline = op.target.capture(frame.region)
    op.point_input(p.point, guard, mode, point_id=p.id)
    image = sample_tooltip(op, p.point, None if mode == "off" else guard, baseline, delay, adaptive=True)
    op.frame = replace(frame, cursor=frame.screen(p.point))
    if image is not None:
        bounds, crop = image
        scan.last_hover = bounds, crop.copy(), bounds.crop(baseline).copy()
    return image


def scan_point(op: CheckedAction, scan: Scan, p: ScanPoint, guard: Rectangle | ScanGuard, *,
               point_index: int, images: bool, delay: int, allow_ownerless: bool = False, compact: bool = False,
               guard_mode: GuardMode = "strict") -> None:
    row = p.model_dump()
    if isinstance(guard, ScanGuard):
        copied = False

        def note_copy() -> None:
            nonlocal copied
            copied = True

        try:
            evidence, image = inspect_point(op, p.point, guard, allow_ownerless=allow_ownerless,
                                            images=images, delay=delay, ref=f"text:{p.id}",
                                            capture_fallback=images or not compact, on_copy=note_copy)
        except Exception as exc:
            if copied and scan.checkpoint is not None:
                reason = (str(exc) if isinstance(exc, FrameRefusal) else
                          "control_lease_expired" if isinstance(exc, ControlLeaseExpiredError) else
                          "operation_unavailable")
                stage = "guard" if reason == "guard_changed" else "post_copy"
                scan.checkpoint.interrupt_copy(point_index, stage, reason)
            raise
        row.update(evidence)
        images = not compact and (images or row["status"] == "clipboard_owner_unavailable")
    else:
        image = _hover(op, scan, p, guard, delay, guard_mode)
        row.update(status="unverified", usable=False)
        if image is not None:
            bounds, crop = image
            ref = f"result:{p.id}"
            observed = _hover_reading(op, p.point, bounds, crop, None if guard_mode == "off" else guard)
            if observed is not None:
                row.update(status="ok", usable=True, result_ref=ref, bounds=bounds.model_dump(), **observed)
                scan.observations[ref] = {**observed, "result_ref": ref, "status": "ok",
                                          "bounds": row["bounds"], "usable": True}
                images = False
            else:
                row.update(status="unconfirmed", bounds=bounds.model_dump())
    if images:
        row["image_status"] = "unverified"
    # Unparsed previews stay in this row, never in the resumable text index.
    if images and image is not None:
        bounds, crop = image
        if scan.keep_image(f"image:{p.id}", crop):
            row.update(image_status="ok", image_ref=f"image:{p.id}", bounds=bounds.model_dump())
        else:
            row["image_status"] = "image_budget_exceeded"
    if isinstance(guard, Rectangle) and not row["usable"]:
        row["result_ref"] = f"result:{p.id}"
        scan.observations[row["result_ref"]] = {
            key: value for key, value in row.items() if key in
            {"status", "image_status", "image_ref", "bounds", "result_ref", "usable"}
        }
    if "text_ref" in row:
        scan.texts[row["text_ref"]] = row["text"]
    scan.rows.append(row)
