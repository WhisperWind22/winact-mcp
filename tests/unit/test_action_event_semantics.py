from __future__ import annotations

import asyncio
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from mcp.types import CallToolResult, ImageContent

from winact_mcp.backends.input import PyAutoGuiInputBackend
from winact_mcp.core.action_engine import VerifiedActionEngine
from winact_mcp.diagnostics.events import ActionEventLog
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import create_app
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools import diagnostics
from winact_mcp.tools import input as input_tools
from winact_mcp.tools.context import ToolContext


def _records(path: Path) -> list[dict]:
    return [json.loads(line) for line in (path / "winact-mcp.jsonl").read_text().splitlines()]


@pytest.mark.parametrize("stage, reason, sent, expected", [
    ("source_recheck", "item_patch_changed", False,
     {"transfer_stage": "source_recheck", "guard_reason": "item_patch_changed", "input_sent": False}),
    ("placement", "control_changed", True,
     {"transfer_stage": "placement", "guard_reason": "control_changed", "input_sent": True}),
    ("private-stage", "private-reason", 0, {}),
])
def test_move_guard_audit_preserves_only_allowlisted_evidence(tmp_path, stage, reason, sent, expected):
    result = ToolResultEnvelope(tool="move_verified", status="error", error="guard_changed", text="private", data={
        "transfer_stage": stage, "suspected_reason": reason, "input_sent": sent, "source": ["private"],
    })
    ActionEventLog(tmp_path).wrap("move_verified", lambda: result)()
    record, = _records(tmp_path)
    assert record["error_code"] == "guard_changed"
    assert {key: record[key] for key in ("transfer_stage", "guard_reason", "input_sent") if key in record} == expected
    assert "private" not in json.dumps(record)


@pytest.mark.parametrize(("tool", "status", "error", "data", "expected"), [
    ("move_verified", "error", "equipment_motion_unverified",
     {"transfer_stage": "held_motion", "last_confirmed_step": "pickup_sent", "input_sent": True,
      "effect_verified": False, "continuation_id": "private-continuation", "visual_settle_reads": 5},
     {"error_code": "equipment_motion_unverified", "transfer_stage": "held_motion", "delivery_state": "partial",
      "recovery_state": "continuation_available", "visual_settle_reads": 5}),
    ("move_verified", "error", "guard_changed",
     {"guard_check": {"source": "equipment_rim", "stage": "during_input", "region": "private-pixels"},
      "input_sent": True, "effect_verified": False, "visual_settle_reads": 3,
      "visual_warnings": ["private-warning", "visual_settled"]},
     {"error_code": "guard_changed", "guard_reason": "equipment_rim", "target_stage": "during_input",
      "delivery_state": "sent_unverified", "visual_settle_reads": 3, "visual_settled": True}),
    ("cursor_state", "ok", None,
     {"holding_item": None, "input_sent": False, "uncertainty_reason": "probe_empty_reference_mismatch"},
     {"error_code": "probe_empty_reference_mismatch", "cursor_state": "unknown", "action_stage": "verification",
      "delivery_state": "not_sent"}),
    ("cursor_state", "error", "gem_motion_second_pose_changed", {"visual_settle_reads": 4},
     {"error_code": "gem_motion_second_pose_changed", "action_stage": "verification", "visual_settle_reads": 4}),
    ("cursor_state", "ok", None, {"holding_item": None, "uncertainty_reason": "gem_motion_art_unverified"},
     {"error_code": "gem_motion_art_unverified", "cursor_state": "unknown"}),
    ("cursor_state", "ok", None, {"holding_item": None, "uncertainty_reason": "private_code",
                                 "evidence_stage": "private_stage", "visual_settle_reads": True},
     {"error_code": "unclassified_error", "cursor_state": "unknown"}),
    ("act_checked", "ok", None, {"input_sent": True, "effect_verified": False},
     {"error_code": "sent_unverified", "delivery_state": "sent_unverified", "effect_verified": False}),
    ("act_checked", "ok", None, {"input_sent": None, "effect_verified": False, "recovery_pending": True},
     {"error_code": "delivery_unknown", "delivery_state": "unknown", "recovery_state": "pending"}),
])
def test_visual_and_delivery_failures_are_normalized_without_private_evidence(
    tmp_path, monkeypatch, tool, status, error, data, expected,
):
    from winact_mcp.diagnostics import events

    digest = "b" * 64
    monkeypatch.setattr(events, "build_identity", lambda: {"source_sha256": digest})
    payload = ToolResultEnvelope(tool=tool, status=status, error=error, text="private-text",
                                 data={**data, "frame": "private-image", "text": "private-text"})
    assert ActionEventLog(tmp_path).wrap(tool, lambda: payload)() is payload
    record, = _records(tmp_path)
    assert record["status"] == status
    assert record["version"] == events.__version__
    assert record["build_source_sha256"] == digest
    assert expected.items() <= record.items()
    assert "private" not in json.dumps(record)


@pytest.mark.parametrize(("sent", "status", "error", "delivery", "action_stage"), [
    (True, "COMPLETED", "inventory_input_continuity_unavailable", "sent_unverified", "verification"),
    (True, "INPUT_PARTIAL", "input_partial", "partial", "input"),
    (None, "INPUT_BACKEND_ERROR", "input_backend_error", "unknown", "input"),
    (False, "VERIFICATION_FAILED", "inventory_input_continuity_unavailable", "not_sent", "verification"),
])
def test_recover_lambda_logging_uses_placement_not_pickup_receipt(
    tmp_path, sent, status, error, delivery, action_stage,
):
    data = {
        "transfer_stage": "placement", "input_sent": sent, "placement_input_sent": sent,
        "effect_verified": False, "recovery_operation_id": "private-operation",
        "action_receipt": {"status": "COMPLETED", "delivery": {"requested": 2, "inserted": 2}},
        "place_receipt": {"status": status},
        "last_confirmed_step": "placement_sent" if sent is True else "picked",
    }
    if sent is not False:
        data["delivery_witness_error"] = "inventory_input_continuity_unavailable"
    result = ToolResultEnvelope(tool="move_verified", status="error", error=error, text="", data=data)
    ActionEventLog(tmp_path).wrap("move_verified", lambda: result)()
    record, = _records(tmp_path)
    assert record["action_status"] == status and record["delivery_state"] == delivery
    assert record["action_stage"] == action_stage and record["error_code"] == error
    assert "delivery_inserted" not in record and "private-operation" not in json.dumps(record)
    if sent is not False:
        assert record["reason_code"] == "inventory_input_continuity_unavailable"


@pytest.mark.parametrize(("tool", "settle"), [
    ("cursor_state", {"visual_settled": True}),
    ("move_verified", {"visual_warnings": ["visual_settled"]}),
])
def test_visual_settle_success_has_one_final_event_and_no_ordinary_success(tmp_path, tool, settle):
    log = ActionEventLog(tmp_path)
    success = {"holding_item": True, "input_sent": True, "effect_verified": True}
    log.wrap(tool, lambda: ToolResultEnvelope(tool=tool, status="ok", text="", data=success))()
    log.wrap(tool, lambda: ToolResultEnvelope(tool=tool, status="ok", text="", data={
        **success, **settle, "visual_settle_reads": 3,
    }))()
    event, = _records(tmp_path)
    assert event["status"] == "ok"
    assert event["visual_settled"] is True
    assert event["visual_settle_reads"] == 3
    assert "error_code" not in event


def test_equipment_dry_run_preflight_does_not_report_cursor_uncertainty(tmp_path):
    result = ToolResultEnvelope(tool="move_verified", status="ok", text="", data={
        "dry_run": True, "preflight_verified": True, "input_sent": False, "effect_verified": False,
        "cursor_state": "unknown", "transfer_stage": "preflight",
    })
    assert ActionEventLog(tmp_path).wrap("move_verified", lambda: result)() is result
    assert not (tmp_path / "winact-mcp.jsonl").exists()


def test_inventory_reconciliation_unknown_is_logged_without_input(tmp_path):
    result = ToolResultEnvelope(tool="inventory_diff", status="ok", text="", data={
        "task_result": "unknown", "reason": "inventory_evidence_not_linked", "input_sent": False,
    })
    assert ActionEventLog(tmp_path).wrap("inventory_diff", lambda: result)() is result
    record, = _records(tmp_path)
    assert record["status"] == "ok"
    assert record["error_code"] == "verification_inconclusive"
    assert record["reason_code"] == "inventory_evidence_not_linked"
    assert record["action_stage"] == "verification"
    assert record["delivery_state"] == "not_sent"


@pytest.mark.parametrize("code", ["equipment_copy_timeout_too_short", "equipment_confirmation_needs_two_empty_probes"])
def test_equipment_precondition_failure_keeps_its_code(tmp_path, code):
    result = ToolResultEnvelope(tool="move_verified", status="error", error=code, text="",
                                data={"input_sent": False, "transfer_stage": "preflight"})
    ActionEventLog(tmp_path).wrap("move_verified", lambda: result)()
    record, = _records(tmp_path)
    assert record["error_code"] == code
    assert record["transfer_stage"] == "preflight"
    assert record["delivery_state"] == "not_sent"


def test_checked_guard_refusal_is_diagnosable_without_item_or_clipboard_text(tmp_path):
    result = ToolResultEnvelope(
        tool="inspect_many", status="error", error="guard_changed", text="private",
        data={"action_receipt": {"status": "TARGET_MISMATCH"},
              "results": [{"item": {"name": "private"}, "owner_verified": False}]},
    )
    ActionEventLog(tmp_path).wrap("inspect_many", lambda: result)()
    record = _records(tmp_path)[0]
    assert record["error_code"] == "guard_changed"
    assert record["action_status"] == "TARGET_MISMATCH"
    assert "private" not in str(record)


@pytest.mark.parametrize("asynchronous", [False, True])
def test_registered_action_logs_delivery_and_failed_verification_without_result_body(tmp_path, asynchronous):
    secret = "private-text /private/path cookie=private-cookie lease-private-token"  # pragma: allowlist secret -- Synthetic logging redaction sentinel.
    result = ToolResultEnvelope(
        tool="click", status="error", error="verification_failed", text=secret,
        data={
            "status": "VERIFICATION_FAILED",
            "action_receipt": {
                "status": "VERIFICATION_FAILED",
                "delivery": {"requested": 2, "inserted": 2, "stage": "mouse", "text": secret},
                "cleanup": {"status": "ok", "remaining_count": 0, "released_count": 0, "attempted_count": 0},
            },
            "evidence": {
                "delivery_attempted": True, "delivery_completed": True,
                "verdict": {"kind": "changed", "matched": False, "page": secret},
                "after": {"title": secret},
            },
            "token": secret,
        },
    )

    def sync_handler(private_text: str) -> ToolResultEnvelope:
        return result

    async def async_handler(private_text: str) -> ToolResultEnvelope:
        return result

    context = ToolContext(backends={"event_log": ActionEventLog(tmp_path)})
    app = create_app(context=context, handlers={"click": async_handler if asynchronous else sync_handler})
    before = datetime.now(UTC)
    asyncio.run(app.call_tool("click", {"private_text": secret}))
    after = datetime.now(UTC)
    record = _records(tmp_path)[0]

    assert record.get("operation_status") == "VERIFICATION_FAILED"
    assert record.get("action_status") == "VERIFICATION_FAILED"
    assert record.get("status") == "error"
    assert record.get("error_code") == "verification_failed"
    assert record.get("action_stage") == "verification"
    assert record.get("delivery_stage") == "mouse"
    assert record.get("delivery_requested") == 2
    assert record.get("delivery_inserted") == 2
    assert "input_accepted" not in record
    assert record.get("delivery_attempted") is True
    assert record.get("delivery_completed") is True
    assert record.get("verification_kind") == "changed"
    assert record.get("verification_matched") is False
    assert record.get("cleanup_status") == "ok"
    assert record.get("cleanup_remaining_count") == 0
    recorded_at = datetime.fromisoformat(record["timestamp_utc"])
    assert before.replace(microsecond=0) <= recorded_at <= after
    assert record["timestamp_utc"].endswith("Z")
    assert "private" not in json.dumps(record)
    assert result.data["token"] == secret


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("status,is_error", [("error", False), ("ok", True)])
def test_failed_image_keeps_only_allowlisted_action_evidence(tmp_path, asynchronous, status, is_error):
    result = CallToolResult(
        content=[ImageContent(type="image", data="private-image", mimeType="image/png")],
        isError=is_error,
        structuredContent={
            "tool": "act_checked", "status": status, "error": "verification_failed",
            "text": "private-text", "data": {
                "action_receipt": {
                    "status": "VERIFICATION_FAILED",
                    "delivery": {"requested": 2, "inserted": 2, "stage": "mouse"},
                    "cleanup": {"status": "ok", "remaining_count": 0},
                },
                "evidence": {"verdict": {"kind": "changed", "matched": False, "title": "private-title"}},
                "token": "private-token",
            },
        },
    )

    async def async_handler():
        return result

    handler = ActionEventLog(tmp_path).wrap("act_checked", async_handler if asynchronous else lambda: result)
    returned = asyncio.run(handler()) if asynchronous else handler()
    assert returned is result
    record, = _records(tmp_path)
    assert record["status"] == "error"
    assert record["action_status"] == "VERIFICATION_FAILED"
    assert record["action_stage"] == "verification"
    assert record["error_code"] == "verification_failed"
    assert record["delivery_inserted"] == 2
    assert record["cleanup_remaining_count"] == 0
    assert record["verification_matched"] is False
    assert "private" not in json.dumps(record)


@pytest.mark.parametrize("result,expected", [
    ({"status": "policy_denied", "error": "private-detail"}, "policy_denied"),
    (CallToolResult(content=[], isError=True), "error"),
    ({"status": "private-status"}, "error"),
    (object(), "error"),
    (None, "error"),
])
def test_non_envelope_results_do_not_default_to_success(tmp_path, result, expected):
    assert ActionEventLog(tmp_path).wrap("click", lambda: result)() is result
    record, = _records(tmp_path)
    assert record["status"] == expected
    assert "private" not in json.dumps(record)


def test_real_release_failures_remain_distinct_from_outer_ok_in_audit_and_metrics(tmp_path):
    class RefusingBackend:
        name = "fake"

        def key_up(self, key):
            raise RuntimeError("private backend diagnostic")

    registry = HeldInputRegistry()
    lease = ControlLeaseManager(token_factory=lambda: "private-lease-token")
    context = ToolContext(backends={
        "input": RefusingBackend(), "input_registry": registry,
        "control_lease": lease, "event_log": ActionEventLog(tmp_path),
    })
    try:
        acquired = input_tools.control_lease_acquire(context)
        token = acquired.data["lease"]["token"]
        owner = acquired.data["lease"]["input_owner"]
        registry.key_down("win", "fake", owner=owner)
        assert lease.track_owner(owner)
        app = create_app(context=context)
        asyncio.run(app.call_tool("stop_all_input", {"release_common": False}))
        asyncio.run(app.call_tool("control_lease_release", {"token": token}))

        stop, release = _records(tmp_path)
        assert stop["status"] == release["status"] == "ok"
        assert stop.get("operation_status") == "released_with_errors"
        assert stop.get("cleanup_status") == "partial"
        assert stop.get("cleanup_remaining_count") == 1
        assert stop.get("cleanup_error_count") == 1
        assert release.get("operation_status") == "not_released"
        assert release.get("reason_code") == "cleanup_incomplete"
        assert release.get("cleanup_status") == "incomplete"
        assert "cleanup_remaining_count" not in release
        assert "private" not in json.dumps([stop, release])
        assert token not in json.dumps([stop, release])
        metrics = diagnostics.diagnostics_metrics(context).data["metrics"]
        assert metrics["status_counts"] == {"ok": 2}
        assert metrics["operation_status_counts"] == {"released_with_errors": 1, "not_released": 1}
        assert metrics["cleanup_status_counts"] == {"partial": 1, "incomplete": 1}
    finally:
        lease.close()


def test_target_mismatch_reason_codes_never_retain_expected_titles_or_processes(tmp_path):
    result = ToolResultEnvelope(
        tool="click", status="policy_denied", error="target_mismatch", text="private",
        data={
            "status": "TARGET_MISMATCH",
            "decision": {"mismatch": True, "prevented": True, "force_bypassed": False,
                         "reasons": ["expected_app_not_found:private-app", "expected_window_not_found:private-title", "private-reason"]},
            "hit": {"title": "private-title"},
        },
    )
    ActionEventLog(tmp_path).wrap("click", lambda: result)()
    record = _records(tmp_path)[0]
    assert record.get("target_mismatch") is True
    assert record.get("target_prevented") is True
    assert record.get("target_mismatch_reasons") == ["expected_app_not_found", "expected_window_not_found"]
    assert record.get("action_stage") == "preflight"
    assert "input_accepted" not in record
    assert "private" not in json.dumps(record)


def test_final_engine_target_refusal_overrides_initial_target_decision_in_audit(tmp_path):
    result = ToolResultEnvelope(tool="click", status="policy_denied", error="target_mismatch", text="private", data={
        "status": "TARGET_MISMATCH",
        "target_decision": {"mismatch": False, "prevented": False, "reasons": []},
        "evidence": {"decision": {"mismatch": True, "prevented": True, "reasons": ["expected_hwnd_mismatch"]}},
    })
    ActionEventLog(tmp_path).wrap("click", lambda: result)()
    record = _records(tmp_path)[0]
    assert record.get("target_mismatch") is True
    assert record.get("target_prevented") is True
    assert record.get("target_mismatch_reasons") == ["expected_hwnd_mismatch"]


@pytest.mark.parametrize("action_status", [
    "TARGET_MISMATCH", "CONTROL_LEASE_EXPIRED", "SECURE_DESKTOP_UNAVAILABLE",
    "INPUT_SECURITY_STATE_UNKNOWN", "INPUT_INTEGRITY_MISMATCH",
])
@pytest.mark.parametrize("attempted, delivery, expected_stage", [
    (True, {"requested": 4, "inserted": 4, "stage": "key"}, "input"),
    (False, {"requested": 0, "inserted": 0, "stage": "key"}, "preflight"),
])
def test_guard_failure_stage_distinguishes_partial_delivery_from_preflight(
    tmp_path, action_status, attempted, delivery, expected_stage
):
    result = ToolResultEnvelope(tool="hotkey", status="error", error=action_status.lower(), text="private", data={
        "status": action_status,
        "action_receipt": {"status": action_status, "delivery": delivery},
        "evidence": {"delivery_attempted": attempted, "delivery_completed": False},
    })
    assert ActionEventLog(tmp_path).wrap("hotkey", lambda: result)() is result
    record = _records(tmp_path)[0]
    assert record["action_status"] == action_status
    assert record["action_stage"] == expected_stage
    assert record["delivery_attempted"] is attempted
    assert record["delivery_completed"] is False
    assert "input_accepted" not in record


@pytest.mark.parametrize("delivery, attempted, expected_stage", [
    ({}, True, "input"),
    ({"requested": 4, "inserted": 4, "stage": "key"}, None, "input"),
    ({"requested": 4, "inserted": 4, "stage": "key"}, False, "input"),
    ({"requested": 1, "inserted": True, "stage": "key"}, None, "preflight"),
    ({"requested": 1, "inserted": 4, "stage": "key"}, None, "preflight"),
    ({}, "true", "preflight"),
])
def test_direct_guard_failure_stage_uses_only_validated_delivery_progress(
    tmp_path, delivery, attempted, expected_stage
):
    result = ToolResultEnvelope(tool="hotkey", status="policy_denied", error="target_mismatch", text="private", data={
        "status": "TARGET_MISMATCH", "delivery": delivery, "delivery_attempted": attempted,
    })
    ActionEventLog(tmp_path).wrap("hotkey", lambda: result)()
    record = _records(tmp_path)[0]
    assert record["action_stage"] == expected_stage
    assert "input_accepted" not in record


@pytest.mark.parametrize("kind, code", [
    ("window_state", "unknown_window_operation"),
    ("window_state", "invalid_window_target"),
    ("window_state", "window_state_unavailable"),
    ("window_state", "window_target_mismatch"),
    ("changed", "verification_input_unavailable"),
])
def test_verifier_error_codes_are_preserved_without_window_data(tmp_path, kind, code):
    result = ToolResultEnvelope(tool="window_activate", status="unavailable", error="verification_failed", text="private", data={
        "status": "error", "action_status": "VERIFICATION_FAILED",
        "evidence": {"verdict": {"kind": kind, "matched": None, "error": code, "window": "private-title"}},
    })
    ActionEventLog(tmp_path).wrap("window_activate", lambda: result)()
    record = _records(tmp_path)[0]
    assert record.get("verification_error") == code
    assert record.get("verification_kind") == kind
    assert record.get("action_status") == "VERIFICATION_FAILED"
    assert "private" not in json.dumps(record)


@pytest.mark.parametrize("stage", ["post_wait", "after_capture", "diff"])
def test_verification_exception_stage_is_retained_without_exception_details(tmp_path, stage):
    result = ToolResultEnvelope(tool="click", status="error", error="verification_failed", text="private", data={
        "status": "VERIFICATION_FAILED",
        "evidence": {"verification_stage": stage, "error": "private exception detail"},
    })
    ActionEventLog(tmp_path).wrap("click", lambda: result)()
    record = _records(tmp_path)[0]
    assert record.get("verification_stage") == stage
    assert "private" not in json.dumps(record)


def test_malformed_semantic_values_cannot_drop_the_outer_audit_event(tmp_path):
    result = ToolResultEnvelope(tool="stop_all_input", status="ok", error="private error", text="private", data={
        "status": ["private-status"], "reason": {"private": "value"},
        "action_receipt": {"status": {"private": "status"}, "delivery": {"stage": ["private-stage"]}},
        "cleanup": {"status": ["private-status"], "remaining_count": True, "error_count": -1},
        "evidence": {"delivery_attempted": "private-bool", "delivery_completed": 1, "verdict": {"matched": "private-bool"}},
    })
    logger = ActionEventLog(tmp_path)
    assert logger.wrap("stop_all_input", lambda: result)() is result
    assert logger.public_status()["code"] == "ACTION_LOG_READY"
    record = _records(tmp_path)[0]
    assert record["status"] == "ok"
    assert record.get("error_code") == "unclassified_error"
    assert not ({"operation_status", "action_status", "delivery_stage", "cleanup_status", "cleanup_remaining_count", "cleanup_error_count", "delivery_attempted", "delivery_completed", "verification_matched"} & record.keys())
    assert "private" not in json.dumps(record)


def test_pyautogui_return_without_native_receipt_does_not_claim_input_acceptance(tmp_path):
    class PyAutoGuiModule:
        def write(self, text):
            return None

    backend = PyAutoGuiInputBackend(module_loader=lambda _: PyAutoGuiModule())
    registry = HeldInputRegistry()
    guard = SimpleNamespace(check_active=lambda **_: ({}, {"prevented": False}))
    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)),
        resolver=None,
        target_guard=guard,
        registry=registry,
        verify_fn=lambda *_: {"matched": True},
    )
    context = ToolContext(backends={
        "input": backend, "input_registry": registry,
        "target_guard": guard, "action_engine": engine,
    })
    result = input_tools.type_text(context, "ab", verify=False, post_settle_ms=0)
    ActionEventLog(tmp_path).record("type_text", result.status, 1, result=result)

    # The real handler synthesizes these accounting counts after write() returns
    # None. Neither the adapter nor the engine supplies native acceptance proof.
    assert result.data["action_receipt"]["delivery"] == {"requested": 4, "inserted": 4, "stage": "unicode"}
    record = _records(tmp_path)[0]
    assert record["delivery_requested"] == record["delivery_inserted"] == 4
    assert record["delivery_attempted"] is True
    assert record["delivery_completed"] is True
    assert "input_accepted" not in record


@pytest.mark.parametrize("delivery, expected", [
    ({"requested": 2, "inserted": 0, "stage": "key"}, (2, 0)),
    ({"requested": 2, "inserted": 1, "stage": "key"}, (2, 1)),
    ({"requested": 0, "inserted": 0, "stage": "key"}, (0, 0)),
    ({"requested": 1, "inserted": True, "stage": "key"}, None),
    ({"requested": 1, "inserted": 2, "stage": "key"}, None),
    ({"requested": 10**100, "inserted": 1, "stage": "key"}, None),
    ({}, None),
])
def test_delivery_accounting_requires_bounded_counts_without_acceptance_claim(tmp_path, delivery, expected):
    result = ToolResultEnvelope(tool="hotkey", status="error", text="private", data={
        "action_receipt": {"status": "INPUT_PARTIAL", "delivery": delivery},
        "evidence": {"input_accepted": True, "delivery_completed": True},
    })
    ActionEventLog(tmp_path).wrap("hotkey", lambda: result)()
    record = _records(tmp_path)[0]
    assert record.get("action_status") == "INPUT_PARTIAL"
    assert "input_accepted" not in record
    if expected is None:
        assert "delivery_requested" not in record
        assert "delivery_inserted" not in record
    else:
        assert (record["delivery_requested"], record["delivery_inserted"]) == expected


def test_managed_audit_exports_drop_untrusted_fields_and_keep_legacy_time_unknown(tmp_path):
    path = tmp_path / "winact-mcp.jsonl"
    legacy = {"tool": "click", "status": "ok", "action_id": "a" * 32, "elapsed_ms": 1,
              "delivery_requested": 2, "delivery_inserted": 2}
    path.write_text(json.dumps({
        **legacy, "page": "private-page", "path": "/private/path",
        "operation_status": "private-status", "error_code": "private-error",
        "timestamp_utc": "private-time", "input_accepted": True,
        "target_mismatch_reasons": ["expected_window_not_found", "private-title"],
    }) + "\nprivate malformed log line\n" + json.dumps({**legacy, "tool": "private_identifier"}) + "\n")
    context = ToolContext(backends={"event_log": ActionEventLog(tmp_path)}, config={"diagnostics_output_dir": str(tmp_path)})

    tail = diagnostics.diagnostics_log_tail(context)
    assert tail.data["parse_errors"] == 1
    assert tail.data["records"] == [{**legacy, "target_mismatch_reasons": ["expected_window_not_found"]}]
    html = diagnostics.diagnostics_export_html(context, "a" * 32)
    # Public paths redact the Windows user profile, including the temp root.
    assert "private" not in (tmp_path / Path(html.data["path"]).name).read_text(encoding="utf-8")
    bundle = diagnostics.diagnostics_bundle(context)
    with zipfile.ZipFile(tmp_path / Path(bundle.data["path"]).name) as archive:
        exported = json.loads(archive.read("records.json"))
    assert exported == tail.data["records"]
    assert "timestamp_utc" not in exported[0]
    assert "input_accepted" not in exported[0]


def test_rotation_projects_new_semantic_fields_and_never_invents_legacy_time(tmp_path):
    path = tmp_path / "winact-mcp.jsonl"
    legacy = {"tool": "control_lease_release", "status": "ok", "action_id": "a" * 32, "elapsed_ms": 1}
    path.write_text(json.dumps({**legacy, "operation_status": "not_released", "reason_code": "cleanup_incomplete",
                                "cleanup_status": "incomplete", "text": "private-text",
                                "input_accepted": True, "delivery_requested": 2, "delivery_inserted": 2}) + "\n")
    logger = ActionEventLog(tmp_path, max_bytes=512)
    backup_path = tmp_path / "winact-mcp.jsonl.1"
    for _ in range(10):
        logger.record("click", "ok", 1)
        if backup_path.exists():
            break
    records = _records(tmp_path)
    assert backup_path.exists()
    backup = [json.loads(line) for line in backup_path.read_text().splitlines()]
    old = next(record for record in records + backup if record["action_id"] == "a" * 32)
    assert old.get("operation_status") == "not_released"
    assert old.get("reason_code") == "cleanup_incomplete"
    assert "timestamp_utc" not in old
    assert "input_accepted" not in old
    assert (old["delivery_requested"], old["delivery_inserted"]) == (2, 2)
    assert "private" not in json.dumps(records + backup)
