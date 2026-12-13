"""G005 clipboard handlers with policy-guarded writes and injected adapters."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any, cast

from winact_mcp.core.action_engine import ActionPlan
from winact_mcp.schemas import ToolResultEnvelope

from .context import ToolContext
from .contracts import ToolHandler, bind_tool_handler

_MAX_CLIPBOARD_TEXT_CHARS = 1_000_000


def _json_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)


def _envelope(tool: str, payload: dict[str, Any], *, status: str = "ok", error: str | None = None) -> ToolResultEnvelope:
    return ToolResultEnvelope(status=cast(Any, status), tool=tool, text=_json_text(payload), data=payload, error=error, compatibility={"legacy_json_text": True})


def _adapter(context: ToolContext) -> Any:
    adapter = context.backends.get("clipboard") or context.backends.get("clipboard_adapter")
    if adapter is None:
        raise RuntimeError("clipboard_adapter_unavailable")
    return adapter


def _action_engine(context: ToolContext) -> Any:
    """Return the composed action engine without initializing platform code."""
    return context.backends.get("action_engine")


def _read_text(adapter: Any) -> tuple[str | None, str | None]:
    for name in ("get_text", "read_text", "paste"):
        method = getattr(adapter, name, None)
        if callable(method):
            value = method()
            return (value if isinstance(value, str) else None), None if isinstance(value, str) or value is None else "non_text_clipboard"
    if hasattr(adapter, "text"):
        value = adapter.text
        return (value if isinstance(value, str) else None), None if isinstance(value, str) or value is None else "non_text_clipboard"
    raise RuntimeError("clipboard_read_unavailable")


def _write_text(adapter: Any, text: str) -> None:
    for name in ("set_text", "write_text", "copy"):
        method = getattr(adapter, name, None)
        if callable(method):
            method(text)
            return
    if hasattr(adapter, "text"):
        adapter.text = text
        return
    raise RuntimeError("clipboard_write_unavailable")


def get_clipboard(context: ToolContext) -> ToolResultEnvelope:
    try:
        text, note = _read_text(_adapter(context))
    except Exception as exc:
        return _envelope("get_clipboard", {"status": "error", "error": "clipboard_backend_error", "detail": type(exc).__name__}, status="error", error="clipboard_backend_error")
    payload: dict[str, Any] = {"status": "ok", "text": text, "length": len(text) if isinstance(text, str) else 0}
    if note:
        payload["note"] = note
    return _envelope("get_clipboard", payload)


def set_clipboard(context: ToolContext, text: str) -> ToolResultEnvelope:
    body = str(text)
    limit = int(context.config.get("max_clipboard_text_chars", _MAX_CLIPBOARD_TEXT_CHARS))
    if len(body) > limit:
        return _envelope("set_clipboard", {"status": "error", "ok": False, "error": "text_too_large", "length": len(body), "max_length": limit}, status="error", error="text_too_large")
    if not context.check_policy("set_clipboard", {"length": len(body)}):
        return _envelope("set_clipboard", {"status": "POLICY_DENIED", "ok": False, "error": "policy_denied"}, status="policy_denied", error="policy_denied")
    engine = _action_engine(context)
    if engine is None:
        return _envelope(
            "set_clipboard",
            {"status": "error", "ok": False, "error": "action_engine_unavailable"},
            status="error",
            error="action_engine_unavailable",
        )
    adapter_name = "clipboard"
    delivered = False

    def _deliver(_resolved: Any, _registry: Any) -> None:
        nonlocal adapter_name, delivered
        adapter = _adapter(context)
        adapter_name = str(getattr(adapter, "name", "clipboard"))
        _write_text(adapter, body)
        delivered = True

    plan = ActionPlan(
        tool="set_clipboard",
        # The adapter acknowledgement is the available write postcondition;
        # capture callbacks intentionally return no clipboard material.
        verification={"kind": "unchanged"},
        max_retries=0,
        idempotent=False,
    )
    try:
        result = engine.execute(
            plan,
            deliver_fn=_deliver,
            before_fn=lambda: None,
            after_fn=lambda: None,
            backend_resolver=lambda _name: _adapter(context),
        )
    except Exception as exc:
        return _envelope("set_clipboard", {"status": "error", "ok": False, "error": "clipboard_backend_error", "detail": type(exc).__name__}, status="error", error="clipboard_backend_error")
    if result.status == "INPUT_BACKEND_ERROR":
        return _envelope(
            "set_clipboard",
            {
                "status": "error",
                "ok": False,
                "error": "clipboard_backend_error",
                "detail": str(result.evidence.get("error", "RuntimeError")),
            },
            status="error",
            error="clipboard_backend_error",
        )
    receipt = {
        "status": str(result.status),
        "ok": result.status == "COMPLETED" and delivered,
        "length": len(body),
        "backend": adapter_name,
        "verification": "adapter_acknowledged" if delivered else "not_acknowledged",
        "evidence": dict(result.evidence),
        "timing": dict(result.timing),
        "cleanup": {
            "remaining": dict(result.held_after),
            "errors": len(result.release_errors),
        },
    }
    if result.status != "COMPLETED":
        error_reason = str(result.status).lower()
        receipt["error"] = error_reason
        return _envelope(
            "set_clipboard", receipt, status="error", error=error_reason
        )
    return _envelope("set_clipboard", receipt)


def tool_handlers(context: ToolContext) -> Mapping[str, ToolHandler]:
    return {
        "get_clipboard": bind_tool_handler(get_clipboard, context),
        "set_clipboard": bind_tool_handler(set_clipboard, context),
    }


__all__ = ["get_clipboard", "set_clipboard", "tool_handlers"]
