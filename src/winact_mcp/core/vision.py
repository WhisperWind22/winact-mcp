"""Foreground-bound read-only sampling and named region OCR."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
import re
from typing import Annotated, Any

from pydantic import Field, model_validator

from winact_mcp.backends.capture import MAX_CAPTURE_HEIGHT, MAX_CAPTURE_PIXELS, MAX_CAPTURE_WIDTH, CaptureBackendUnavailableError
from winact_mcp.core.action_engine import ActionTargetMismatchError
from winact_mcp.core.display_topology import DisplayTopologyUnavailable
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.native_calibration import Landmark, NativeProfile, native_candidates, observed_dpi, select_profile
from winact_mcp.core.vision_calibration import POE2_REGION_NAMES, PASSIVE_POINTS, NamedRegion, calibrate_named
from winact_mcp.ocr.reading import Language, OCRReading, ReadKind, ReadStatus, ReadValue, normalize_text, parse_value, read_crop
from winact_mcp.state.control_state import ControlLeaseExpiredError, ControlLeaseManager
from winact_mcp.state.frames import Frame, FrameRefusal, Point, Rectangle
from winact_mcp.tools.context import ToolContext


class RegionSpec(Rectangle):
    id: str = Field(pattern=r'^[a-zA-Z0-9_.-]{1,64}$', description='Caller-chosen name for the result.')
    kind: ReadKind = Field(default='text', description='Parse text, a plain number, a percent, or a numerator/denominator.')


RegionRequest = RegionSpec | Annotated[str, Field(pattern=r'^[a-zA-Z0-9_.-]{1,64}$')]
MAX_READ_REGIONS = 16


class RegionCalibration(NativeProfile):
    landmarks: list[Landmark] = Field(min_length=2, max_length=8)
    regions: list[RegionSpec] = Field(min_length=1, max_length=MAX_READ_REGIONS)

    @model_validator(mode='after')
    def _validate_regions(self) -> RegionCalibration:
        ids = {r.id for r in self.regions}
        if len(ids) != len(self.regions) or ids & POE2_REGION_NAMES:
            raise ValueError('calibrated region IDs must be unique and must not replace built-in PoE 2 IDs')
        if any(not self.contains(r) for r in (*self.regions, *(landmark.region for landmark in self.landmarks))):
            raise ValueError('calibrated rectangle lies outside the native window dimensions')
        if any(a.region.overlaps(b.region) for i, a in enumerate(self.landmarks) for b in self.landmarks[i + 1:]):
            raise ValueError('calibration landmarks must be independent')
        return self


@dataclass(frozen=True, slots=True)
class RegionReading:
    id: str
    region: Rectangle | None
    reading: OCRReading | None
    pixels: Any = None
    fields: dict[str, OCRReading] | None = None

    @property
    def status(self) -> str:
        return self.reading.status if self.reading is not None else 'visual_only' if self.region else 'not_calibrated'

    @property
    def text(self) -> str | None:
        return self.reading.text if self.reading is not None else None

    @property
    def value(self) -> ReadValue | None:
        return self.reading.value if self.reading is not None else None

    @property
    def confidence(self) -> float | None:
        return self.reading.confidence if self.reading is not None else None

    def as_dict(self) -> dict[str, Any]:
        row: dict[str, Any] = {'id': self.id, 'region': self.region.model_dump() if self.region else None,
               'status': self.status, 'text': self.text, 'value': self.value, 'confidence': self.confidence,
               'backend': self.reading.backend if self.reading is not None else None}
        if self.fields is not None:
            row['fields'] = {key: {'value': field.value, 'status': field.status, 'confidence': field.confidence}
                             for key, field in self.fields.items()}
        return row


OBSERVATION_ERRORS = (FrameRefusal, ControlLeaseExpiredError, ActionTargetMismatchError,
                      CaptureBackendUnavailableError, DisplayTopologyUnavailable, ImportError, OSError)


def unknown_evidence(exc: Exception) -> dict[str, str]:
    """For multi-frame checks, distinguish a changed target from missing observations."""
    reason = 'target_mismatch' if isinstance(exc, ActionTargetMismatchError) else observation_error(exc)
    return {'status': 'unknown', 'reason': reason}


def require_observation_lease(lease: ControlLeaseManager, token: str) -> None:
    lease.check_expiry()
    if not token.isascii() or not lease.validate(token=token)['ok']:
        raise FrameRefusal('control_lease_required')


def observation_error(exc: Exception) -> str:
    if isinstance(exc, FrameRefusal):
        return str(exc)
    if isinstance(exc, ControlLeaseExpiredError):
        return 'control_lease_expired'
    return 'observation_unavailable'


def require_read(context: ToolContext, tool: str) -> None:
    if not all(context.check_policy(name, {}) for name in (tool, 'observe', 'screenshot')):
        raise FrameRefusal('policy_denied')


def bounds(regions: list[Rectangle]) -> Rectangle:
    left, top = min(r.left for r in regions), min(r.top for r in regions)
    width = max(r.left + r.width for r in regions) - left
    height = max(r.top + r.height for r in regions) - top
    if width > MAX_CAPTURE_WIDTH or height > MAX_CAPTURE_HEIGHT or width * height > MAX_CAPTURE_PIXELS:
        raise FrameRefusal('regions_too_large')
    return Rectangle(left=left, top=top, width=width, height=height)


def evidence_regions(regions: list[Rectangle], *, max_pixels: int) -> tuple[Rectangle, tuple[Rectangle, ...]]:
    """Bound one window capture and express its evidence boxes relative to that crop."""
    crop = bounds(regions)
    if crop.width * crop.height > max_pixels:
        raise FrameRefusal('evidence_regions_too_large')
    return crop, tuple(_offset(box, -crop.left, -crop.top) for box in regions)


def region_points(frame: Frame, region: Rectangle, *, sample_points: tuple[Point, ...] = ()) -> tuple[Point, ...]:
    """Map the region's boundary checks and crop-local samples to screen pixels."""
    x, y = region.left, region.top
    r, b = x + region.width - 1, y + region.height - 1
    points = (region.center, (x, y), (x, b), (r, y), (r, b), *((x + sx, y + sy) for sx, sy in sample_points))
    return tuple(dict.fromkeys(frame.screen(point) for point in points))


def sample_region(target: FrameTarget, frame: Frame, region: Rectangle, *, cursor: Point | None = None,
                  sample_points: tuple[Point, ...] = ()) -> Any:
    points = region_points(frame, region, sample_points=sample_points)
    bounds([region])
    frame.check_age()
    target.check(frame, *points)
    pixels = target.crop(frame, region)
    target.check(frame, *points)
    if cursor is not None and target.cursor() != cursor:
        raise FrameRefusal('cursor_moved')
    frame.check_age()
    return pixels


def _offset(box: Rectangle, dx: int, dy: int) -> Rectangle:
    return Rectangle(left=box.left + dx, top=box.top + dy, width=box.width, height=box.height)


_RESISTANCE_KEYS = ('fire', 'cold', 'lightning', 'chaos')
_POINTS_ROW = re.compile(rf'(?:{PASSIVE_POINTS})[: ]+([0-9]{{1,3}})|([0-9]{{1,3}}) (?:{PASSIVE_POINTS})')


def _read_named(identifier: str, region: NamedRegion, read: Callable[[Rectangle, ReadKind], OCRReading]
                ) -> tuple[OCRReading, dict[str, OCRReading] | None]:
    if identifier == 'poe2.character.resistances':
        fields = {}
        for key in _RESISTANCE_KEYS:
            box = region.cells.get(key)
            row = read(box, 'percent') if box else OCRReading(None, None, None, 'unavailable', None)
            if row.status == 'confirmed' and (
                    not isinstance(row.value, (int, float)) or not -100 <= row.value <= 100):
                row = replace(row, value=None, status='uncertain')
            fields[key] = row
        confirmed = all(row.status == 'confirmed' for row in fields.values())
        text = '\n'.join(f'{key}: {row.value}%' for key, row in fields.items() if row.value is not None) or None
        confidence = min((row.confidence for row in fields.values() if row.confidence is not None), default=None)
        return OCRReading(text, text if confirmed else None, confidence,
                          'confirmed' if confirmed else 'uncertain', None), fields

    if identifier == 'poe2.passives.points':
        box = region.cells.get('points')
        cell = read(box, 'number') if box else None
        if cell and cell.status == 'confirmed' and isinstance(cell.value, int) and 0 <= cell.value <= 999:
            return cell, None
        row = read(region.area, 'text')
        match = _POINTS_ROW.fullmatch(normalize_text(row.text)) if row.status == 'confirmed' and row.text else None
        value = int(match[1] or match[2]) if match else None
        # A whole-row read cannot overrule contradictory evidence from
        # its isolated numerical cell.
        isolated = parse_value(cell.text, 'number') if cell and cell.text else None
        if isolated is not None and value != isolated:
            value = None
        status: ReadStatus = 'confirmed' if value is not None else (
            'unavailable' if row.status == 'unavailable' else 'uncertain')
        return replace(row, value=value, status=status), None

    reading = read(region.area, 'text')
    if identifier == 'poe2.inventory.gold' and reading.status == 'confirmed' and reading.text:
        numbers = re.findall(r'[0-9]+(?:[ \u00a0\u202f][0-9]{3})*', reading.text)
        gold = parse_value(numbers[0], 'number') if len(numbers) == 1 else None
        reading = replace(reading, value=gold, status='uncertain' if gold is None else 'confirmed')
    return reading, None


def _calibrated_regions(context: ToolContext, target: FrameTarget, frame: Frame, pixels: Any,
                        profiles: Sequence[RegionCalibration], names: set[str]) -> dict[str, RegionSpec]:
    relevant = [p for p in profiles if any(r.id in names for r in p.regions)]
    dpi = observed_dpi(context, frame) if any(p.dpi is not None for p in relevant) else None
    selected, _ = select_profile(
        native_candidates(relevant, frame, pixels, dpi),
        lambda p: all(mark.matches(context, pixels, frame.captured_at) for mark in p.landmarks),
    )
    if selected is None:
        return {}
    target.check(frame, *(frame.screen((mark.region.left + sample.x, mark.region.top + sample.y))
                          for mark in selected.landmarks for sample in mark.samples))
    return {r.id: r for r in selected.regions if r.id in names}


def read_observed_regions(context: ToolContext, target: FrameTarget, frame: Frame, pixels: Any,
                          capture_box: Rectangle, regions: list[RegionRequest], *, language: Language,
                          min_confidence: float, check: Callable[[], None],
                          calibrations: Sequence[RegionCalibration] = ()) -> list[RegionReading]:
    """Read a synchronized capture already checked by the caller. Boxes are frame-relative."""
    names = {r for r in regions if isinstance(r, str)}
    custom = {r.id for p in calibrations for r in p.regions if r.id in names}
    names -= custom
    if names:
        from winact_mcp.extensions.poe2 import matches_process

        if not matches_process(frame.window.process):
            raise FrameRefusal('named_region_target_mismatch')
    check()
    calibrated = _calibrated_regions(context, target, frame, pixels, calibrations, custom) if custom else {}
    named = calibrate_named(context, pixels, names, language)
    check()
    rows = []
    for request in regions:
        fitted = None
        if isinstance(request, str) and request in custom:
            if (resolved := calibrated.get(request)) is None:
                rows.append(RegionReading(request, None, None))
                continue
            request = resolved
        if isinstance(request, str):
            fitted = named.get(request)
            if fitted is None:
                rows.append(RegionReading(request, None, None))
                continue
            box = fitted.area
            area = _offset(box, capture_box.left, capture_box.top)
            kind: ReadKind = 'text'
            identifier = request
        else:
            area = Rectangle(**request.model_dump(include={'left', 'top', 'width', 'height'}))
            box = _offset(area, -capture_box.left, -capture_box.top)
            kind = request.kind
            identifier = request.id
        points = region_points(frame, area)
        target.check(frame, *points)
        crop = box.crop(pixels)
        if identifier in {'poe2.inventory.backpack', 'poe2.stash.grid'} and isinstance(request, str):
            rows.append(RegionReading(identifier, area, None, crop))
            continue
        fields = None
        if fitted is None:
            reading = read_crop(context, crop, language=language, kind=kind, min_confidence=min_confidence)
        else:
            def read_field(field: Rectangle, kind: ReadKind) -> OCRReading:
                check()
                field_area = _offset(field, capture_box.left, capture_box.top)
                target.check(frame, *region_points(frame, field_area))
                return read_crop(context, field.crop(pixels), language=language, kind=kind,
                                 min_confidence=min_confidence)

            reading, fields = _read_named(identifier, fitted, read_field)
        check()
        target.check(frame, *points)
        rows.append(RegionReading(identifier, area, reading, None if reading.status == 'confirmed' else crop, fields))
    return rows


def validate_requests(regions: list[RegionRequest]) -> None:
    if not 1 <= len(regions) <= MAX_READ_REGIONS or len({r if isinstance(r, str) else r.id for r in regions}) != len(regions):
        raise FrameRefusal('invalid_regions')


def read_frame_regions(context: ToolContext, target: FrameTarget, frame: Frame, regions: list[RegionRequest], *,
                       language: Language = 'auto', min_confidence: float = .8,
                       check: Callable[[], None] | None = None) -> list[RegionReading]:
    """Recapture regions under the caller's lease and preserve the original frame's identity."""
    require_read(context, 'read_regions')
    validate_requests(regions)
    from winact_mcp.core import input_service as inputs
    from winact_mcp.core.item_evidence import ocr_session

    check_lease = check or inputs.lease(context).check_expiry

    def verify() -> None:
        check_lease()
        frame.check_age()
        target.check(frame)

    area = (Rectangle(left=0, top=0, width=frame.region.width, height=frame.region.height)
            if any(isinstance(r, str) for r in regions) else bounds([r for r in regions if isinstance(r, Rectangle)]))
    verify()
    pixels = sample_region(target, frame, area)
    with ocr_session():
        return read_observed_regions(context, target, frame, pixels, area, regions, language=language,
                                     min_confidence=min_confidence, check=verify)