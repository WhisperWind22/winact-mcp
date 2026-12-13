"""Opt-in, prompt-bound UAC consent tools; never inject keys or credentials."""

from __future__ import annotations

import base64
from typing import Any, cast

from mcp.types import CallToolResult, ImageContent

from winact_mcp.policy import public_json
from winact_mcp.schemas import ImagePayload, ImageToolResultEnvelope, ToolResultEnvelope
from .context import ToolContext
from .contracts import ToolHandler, bind_tool_handler


def _backend(context: ToolContext) -> Any:
    backend = context.backends.get("uac_broker")
    if backend is not None:
        return backend
    from winact_mcp.backends import uac_broker
    return uac_broker


def _envelope(tool: str, payload: dict[str, Any]) -> ToolResultEnvelope:
    success = payload.get("status") in {"UAC_PROMPT", "UAC_RESPONSE_SENT"}
    return ToolResultEnvelope(
        status="ok" if success else "unavailable",
        tool=tool, text=public_json(payload), data=payload,
        error=None if success else str(payload.get("status", "UAC_UNAVAILABLE")),
    )


def uac_inspect(context: ToolContext) -> ImageToolResultEnvelope:
    """Inspect supported secure-desktop Yes/No consent; issue a single-use ID."""
    try:
        payload = dict(_backend(context).inspect_prompt(
            enabled=context.config.get("enable_uac_broker") is True,
        ))
        encoded = payload.pop("image_base64", None)
        envelope = ImageToolResultEnvelope(**_envelope("uac_inspect", payload).model_dump())
        if encoded is None:
            return envelope
        image = base64.b64decode(encoded, validate=True)
        envelope.image = ImagePayload(media_type="image/png", bytes=len(image))
        return cast(ImageToolResultEnvelope, CallToolResult(
            content=[ImageContent(type="image", data=encoded, mimeType="image/png")],
            structuredContent=envelope.model_dump(mode="json"),
        ))
    except Exception as exc:
        return ImageToolResultEnvelope(**_envelope("uac_inspect", {
            "status": "UAC_UNAVAILABLE", "error": type(exc).__name__,
        }).model_dump())


def uac_respond(
    context: ToolContext, prompt_id: str, decision: str, force: bool = False,
) -> ToolResultEnvelope:
    """Respond once to the inspected prompt; requires force and policy approval."""
    if force is not True:
        return _envelope("uac_respond", {"status": "UAC_FORCE_REQUIRED"})
    if decision not in {"approve", "deny"}:
        return _envelope("uac_respond", {"status": "INVALID_UAC_DECISION"})
    arguments = {"prompt_id": prompt_id, "decision": decision, "force": force}
    if not context.check_policy("uac_respond", arguments):
        return ToolResultEnvelope(
            status="policy_denied", tool="uac_respond", text="UAC policy denied",
            data={"status": "POLICY_DENIED"}, error="policy_denied",
        )
    try:
        return _envelope("uac_respond", _backend(context).respond(
            prompt_id, decision, enabled=context.config.get("enable_uac_broker") is True,
        ))
    except Exception as exc:
        # A timeout may follow a successful invocation. Never retry this action.
        return _envelope("uac_respond", {
            "status": "UAC_UNAVAILABLE", "error": type(exc).__name__,
            "automatic_retry": False,
        })


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    return {
        function.__name__: bind_tool_handler(function, context)
        for function in (uac_inspect, uac_respond)
    }
