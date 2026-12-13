from __future__ import annotations

import json
from typing import Any

from winact_mcp.core.action_engine import ActionResult
from winact_mcp.tools.clipboard import tool_handlers
from winact_mcp.tools.context import ToolContext


class FakeClipboard:
    def __init__(self) -> None:
        self.text = "initial"

    def get_text(self) -> str:
        return self.text

    def set_text(self, text: str) -> None:
        self.text = text


class AllowAll:
    def allow_tool(self, name: str, arguments: dict) -> bool:
        return True


class DenySetClipboard:
    def allow_tool(self, name: str, arguments: dict) -> bool:
        return name != "set_clipboard"


class RecordingEngine:
    def __init__(self) -> None:
        self.plans: list[Any] = []

    def execute(self, plan, *, deliver_fn, before_fn, after_fn, backend_resolver):
        self.plans.append(plan)
        before = before_fn()
        try:
            deliver_fn(None, None)
        except Exception as exc:
            return ActionResult(
                status="INPUT_BACKEND_ERROR",
                evidence={"error": type(exc).__name__},
                held_after={},
                release_errors=[],
                timing={"total_ms": 1},
            )
        return ActionResult(
            status="COMPLETED",
            evidence={"before": before, "after": after_fn(), "verdict": {"matched": True}},
            held_after={},
            release_errors=[],
            timing={"total_ms": 1},
        )


class BrokenClipboard(FakeClipboard):
    def set_text(self, text: str) -> None:
        del text
        raise RuntimeError("adapter failure")


def body(result):
    return json.loads(result.text)


def test_get_and_set_clipboard_use_injected_adapter() -> None:
    adapter = FakeClipboard()
    engine = RecordingEngine()
    handlers = tool_handlers(
        ToolContext(backends={"clipboard": adapter, "action_engine": engine}, policy=AllowAll())
    )
    assert body(handlers["get_clipboard"]())["text"] == "initial"
    out = handlers["set_clipboard"]("updated")
    assert out.status == "ok"
    assert adapter.text == "updated"
    assert engine.plans[0].idempotent is False
    assert engine.plans[0].max_retries == 0


def test_set_clipboard_is_policy_guarded_and_bounded() -> None:
    adapter = FakeClipboard()
    handlers = tool_handlers(
        ToolContext(
            backends={"clipboard": adapter},
            policy=DenySetClipboard(),
            config={"max_clipboard_text_chars": 4},
        )
    )
    large = handlers["set_clipboard"]("abcde")
    assert large.status == "error"
    assert body(large)["error"] == "text_too_large"
    denied = handlers["set_clipboard"]("abc")
    assert denied.status == "policy_denied"
    assert adapter.text == "initial"


def test_clipboard_missing_adapter_reports_unavailable_error() -> None:
    result = tool_handlers(ToolContext())["get_clipboard"]()
    assert result.status == "error"
    assert body(result)["error"] == "clipboard_backend_error"


def test_set_clipboard_policy_denial_precedes_engine_and_adapter_access() -> None:
    adapter = FakeClipboard()
    engine = RecordingEngine()
    handler = tool_handlers(
        ToolContext(
            backends={"clipboard": adapter, "action_engine": engine},
            policy=DenySetClipboard(),
        )
    )["set_clipboard"]

    result = handler("blocked")

    assert result.status == "policy_denied"
    assert adapter.text == "initial"
    assert engine.plans == []


def test_set_clipboard_adapter_failure_is_mapped_from_engine_receipt() -> None:
    engine = RecordingEngine()
    sentinel = "clipboard-failure-sentinel"
    handler = tool_handlers(
        ToolContext(
            backends={"clipboard": BrokenClipboard(), "action_engine": engine},
            policy=AllowAll(),
        )
    )["set_clipboard"]

    result = handler(sentinel)

    assert result.status == "error"
    assert body(result)["error"] == "clipboard_backend_error"
    assert len(engine.plans) == 1
    assert sentinel not in result.text
    assert sentinel not in json.dumps(result.data, ensure_ascii=False, sort_keys=True)


def test_set_clipboard_receipt_is_metadata_only_and_never_serializes_content() -> None:
    sentinel = "clipboard-sentinel-must-never-appear"
    adapter = FakeClipboard()
    engine = RecordingEngine()
    handler = tool_handlers(
        ToolContext(
            backends={"clipboard": adapter, "action_engine": engine},
            policy=AllowAll(),
        )
    )["set_clipboard"]

    result = handler(sentinel)
    payload = body(result)

    assert result.status == "ok"
    assert payload["status"] == "COMPLETED"
    assert payload["length"] == len(sentinel)
    assert payload["backend"] == "clipboard"
    assert payload["verification"] == "adapter_acknowledged"
    assert sentinel not in result.text
    assert sentinel not in json.dumps(result.data, ensure_ascii=False, sort_keys=True)
    assert sentinel not in json.dumps(payload["evidence"], ensure_ascii=False, sort_keys=True)
