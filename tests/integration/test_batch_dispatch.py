from __future__ import annotations

import asyncio
import json
from unittest.mock import Mock

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools.automation import batch
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import bind_tool_handler


async def _call(app, steps, **kwargs):
    async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
        await session.initialize()
        result = await session.call_tool("batch", {"steps": steps, **kwargs})
    assert not result.isError
    assert result.structuredContent is not None
    return result.structuredContent["data"]


def test_batch_dispatches_actual_registered_handler_through_mcp() -> None:
    data = asyncio.run(_call(create_app(), [{"tool": "server_info", "args": {}}]))
    assert data["aggregate_status"] == "ok"
    assert data["steps"][0]["tool"] == "server_info"
    assert data["steps"][0]["status"] == "ok"


def test_batch_cannot_use_hidden_or_unregistered_context_handlers() -> None:
    hidden = Mock(side_effect=AssertionError("hidden handler must not execute"))
    context = ToolContext(backends={"tool_handlers": {"window_close": hidden, "custom": hidden}})
    app = create_app(AppConfig(include_guarded=False), context=context)
    data = asyncio.run(_call(app, [{"tool": "window_close", "args": {"hwnd": 1}}]))
    assert data["steps"][0]["error"] == "unknown_tool"
    data = asyncio.run(_call(app, [{"tool": "custom", "args": {}}]))
    assert data["steps"][0]["error"] == "unknown_tool"
    hidden.assert_not_called()


@pytest.mark.parametrize("repeat", [1, 2])
def test_semantic_batch_never_replays_or_continues_after_unknown_delivery(repeat):
    invoke = Mock(return_value=ToolResultEnvelope(tool="ui_invoke", status="ok", text="",
                                                  data={"verified": False, "dispatched": True}))
    later = Mock(side_effect=AssertionError("must not dispatch after uncertainty"))
    ctx = ToolContext(backends={"tool_handlers": {"ui_invoke": invoke, "click": later}})
    data = batch(ctx, [{"tool": "ui_invoke", "repeat": repeat}, {"tool": "click"}], stop_on_error=False).data
    assert data["steps"][0]["error"] == ("semantic_repeat_not_allowed" if repeat == 2 else "semantic_effect_unverified")
    assert invoke.call_count == (0 if repeat == 2 else 1)
    later.assert_not_called()


def test_batch_rejects_recursion_without_entering_a_child_batch() -> None:
    recursive = Mock(side_effect=AssertionError("nested batch must not execute"))
    app = create_app(context=ToolContext(backends={"tool_handlers": {"batch": recursive}}))
    data = asyncio.run(_call(app, [{"tool": "batch", "args": {"steps": []}}]))
    assert data["steps"][0]["error"] == "recursive_batch"
    assert data["count"] == 1
    recursive.assert_not_called()


def test_batch_dispatch_remains_scoped_when_apps_share_runtime_context() -> None:
    context = ToolContext()
    restricted = create_app(AppConfig(include_guarded=False), context=context)
    full = create_app(context=context)
    steps = [{"tool": "window_close", "args": {"hwnd": 1}}]
    assert asyncio.run(_call(restricted, steps))["steps"][0]["error"] == "unknown_tool"
    assert asyncio.run(_call(full, steps))["steps"][0]["status"] == "policy_denied"
    assert asyncio.run(_call(restricted, steps))["steps"][0]["error"] == "unknown_tool"


@pytest.mark.parametrize("compact", [False, True])
@pytest.mark.parametrize("stop_on_error", [False, True])
def test_invalid_lease_stops_batch_even_when_ordinary_errors_may_continue(compact, stop_on_error) -> None:
    context = ToolContext(config={"input": {"require_control_lease": True}})
    app = create_app(context=context)
    try:
        data = asyncio.run(_call(app, [
            {"tool": "click", "args": {"control_lease_token": "wrong-token"}},
            {"tool": "server_info", "args": {}},
        ], stop_on_error=stop_on_error, compact=compact))
        assert data["count"] == 1
        assert data["steps"][0]["error"] == "control_lease_required"
        assert "wrong-token" not in repr(data)
    finally:
        if context._default_control_lease is not None:
            context._default_control_lease.close()


def test_nested_arguments_use_the_same_sdk_coercion_as_direct_calls() -> None:
    received = []

    def child(force: bool = False) -> ToolResultEnvelope:
        received.append(force)
        return ToolResultEnvelope(tool="click", status="ok", text="ok", data={"force": force})

    context = ToolContext()
    app = create_app(context=context, handlers={
        "batch": bind_tool_handler(batch, context), "click": child,
    })

    async def exercise():
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            direct = await session.call_tool("click", {"force": "false"})
            assert not direct.isError
            nested = await session.call_tool("batch", {"steps": [{"tool": "click", "args": {"force": "false"}}]})
            assert not nested.isError
            invalid = await session.call_tool("batch", {"steps": [{"tool": "click", "args": {"force": "invalid-bool-sentinel"}}]})
            assert not invalid.isError
            assert invalid.structuredContent["data"]["aggregate_status"] == "error"
            assert "invalid-bool-sentinel" not in json.dumps(invalid.structuredContent)

    asyncio.run(exercise())
    assert received == [False, False]
    assert all(type(value) is bool for value in received)
