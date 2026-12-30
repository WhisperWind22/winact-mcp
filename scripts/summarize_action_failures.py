#!/usr/bin/env python3
"""Group WinAct action-log failures without printing raw records or input paths."""
from __future__ import annotations

import argparse
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
import json
from pathlib import Path
from typing import Any

from winact_mcp.core.safe_input import SafeInputError, read_relative_file
from winact_mcp.diagnostics.events import (
    LOG_NAME, MAX_LOG_BYTES, event_delivery_state, event_failure_code, is_product_version, project_action_event,
)


@dataclass
class Counts:
    count: int = 0
    first_utc: str | None = None
    last_utc: str | None = None
    delivery: Counter[str] = field(default_factory=Counter)
    recovery: Counter[str] = field(default_factory=Counter)

    def add(self, record: dict[str, Any], timestamp: str | None) -> None:
        self.count += 1
        if timestamp is not None:
            self.first_utc = min(self.first_utc or timestamp, timestamp)
            self.last_utc = max(self.last_utc or timestamp, timestamp)
        self.delivery[event_delivery_state(record) or "missing"] += 1
        self.recovery[record.get("recovery_state") or "missing"] += 1

    def payload(self) -> dict[str, Any]:
        return {
            "count": self.count, "first_utc": self.first_utc, "last_utc": self.last_utc,
            "partial_delivery": self.delivery["partial"],
            "delivery_counts": dict(self.delivery), "recovery_counts": dict(self.recovery),
        }


def _utc(value: str) -> str:
    try:
        timestamp = datetime.fromisoformat(value)
        if timestamp.tzinfo is None:
            raise ValueError
        # Keep filter precision; writer timestamps are fixed to milliseconds.
        return timestamp.astimezone(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")
    except (ValueError, OverflowError) as exc:
        raise argparse.ArgumentTypeError("expected an ISO-8601 timestamp with timezone") from exc


def _read_log(directory: Path, name: str) -> tuple[str, bytes]:
    try:
        return "read", read_relative_file(directory, name, max_bytes=MAX_LOG_BYTES).data
    except SafeInputError as exc:
        return ("missing" if exc.reason == "input_not_found" else "unreadable"), b""


def _project_log(raw: bytes) -> list[dict[str, Any] | None]:
    result = []
    for line in raw.splitlines():
        try:
            record = project_action_event(json.loads(line))
        except (ValueError, UnicodeError, RecursionError):
            record = None
        result.append(record)
    return result


def _snapshot(directory: Path) -> tuple[str, dict[str, str], list[dict[str, Any] | None]]:
    backup_name = LOG_NAME + ".1"
    for _ in range(2):
        before = _read_log(directory, backup_name)
        current_status, current = _read_log(directory, LOG_NAME)
        backup_status, backup = after = _read_log(directory, backup_name)
        if before != after or (current and current == backup):
            continue
        current_records = _project_log(current)
        backup_records = _project_log(backup)
        if current_records and backup_records:
            current_ids = {record["action_id"] for record in current_records if record is not None}
            backup_ids = {record["action_id"] for record in backup_records if record is not None}
            # Rotation publishes the projected old current as backup *before*
            # replacing current. Check IDs, not bytes: projection may strip old fields.
            if current_ids and current_ids <= backup_ids:
                continue
        state = "consistent" if current_status == "read" and backup_status != "unreadable" else "incomplete"
        return state, {LOG_NAME: current_status, backup_name: backup_status}, current_records + backup_records
    # Both attempts raced a rotation. A single handle-anchored current file is
    # still useful, but must not be reported as a successful two-file snapshot.
    current_status, current = _read_log(directory, LOG_NAME)
    return "incomplete", {LOG_NAME: current_status, backup_name: "unstable"}, _project_log(current)


_VERSION_ERROR = "expected a numeric WinAct product version (for example 0.1.1)"


def _version(value: str) -> str:
    if not is_product_version(value):
        raise argparse.ArgumentTypeError(_VERSION_ERROR)
    return value


def summarize(directory: Path, *, since: str | None = None, until: str | None = None,
              version: str | None = None, build: str | None = None) -> dict[str, Any]:
    if version is not None and not is_product_version(version):
        raise ValueError(_VERSION_ERROR)
    snapshot, sources, records = _snapshot(directory)
    groups: dict[tuple[str, str, str, str], tuple[Counts, dict[tuple[str, str], Counts]]] = {}
    settled: dict[tuple[str, str, str], Counts] = {}
    gaps: Counter[str] = Counter(dict.fromkeys((
        "invalid_lines", "duplicate_ids", "non_failures", "outside_filters", "unknown_for_filters",
        "missing_timestamp", "missing_version", "missing_build", "missing_stage", "missing_reason",
        "missing_delivery", "missing_recovery",
    ), 0))
    seen: set[str] = set()
    for record in records:
        if record is None:
            gaps["invalid_lines"] += 1
            continue
        action_id = record["action_id"]
        if action_id in seen:
            gaps["duplicate_ids"] += 1
            continue
        seen.add(action_id)
        code = event_failure_code(record)
        if code is None and not (record["tool"] in ("cursor_state", "move_verified")
                                 and record.get("visual_settled") is True
                                 and record.get("visual_settle_reads", 0) > 0):
            gaps["non_failures"] += 1
            continue
        timestamp = record.get("timestamp_utc")
        recorded_version = record.get("version")
        recorded_build = record.get("build_source_sha256")
        stage = (record.get("transfer_stage") or record.get("evidence_stage") or record.get("target_stage")
                 or record.get("verification_stage") or record.get("action_stage") or record.get("delivery_stage"))
        reason = (record.get("placement_reason") or record.get("guard_reason") or record.get("reason_code")
                  or record.get("verification_error"))
        if reason is None:
            reason = "+".join(record.get("target_mismatch_reasons", ())) or None
        if code is not None:
            for key, value in (
                ("timestamp", timestamp), ("version", recorded_version), ("build", recorded_build),
                ("stage", stage), ("reason", reason), ("delivery", event_delivery_state(record)),
                ("recovery", record.get("recovery_state")),
            ):
                if value is None:
                    gaps[f"missing_{key}"] += 1
        if ((since or until) and timestamp is None or version and recorded_version is None
                or build and recorded_build is None):
            gaps["unknown_for_filters"] += 1
            continue
        # Event timestamps are already validated, UTC and sortable; pad to filter precision.
        exact_time = timestamp[:-1] + "000Z" if timestamp else ""
        if (since and exact_time < since or until and exact_time >= until
                or version and version != recorded_version or build and not (recorded_build or "").startswith(build)):
            gaps["outside_filters"] += 1
            continue
        identity = (recorded_version or "", recorded_build or "")
        if code is None:
            settle_key = (record["tool"], *identity)
            if settle_key not in settled:
                settled[settle_key] = Counts()
            settled[settle_key].add(record, timestamp)
            continue
        signature = (record["tool"], code, stage or "", reason or "")
        if signature not in groups:
            groups[signature] = Counts(), {}
        overall, versions = groups[signature]
        overall.add(record, timestamp)
        if identity not in versions:
            versions[identity] = Counts()
        versions[identity].add(record, timestamp)
    results = []
    for (tool, code, stage, reason), (overall, versions) in sorted(groups.items(), key=lambda row: (-row[1][0].count, row[0])):
        results.append({
            "tool": tool, "code": code, "stage": stage or None, "reason": reason or None,
            **overall.payload(),
            "versions": [{"version": version or None, "build_source_sha256": digest or None, **counts.payload()}
                         for (version, digest), counts in sorted(versions.items())],
        })
    return {
        "snapshot": snapshot,
        "sources": sources, "filters": {"since": since, "until": until, "version": version, "build": build},
        "coverage": dict(gaps), "failure_count": sum(row["count"] for row in results), "groups": results,
        "settled_successes": [
            {"tool": tool, "version": version or None, "build_source_sha256": digest or None,
             "count": counts.count, "first_utc": counts.first_utc, "last_utc": counts.last_utc}
            for (tool, version, digest), counts in sorted(settled.items())
        ],
    }


def _text(report: dict[str, Any]) -> str:
    rows = [f"{report['failure_count']} failure event(s) in {len(report['groups'])} group(s)",
            f"Snapshot: {report['snapshot']}",
            "Sources: " + ", ".join(f"{name}={status}" for name, status in report["sources"].items())]
    for group in report["groups"]:
        rows.append(f"{group['count']:>5}  {group['tool']}/{group['code']}  "
                    f"stage={group['stage'] or '?'} reason={group['reason'] or '?'} "
                    f"partial={group['partial_delivery']}  {group['first_utc'] or '?'} .. {group['last_utc'] or '?'}")
        for row in group["versions"]:
            delivery = ",".join(f"{state}:{count}" for state, count in sorted(row["delivery_counts"].items()))
            recovery = ",".join(f"{state}:{count}" for state, count in sorted(row["recovery_counts"].items()))
            rows.append(f"       {row['version'] or '?'} {row['build_source_sha256'] or '?'}: {row['count']}  "
                        f"delivery={delivery} recovery={recovery}")
    for row in report["settled_successes"]:
        rows.append(f"Settled {row['tool']}: {row['count']}  {row['version'] or '?'} {row['build_source_sha256'] or '?'}")
    rows.append("Coverage: " + ", ".join(f"{key}={count}" for key, count in report["coverage"].items()))
    return "\n".join(rows)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path, help="configured diagnostics directory or local snapshot")
    parser.add_argument("--since", type=_utc, help="inclusive ISO-8601 start with timezone")
    parser.add_argument("--until", type=_utc, help="exclusive ISO-8601 end with timezone")
    parser.add_argument("--version", type=_version, help="exact WinAct product version")
    parser.add_argument("--build", type=str.lower, help="build source SHA-256 or prefix (at least eight hex digits)")
    parser.add_argument("--json", action="store_true", help="emit indented JSON")
    args = parser.parse_args()
    if args.since and args.until and args.since >= args.until:
        parser.error("--since must precede --until")
    if args.build and (not 8 <= len(args.build) <= 64 or any(c not in "0123456789abcdef" for c in args.build)):
        parser.error("--build must be a hexadecimal SHA-256 or prefix (8–64 digits)")
    report = summarize(args.directory, since=args.since, until=args.until, version=args.version, build=args.build)
    print(json.dumps(report, indent=2, sort_keys=True) if args.json else _text(report))
    return 0 if report["snapshot"] == "consistent" else 1


if __name__ == "__main__":
    raise SystemExit(main())
