"""Allowlisted action events, stored as bounded handle-anchored snapshots.

The local log is at most 1 MiB plus one equally bounded rotation backup. Each
update atomically rewrites the snapshot under a process-local lock rather than
introducing a separate append implementation. The configured root and its
ancestors remain operator-trusted, as with other safe input/output consumers.
"""

from __future__ import annotations

import inspect
import json
import math
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from functools import wraps
from pathlib import Path
from typing import Any, TypeGuard

from winact_mcp.core.safe_input import SafeInputError, read_relative_file
from winact_mcp.core.safe_output import OutputMode, prepare_relative_output
from winact_mcp.outcomes import ToolOutcome, normalize_result

LOG_NAME = "winact-mcp.jsonl"
MAX_LOG_BYTES = 1024 * 1024
_STATUSES = frozenset({"ok", "error", "unavailable", "policy_denied", "not_implemented"})
_TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}\Z")
_ACTION_ID = re.compile(r"[0-9a-f]{32}\Z")
_UTC_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\Z")
_MAX_COUNT = 1_000_000
_ACTION_STATUSES = frozenset({
    "COMPLETED", "UNVERIFIED", "TARGET_MISMATCH", "TARGET_NOT_READY",
    "TOPOLOGY_CHANGED", "TOPOLOGY_UNAVAILABLE", "STALE_COORDINATES",
    "INPUT_BACKEND_ERROR", "INPUT_PARTIAL", "INPUT_BLOCKED_OR_UIPI", "UIPI_DENIED",
    "BACKEND_UNAVAILABLE", "VERIFICATION_FAILED", "CLEANUP_INCOMPLETE",
    "CONTROL_LEASE_EXPIRED", "SECURE_DESKTOP_UNAVAILABLE",
    "INPUT_SECURITY_STATE_UNKNOWN", "INPUT_INTEGRITY_MISMATCH",
})
_OPERATION_STATUSES = _STATUSES | _ACTION_STATUSES | frozenset({
    "clicked", "dragged", "typed", "hotkey", "scrolled", "key_down", "key_up",
    "tap", "moved_relative", "dry_run", "release_attempted", "released",
    "released_with_errors", "not_released", "acquired", "renewed", "busy", "launched",
    "queued", "cancelled", "manual_recovery_acknowledged", "not_acknowledged",
})
_ERROR_CODES = _ACTION_STATUSES | frozenset(value.lower() for value in _ACTION_STATUSES) | frozenset({
    "action_delivery_failed", "control_lease_required", "text_too_large", "empty_keys",
    "unsupported_key", "unsupported_button", "policy_denied", "destructive_tool_policy_denied",
    "invalid_hwnd", "hwnd_requires_coordinates", "invalid_queue_options",
    "target_lease_requires_checked_input", "foreground_monitor_unavailable",
    "manual_recovery_required", "recovery_force_conflict",
    "uia_target_unavailable", "uia_unavailable", "uia_timeout", "unclassified_error",
    "verification_inconclusive",
    "guard_changed", "cursor_moved", "item_position_changed", "stale_frame", "window_or_display_changed",
    "capture_geometry_mismatch", "clipboard_owner_unavailable", "clipboard_owner_mismatch",
    "clipboard_not_updated", "clipboard_sequence_changed", "clipboard_sequence_unavailable",
    "clipboard_busy", "clipboard_read_failed", "clipboard_text_unavailable", "invalid_item_format",
})
_ENUM_FIELDS = {
    "operation_status": _OPERATION_STATUSES,
    "action_status": _ACTION_STATUSES,
    "error_code": _ERROR_CODES,
    "reason_code": frozenset({
        "cleanup_incomplete", "busy", "closed", "missing", "expired", "not_owner",
        "no_active_lease", "renew_force_conflict", "queue_full", "queue_ticket_unavailable", "held_input",
        "manual_recovery_required", "recovery_not_available",
    }),
    "action_stage": frozenset({"preflight", "input", "verification", "cleanup", "completed"}),
    "delivery_stage": frozenset({"input", "mouse", "key", "wheel", "unicode", "drag", "cleanup_release", "script_key_down", "script_mouse_down"}),
    "transfer_stage": frozenset({"source_preflight", "source_description", "source_recheck", "pickup",
                                 "held_probe", "placement", "slot_verification", "destination_description"}),
    "guard_reason": frozenset({"active_tab_changed", "control_changed", "item_patch_changed", "grid_changed",
                               "tooltip_overlap", "tooltip_changed", "insufficient_witnesses", "hover_highlight",
                               "minor_pixel_drift"}),
    "verification_kind": frozenset({"changed", "unchanged", "color", "template_present", "template_absent", "window_state", "disabled", "launch"}),
    "verification_stage": frozenset({"post_wait", "after_capture", "diff"}),
    "verification_error": frozenset({"unknown_kind", "verification_unavailable", "verification_input_unavailable", "window_state_unavailable", "unknown_window_operation", "invalid_window_target", "window_target_mismatch"}),
    "cleanup_status": frozenset({"ok", "partial", "not_attempted", "unavailable", "incomplete"}),
}
_BOOLEAN_FIELDS = frozenset({
    "delivery_attempted", "delivery_completed", "verification_matched", "input_sent",
    "target_mismatch", "target_prevented", "target_force_bypassed",
})
_CLEANUP_COUNT_FIELDS = frozenset({
    "cleanup_remaining_count", "cleanup_error_count", "cleanup_released_count", "cleanup_attempted_count",
})
_TARGET_REASON_CODES = frozenset({
    "missing_hit_test", "expected_app_not_found", "expected_window_not_found",
    "invalid_expected_hwnd", "expected_hwnd_unavailable", "expected_hwnd_mismatch",
})


def _count(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= _MAX_COUNT


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _held_count(value: Any) -> int | None:
    counts = _mapping(_mapping(value).get("counts"))
    keys, buttons = counts.get("keys"), counts.get("buttons")
    if _count(keys) and _count(buttons) and keys + buttons <= _MAX_COUNT:
        return int(keys + buttons)
    return None


def project_event_semantics(record: Mapping[str, Any]) -> dict[str, Any]:
    """Project a fixed vocabulary; never stringify or traverse arbitrary payloads.

    Delivery counts are accounting supplied by adapters and may be synthesized
    after a callback returns. They do not establish native input acceptance, so
    ``input_accepted`` is deliberately excluded, including from legacy records.
    An absent field means evidence is missing, unsupported or invalid.
    """
    projected: dict[str, Any] = {}
    for field, allowed in _ENUM_FIELDS.items():
        value = record.get(field)
        if isinstance(value, str) and value in allowed:
            projected[field] = value
    for field in _BOOLEAN_FIELDS:
        if type(record.get(field)) is bool:
            projected[field] = record[field]
    for field in _CLEANUP_COUNT_FIELDS:
        if _count(record.get(field)):
            projected[field] = record[field]
    requested, inserted = record.get("delivery_requested"), record.get("delivery_inserted")
    if _count(requested) and _count(inserted) and inserted <= requested:
        projected.update(delivery_requested=requested, delivery_inserted=inserted)
    reasons = record.get("target_mismatch_reasons")
    if isinstance(reasons, (list, tuple)):
        projected["target_mismatch_reasons"] = sorted({
            reason for reason in reasons[:16] if isinstance(reason, str) and reason in _TARGET_REASON_CODES
        })
    return projected


def _result_semantics(tool: str, result: ToolOutcome) -> dict[str, Any]:
    data = result.data
    receipt = result.action_receipt
    evidence = _mapping(data.get("evidence"))
    delivery = _mapping(receipt.get("delivery") or evidence.get("delivery") or data.get("delivery"))
    cleanup = _mapping(receipt.get("cleanup") or data.get("cleanup"))
    verdict = _mapping(evidence.get("verdict") or data.get("verdict") or data.get("verification"))
    # A final engine guard can reject after the tool's initial guard allowed it.
    decision = _mapping(evidence.get("decision")) or _mapping(data.get("decision")) or _mapping(data.get("target_decision"))
    error = result.error or data.get("error")
    summary = {
        "operation_status": data.get("status"),
        "action_status": receipt.get("status") or data.get("action_status") or data.get("status"),
        "error_code": error if isinstance(error, str) and error in _ERROR_CODES else "unclassified_error" if error else None,
        "reason_code": data.get("reason"),
        "delivery_stage": delivery.get("stage"),
        "delivery_requested": delivery.get("requested"),
        "delivery_inserted": delivery.get("inserted"),
        "delivery_attempted": evidence.get("delivery_attempted", data.get("delivery_attempted")),
        "delivery_completed": evidence.get("delivery_completed", data.get("delivery_completed")),
        "verification_kind": verdict.get("kind"),
        "verification_stage": evidence.get("verification_stage"),
        "verification_matched": verdict.get("matched"),
        "verification_error": verdict.get("error"),
        "cleanup_status": cleanup.get("status"),
        "cleanup_remaining_count": cleanup.get("remaining_count"),
        "cleanup_attempted_count": cleanup.get("attempted_count"),
        "cleanup_released_count": cleanup.get("released_count"),
        "cleanup_error_count": cleanup.get("error_count", cleanup.get("release_error_count", data.get("release_error_count"))),
        "target_mismatch": decision.get("mismatch"),
        "target_prevented": decision.get("prevented"),
        "target_force_bypassed": decision.get("force_bypassed"),
    }
    if tool == "move_verified" and error == "guard_changed":
        summary.update(transfer_stage=data.get("transfer_stage"), guard_reason=data.get("suspected_reason"),
                       input_sent=data.get("input_sent"))
    verification_error = summary["verification_error"]
    if isinstance(verification_error, str) and verification_error.startswith("unknown_kind:"):
        summary["verification_error"] = "unknown_kind"
    reasons = decision.get("reasons")
    if isinstance(reasons, (list, tuple)):
        summary["target_mismatch_reasons"] = [
            reason.split(":", 1)[0] for reason in reasons[:16] if isinstance(reason, str)
        ]
    if summary["cleanup_remaining_count"] is None:
        summary["cleanup_remaining_count"] = _held_count(
            cleanup.get("remaining") or data.get("held_after") or data.get("held_inputs")
        )
    if summary["cleanup_error_count"] is None:
        errors = cleanup.get("errors", data.get("release_errors"))
        summary["cleanup_error_count"] = len(errors) if isinstance(errors, (list, tuple)) else errors
    if data.get("reason") == "cleanup_incomplete":
        summary["cleanup_status"] = "incomplete"
    elif tool == "stop_all_input" and isinstance(data.get("status"), str) and data["status"] in {"released", "released_with_errors"}:
        summary["cleanup_status"] = "partial" if data["status"] == "released_with_errors" else "ok"
    elif cleanup and summary["cleanup_status"] is None:
        errors, remaining = summary["cleanup_error_count"], summary["cleanup_remaining_count"]
        if _count(errors) and _count(remaining):
            summary["cleanup_status"] = "partial" if errors or remaining else "ok"

    safe = project_event_semantics(summary)
    action = safe.get("action_status")
    error_code = safe.get("error_code")
    if action in {"TARGET_MISMATCH", "TOPOLOGY_CHANGED", "TOPOLOGY_UNAVAILABLE", "STALE_COORDINATES", "CONTROL_LEASE_EXPIRED", "SECURE_DESKTOP_UNAVAILABLE", "INPUT_SECURITY_STATE_UNKNOWN", "INPUT_INTEGRITY_MISMATCH"} or error_code in {"target_mismatch", "control_lease_required", "unsupported_key", "unsupported_button", "empty_keys", "text_too_large", "invalid_hwnd", "hwnd_requires_coordinates"}:
        # Guards also run during compound input. Classify their refusal using
        # validated callback/progress evidence, without claiming OS acceptance.
        delivery_started = safe.get("delivery_attempted") is True or safe.get("delivery_inserted", 0) > 0
        safe["action_stage"] = "input" if delivery_started else "preflight"
    elif action in {"VERIFICATION_FAILED", "TARGET_NOT_READY", "UNVERIFIED"} or error_code == "verification_failed":
        safe["action_stage"] = "verification"
    elif action == "CLEANUP_INCOMPLETE" or safe.get("reason_code") == "cleanup_incomplete" or safe.get("operation_status") == "released_with_errors":
        safe["action_stage"] = "cleanup"
    elif action in {"INPUT_BACKEND_ERROR", "INPUT_PARTIAL", "INPUT_BLOCKED_OR_UIPI", "UIPI_DENIED", "BACKEND_UNAVAILABLE"} or error_code == "input_backend_error":
        safe["action_stage"] = "input"
    elif action == "COMPLETED":
        safe["action_stage"] = "completed"
    return safe


def _encoded_event(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


def project_action_event(record: Any) -> dict[str, Any] | None:
    """Retain only validated producer fields, including in an existing log."""
    if not isinstance(record, dict):
        return None
    tool = record.get("tool")
    status = record.get("status")
    action_id = record.get("action_id")
    elapsed = record.get("elapsed_ms")
    if (
        not isinstance(tool, str) or not _TOOL_NAME.fullmatch(tool)
        or not isinstance(status, str) or status not in _STATUSES
        or not isinstance(action_id, str) or not _ACTION_ID.fullmatch(action_id)
        or isinstance(elapsed, bool) or not isinstance(elapsed, (int, float))
        or not 0 <= elapsed <= 1e12 or not math.isfinite(elapsed)
    ):
        return None
    projected = {"tool": tool, "status": status, "action_id": action_id, "elapsed_ms": elapsed}
    timestamp = record.get("timestamp_utc")
    if isinstance(timestamp, str) and _UTC_TIMESTAMP.fullmatch(timestamp):
        try:
            datetime.strptime(timestamp, "%Y-%m-%dT%H:%M:%S.%fZ")
        except ValueError:
            pass
        else:
            projected["timestamp_utc"] = timestamp
    projected.update(project_event_semantics(record))
    return projected


class ActionEventLog:
    """Best-effort event producer; failures never change an action's result."""

    def __init__(self, directory: str | Path | None, *, max_bytes: int = MAX_LOG_BYTES) -> None:
        self._root = Path(directory).expanduser() if directory else None
        self._max_bytes = max(256, min(int(max_bytes), MAX_LOG_BYTES))
        self._lock = threading.RLock()
        self._code = "ACTION_LOG_NOT_CHECKED" if self._root is not None else "ACTION_LOG_DISABLED"

    @property
    def path(self) -> Path | None:
        return self._root / LOG_NAME if self._root is not None else None

    def public_status(self) -> dict[str, Any]:
        with self._lock:
            return {"enabled": self._root is not None, "code": self._code, "max_bytes": self._max_bytes, "backups": 1}

    def record(self, tool: str, status: str, elapsed_ms: float, *, result: Any = None) -> None:
        if self._root is None:
            return
        with self._lock:
            try:
                # Normalize inside the best-effort boundary, and only when enabled.
                semantics: dict[str, Any] = {}
                if result is not None:
                    outcome = normalize_result(result)
                    status = outcome.status if outcome.status in _STATUSES else "error"
                    semantics = _result_semantics(tool, outcome)
                record = project_action_event({
                    "tool": tool, "status": status, "elapsed_ms": round(elapsed_ms, 3),
                    "action_id": uuid.uuid4().hex,
                    "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                    **semantics,
                })
                if record is None:
                    raise ValueError("invalid_event")
                event = _encoded_event(record)
                # Reserve before reading: reject an unsafe live destination even
                # when it would otherwise look like an absent/empty log.
                with prepare_relative_output(self._root, LOG_NAME, OutputMode.UPSERT_REGULAR) as output:
                    try:
                        raw = read_relative_file(self._root, LOG_NAME, max_bytes=self._max_bytes).data
                    except SafeInputError as exc:
                        if exc.reason != "input_not_found":
                            raise
                        raw = b""
                    previous = bytearray()
                    for line in raw.splitlines():
                        try:
                            projected = project_action_event(json.loads(line))
                        except (ValueError, UnicodeError):
                            continue
                        if projected is not None:
                            previous.extend(_encoded_event(projected))
                    if len(previous) > self._max_bytes or len(event) > self._max_bytes:
                        raise ValueError("event_log_too_large")
                    if len(previous) + len(event) > self._max_bytes:
                        with prepare_relative_output(self._root, LOG_NAME + ".1", OutputMode.UPSERT_REGULAR) as backup:
                            backup.commit_bytes(previous)
                        previous.clear()
                    output.commit_bytes(previous + event)
                self._code = "ACTION_LOG_READY"
            except Exception:
                # Never retain error messages, paths, arguments or result bodies.
                self._code = "ACTION_LOG_UNAVAILABLE"

    def wrap(self, tool: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        # An exception or missing result has no structured status to override error.
        if inspect.iscoroutinefunction(handler):
            @wraps(handler)
            async def asynchronous(*args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                result = None
                try:
                    result = await handler(*args, **kwargs)
                    return result
                finally:
                    self.record(tool, "error", (time.perf_counter() - started) * 1000, result=result)
            wrapped = asynchronous
        else:
            @wraps(handler)
            def synchronous(*args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                result = None
                try:
                    result = handler(*args, **kwargs)
                    return result
                finally:
                    self.record(tool, "error", (time.perf_counter() - started) * 1000, result=result)
            wrapped = synchronous
        # Resolve annotations in the original handler's namespace. FastMCP must
        # see its actual public signature, not this module's *args/**kwargs.
        setattr(wrapped, "__signature__", inspect.signature(handler, eval_str=True))
        return wrapped
