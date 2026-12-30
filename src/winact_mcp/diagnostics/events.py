"""Allowlisted action events, stored as bounded handle-anchored snapshots.

The local log is at most 1 MiB plus one equally bounded rotation backup. Each
update atomically rewrites the snapshot under a process-local lock rather than
introducing a separate append implementation. The configured root and its
ancestors remain operator-trusted, as with other safe input/output consumers.
"""

from __future__ import annotations

import asyncio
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

from winact_mcp import __version__
from winact_mcp.core.safe_input import SafeInputError, read_relative_file
from winact_mcp.core.safe_output import OutputMode, prepare_relative_output
from winact_mcp.diagnostics.foreground import project_foreground
from winact_mcp.outcomes import ToolOutcome, normalize_result
from winact_mcp.provenance import build_identity
from winact_mcp.registry import public_tool_names

LOG_NAME = "winact-mcp.jsonl"
MAX_LOG_BYTES = 1024 * 1024
_STATUSES = frozenset({"ok", "error", "unavailable", "policy_denied", "not_implemented"})
_TOOL_NAMES = frozenset(public_tool_names())
_ACTION_ID = re.compile(r"[0-9a-f]{32}\Z")
_UTC_TIMESTAMP = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z\Z")
_VERSION = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}(?:(?:a|b|rc|\.post|\.dev)[0-9]{1,5})?\Z")
_BUILD = re.compile(r"[0-9a-f]{64}\Z")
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
_ERROR_CODES = (_STATUSES - {"ok"}) | _ACTION_STATUSES | frozenset(value.lower() for value in _ACTION_STATUSES) | frozenset({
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
    "target_mismatch", "cancelled", "operation_unavailable", "invalid_child_result", "handler_exception",
    "sent_unverified", "delivery_unknown", "cursor_unverified", "effect_mismatch",
    "batch_incomplete", "cleanup_incomplete", "not_released", "not_acknowledged", "busy",
    "cursor_reference_required", "source_empty", "invalid_continuation", "unsupported_process",
    "invalid_cursor_calibration_arguments", "cursor_calibration_panel_changed", "cursor_calibration_pixels_changed",
    "probe_outside_frame", "probe_overlaps_empty_reference", "probe_overlaps_source", "probe_changed_since_observation",
    "probe_empty_reference_mismatch", "empty_reference_changed", "cursor_probe_center_required",
    "source_not_proved_empty", "destination_not_proved_empty", "transfer_footprint_not_proved", "held_item_unverified",
    "equipment_motion_unverified", "equipment_empty_cursor_unverified", "equipment_source_changed",
    "equipment_destination_not_proved_empty", "equipment_placement_unverified", "equipment_placement_changed",
    "equipment_art_geometry_unverified", "equipment_destination_has_item", "equipment_destination_refusal_unproved",
    "equipment_destination_background_changed", "equipment_destination_silhouette_unverified",
    "equipment_empty_reference_unverified", "equipment_grid_not_proved_empty", "equipment_grid_unverified",
    "equipment_hover_art_changed", "equipment_hover_not_restored", "equipment_item_hover_unverified",
    "equipment_preflight_changed", "equipment_return_unverified", "equipment_rim_not_restored",
    "equipment_source_vacancy_unverified", "equipment_vacated_background_changed",
    "equipment_weapon_set_not_restored", "equipment_description_mismatch", "equipment_recognition_forecast_unverified",
    "equipment_copy_timeout_too_short", "equipment_confirmation_needs_two_empty_probes",
    "equipment_recovery_character_changed", "equipment_recovery_character_unverified",
    "equipment_recovery_geometry_changed", "equipment_recovery_unavailable", "equipment_recovery_identity_required",
    "invalid_inventory_recovery_arguments", "inventory_recovery_unavailable", "inventory_recovery_requires_native_cells",
    "inventory_character_panel_unverified", "inventory_input_continuity_unavailable",
    "inventory_input_continuity_lost", "inventory_single_pose_inconclusive",
    "invalid_equipment_motion_arguments", "invalid_equipment_motion_layout", "equipment_footprint_halo_conflict",
    "equipment_return_delivery_possible", "equipment_return_pickup_unverified", "equipment_return_motion_lost",
    "equipment_return_reserve_background_changed",
    "invalid_equipment_cursor_arguments", "equipment_cursor_frame_lease_mismatch",
    "equipment_cursor_frames_mismatch", "equipment_cursor_invalid_layout", "equipment_cursor_art_unverified",
    "equipment_cursor_character_unverified", "equipment_cursor_background_unverified", "equipment_cursor_motion_unverified",
    "invalid_gem_motion_arguments", "gem_motion_frame_lease_mismatch", "gem_motion_frames_mismatch",
    "gem_motion_original_unverified", "gem_motion_invalid_layout", "gem_motion_invalid_hint",
    "gem_motion_second_pose_changed", "gem_motion_source_not_empty", "gem_motion_original_art_unverified",
    "gem_motion_art_unverified", "gem_motion_did_not_follow", "gem_motion_probe_background_unverified",
    "gem_motion_target_not_proved_empty",
})
_FAILED_OPERATIONS = frozenset({"busy", "not_released", "not_acknowledged", "released_with_errors"})
_FAILED_ACTIONS = _ACTION_STATUSES - {"COMPLETED"}
_ENUM_FIELDS = {
    "operation_status": _OPERATION_STATUSES,
    "action_status": _ACTION_STATUSES,
    "error_code": _ERROR_CODES,
    "reason_code": frozenset({
        "cleanup_incomplete", "busy", "closed", "missing", "expired", "not_owner",
        "no_active_lease", "renew_force_conflict", "queue_full", "queue_ticket_unavailable", "held_input",
        "manual_recovery_required", "recovery_not_available", "inventory_snapshot_not_available",
        "inventory_evidence_not_linked", "inventory_panels_overlap", "source_footprint_or_copy_missing",
        "inventory_inspection_guard_incomplete", "window_or_display_changed", "cursor_moved",
        "inventory_changed_since_observation", "changed_unresolved_cells", "unrelated_source_change",
        "cursor_unverified", "source_on_cursor", "cursor_and_panels_disagree",
        "source_not_proved_empty", "duplicate_item", "destination_change_missing",
        "gem_motion_pose_pixels_changed", "gem_motion_art_unverified", "gem_motion_source_not_empty",
        "gem_motion_probe_background_unverified", "gem_motion_target_not_proved_empty",
        "inventory_input_continuity_lost", "inventory_input_continuity_unavailable",
    }),
    "action_stage": frozenset({"preflight", "input", "verification", "cleanup", "completed"}),
    "delivery_stage": frozenset({"input", "mouse", "key", "wheel", "unicode", "drag", "cleanup_release", "script_key_down", "script_mouse_down"}),
    "transfer_stage": frozenset({"preflight", "empty_cursor", "equipment_vacancy", "source_preflight",
                                 "source_description", "source_read_completed", "source_recheck", "pickup",
                                 "held_probe", "held_motion", "destination_preflight", "placement",
                                 "slot_verification", "destination_description", "return_source", "final_cursor"}),
    "evidence_stage": frozenset({"panel_guard", "baseline_to_observation", "observation_to_live"}),
    "target_stage": frozenset({"preflight", "during_input", "post_input"}),
    "delivery_state": frozenset({"not_sent", "sent", "sent_unverified", "complete", "partial", "unknown"}),
    "recovery_state": frozenset({"manual_required", "continuation_available", "recorded",
                                  "pending", "cleared", "rollback_verified", "rollback_unverified"}),
    "cursor_state": frozenset({"unknown", "item", "empty"}),
    "last_confirmed_step": frozenset({"none", "input_sent", "verified", "pickup_sent", "picked",
                                      "placement_sent", "destination_confirmed", "source_restored", "rollback_verified"}),
    "task_result": frozenset({"verified", "mismatch", "unknown", "not_checked"}),
    "guard_reason": frozenset({"active_tab_changed", "control_changed", "item_patch_changed", "grid_changed",
                               "tooltip_overlap", "tooltip_changed", "insufficient_witnesses", "hover_highlight",
                               "minor_pixel_drift", "equipment_rim"}),
    "placement_reason": frozenset({"art_unverified", "art_outside_destination", "art_offset_changed",
                                   "source_background_changed", "probe_background_changed",
                                   "destination_background_changed", "rim_background_changed",
                                   "placement_tint_rejected"}),
    "verification_kind": frozenset({"changed", "unchanged", "color", "template_present", "template_absent", "window_state", "disabled", "launch"}),
    "verification_stage": frozenset({"post_wait", "after_capture", "diff"}),
    "verification_error": frozenset({"unknown_kind", "verification_unavailable", "verification_input_unavailable", "window_state_unavailable", "unknown_window_operation", "invalid_window_target", "window_target_mismatch"}),
    "cleanup_status": frozenset({"ok", "partial", "not_attempted", "unavailable", "incomplete"}),
}
_BOOLEAN_FIELDS = frozenset({
    "delivery_attempted", "delivery_completed", "verification_matched", "input_sent",
    "target_mismatch", "target_prevented", "target_force_bypassed", "effect_verified", "recovery_pending",
    "visual_settled", "preflight_verified", "placement_input_sent",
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


def _settle_reads(value: Any) -> TypeGuard[int]:
    return type(value) is int and 0 <= value <= 100


def _visual_settled(tool: str, data: Mapping[str, Any]) -> bool | None:
    if tool not in ("cursor_state", "move_verified"):
        return None
    flag = data.get("visual_settled")
    warnings = data.get("visual_warnings")
    if isinstance(warnings, (list, tuple)) and "visual_settled" in warnings[:16]:
        return True
    return flag if type(flag) is bool else None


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
    reads = record.get("visual_settle_reads")
    if _settle_reads(reads):
        projected["visual_settle_reads"] = reads
    reasons = record.get("target_mismatch_reasons")
    if isinstance(reasons, (list, tuple)):
        projected["target_mismatch_reasons"] = sorted({
            reason for reason in reasons[:16] if isinstance(reason, str) and reason in _TARGET_REASON_CODES
        })
    return projected


def _error_code(value: Any) -> str:
    return value.lower() if isinstance(value, str) and value in _ERROR_CODES else "unclassified_error"


def _verification_failure(tool: str, data: Mapping[str, Any]) -> str | None:
    task_result = data.get("task_result")
    if task_result == "mismatch":
        return "effect_mismatch"
    if data.get("effect_verified") is False or task_result == "unknown":
        if data.get("input_sent") is True:
            return "sent_unverified"
        if "input_sent" in data and data["input_sent"] is None:
            return "delivery_unknown"
        if tool == "inventory_diff" and task_result == "unknown":
            return "verification_inconclusive"
    if data.get("cursor_state") == "unknown" and not (
        tool == "move_verified" and data.get("preflight_verified") is True and data.get("input_sent") is False
    ):
        return "cursor_unverified"
    if data.get("recovery_pending") is True and data.get("input_sent") is True:
        return "manual_recovery_required"
    return None


def _result_failure(tool: str, outcome: ToolOutcome) -> str | None:
    """Cheap predicates on borrowed metadata; do not serialize ordinary results."""
    data = outcome.data
    error = outcome.error or data.get("error")
    if error:
        return _error_code(error)
    if outcome.status != "ok":
        return outcome.status if outcome.status in _STATUSES else "unclassified_error"
    operation = data.get("status")
    if isinstance(operation, str) and operation in _FAILED_OPERATIONS:
        return "cleanup_incomplete" if operation == "released_with_errors" or data.get("reason") == "cleanup_incomplete" else operation
    action = _mapping(data.get("action_receipt")).get("status") or data.get("action_status") or operation
    if isinstance(action, str) and action in _FAILED_ACTIONS:
        return action.lower()
    if tool == "batch" and data.get("aggregate_status") in ("error", "partial"):
        return "batch_incomplete"
    if tool == "cursor_state" and any(field in data and data[field] is None
                                      for field in ("holding_item", "target_empty")):
        return _error_code(data["uncertainty_reason"]) if data.get("uncertainty_reason") else "cursor_unverified"
    return _verification_failure(tool, data)


def event_failure_code(record: Mapping[str, Any]) -> str | None:
    """Identify a failure in a projected current or legacy event."""
    code = record.get("error_code")
    if code:
        return _error_code(code)
    if record["status"] != "ok":
        return record["status"]
    operation = record.get("operation_status")
    if operation in _FAILED_OPERATIONS:
        return "cleanup_incomplete" if operation == "released_with_errors" or record.get("reason_code") == "cleanup_incomplete" else operation
    if record.get("action_status") in _FAILED_ACTIONS:
        return record["action_status"].lower()
    if record.get("cleanup_status") in ("incomplete", "partial"):
        return "cleanup_incomplete"
    return _verification_failure(record["tool"], record)


def event_delivery_state(record: Mapping[str, Any]) -> str | None:
    """Summarize only observed accounting, not native acceptance."""
    requested, inserted = record.get("delivery_requested", 0), record.get("delivery_inserted", 0)
    if (record.get("action_status") == "INPUT_PARTIAL" or 0 < inserted < requested
            or record.get("delivery_completed") is False and (inserted > 0 or record.get("input_sent") is True)):
        return "partial"
    if record.get("delivery_state"):
        return record["delivery_state"]
    if record.get("input_sent") is True:
        return "sent_unverified" if record.get("effect_verified") is False else "sent"
    if record.get("delivery_completed") is True:
        return "complete"
    if record.get("input_sent") is False or record.get("delivery_attempted") is False:
        return "not_sent"
    if record.get("delivery_attempted") is True:
        return "unknown"
    return None


def _result_semantics(tool: str, result: ToolOutcome, error: str | None) -> dict[str, Any]:
    data = result.data
    stage = data.get("transfer_stage")
    placement = tool == "move_verified" and stage in ("placement", "return_source") and "placement_input_sent" in data
    receipt = _mapping(data.get("place_receipt")) if placement else result.action_receipt
    evidence = _mapping(data.get("evidence"))
    delivery = _mapping(receipt.get("delivery") or evidence.get("delivery") or data.get("delivery"))
    cleanup = _mapping(receipt.get("cleanup") or data.get("cleanup"))
    verdict = _mapping(evidence.get("verdict") or data.get("verdict") or data.get("verification"))
    # A final engine guard can reject after the tool's initial guard allowed it.
    decision = _mapping(evidence.get("decision")) or _mapping(data.get("decision")) or _mapping(data.get("target_decision"))
    guard = _mapping(data.get("guard_check"))
    holding = data.get("holding_item")
    cursor = data.get("cursor_state")
    if tool == "cursor_state" and "holding_item" in data:
        cursor = "item" if holding is True else "empty" if holding is False else "unknown"
    summary = {
        "operation_status": data.get("status"),
        "action_status": receipt.get("status") or data.get("action_status") or data.get("status"),
        "error_code": error,
        "reason_code": data.get("reason") or data.get("delivery_witness_error"),
        "transfer_stage": stage,
        "guard_reason": data.get("suspected_reason") or guard.get("suspected_reason") or guard.get("source"),
        "target_stage": guard.get("stage") or _mapping(data.get("target_transition")).get("stage"),
        "evidence_stage": data.get("evidence_stage"),
        "input_sent": data.get("input_sent"),
        "effect_verified": data.get("effect_verified"),
        "preflight_verified": data.get("preflight_verified"),
        "task_result": data.get("task_result"),
        "cursor_state": cursor,
        "last_confirmed_step": data.get("last_confirmed_step"),
        "recovery_pending": data.get("recovery_pending"),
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
    if tool in ("cursor_state", "move_verified"):
        summary["visual_settle_reads"] = data.get("visual_settle_reads")
        summary["visual_settled"] = _visual_settled(tool, data)
    if tool == "move_verified" and stage in ("destination_preflight", "placement", "return_source"):
        summary["placement_input_sent"] = data.get("placement_input_sent")
        summary["placement_reason"] = data.get("placement_reason")
    if data.get("manual_inspection_required") is True or error == "manual_recovery_required":
        summary["recovery_state"] = "manual_required"
    elif data.get("rollback_verified") is True:
        summary["recovery_state"] = "rollback_verified"
    elif data.get("rollback_verified") is False:
        summary["recovery_state"] = "rollback_unverified"
    elif data.get("continuation_id"):
        summary["recovery_state"] = "continuation_available"
    elif data.get("recovery_pending") is True:
        summary["recovery_state"] = "pending"
    elif data.get("recovery_pending") is False:
        summary["recovery_state"] = "cleared"
    elif data.get("recovery_operation_id"):
        summary["recovery_state"] = "recorded"
    if (tool == "move_verified" and error is not None and data.get("input_sent") is True
            and data.get("last_confirmed_step") in ("picked", "pickup_sent")
            and (stage in ("pickup", "held_probe", "held_motion", "destination_preflight")
                 or placement and data["placement_input_sent"] is False)):
        summary["delivery_state"] = "partial"
    elif data.get("input_sent") is None and "input_sent" in data:
        summary["delivery_state"] = "unknown"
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
    delivery_state = event_delivery_state(safe)
    if delivery_state is not None:
        safe["delivery_state"] = delivery_state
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
    elif error in {"sent_unverified", "effect_mismatch", "cursor_unverified", "verification_inconclusive"} or tool == "cursor_state" and (
        cursor == "unknown" or isinstance(error, str) and error.startswith("gem_motion_")
    ):
        safe["action_stage"] = "verification"
    elif tool == "move_verified" and error in {"inventory_input_continuity_lost", "inventory_input_continuity_unavailable"}:
        safe["action_stage"] = "verification" if data.get("delivery_witness_error") else "preflight"
    elif action == "COMPLETED":
        safe["action_stage"] = "completed"
    return safe


def _encoded_event(record: dict[str, Any]) -> bytes:
    return (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")


def is_product_version(value: Any) -> TypeGuard[str]:
    """Use the same bounded version vocabulary for stored events and filters."""
    return isinstance(value, str) and _VERSION.fullmatch(value) is not None


def project_action_event(record: Any) -> dict[str, Any] | None:
    """Retain only validated producer fields, including in an existing log."""
    if not isinstance(record, dict):
        return None
    tool = record.get("tool")
    status = record.get("status")
    action_id = record.get("action_id")
    elapsed = record.get("elapsed_ms")
    if (
        not isinstance(tool, str) or (tool not in _TOOL_NAMES and tool != "foreground_transition")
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
            datetime.fromisoformat(timestamp)
        except ValueError:
            pass
        else:
            projected["timestamp_utc"] = timestamp
    version = record.get("version")
    build = record.get("build_source_sha256")
    if is_product_version(version):
        projected["version"] = version
    if isinstance(build, str) and _BUILD.fullmatch(build):
        projected["build_source_sha256"] = build
    if tool == "foreground_transition":
        metadata = project_foreground(record)
        if metadata is None or "timestamp_utc" not in projected:
            return None
        projected.update(metadata)
    else:
        projected.update(project_event_semantics(record))
    return projected


class ActionEventLog:
    """Best-effort event producer; failures never change an action's result."""

    def __init__(self, directory: str | Path | None, *, max_bytes: int = MAX_LOG_BYTES) -> None:
        self._root = Path(directory).expanduser() if directory else None
        self._max_bytes = max(256, min(int(max_bytes), MAX_LOG_BYTES))
        self._lock = threading.RLock()
        self._code = "ACTION_LOG_NOT_CHECKED" if self._root is not None else "ACTION_LOG_DISABLED"
        self._build = build_identity()["source_sha256"] if self._root is not None else None

    @property
    def path(self) -> Path | None:
        return self._root / LOG_NAME if self._root is not None else None

    def public_status(self) -> dict[str, Any]:
        with self._lock:
            return {"enabled": self._root is not None, "code": self._code, "max_bytes": self._max_bytes, "backups": 1}

    def record(self, tool: str, status: str, elapsed_ms: float, *, result: Any = None) -> None:
        self._record(tool, status, elapsed_ms, result, failures_only=False, fault=None)

    def _record(
        self, tool: str, status: str, elapsed_ms: float, result: Any, *, failures_only: bool, fault: str | None,
    ) -> None:
        root = self._root
        if root is None:
            return
        try:
            if fault is not None:
                semantics = {"error_code": fault}
            elif failures_only or result is not None or status != "ok":
                outcome = normalize_result(result) if failures_only or result is not None else ToolOutcome(status, {})
                fault = _result_failure(tool, outcome)
                if fault is None and failures_only:
                    reads = outcome.data.get("visual_settle_reads")
                    if not (_settle_reads(reads) and reads > 0 and _visual_settled(tool, outcome.data) is True):
                        return
                status = outcome.status if outcome.status in _STATUSES else "error"
                semantics = _result_semantics(tool, outcome, fault)
            else:
                semantics = {}
            record = project_action_event({
                "tool": tool, "status": status, "elapsed_ms": round(elapsed_ms, 3),
                "action_id": uuid.uuid4().hex,
                "timestamp_utc": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                **semantics,
            })
            if record is None:
                raise ValueError("invalid_event")
            if failures_only or fault is not None:
                if is_product_version(__version__):
                    record["version"] = __version__
                if self._build is not None and _BUILD.fullmatch(self._build):
                    record["build_source_sha256"] = self._build
            self._write(root, record)
        except Exception:
            # Never retain error messages, paths, arguments or result bodies.
            with self._lock:
                self._code = "ACTION_LOG_UNAVAILABLE"

    def record_foreground(self, time_ns: int, tick: int, previous: Any, foreground: Any, *,
                          lost: int, route: str | None) -> None:
        root = self._root
        if root is None:
            return
        try:
            utc = datetime.fromtimestamp(time_ns / 1_000_000_000, UTC)
            record = project_action_event({
                "tool": "foreground_transition", "status": "ok", "elapsed_ms": 0,
                "action_id": uuid.uuid4().hex, "timestamp_utc": utc.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "system_tick": tick, "lost_events": lost, "previous": previous, "foreground": foreground,
                "winact_verified_focus": route, "build_source_sha256": self._build,
            })
            if record is not None:
                self._write(root, record)
        except Exception:
            with self._lock:
                self._code = "ACTION_LOG_UNAVAILABLE"

    def _write(self, root: Path, record: dict[str, Any]) -> None:
        event = _encoded_event(record)
        with self._lock:
            # Reserve before reading: reject an unsafe live destination even
            # when it would otherwise look like an absent/empty log.
            with prepare_relative_output(root, LOG_NAME, OutputMode.UPSERT_REGULAR) as output:
                try:
                    raw = read_relative_file(root, LOG_NAME, max_bytes=self._max_bytes).data
                except SafeInputError as exc:
                    if exc.reason != "input_not_found":
                        raise
                    raw = b""
                previous = bytearray()
                for line in raw.splitlines():
                    try:
                        projected = project_action_event(json.loads(line))
                    except (ValueError, UnicodeError, RecursionError):
                        continue
                    if projected is not None:
                        previous.extend(_encoded_event(projected))
                if len(previous) > self._max_bytes or len(event) > self._max_bytes:
                    raise ValueError("event_log_too_large")
                if len(previous) + len(event) > self._max_bytes:
                    with prepare_relative_output(root, LOG_NAME + ".1", OutputMode.UPSERT_REGULAR) as backup:
                        backup.commit_bytes(previous)
                    previous.clear()
                output.commit_bytes(previous + event)
            self._code = "ACTION_LOG_READY"

    def wrap(self, tool: str, handler: Callable[..., Any]) -> Callable[..., Any]:
        # No instrumentation when the operator has not configured a log.
        if self._root is None:
            return handler
        if inspect.iscoroutinefunction(handler):
            @wraps(handler)
            async def asynchronous(*args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                try:
                    result = await handler(*args, **kwargs)
                except (Exception, asyncio.CancelledError) as exc:
                    self._record(tool, "error", (time.perf_counter() - started) * 1000, None, failures_only=True,
                                 fault="cancelled" if isinstance(exc, asyncio.CancelledError) else "handler_exception")
                    raise
                self._record(tool, "error", (time.perf_counter() - started) * 1000, result,
                             failures_only=True, fault=None)
                return result
            wrapped = asynchronous
        else:
            @wraps(handler)
            def synchronous(*args: Any, **kwargs: Any) -> Any:
                started = time.perf_counter()
                try:
                    result = handler(*args, **kwargs)
                except Exception:
                    self._record(tool, "error", (time.perf_counter() - started) * 1000, None,
                                 failures_only=True, fault="handler_exception")
                    raise
                self._record(tool, "error", (time.perf_counter() - started) * 1000, result,
                             failures_only=True, fault=None)
                return result
            wrapped = synchronous
        # Resolve annotations in the original handler's namespace. FastMCP must
        # see its actual public signature, not this module's *args/**kwargs.
        setattr(wrapped, "__signature__", inspect.signature(handler, eval_str=True))
        return wrapped
