from __future__ import annotations

import asyncio
import inspect
import json

import pytest

from winact_mcp.runtime import RuntimeConfig, build_tool_context
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import create_app
from winact_mcp.tools import diagnostics


def test_registered_runtime_action_is_readable_through_diagnostics_tail(tmp_path):
    context = build_tool_context(RuntimeConfig(platform_name="Linux", diagnostics_dir=str(tmp_path)))
    assert context.backends.get("event_log") is not None
    app = create_app(context=context)
    asyncio.run(app.call_tool("click", {"x": 1, "y": 2}))

    tail = diagnostics.diagnostics_log_tail(context, tool="click")

    assert tail.data["count"] == 1
    record = tail.data["records"][0]
    assert record["tool"] == "click"
    assert record["status"] != "ok"
    assert record["error_code"]
    assert record["version"]
    assert record["timestamp_utc"].endswith("Z")
    assert record["elapsed_ms"] >= 0
    assert len(record["action_id"]) == 32
    assert diagnostics.diagnostics_log_status(context).data["writer"]["code"] == "ACTION_LOG_READY"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_action_wrapper_preserves_schema_and_excludes_arguments_and_result(tmp_path, asynchronous):
    from winact_mcp.diagnostics.events import ActionEventLog
    from winact_mcp.tools.context import ToolContext

    def sync_handler(private_text: str) -> ToolResultEnvelope:
        return ToolResultEnvelope(status="error", tool="server_info", error="operation_unavailable",
                                  text=private_text, data={"token": private_text})

    async def async_handler(private_text: str) -> ToolResultEnvelope:
        return sync_handler(private_text)

    original = async_handler if asynchronous else sync_handler
    unwrapped = create_app(handlers={"server_info": original})
    baseline_schema = asyncio.run(unwrapped.list_tools())[0]
    logger = ActionEventLog(tmp_path)
    context = ToolContext(backends={"event_log": logger}, config={"diagnostics_dir": str(tmp_path)})
    app = create_app(context=context, handlers={"server_info": original})
    secret = "private-token /private/host/path"  # pragma: allowlist secret -- Synthetic logging redaction sentinel.

    asyncio.run(app.call_tool("server_info", {"private_text": secret}))
    registered = asyncio.run(app.list_tools())[0]
    assert registered.inputSchema["properties"]["private_text"]["type"] == "string"
    assert registered.inputSchema["required"] == ["private_text"]
    assert registered.inputSchema == baseline_schema.inputSchema
    assert registered.outputSchema == baseline_schema.outputSchema
    assert inspect.signature(logger.wrap("server_info", original)) == inspect.signature(original, eval_str=True)
    raw = (tmp_path / "winact-mcp.jsonl").read_text()
    assert "private-token" not in raw
    assert "/private/host/path" not in raw
    assert "private_text" not in raw
    assert json.loads(raw)["error_code"] == "operation_unavailable"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_verified_success_does_not_create_or_touch_the_failure_log(tmp_path, asynchronous):
    from winact_mcp.diagnostics.events import ActionEventLog, LOG_NAME

    result = ToolResultEnvelope(tool="act_checked", status="ok", text="",
                                data={"input_sent": True, "effect_verified": True})

    async def async_handler():
        return result

    log = ActionEventLog(tmp_path)
    handler = log.wrap("act_checked", async_handler if asynchronous else lambda: result)
    assert (asyncio.run(handler()) if asynchronous else handler()) is result
    assert not (tmp_path / LOG_NAME).exists()
    assert log.public_status()["code"] == "ACTION_LOG_NOT_CHECKED"


def test_failed_action_keeps_original_result_if_journal_is_unavailable(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog

    log = ActionEventLog(tmp_path / "missing")
    result = ToolResultEnvelope(tool="cursor_state", status="error", error="gem_motion_second_pose_changed", text="")
    assert log.wrap("cursor_state", lambda: result)() is result
    assert log.public_status()["code"] == "ACTION_LOG_UNAVAILABLE"


def test_handler_exception_produces_stable_error_record_without_exception_text(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog
    from winact_mcp.tools.context import ToolContext

    def handler() -> ToolResultEnvelope:
        raise RuntimeError("private-token /private/host/path")

    logger = ActionEventLog(tmp_path)
    app = create_app(context=ToolContext(backends={"event_log": logger}), handlers={"server_info": handler})
    with pytest.raises(Exception):
        asyncio.run(app.call_tool("server_info", {}))
    raw = (tmp_path / "winact-mcp.jsonl").read_text()
    assert "private-token" not in raw
    assert "/private/host/path" not in raw
    assert json.loads(raw)["error_code"] == "handler_exception"


def test_unconfigured_logger_does_not_write_to_working_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    context = build_tool_context(RuntimeConfig(platform_name="Linux"))
    app = create_app(context=context)
    asyncio.run(app.call_tool("server_info", {}))
    assert list(tmp_path.iterdir()) == []
    assert context.backends["event_log"].public_status()["code"] == "ACTION_LOG_DISABLED"


def test_missing_log_directory_is_unavailable_without_creation(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog

    root = tmp_path / "missing"
    logger = ActionEventLog(root)
    logger.record("click", "ok", 1)
    assert not root.exists()
    assert logger.public_status()["code"] == "ACTION_LOG_UNAVAILABLE"


def test_log_symlink_cannot_change_outside_sentinel(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog

    root = tmp_path / "logs"
    root.mkdir()
    sentinel = tmp_path / "outside.txt"
    sentinel.write_bytes(b"must stay")
    (root / "winact-mcp.jsonl").symlink_to(sentinel)
    logger = ActionEventLog(root)
    logger.record("click", "ok", 1)
    assert sentinel.read_bytes() == b"must stay"
    assert logger.public_status()["code"] == "ACTION_LOG_UNAVAILABLE"


def test_action_log_rotates_to_one_bounded_backup(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog

    logger = ActionEventLog(tmp_path, max_bytes=512)
    for _ in range(20):
        logger.record("click", "ok", 1)
    assert {path.name for path in tmp_path.iterdir()} == {"winact-mcp.jsonl", "winact-mcp.jsonl.1"}
    for path in tmp_path.iterdir():
        assert path.stat().st_size <= 512
        assert all(json.loads(line)["tool"] == "click" for line in path.read_text().splitlines())
    assert logger.public_status()["code"] == "ACTION_LOG_READY"


def test_rotation_backup_symlink_leaves_current_and_sentinel_unchanged(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog

    root = tmp_path / "logs"
    root.mkdir()
    logger = ActionEventLog(root, max_bytes=256)
    logger.record("click", "ok", 1)
    current = root / "winact-mcp.jsonl"
    original = current.read_bytes()
    sentinel = tmp_path / "outside.txt"
    sentinel.write_bytes(b"must stay")
    (root / "winact-mcp.jsonl.1").symlink_to(sentinel)
    for _ in range(3):
        logger.record("click", "ok", 1)
    assert current.read_bytes() == original
    assert sentinel.read_bytes() == b"must stay"
    assert logger.public_status()["code"] == "ACTION_LOG_UNAVAILABLE"


def test_existing_records_are_projected_to_allowlist_before_rewriting(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog

    path = tmp_path / "winact-mcp.jsonl"
    path.write_text(json.dumps({
        "tool": "click", "status": "ok", "action_id": "a" * 32, "elapsed_ms": 1,
        "token": "private-token", "text": "/private/host/path",
    }) + "\ninvalid-json\n")
    logger = ActionEventLog(tmp_path)

    logger.record("click", "ok", 2)

    raw = path.read_text()
    assert "private-token" not in raw
    assert "/private/host/path" not in raw
    records = [json.loads(line) for line in raw.splitlines()]
    assert len(records) == 2
    assert set(records[0]) == {"action_id", "tool", "status", "elapsed_ms"}
    assert set(records[1]) == {"action_id", "tool", "status", "elapsed_ms", "timestamp_utc"}


def test_oversized_existing_log_is_not_read_or_rewritten_unboundedly(tmp_path):
    from winact_mcp.diagnostics.events import ActionEventLog

    path = tmp_path / "winact-mcp.jsonl"
    original = b"x" * 1025
    path.write_bytes(original)
    logger = ActionEventLog(tmp_path, max_bytes=512)

    logger.record("click", "ok", 2)

    assert path.read_bytes() == original
    assert logger.public_status()["code"] == "ACTION_LOG_UNAVAILABLE"


def test_concurrent_producers_do_not_lose_records(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from winact_mcp.diagnostics.events import ActionEventLog

    logger = ActionEventLog(tmp_path)
    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(lambda _: logger.record("click", "ok", 1), range(20)))

    records = [json.loads(line) for line in (tmp_path / "winact-mcp.jsonl").read_text().splitlines()]
    assert len(records) == 20
    assert len({record["action_id"] for record in records}) == 20
