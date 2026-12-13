from __future__ import annotations

import json
from unittest.mock import Mock

import pytest
from mcp.types import CallToolResult, ImageContent

from winact_mcp.schemas import BinaryPayload, BinaryToolResultEnvelope, ToolResultEnvelope
from winact_mcp.tools.automation import batch
from winact_mcp.tools.context import ToolContext


def _ok(**data):
    return ToolResultEnvelope(tool="child", status="ok", text="ok", data=data)


@pytest.mark.parametrize("compact", [False, True])
def test_successful_mcp_image_preserves_status_without_copying_content(compact):
    screenshot = CallToolResult(
        content=[ImageContent(type="image", data="private-image-sentinel", mimeType="image/png")],
        structuredContent={"status": "ok", "tool": "screenshot", "data": {"width": 3, "height": 2}},
    )
    result = batch(ToolContext(backends={"tool_handlers": {"screenshot": lambda: screenshot}}),
                   [{"tool": "screenshot"}], compact=compact)
    assert result.data["aggregate_status"] == "ok"
    assert result.data["child_receipts"][0]["status"] == "ok"
    assert result.data["steps"][0]["data"]["width"] == 3
    assert "private-image-sentinel" not in result.model_dump_json()


@pytest.mark.parametrize("compact", [False, True])
def test_binary_bodies_are_removed_before_aggregation(compact):
    child = BinaryToolResultEnvelope(
        tool="get_file", status="ok", text="private-file-sentinel",
        data={"data_base64": "private-file-sentinel", "zip_base64": "private-file-sentinel", "bytes": 21},
        payload=BinaryPayload(media_type="application/octet-stream", encoding="base64", data="private-file-sentinel", bytes=21),
    )
    result = batch(ToolContext(backends={"tool_handlers": {"get_file": lambda: child}}),
                   [{"tool": "get_file"}], compact=compact)
    assert result.data["aggregate_status"] == "ok"
    assert result.data["steps"][0]["data"]["bytes"] == 21
    assert "private-file-sentinel" not in result.model_dump_json()


@pytest.mark.parametrize("compact", [False, True])
def test_extension_process_output_and_task_are_not_batch_metadata(compact):
    child = _ok(stdout="private-stream-sentinel", stderr="private-stream-sentinel", task="private-task-sentinel", returncode=0)
    result = batch(ToolContext(backends={"tool_handlers": {"ufo_run": lambda: child}}),
                   [{"tool": "ufo_run"}], compact=compact)
    assert result.data["aggregate_status"] == "ok"
    assert result.data["steps"][0]["data"]["returncode"] == 0
    assert "private-stream-sentinel" not in result.model_dump_json()
    assert "private-task-sentinel" not in result.model_dump_json()


@pytest.mark.parametrize("tool,operation_status", [("control_lease_acquire", "busy"), ("control_lease_release", "not_released")])
@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("stop_on_error", [False, True])
def test_failed_lease_operations_are_mandatory_stops(tool, operation_status, compact, stop_on_error):
    later = Mock(return_value=_ok())
    context = ToolContext(backends={"tool_handlers": {tool: lambda: _ok(status=operation_status), "later": later}})
    result = batch(context, [{"tool": tool}, {"tool": "later"}], compact=compact, stop_on_error=stop_on_error)
    assert result.data["count"] == 1
    assert result.data["aggregate_status"] == "error"
    later.assert_not_called()


@pytest.mark.parametrize("compact", [False, True])
def test_native_action_security_status_is_used_before_projection(compact):
    child = ToolResultEnvelope(tool="window_close", status="unavailable", text="refused",
                               error="action_delivery_failed", data={"status": "error", "action_status": "SECURE_DESKTOP_UNAVAILABLE"})
    later = Mock(return_value=_ok())
    context = ToolContext(backends={"tool_handlers": {"window_close": lambda: child, "later": later}})
    result = batch(context, [{"tool": "window_close"}, {"tool": "later"}], compact=compact, stop_on_error=False)
    assert result.data["count"] == 1
    later.assert_not_called()


@pytest.mark.parametrize("malformed", [
    {"tool": "sleep", "args": {"seconds": "not-a-number"}},
    {"tool": "done", "args": 1},
    {"tool": "done", "repeat": "not-a-number"},
])
def test_malformed_later_step_preserves_receipt_for_completed_action(malformed):
    called = []
    def done():
        called.append(True)
        return _ok()
    context = ToolContext(backends={"tool_handlers": {"done": done}})
    result = batch(context, [{"tool": "done"}, malformed])
    assert called == [True]
    assert result.data["count"] == 2
    assert result.data["child_receipts"][0]["status"] == "ok"
    assert result.data["child_receipts"][1]["status"] == "error"


def test_expansion_limit_applies_to_malformed_entries_too():
    result = batch(ToolContext(backends={"tool_handlers": {"done": lambda: _ok()}}),
                   [{"tool": "done", "repeat": 250}, None, None], stop_on_error=False)
    assert result.data["expanded_count"] == 250
    assert result.data["count"] == 250
    assert result.data["truncated"] is True


def test_standalone_injected_handlers_keep_sleep_compatibility():
    result = batch(ToolContext(backends={"tool_handlers": {"done": lambda: _ok()}}),
                   [{"tool": "done"}, {"tool": "sleep", "args": {"seconds": 0}}])
    assert result.data["aggregate_status"] == "ok"
    assert result.data["count"] == 2


def test_large_recursive_metadata_is_bounded_without_losing_receipts():
    data = {f"entry_{i}": "m" * 100_000 for i in range(80)}
    data["cycle"] = data
    child = _ok()
    child.data = data
    result = batch(ToolContext(backends={"tool_handlers": {"done": lambda: child}}),
                   [{"tool": "done", "repeat": 250}], stop_on_error=False)
    assert result.data["count"] == 250
    assert result.data["aggregate_status"] == "ok"
    assert result.data["metadata_truncated"] is True
    assert len(json.dumps(result.data).encode()) < 512 * 1024
