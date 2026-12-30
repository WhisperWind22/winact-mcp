from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest
import summarize_action_failures as summary
from summarize_action_failures import summarize
from winact_mcp.diagnostics.events import LOG_NAME, MAX_LOG_BYTES, ActionEventLog

_SCRIPT = Path(__file__).parents[2] / "scripts" / "summarize_action_failures.py"


def _event_line(index, **values):
    return json.dumps({
        "action_id": f"{index:032x}", "elapsed_ms": 1, "tool": "click",
        "status": "error", "error_code": "guard_changed", **values,
    }) + "\n"


def test_cli_groups_rotated_failures_and_keeps_missing_evidence_explicit(tmp_path):
    prior = "a" * 64
    new = "b" * 64

    def event(index, time, version, build, **values):
        return json.dumps({
            "tool": "move_verified", "status": "error", "error_code": "guard_changed",
            "transfer_stage": "held_motion", "guard_reason": "equipment_rim",
            "timestamp_utc": time, "version": version, "build_source_sha256": build,
            "action_id": f"{index:032x}", "elapsed_ms": 2,
            "continuation_id": "private-token", "text": "private-payload", **values,
        })

    first = "2026-12-22T04:00:00.000Z"
    boundary = "2026-12-22T05:00:00.000Z"
    last = "2026-12-22T06:00:00.000Z"
    duplicate = event(2, boundary, "0.1.1", prior, delivery_requested=4, delivery_inserted=2)
    (tmp_path / (LOG_NAME + ".1")).write_text("\n".join([
        event(1, first, "0.1.1", prior, input_sent=False), duplicate,
        event(4, None, None, None), "malformed private-content",
    ]) + "\n")
    (tmp_path / LOG_NAME).write_text("\n".join([
        duplicate, event(3, last, "0.1.1", new, visual_settle_reads=4),
        event(5, last, "0.1.1", new, status="ok", error_code=None, visual_settled=True, visual_settle_reads=1),
        event(6, last, "0.1.1", new, status="ok", error_code=None),
        event(7, last, "0.1.1", new, guard_reason="control_changed"),
    ]) + "\n")
    all_rows = summarize(tmp_path)
    assert all_rows["failure_count"] == 5
    dominant, other = all_rows["groups"]
    assert (dominant["count"], dominant["first_utc"], dominant["last_utc"], dominant["partial_delivery"]) == (4, first, last, 1)
    assert dominant["delivery_counts"] == {"partial": 1, "not_sent": 1, "missing": 2}
    assert [(row["build_source_sha256"], row["count"]) for row in dominant["versions"]] == [(None, 1), (prior, 2), (new, 1)]
    assert other["reason"] == "control_changed"
    assert all_rows["settled_successes"][0]["count"] == 1
    assert all_rows["coverage"]["duplicate_ids"] == all_rows["coverage"]["invalid_lines"] == 1
    assert all_rows["coverage"]["missing_timestamp"] == all_rows["coverage"]["missing_build"] == 1
    assert all_rows["coverage"]["non_failures"] == 1
    assert "private" not in json.dumps(all_rows)

    filtered = subprocess.run([
        sys.executable, str(_SCRIPT), "--directory", str(tmp_path), "--since", "2026-12-22T06:00:00+01:00",
        "--until", last, "--build", prior[:8].upper(), "--version", "0.1.1", "--json",
    ], check=True, capture_output=True, text=True)
    rows = json.loads(filtered.stdout)
    assert rows["failure_count"] == rows["groups"][0]["partial_delivery"] == 1
    assert rows["groups"][0]["first_utc"] == boundary
    assert rows["coverage"]["unknown_for_filters"] == 1
    assert rows["coverage"]["outside_filters"] == 4
    assert rows["settled_successes"] == []
    assert str(tmp_path) not in filtered.stdout


def test_equipment_placement_reasons_survive_journal_and_grouping(tmp_path):
    from winact_mcp.schemas import ToolResultEnvelope

    log = ActionEventLog(tmp_path)
    reasons = ("art_unverified", "art_outside_destination", "destination_background_changed",
               "placement_tint_rejected", "private-item-title")
    for reason in reasons:
        data = {
            "transfer_stage": "destination_preflight",
            "placement_input_sent": False,
            "input_sent": True,
            "last_confirmed_step": "picked",
            "placement_reason": reason,
            "motion_check": {"region": "private-image", "offsets": [42, 42]},
        }
        result = ToolResultEnvelope(tool="move_verified", status="error", text="private-clipboard",
                                    error="equipment_placement_unverified", data=data)
        log.wrap("move_verified", lambda: result)()
    report = summarize(tmp_path)
    assert report["failure_count"] == 5
    assert {row["reason"] for row in report["groups"]} == {*reasons[:-1], None}
    assert {row["stage"] for row in report["groups"]} == {"destination_preflight"}
    records = [json.loads(line) for line in (tmp_path / LOG_NAME).read_text().splitlines()]
    assert all(row["input_sent"] is True and row["placement_input_sent"] is False for row in records)
    assert "private" not in json.dumps(records) and "private" not in json.dumps(report)


def test_summary_exposes_missing_or_unsafe_sources_without_filling_gaps(tmp_path):
    path = tmp_path / LOG_NAME
    backup_name = LOG_NAME + ".1"
    assert summarize(tmp_path)["sources"] == {LOG_NAME: "missing", backup_name: "missing"}
    outside = tmp_path / "private.jsonl"
    outside.write_text("private-data")
    path.symlink_to(outside)
    (tmp_path / backup_name).write_bytes(b"x" * (MAX_LOG_BYTES + 1))
    report = summarize(tmp_path)
    assert report["sources"] == {LOG_NAME: "unreadable", backup_name: "unreadable"}
    assert report["groups"] == []
    assert "private" not in json.dumps(report)


def test_summary_does_not_echo_an_imported_identifier_or_invalid_version(tmp_path):
    private = "private_identifier"
    (tmp_path / LOG_NAME).write_text(_event_line(1, tool=private) + _event_line(2, version=private))
    report = summarize(tmp_path)
    assert report["coverage"]["invalid_lines"] == 1
    assert report["groups"][0]["versions"][0]["version"] is None
    assert private not in json.dumps(report)
    with pytest.raises(ValueError, match="numeric WinAct product version"):
        summarize(tmp_path, version=private)
    cli = subprocess.run([
        sys.executable, str(_SCRIPT), "--directory", str(tmp_path), "--version", private, "--json",
    ], capture_output=True, text=True)
    assert cli.returncode == 2
    assert "numeric WinAct product version" in cli.stderr
    assert private not in cli.stderr + cli.stdout


def test_legacy_ok_reports_unknown_cursor_and_inventory_reconciliation(tmp_path):
    (tmp_path / LOG_NAME).write_text(
        _event_line(1, tool="cursor_state", status="ok", error_code=None, cursor_state="unknown", input_sent=False)
        + _event_line(2, tool="inventory_diff", status="ok", error_code=None, task_result="unknown", input_sent=False)
        + _event_line(3, tool="move_verified", status="ok", error_code=None, cursor_state="unknown", input_sent=False,
                      preflight_verified=True)
    )
    report = summarize(tmp_path)
    assert [(row["tool"], row["code"], row["delivery_counts"]) for row in report["groups"]] == [
        ("cursor_state", "cursor_unverified", {"not_sent": 1}),
        ("inventory_diff", "verification_inconclusive", {"not_sent": 1}),
    ]
    assert report["coverage"]["non_failures"] == 1


def test_summary_retries_if_writer_rotates_between_reads(tmp_path, monkeypatch):
    (tmp_path / LOG_NAME).write_text(_event_line(1) + _event_line(2))
    (tmp_path / (LOG_NAME + ".1")).write_text(_event_line(3, error_code="stale_frame"))
    logger = ActionEventLog(tmp_path, max_bytes=400)
    read = summary.read_relative_file
    rotated = False

    def read_during_rotation(directory, name, *, max_bytes):
        nonlocal rotated
        result = read(directory, name, max_bytes=max_bytes)
        if name == LOG_NAME and not rotated:
            rotated = True
            logger.wrap("cursor_state", lambda: {
                "status": "error", "error": "gem_motion_second_pose_changed",
            })()
        return result

    monkeypatch.setattr(summary, "read_relative_file", read_during_rotation)
    report = summarize(tmp_path)
    assert rotated
    assert report["snapshot"] == "consistent"
    assert [(row["code"], row["count"]) for row in report["groups"]] == [
        ("guard_changed", 2), ("gem_motion_second_pose_changed", 1),
    ]
    assert report["coverage"]["duplicate_ids"] == 0


def test_summary_marks_mid_rotation_incomplete_even_when_snapshot_bytes_differ(tmp_path):
    # Backup committed and sanitized; current is not committed yet.
    (tmp_path / LOG_NAME).write_text(_event_line(1, text="private_payload"))
    (tmp_path / (LOG_NAME + ".1")).write_text(_event_line(1))
    cli = subprocess.run([
        sys.executable, str(_SCRIPT), "--directory", str(tmp_path), "--json",
    ], capture_output=True, text=True)
    assert cli.returncode == 1
    assert "private_payload" not in cli.stdout
    report = json.loads(cli.stdout)
    assert report["snapshot"] == "incomplete"
    assert report["sources"] == {LOG_NAME: "read", LOG_NAME + ".1": "unstable"}
    assert report["failure_count"] == 1
