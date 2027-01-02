"""Lease-bound read-only OCR and visual state waits."""

from __future__ import annotations

import base64
from io import BytesIO
from typing import Annotated, Any, cast

from mcp.types import CallToolResult, ImageContent
from pydantic import Field, StrictBool, StrictInt

from winact_mcp.core import input_service as inputs
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.item_evidence import ocr_session
from winact_mcp.core.vision import (
    MAX_READ_REGIONS,
    RegionCalibration, RegionRequest, RegionSpec, bounds, read_observed_regions, region_points, require_read, sample_region,
    validate_requests,
)
from winact_mcp.core.vision_state import Condition, Confidence, PollInterval, StateProbe, poll_state
from winact_mcp.ocr.reading import Language
from winact_mcp.schemas import ImageToolResultEnvelope, ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError, ControlLeaseManager
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler, bind_tool_handler
from winact_mcp.tools.observe import _capture_frame, _json

Hwnd = Annotated[StrictInt, Field(gt=0, description='Foreground window handle (HWND).')]
Token = Annotated[str, Field(description='Current exclusive desktop control lease token; no input is sent.')]
Regions = Annotated[list[RegionRequest], Field(
    min_length=1, max_length=MAX_READ_REGIONS,
    description='Built-in PoE 2 or user-calibrated region IDs, or explicit window-relative pixel rectangles. '
                'Named coordinates require current visual landmarks.',
)]


def _lease_check(lease: ControlLeaseManager, token: str) -> None:
    lease.check_expiry()
    if not token.isascii() or not lease.validate(token=token)['ok']:
        raise FrameRefusal('control_lease_required')


def _target(context: ToolContext) -> FrameTarget:
    return FrameTarget(context.backends, lambda region: _capture_frame(context, region=region.as_monitor()))


def _error(exc: Exception) -> str:
    if isinstance(exc, FrameRefusal):
        return str(exc)
    if isinstance(exc, ControlLeaseExpiredError):
        return 'control_lease_expired'
    return 'observation_unavailable'


def _image(row: dict[str, Any], pixels: Any, blocks: list[ImageContent]) -> None:
    try:
        from PIL import Image

        image = Image.fromarray(pixels)
        # Bounded evidence, not a new actionable observation. Keep small crops
        # lossless; scale larger fallbacks to fit the per-region response budget.
        image.thumbnail((640, 480), Image.Resampling.LANCZOS)
        buffer = BytesIO()
        image.save(buffer, format='PNG')
    except (ImportError, ValueError, OSError):
        row['image_unavailable'] = True
        return
    row.update(image_index=len(blocks), image_width=image.width, image_height=image.height)
    blocks.append(ImageContent(type='image', data=base64.b64encode(buffer.getbuffer()).decode('ascii'), mimeType='image/png'))


def read_regions(context: ToolContext, hwnd: Hwnd, regions: Regions, control_lease_token: Token,
                 language: Annotated[Language, Field(description='OCR language: English, Russian, or both.')] = 'auto',
                 min_confidence: Confidence = .8,
                 include_uncertain_images: Annotated[StrictBool, Field(
                     description='Include only corresponding crops whose reading could not be confirmed.',
                 )] = True,
                 calibrations: Annotated[list[RegionCalibration] | None, Field(
                     min_length=1, max_length=6, description='Native-window profiles for user-calibrated region IDs. '
                     'Exactly one profile must match the full capture and all of its independent landmarks.',
                 )] = None) -> ImageToolResultEnvelope:
    """Read named or explicit regions with local OCR, without authorizing future input."""
    tool = 'read_regions'
    lease = inputs.lease(context)
    with lease.operation():
        try:
            require_read(context, tool)
            _lease_check(lease, control_lease_token)
            validate_requests(regions)
            target = _target(context)
            explicit = [r for r in regions if isinstance(r, RegionSpec)]
            scope = None if len(explicit) != len(regions) else bounds(list(explicit))
            frame = target.observe(hwnd, scope, actionable=False)
            dx = frame.region.left - frame.window.bounds.left
            dy = frame.region.top - frame.window.bounds.top
            requests: list[RegionRequest] = []
            for r in regions:
                if isinstance(r, RegionSpec):
                    if r.left < dx or r.top < dy:
                        raise FrameRefusal('outside_window')
                    local = r.model_copy(update={'left': r.left - dx, 'top': r.top - dy})
                    target.check(frame, *region_points(frame, local))
                    requests.append(local)
                else:
                    requests.append(r)

            def check() -> None:
                _lease_check(lease, control_lease_token)
                frame.check_age()
                target.check(frame)

            box = Rectangle(left=0, top=0, width=frame.region.width, height=frame.region.height)
            with ocr_session():
                readings = read_observed_regions(context, target, frame, frame.pixels, box, requests,
                                                 language=language, min_confidence=min_confidence, check=check,
                                                 calibrations=calibrations or ())
            rows = []
            blocks: list[ImageContent] = []
            for reading in readings:
                row = reading.as_dict()
                if row['region'] is not None:
                    row['region']['left'] += dx
                    row['region']['top'] += dy
                if include_uncertain_images and reading.pixels is not None:
                    _image(row, reading.pixels, blocks)
                rows.append(row)
            data = {'regions': rows, 'confirmed': all(r.status == 'confirmed' for r in readings)}
            result = ImageToolResultEnvelope(tool=tool, status='ok', data=data, text=_json(data))
            if not blocks:
                return result
            return cast(ImageToolResultEnvelope, CallToolResult(
                content=[*blocks], structuredContent=result.model_dump(mode='json'),
            ))
        except Exception as exc:
            return ImageToolResultEnvelope(tool=tool, status='error', error=_error(exc), text='{}')


def wait_for_state(context: ToolContext, hwnd: Hwnd,
                   condition: Annotated[Condition, Field(description='Visual predicate with a window-relative region.')],
                   control_lease_token: Token,
                   timeout_ms: Annotated[StrictInt, Field(ge=0, le=10000, description='Maximum wait; zero samples once.')] = 1500,
                   poll_ms: Annotated[PollInterval, Field(description='Delay between visual samples, in milliseconds.')] = 75,
                   ) -> ToolResultEnvelope:
    """Wait for visual evidence in a window-relative region. No input, retry or frame authorization."""
    tool = 'wait_for_state'
    lease = inputs.lease(context)
    with lease.operation():
        try:
            require_read(context, tool)
            _lease_check(lease, control_lease_token)
            target = _target(context)
            probe = StateProbe(condition)
            samples = probe.points_in(condition.region)
            origin = target.observe(hwnd, condition.region, sample_points=samples, actionable=False)
            box = Rectangle(left=0, top=0, width=origin.region.width, height=origin.region.height)
            points = region_points(origin, box, sample_points=samples)
            first = True

            def check() -> None:
                _lease_check(lease, control_lease_token)
                origin.check_age()
                target.check(origin, *points)

            def sample() -> Any:
                nonlocal first
                if first:
                    first = False
                    return origin.pixels
                return sample_region(target, origin, box, sample_points=samples)

            result = poll_state(context, probe, sample, check, timeout_ms=timeout_ms, poll_ms=poll_ms)
            data = {**result.as_dict(), 'input_sent': False}
            return ToolResultEnvelope(tool=tool, status='ok' if result.matched else 'error',
                                      error=None if result.matched else 'state_timeout', text=_json(data), data=data)
        except Exception as exc:
            return ToolResultEnvelope(tool=tool, status='error', error=_error(exc), text='{"input_sent":false}',
                                      data={'input_sent': False})


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    return {tool.__name__: bind_tool_handler(tool, context) for tool in (read_regions, wait_for_state)}
