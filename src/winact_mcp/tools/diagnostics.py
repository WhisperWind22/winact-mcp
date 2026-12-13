"""Diagnostics tool handlers backed by pure redaction/bundle helpers."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any

from winact_mcp.backends.capabilities import public_capability_projection
from winact_mcp.core.safe_output import (
    OutputMode,
    SafeOutputError,
    prepare_relative_output,
)
from winact_mcp.diagnostics.core import (
    build_diagnostics_bundle,
    collect_referenced_files,
    latency_metrics,
    read_jsonl_tail,
    render_trace_html,
)
from winact_mcp.diagnostics.events import LOG_NAME, ActionEventLog
from winact_mcp.policy import public_envelope
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler, bind_tool_handler


def _result(tool: str, data: dict[str, Any], *, status: str = "ok", error: str | None = None) -> ToolResultEnvelope:
    return public_envelope(tool, data, envelope_status=status, error=error)


def _log_path(context: ToolContext) -> Path:
    event_log = context.backends.get("event_log")
    if isinstance(event_log, ActionEventLog) and event_log.path is not None:
        return event_log.path
    configured = context.config.get("diagnostics_log") or context.config.get("log_file")
    if configured:
        return Path(str(configured))
    log_dir = Path(
        str(
            context.config.get("diagnostics_dir")
            or context.config.get("log_dir")
            or "."
        )
    )
    return log_dir / LOG_NAME


def _is_action_log(context: ToolContext) -> bool:
    """Use the same strict projection for managed logs and their backup files."""
    event_log = context.backends.get("event_log")
    return (
        isinstance(event_log, ActionEventLog) and event_log.path is not None
    ) or _log_path(context).name in {LOG_NAME, LOG_NAME + ".1"}


def _output_dir(context: ToolContext) -> Path:
    configured = context.config.get("diagnostics_output_dir")
    if not configured:
        raise PermissionError("diagnostics_output_dir_required")
    try:
        path = Path(str(configured)).expanduser().resolve(strict=True)
    except (OSError, RuntimeError, ValueError) as exc:
        raise PermissionError("diagnostics_output_dir_required") from exc
    if not path.is_dir():
        raise PermissionError("diagnostics_output_dir_required")
    return path


_ASCII_ALNUM = frozenset(
    "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
)
_ACTION_ID_CHARS = _ASCII_ALNUM | frozenset("_.-")


def _validate_action_id(action_id: object) -> str:
    """Return an opaque diagnostics ID or raise without echoing its value."""
    if (
        not isinstance(action_id, str)
        or not 1 <= len(action_id) <= 80
        or action_id[0] not in _ASCII_ALNUM
        or any(character not in _ACTION_ID_CHARS for character in action_id)
        or ".." in action_id
        or action_id.endswith(".")
    ):
        raise ValueError("invalid_action_id")
    return action_id


def _error(tool: str, exc: Exception) -> ToolResultEnvelope:
    code = type(exc).__name__
    return _result(
        tool,
        {"status": "error", "error": code},
        status="error",
        error=code,
    )


def _published_cleanup_error(
    tool: str, *, reason: str, path: Path, payload: bytes
) -> ToolResultEnvelope:
    return _result(
        tool,
        {
            "status": "error",
            "error": reason,
            "published": True,
            "cleanup_complete": False,
            "path": str(path),
            "bytes": len(payload),
        },
        status="error",
        error=reason,
    )


def _public_capability_statuses(context: ToolContext) -> dict[str, dict[str, Any]]:
    """Expose the shared capability vocabulary without adapter diagnostics."""
    raw_statuses = context.config.get("backend_statuses", {})
    if not isinstance(raw_statuses, dict):
        return {}
    statuses: dict[str, dict[str, Any]] = {}
    for feature, raw_status in raw_statuses.items():
        if not isinstance(feature, str) or not isinstance(raw_status, dict):
            continue
        capability = public_capability_projection(feature, raw_status.get("capability"))
        if capability is not None:
            statuses[feature] = {"capability": capability}
            if feature == "external_provider":
                raw_providers = raw_status.get("providers", ())
                providers: list[dict[str, Any]] = []
                if isinstance(raw_providers, list):
                    for raw_provider in raw_providers:
                        if not isinstance(raw_provider, dict):
                            continue
                        provider_id = raw_provider.get("provider_id")
                        provider_capability = public_capability_projection(
                            "external_provider", raw_provider.get("capability")
                        )
                        if (
                            isinstance(provider_id, str)
                            and re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", provider_id)
                            and provider_capability is not None
                        ):
                            providers.append(
                                {
                                    "provider_id": provider_id,
                                    "capability": provider_capability,
                                }
                            )
                statuses[feature]["providers"] = providers
    return statuses


def diagnostics_log_status(context: ToolContext) -> ToolResultEnvelope:
    path = _log_path(context)
    data = {
        "status": "ok",
        "path": str(path),
        "exists": path.exists(),
        "bytes": path.stat().st_size if path.exists() else 0,
        "backend_statuses": _public_capability_statuses(context),
    }
    event_log = context.backends.get("event_log")
    if isinstance(event_log, ActionEventLog):
        data["writer"] = event_log.public_status()
    return _result("diagnostics_log_status", data)


def diagnostics_log_tail(
    context: ToolContext,
    lines: int = 50,
    action_id: str | None = None,
    tool: str | None = None,
) -> ToolResultEnvelope:
    records, parse_errors = read_jsonl_tail(
        _log_path(context),
        lines=max(1, min(int(lines), 5000)),
        action_id=action_id,
        tool=tool,
        project_events=_is_action_log(context),
    )
    data = {
        "status": "ok",
        "records": records,
        "count": len(records),
        "parse_errors": parse_errors,
    }
    return _result("diagnostics_log_tail", data)


def diagnostics_export_html(
    context: ToolContext, action_id: str, lines: int = 500
) -> ToolResultEnvelope:
    reservation = None
    payload: bytes | None = None
    try:
        validated_id = _validate_action_id(action_id)
        reservation = prepare_relative_output(
            _output_dir(context),
            f"trace-{validated_id}.html",
            OutputMode.UPSERT_REGULAR,
        )
        with reservation:
            records, _ = read_jsonl_tail(
                _log_path(context),
                lines=max(1, min(int(lines), 5000)),
                action_id=validated_id,
                project_events=_is_action_log(context),
            )
            payload = render_trace_html(validated_id, records).encode("utf-8")
            committed = reservation.commit_bytes(payload)
        data = {
            "status": "ok",
            "path": str(committed.target_path),
            "bytes": committed.bytes_written,
            "records": len(records),
        }
        return _result("diagnostics_export_html", data)
    except SafeOutputError as exc:
        if exc.published and reservation is not None and payload is not None:
            return _published_cleanup_error(
                "diagnostics_export_html",
                reason=exc.reason,
                path=reservation.target_path,
                payload=payload,
            )
        return _error("diagnostics_export_html", exc)
    except Exception as exc:
        return _error("diagnostics_export_html", exc)


def diagnostics_metrics(
    context: ToolContext,
    lines: int = 500,
    action_id: str | None = None,
    tool: str | None = None,
) -> ToolResultEnvelope:
    records, parse_errors = read_jsonl_tail(
        _log_path(context),
        lines=max(1, min(int(lines), 10000)),
        action_id=action_id,
        tool=tool,
        project_events=_is_action_log(context),
    )
    data = {
        "status": "ok",
        "parse_errors": parse_errors,
        "metrics": latency_metrics(records),
    }
    return _result("diagnostics_metrics", data)


def diagnostics_bundle(
    context: ToolContext,
    action_id: str | None = None,
    lines: int = 500,
    include_files: bool = True,
) -> ToolResultEnvelope:
    reservation = None
    payload: bytes | None = None
    try:
        bundle_id = "recent" if action_id is None else _validate_action_id(action_id)
        reservation = prepare_relative_output(
            _output_dir(context),
            f"diagnostics-{bundle_id}.zip",
            OutputMode.UPSERT_REGULAR,
        )
        with reservation:
            records, parse_errors = read_jsonl_tail(
                _log_path(context),
                lines=max(1, min(int(lines), 10000)),
                action_id=action_id,
                project_events=_is_action_log(context),
            )
            manifest = {
                "created_at": round(time.time(), 3),
                "action_id": action_id,
                "records": len(records),
                "parse_errors": parse_errors,
            }
            file_entries: list[tuple[str, Any]] = []
            if include_files:
                file_entries = [
                    (f"files/{path.name}", path)
                    for path in collect_referenced_files(
                        records, root=reservation.target_path.parent
                    )
                ]
            payload, metadata = build_diagnostics_bundle(
                manifest=manifest,
                json_entries={"records.json": records},
                file_entries=file_entries,
            )
            committed = reservation.commit_bytes(payload)
        data = {
            "status": "ok",
            **metadata,
            "path": str(committed.target_path),
            "bytes": committed.bytes_written,
        }
        return _result("diagnostics_bundle", data)
    except SafeOutputError as exc:
        if exc.published and reservation is not None and payload is not None:
            return _published_cleanup_error(
                "diagnostics_bundle",
                reason=exc.reason,
                path=reservation.target_path,
                payload=payload,
            )
        return _error("diagnostics_bundle", exc)
    except Exception as exc:
        return _error("diagnostics_bundle", exc)


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    """Return annotated handlers bound to an injected context."""
    return {
        "diagnostics_log_status": bind_tool_handler(diagnostics_log_status, context),
        "diagnostics_log_tail": bind_tool_handler(diagnostics_log_tail, context),
        "diagnostics_export_html": bind_tool_handler(diagnostics_export_html, context),
        "diagnostics_metrics": bind_tool_handler(diagnostics_metrics, context),
        "diagnostics_bundle": bind_tool_handler(diagnostics_bundle, context),
    }


__all__ = [
    "tool_handlers",
    "diagnostics_log_status",
    "diagnostics_log_tail",
    "diagnostics_export_html",
    "diagnostics_metrics",
    "diagnostics_bundle",
]
