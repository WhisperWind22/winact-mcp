"""Shared state for checked tools registered together."""

from __future__ import annotations

from winact_mcp.core import input_service as inputs
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.region_capture import RegionComparisons
from winact_mcp.state.frames import FrameRefusal, FrameStore
from winact_mcp.state.operation_history import OperationHistory
from winact_mcp.state.scan_archive import ScanArchive
from winact_mcp.state.scan_results import ScanResults
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.observe import _capture_frame


class CheckedSession:
    def __init__(self, context: ToolContext) -> None:
        self.context = context
        self.lease = inputs.lease(context)
        self.frames = FrameStore(self.lease)
        if "_region_comparisons" not in context.backends:
            context.backends["_region_comparisons"] = RegionComparisons()
        self.region_comparisons: RegionComparisons = context.backends["_region_comparisons"]
        self.history = OperationHistory()
        self.scans = ScanResults(self.lease)
        self.archive = ScanArchive(context.config)
        self.target = FrameTarget(context.backends, lambda region: _capture_frame(context, region=region.as_monitor()))

    def _authorize(self, tool: str, token: str) -> None:
        if not self.context.check_policy(tool, {}):
            raise FrameRefusal("policy_denied")
        if not token.isascii() or not self.lease.validate(token=token)["ok"]:
            raise FrameRefusal("control_lease_required")
