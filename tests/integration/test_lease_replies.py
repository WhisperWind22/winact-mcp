"""Public MCP lease timing and renewal, without desktop access."""

import asyncio
import json

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.diagnostics.events import ActionEventLog
from winact_mcp.runtime import RuntimePolicy
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import AppConfig, create_app
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import tool_handlers
from winact_mcp.tools.observe import screenshot
from winact_mcp.tools.contracts import bind_tool_handler


@pytest.mark.parametrize("profile", ["full", "desktop"])
def test_renewal_and_reply_deadlines_are_shared_across_result_types(profile, tmp_path):
    now = 10.0
    lease = ControlLeaseManager(clock=lambda: now)

    class Capture:
        def capture(self, **kwargs):
            return CaptureFrame("mss", 1, 1, 3, "RGB8", b"\x00\x00\x00")

    context = ToolContext(backends={"control_lease": lease, "capture": Capture(),
                                    "event_log": ActionEventLog(tmp_path)})
    payload = {"lease_remaining_ms": "unrelated tool data"}

    async def server_info() -> ToolResultEnvelope:
        nonlocal now
        now += 0.25
        return ToolResultEnvelope(tool="server_info", status="error", error="unavailable", text="", data=payload)

    def screen_info() -> ToolResultEnvelope:
        raise RuntimeError("private error")

    async def run():
        nonlocal now
        handlers = {**tool_handlers(context), "server_info": server_info, "screen_info": screen_info,
                    "screenshot": bind_tool_handler(screenshot, context)}
        app = create_app(AppConfig(tool_profile=profile), context=context, handlers=handlers)
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            acquire = "control_lease_acquire"
            schema = next(t.inputSchema for t in (await client.list_tools()).tools if t.name == acquire)
            assert "default" not in schema["properties"]["renew_token"]
            first = await client.call_tool(acquire, {"owner": "client", "ttl_ms": 1000})
            assert first.structuredContent["lease_remaining_ms"] == 1000
            token = first.structuredContent["data"]["lease"]["token"]
            now += 0.5
            for value in ({"private": token}, "null", None):
                invalid = await client.call_tool(acquire, {"renew_token": value, "force": True})
                assert invalid.isError and invalid.structuredContent["lease_remaining_ms"] == 500
                assert token not in invalid.model_dump_json()
            denied = await client.call_tool(acquire, {"renew_token": "wrong", "owner": "client"})
            assert denied.structuredContent["data"]["reason"] == "not_owner"
            assert denied.structuredContent["lease_remaining_ms"] == 500
            assert token not in denied.model_dump_json()
            context.policy = RuntimePolicy(input_enabled=False)
            blocked = await client.call_tool(acquire, {"renew_token": token})
            assert blocked.structuredContent["status"] == "policy_denied"
            assert blocked.structuredContent["lease_remaining_ms"] == 500
            assert token not in blocked.model_dump_json()
            context.policy = RuntimePolicy(input_enabled=True)
            renewed = await client.call_tool(acquire, {"renew_token": token, "ttl_ms": 2000})
            assert renewed.structuredContent["data"]["status"] == "renewed"
            assert renewed.structuredContent["data"]["owner"] == "client"
            assert renewed.structuredContent["lease_remaining_ms"] == 2000
            assert token not in renewed.model_dump_json()
            now += 1
            failure = await client.call_tool("server_info", {})
            assert failure.structuredContent["data"] == payload
            assert failure.structuredContent["lease_remaining_ms"] == 750
            if profile == "desktop":
                assert not failure.content
                help_result = await client.call_tool("tool_help", {"name": acquire})
                assert help_result.structuredContent["lease_remaining_ms"] == 750
                bad_option = await client.call_tool(acquire, {"options": {"renew_token": token}})
                assert bad_option.isError and bad_option.structuredContent["lease_remaining_ms"] == 750
                assert token not in bad_option.model_dump_json()
            else:
                assert json.loads(failure.content[0].text)["lease_remaining_ms"] == 750
            fault = await client.call_tool("screen_info", {})
            assert fault.isError and fault.structuredContent["lease_remaining_ms"] == 750
            assert "private error" not in fault.model_dump_json()
            image = await client.call_tool("screenshot", {})
            assert image.content[0].type == "image"
            assert image.structuredContent["lease_remaining_ms"] == 750
            released = await client.call_tool("control_lease_release", {"token": token})
            assert released.structuredContent["data"]["status"] == "released"
            assert released.structuredContent["lease_remaining_ms"] == 0
            assert token not in released.model_dump_json()
            log = (tmp_path / "winact-mcp.jsonl").read_text(encoding="utf-8")
            assert token not in log
            assert any(json.loads(row).get("error_code") == "handler_exception" for row in log.splitlines())

    try:
        asyncio.run(run())
    finally:
        lease.close()


def test_batch_stops_on_failed_renewal_and_cannot_dispatch_inventory_execution():
    lease = ControlLeaseManager(clock=lambda: 1.0)
    context = ToolContext(backends={"control_lease": lease})

    async def run():
        app = create_app(AppConfig(enabled_extensions=frozenset({"poe2"})), context=context)
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            acquired = await client.call_tool("control_lease_acquire", {})
            token = acquired.structuredContent["data"]["lease"]["token"]
            steps = [{"tool": "control_lease_acquire", "args": {"renew_token": "wrong"}},
                     {"tool": "control_lease_release", "args": {"token": token}}]
            failed = await client.call_tool("batch", {"steps": steps, "stop_on_error": False})
            data = failed.structuredContent["data"]
            assert data["count"] == 1 and data["steps"][0]["error"] == "control_lease_busy"
            assert token not in failed.model_dump_json()
            assert lease.validate(token=token)["ok"]
            plan = await client.call_tool("batch", {"steps": [{"tool": "execute_inventory_plan", "args": {}}]})
            assert plan.structuredContent["data"]["steps"][0]["error"] == "unknown_tool"

    try:
        asyncio.run(run())
    finally:
        lease.close()
