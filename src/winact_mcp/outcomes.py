"""Read structured tool outcomes without serializing content or binary bodies."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from winact_mcp.schemas import ImagePayload, ImageToolResultEnvelope, ToolResultEnvelope


@dataclass(frozen=True, slots=True, repr=False)
class ToolOutcome:
    """Borrowed, unredacted evidence. Consumers project only what they expose."""

    status: str
    data: dict[str, Any]
    error: str | None = None
    compatibility: dict[str, Any] | None = None
    image: ImagePayload | dict[str, Any] | None = None

    @property
    def action_receipt(self) -> Mapping[str, Any]:
        receipt = self.data.get("action_receipt")
        return receipt if isinstance(receipt, Mapping) else {}

    def image_metadata(self) -> dict[str, Any]:
        """An SDK image block's data field is never batch metadata."""
        image = vars(self.image) if isinstance(self.image, ImagePayload) else self.image
        if not image:
            return {}
        return {
            key: image[key] for key in ImagePayload.model_fields
            if key in image and (image[key] is None or isinstance(image[key], (str, int)))
        }


def normalize_result(result: object) -> ToolOutcome:
    """Keep outer status distinct from operation, delivery and cleanup evidence."""
    if isinstance(result, ToolResultEnvelope):
        return ToolOutcome(
            result.status, result.data, result.error, result.compatibility,
            result.image if isinstance(result, ImageToolResultEnvelope) else None,
        )

    # Keep the SDK out of the import path of pure handlers and diagnostics.
    from mcp.types import CallToolResult

    is_error = False
    if isinstance(result, CallToolResult):
        payload = result.structuredContent or {}
        is_error = result.isError
    elif isinstance(result, dict):
        payload = result
    else:
        return ToolOutcome("error", {}, "invalid_child_result")

    error = payload.get("error")
    status = payload.get("status", "error" if error or is_error else "ok")
    if not isinstance(status, str) or not status or (is_error and status == "ok"):
        status = "error"
    data = payload.get("data")
    compatibility = payload.get("compatibility")
    image = payload.get("image")
    return ToolOutcome(
        status, data if isinstance(data, dict) else {},
        error if isinstance(error, str) else None,
        compatibility if isinstance(compatibility, dict) else None,
        image if isinstance(image, dict) else None,
    )
