"""Native frame metadata and bounded image responses for checked tools."""

from __future__ import annotations

import base64
import time
from typing import Annotated, Any, Literal, cast

from mcp.types import CallToolResult, ImageContent
from pydantic import Field, StrictInt

from winact_mcp.core.capture import MAX_BINARY_BYTES, MAX_FRAME_PIXELS, region_in_window
from winact_mcp.policy import public_json
from winact_mcp.schemas import ImagePayload, ImageToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle

Quality = Annotated[StrictInt, Field(ge=1, le=100)]
ImageFormat = Annotated[Literal["png", "jpeg", "webp"], Field(description=(
    "PNG preserves text and fine detail; select JPEG or WebP for overviews only when the client supports it."
))]

TARGET_FAILURES = frozenset({"target_mismatch", "window_or_display_changed", "display_topology_unavailable"})


def frame_remaining_ms(frame: Frame) -> int:
    return max(0, int((frame.expires - time.monotonic()) * 1000))


def capture_metadata(frame: Frame) -> dict[str, Any]:
    window, scope = frame.window, frame.region
    return {
        "expires_in_ms": frame_remaining_ms(frame),
        "hwnd": window.hwnd, "process_id": window.pid, "process": window.process,
        "title": window.title, "window_rect": window.bounds.as_monitor(), "region": scope.as_monitor(),
        "region_in_window": region_in_window(scope, window.bounds),
        "topology_generation": window.generation, "scale": 1,
        "coordinate_space": "virtual_physical_px", "origin": [scope.left, scope.top],
    }


def whole_frame(frame: Frame) -> Rectangle:
    return Rectangle(left=0, top=0, width=frame.region.width, height=frame.region.height)


def image_result(tool: str, data: dict[str, Any], pixels: Any = None,
           error: str | None = None, *, image_format: ImageFormat = "png",
           jpeg_quality: int = 85) -> ImageToolResultEnvelope:
    result = ImageToolResultEnvelope(tool=tool, data=data, text=public_json(data),
                                     status="error" if error else "ok", error=error)
    if pixels is None:
        return result
    height, width = pixels.shape[:2]
    try:
        from io import BytesIO
        from PIL import Image

        if width * height > MAX_FRAME_PIXELS:
            raise ValueError("frame_dimensions_too_large")
        buffer = BytesIO()
        image = Image.fromarray(pixels)
        if image_format == "png":
            image.save(buffer, "PNG")
        else:
            image.save(buffer, image_format.upper(), quality=jpeg_quality)
        if buffer.tell() > MAX_BINARY_BYTES:
            raise ValueError("payload_too_large")
        media, payload = f"image/{image_format}", buffer.getvalue()
    except (ImportError, ValueError, OSError):
        if tool in {"observe", "observe_regions"}:
            raise FrameRefusal("image_unavailable") from None
        # Never lose the delivery receipt because a diagnostic image was too large.
        result.data["image_unavailable"] = True
        guard = result.data.get("guard_check")
        if isinstance(guard, dict) and "diff_thumbnail" in guard:
            guard["diff_thumbnail"]["status"] = "unavailable"
        for step in result.data.get("steps", []):
            if "diff_thumbnail" in step.get("guard_check", {}):
                step["guard_check"]["diff_thumbnail"]["status"] = "unavailable"
        if result.data.get("evidence_pair", {}).get("status") == "captured":
            result.data["evidence_pair"] = {
                "operation_id": result.data["operation_id"], "status": "unavailable", "reason": "image_unavailable",
            }
        result.text = public_json(result.data)
        return result
    result.image = ImagePayload(media_type=media, width=width, height=height, bytes=len(payload))
    return cast(ImageToolResultEnvelope, CallToolResult(
        content=[ImageContent(type="image", data=base64.b64encode(payload).decode("ascii"), mimeType=media)],
        structuredContent=result.model_dump(mode="json"),
    ))
