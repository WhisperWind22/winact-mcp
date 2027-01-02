"""Lease-scoped receipts, cancellation and live or archived scan results."""

from __future__ import annotations

from typing import Annotated, Literal, cast

from pydantic import Field, StrictBool, StrictInt

from winact_mcp.schemas import ImageToolResultEnvelope, ToolResultEnvelope
from winact_mcp.state.frames import FrameRefusal
from winact_mcp.state.scan_results import Scan
from winact_mcp.tools.checked_images import image_result
from winact_mcp.tools.checked_session import CheckedSession
from winact_mcp.policy import public_json, structured_result

HistoryId = Annotated[str, Field(description="Opaque operation ID; stored results are available without a control lease.")]
ExportScan = Annotated[StrictBool, Field(description="Return the approved archival results as one checksummed JSON export.")]


class OperationTools:
    def __init__(self, session: CheckedSession) -> None:
        self.session = session

    def _receipts(self, tool: str, token: str, frame_id: str | None = None, *,
                  include_steps: bool = False) -> ToolResultEnvelope:
        with self.session.lease.operation():
            try:
                self.session._authorize(tool, token)
            except FrameRefusal as exc:
                status: Literal["policy_denied", "error"] = "policy_denied" if str(exc) == "policy_denied" else "error"
                return ToolResultEnvelope(tool=tool, status=status, error=str(exc), text="{}")
            scan = self.session.scans.find(frame_id, token) if frame_id is not None else None
            if scan and scan.running:
                data = {**scan.progress(), "state": "sending"}
            elif frame_id is not None:
                data = self.session.history.lookup(token, frame_id, include_steps=include_steps)
            else:
                data = {"operations": self.session.history.recent(token)}
        return ToolResultEnvelope(tool=tool, status="ok", data=data, text=public_json(data))

    def operation_status(
        self, frame_id: str, control_lease_token: str,
        include_steps: Annotated[StrictBool, Field(description="Include sanitized sequence step delivery receipts.")] = False,
    ) -> ToolResultEnvelope:
        return self._receipts("operation_status", control_lease_token, frame_id, include_steps=include_steps)

    def operation_history(self, control_lease_token: str) -> ToolResultEnvelope:
        return self._receipts("operation_history", control_lease_token)

    def operation_cancel(self, frame_id: str, control_lease_token: str) -> ToolResultEnvelope:
        tool = "operation_cancel"
        with self.session.lease.operation():
            try:
                self.session._authorize(tool, control_lease_token)
                scan = self.session.scans.find(frame_id, control_lease_token)
                if not scan or not scan.running:
                    raise FrameRefusal("scan_not_running")
                scan.cancelled = True
                data = {**scan.progress(), "cancel_requested": True}
                return structured_result(tool, data)
            except FrameRefusal as exc:
                return ToolResultEnvelope(tool=tool, status="error", error=str(exc), text="{}")

    def operation_results(self, frame_id: str | None = None, control_lease_token: str | None = None,
                          offset: StrictInt = 0, ref: str | None = None, refs: list[str] | None = None,
                          operation_id: HistoryId | None = None,
                          export_json: ExportScan = False) -> ImageToolResultEnvelope:
        tool = "operation_results"
        if not self.session.context.check_policy(tool, {}):
            return image_result(tool, {}, error="policy_denied")
        if (frame_id is None) == (operation_id is None):
            return image_result(tool, {}, error="invalid_result_identifier")
        if export_json and operation_id is None:
            return image_result(tool, {}, error="invalid_result_identifier")
        if ref is not None or refs is not None:
            if export_json or offset or (ref is not None and refs is not None):
                return image_result(tool, {}, error="invalid_references")
            if refs is not None and (not 1 <= len(refs) <= 20 or len(set(refs)) != len(refs)):
                return image_result(tool, {}, error="invalid_references")
        elif export_json and offset:
            return image_result(tool, {}, error="invalid_references")
        key = frame_id if frame_id is not None else cast(str, operation_id)
        with self.session.lease.operation():
            try:
                scan = None
                if not export_json and control_lease_token is not None and self.session.lease.validate(
                    token=control_lease_token
                )["ok"]:
                    scan = self.session.scans.find(key, control_lease_token)
                if scan is None:
                    if operation_id is None:
                        self.session._authorize(tool, control_lease_token or "")
                        raise FrameRefusal("scan_not_available")
                    return self._archived_results(operation_id, offset, ref, refs, export_json)
                assert control_lease_token is not None
                return self._live_results(scan, control_lease_token, offset, ref, refs)
            except FrameRefusal as exc:
                return image_result(tool, {}, error=str(exc))

    def _live_results(self, scan: Scan, control_lease_token: str, offset: int,
                      ref: str | None, refs: list[str] | None) -> ImageToolResultEnvelope:
        tool = "operation_results"
        if refs is not None:
            if scan.tool == "hover_scan":
                self.session._authorize("screenshot", control_lease_token)
                if any(key not in scan.observations for key in refs):
                    raise FrameRefusal("unknown_reference")
                return image_result(tool, {"historical": False, "results": [scan.observations[key] for key in refs]})
            self.session._authorize("get_clipboard", control_lease_token)
            if any(key not in scan.texts for key in refs):
                raise FrameRefusal("unknown_reference")
            return image_result(tool, {"historical": False,
                                 "results": [{"text_ref": key, "text": scan.texts[key]} for key in refs]})
        if ref is not None:
            if ref in scan.images:
                self.session._authorize("screenshot", control_lease_token)
                return image_result(tool, {"image_ref": ref}, scan.images[ref])
            if ref in scan.texts:
                self.session._authorize("get_clipboard", control_lease_token)
                return image_result(tool, {"historical": False, "text_ref": ref, "text": scan.texts[ref]})
            if ref in scan.observations:
                self.session._authorize("screenshot", control_lease_token)
                return image_result(tool, {"historical": False, **scan.observations[ref]})
            raise FrameRefusal("unknown_reference")
        if not 0 <= offset <= len(scan.rows):
            raise FrameRefusal("invalid_offset")
        if scan.tool in {"inspect_item", "inspect_many"}:
            self.session._authorize("get_clipboard", control_lease_token)
        else:
            self.session._authorize("screenshot", control_lease_token)
        if scan.details is not None and scan.tool == "inspect_item":
            return image_result(tool, {**scan.details, "historical": False})
        end = min(len(scan.rows), offset + 5)
        details = scan.details or {**scan.progress(), **scan.series()}
        return image_result(tool, {**details, "running": scan.running, "historical": False,
                            "results": scan.rows[offset:end],
                            "next_offset": end if end < len(scan.rows) else None})

    def _archived_results(self, operation_id: str, offset: int, ref: str | None,
                          refs: list[str] | None, export_json: bool) -> ImageToolResultEnvelope:
        from hashlib import sha256
        import json

        def allowed(source: str) -> bool:
            primitive = "screenshot" if source == "hover_scan" else "get_clipboard"
            return self.session.context.check_policy(source, {}) and self.session.context.check_policy(primitive, {})

        data = self.session.archive.get(operation_id, allowed)
        results = data["results"]
        if export_json:
            exported = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
            return image_result("operation_results", {"operation_id": operation_id, "historical": True, "fresh": False,
                                                "json": exported,
                                                "export_sha256": sha256(exported.encode()).hexdigest()})
        if ref is not None or refs is not None:
            selected = [ref] if refs is None else refs
            by_ref = {row["ref"]: row for row in results}
            if any(key not in by_ref for key in selected):
                raise FrameRefusal("unknown_reference")
            data["results"] = [by_ref[key] for key in selected]
        else:
            if not 0 <= offset <= len(results):
                raise FrameRefusal("invalid_offset")
            data["results"] = results[offset:offset+5]
            data["next_offset"] = offset + 5 if offset + 5 < len(results) else None
        return image_result("operation_results", data)
