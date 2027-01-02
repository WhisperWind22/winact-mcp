"""Central policy/refusal and outward sanitization helpers."""

from __future__ import annotations

from collections.abc import Mapping
import json
from typing import Any, cast

from .config.settings import normalize_policy_mode, redact_sensitive, safe_error_code
from .schemas import ToolResultEnvelope


def policy_refusal(
    tool: str,
    reason: str,
    *,
    policy_mode: str = "require_force",
    code: str = "policy_denied",
) -> ToolResultEnvelope:
    """Build a stable refusal without echoing target paths, args, cwd, or tokens."""
    data = {
        "status": "POLICY_DENIED",
        "code": code,
        "policy_mode": normalize_policy_mode(policy_mode),
        "tool": tool,
        "allowed": False,
        "reason": reason,
    }
    text = (
        '{"allowed": false, "code": "'
        + code
        + '", "policy_mode": "'
        + str(data["policy_mode"])
        + '", "reason": "'
        + reason
        + '", "status": "POLICY_DENIED", "tool": "'
        + tool
        + '"}'
    )
    return ToolResultEnvelope(
        status="policy_denied",
        tool=tool,
        text=text,
        data=data,
        error=code,
    )


def sanitized_error(tool: str, exc: BaseException | str, *, status: str = "error") -> ToolResultEnvelope:
    """Build an outward error envelope with stable codes and no raw exception text."""
    code = safe_error_code(exc)
    data = {"status": status, "error": code}
    return ToolResultEnvelope(
        status="unavailable" if status == "unavailable" else "error",
        tool=tool,
        text=f"{tool} {status}: {code}",
        data=redact_sensitive(data),
        error=code,
    )


def public_redacted(value: Mapping[str, Any] | list[Any] | str) -> Any:
    """Sanitize outward response values before they reach data/text surfaces."""
    return redact_sensitive(value)


def public_json(value: Mapping[str, Any] | list[Any]) -> str:
    """Serialize sanitized public response data with stable ordering."""
    return json.dumps(public_redacted(value), ensure_ascii=False, sort_keys=True)


def structured_result(tool: str, data: dict[str, Any], error: str | None = None) -> ToolResultEnvelope:
    """Keep typed public fields intact; redact the legacy JSON text projection."""
    return ToolResultEnvelope(tool=tool, status="error" if error else "ok", data=data,
                              text=public_json(data), error=error)


def public_envelope(
    tool: str,
    data: dict[str, Any],
    *,
    envelope_status: str = "ok",
    error: str | None = None,
) -> ToolResultEnvelope:
    """Build a ToolResultEnvelope whose data and text share sanitized content."""
    public_data = public_redacted(data)
    return ToolResultEnvelope(
        status=cast(Any, envelope_status),
        tool=tool,
        text=public_json(public_data),
        data=public_data,
        error=error,
    )
