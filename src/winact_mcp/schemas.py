"""Typed, stable result contracts for migrated tools and pure primitives."""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any, Literal, NotRequired, TypedDict

from pydantic import BaseModel, ConfigDict, Field


class TargetDecision(TypedDict):
    """Result returned by target mismatch evaluation."""

    reasons: list[str]
    mismatch: bool
    prevented: bool
    force_bypassed: bool


class ChangeVerdict(TypedDict):
    """Classification of a verification-area pixel difference."""

    changed: bool
    scene_changed: bool


class VerificationResult(TypedDict):
    """Common fields returned by semantic verification predicates."""

    kind: str
    matched: bool | None
    diff_ratio: NotRequired[float]
    scene_changed: NotRequired[bool]
    sampled_rgb: NotRequired[list[int]]
    distance: NotRequired[float]
    tolerance: NotRequired[float]
    score: NotRequired[float]
    location: NotRequired[dict[str, int] | None]
    threshold: NotRequired[float]
    error: NotRequired[str]


class OcrResult(TypedDict):
    """Stable success/failure envelope returned by the OCR adapter."""

    available: bool
    text: str | None
    confidence: float | None
    backend: str | None
    reason: str | None


class InputSnapshot(TypedDict):
    """Serializable held-input registry snapshot."""

    keys: list[dict[str, Any]]
    buttons: list[dict[str, Any]]
    counts: dict[str, int]


ResultStatus = Literal["ok", "error", "unavailable", "policy_denied", "not_implemented"]
OutputMode = Literal["structured", "binary", "image"]


class BinaryPayload(BaseModel):
    """Explicit binary/list payload contract for file and screenshot fallbacks."""

    model_config = ConfigDict(extra="forbid")

    media_type: str = Field(description="IANA media type for the encoded data")
    encoding: Literal["base64", "utf-8", "list"]
    data: str | list[dict[str, Any]]
    bytes: int = Field(ge=0)


class ImagePayload(BaseModel):
    """Explicit image metadata when a tool returns an MCP Image content block."""

    model_config = ConfigDict(extra="forbid")

    media_type: str = Field(default="image/png")
    width: int | None = Field(default=None, ge=0)
    height: int | None = Field(default=None, ge=0)
    bytes: int | None = Field(default=None, ge=0)


# Request-local even when HTTP and SSE dispatch concurrently on a shared runtime.
full_response: ContextVar[bool] = ContextVar("full_response", default=False)


class CompactResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tool: str
    status: ResultStatus
    data: dict[str, Any]
    lease_remaining_ms: int = Field(default=0, ge=0)
    error: str | None = None
    image: dict[str, Any] | None = None
    text: str | None = None
    compatibility: dict[str, Any] | None = None
    payload: dict[str, Any] | None = None


class ToolResultEnvelope(BaseModel):
    """Stable structuredContent envelope for migrated JSON-string tools.

    ``text`` preserves the legacy compatibility string promised by the migration
    matrix, while ``data`` carries object-shaped structured details for new MCP
    clients. ``annotations`` remain descriptive metadata and never authorize a
    sensitive action.
    """

    model_config = ConfigDict(extra="forbid")

    status: ResultStatus
    tool: str
    text: str
    data: dict[str, Any] = Field(default_factory=dict)
    lease_remaining_ms: int = Field(default=0, ge=0)
    error: str | None = None
    compatibility: dict[str, Any] = Field(default_factory=dict)


class BinaryToolResultEnvelope(ToolResultEnvelope):
    """Envelope for tools that may return binary/list compatibility payloads."""

    payload: BinaryPayload | None = None


class ImageToolResultEnvelope(ToolResultEnvelope):
    """Envelope accompanying tools whose primary MCP result is an Image block."""

    image: ImagePayload | None = None


TOOL_RESULT_OUTPUT_SCHEMA = ToolResultEnvelope.model_json_schema()
BINARY_TOOL_RESULT_OUTPUT_SCHEMA = BinaryToolResultEnvelope.model_json_schema()
IMAGE_TOOL_RESULT_OUTPUT_SCHEMA = ImageToolResultEnvelope.model_json_schema()


def envelope_for_tool(
    tool: str,
    *,
    status: ResultStatus = "ok",
    text: str = "ok",
    data: dict[str, Any] | None = None,
    error: str | None = None,
    compatibility: dict[str, Any] | None = None,
) -> ToolResultEnvelope:
    """Build and validate the standard structured tool envelope."""
    return ToolResultEnvelope(
        status=status,
        tool=tool,
        text=text,
        data=data or {},
        error=error,
        compatibility=compatibility or {},
    )


def validate_structured_payload(payload: Any) -> ToolResultEnvelope:
    """Validate a standard structuredContent payload against its schema model."""
    return ToolResultEnvelope.model_validate(payload)


def validate_binary_payload(payload: Any) -> BinaryToolResultEnvelope:
    """Validate a binary/list structuredContent payload against its schema model."""
    return BinaryToolResultEnvelope.model_validate(payload)


def validate_image_payload(payload: Any) -> ImageToolResultEnvelope:
    """Validate an image metadata structuredContent payload against its schema model."""
    return ImageToolResultEnvelope.model_validate(payload)


__all__ = [
    "BINARY_TOOL_RESULT_OUTPUT_SCHEMA",
    "CompactResult",
    "BinaryPayload",
    "BinaryToolResultEnvelope",
    "ChangeVerdict",
    "IMAGE_TOOL_RESULT_OUTPUT_SCHEMA",
    "ImagePayload",
    "ImageToolResultEnvelope",
    "InputSnapshot",
    "OcrResult",
    "OutputMode",
    "ResultStatus",
    "TOOL_RESULT_OUTPUT_SCHEMA",
    "TargetDecision",
    "ToolResultEnvelope",
    "VerificationResult",
    "envelope_for_tool",
    "validate_binary_payload",
    "validate_image_payload",
    "validate_structured_payload",
]
