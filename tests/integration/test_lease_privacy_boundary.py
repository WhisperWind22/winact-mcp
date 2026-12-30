"""Exercise real MCP serialization and checked actions on synthetic state."""

import asyncio
import json
import logging

import httpx
import pytest

from tests.integration.test_checked_tools import EFFECT, Desktop, run
from winact_mcp.diagnostics.events import ActionEventLog
from winact_mcp.diagnostics.log_policy import private_transport_logs
from winact_mcp.server import AppConfig, create_app
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.tools.context import ToolContext


MARKER = "synthetic-opaque-lease-probe"


@pytest.mark.parametrize("profile", ["full", "desktop"])
def test_wire_lease_credentials_only_in_authorized_acquire(profile, tmp_path, caplog):
    lease = ControlLeaseManager(clock=lambda: 100, token_factory=lambda: MARKER)
    context = ToolContext(backends={"control_lease": lease, "event_log": ActionEventLog(tmp_path)})
    caplog.set_level(logging.DEBUG)

    async def scenario():
        app = create_app(AppConfig(tool_profile=profile), context=context)
        transport = httpx.ASGITransport(app=app.streamable_http_app())
        async with app.session_manager.run(), httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8767",
            headers={"accept": "application/json, text/event-stream"},
        ) as peer:
            async def request(method, params):
                response = await peer.post("/mcp", json={
                    "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
                })
                assert response.status_code == 200
                return response.json()

            await request("initialize", {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "synthetic", "version": "0.0.0"},
            })

            async def call(name, arguments):
                return await request("tools/call", {"name": name, "arguments": arguments})

            acquired = (await call("control_lease_acquire", {"ttl_ms": 1000}))["result"]["structuredContent"]
            token = acquired["data"]["lease"]["token"]
            assert token == MARKER
            assert acquired["lease_remaining_ms"] == 1000
            for tool, arguments in (
                ("control_lease_release", [MARKER]),
                ("control_lease_release", {"token": [MARKER]}),
                ("control_lease_release", {"unknown": MARKER}),
                ("control_lease_release", {f"extra-{MARKER}": MARKER}),
                ("control_lease_acquire", {"renew_token": [MARKER], "force": True}),
                ("control_lease_acquire", {"recovery_token": [MARKER]}),
                ("control_lease_acquire", {"recovery_token": MARKER, "enqueue": True}),
                ("act_checked", {"control_lease_token": [MARKER]}),
                ("operation_history", {"control_lease_token": token}),
            ):
                response = await call(tool, arguments)
                assert MARKER not in json.dumps(response)
            denied = (await call("control_lease_release", {"owner": "agent"}))["result"]["structuredContent"]
            assert denied["data"]["status"] == "not_released"
            assert denied["lease_remaining_ms"] == 1000
            assert lease.validate(token=token)["ok"]
            renewed = await call("control_lease_acquire", {"renew_token": token, "ttl_ms": 2000})
            assert MARKER not in json.dumps(renewed)
            payload = renewed["result"]["structuredContent"]
            assert payload["data"]["status"] == "renewed"
            assert payload["lease_remaining_ms"] == 2000
            released = await call("control_lease_release", {"token": token})
            assert MARKER not in json.dumps(released)
            payload = released["result"]["structuredContent"]
            assert payload["data"]["status"] == "released"
            assert payload["lease_remaining_ms"] == 0
            inactive = await call("control_lease_status", {})
            assert inactive["result"]["structuredContent"]["data"]["control_lease"]["active"] is False

    try:
        with private_transport_logs():
            asyncio.run(scenario())
    finally:
        lease.close()
    audit = (tmp_path / "winact-mcp.jsonl").read_text(encoding="utf-8")
    assert MARKER not in audit + caplog.text


def test_expired_lease_does_not_authorize_next_click_on_stale_target():
    desktop = Desktop()
    desktop.lease.close()
    desktop.lease = ControlLeaseManager(clock=lambda: desktop.now)
    desktop.token = desktop.lease.acquire(owner="first", ttl_ms=1000)["lease"]["token"]

    async def scenario(observe, call):
        start = await observe()
        first, _ = await call("act_checked", frame_id=start["frame_id"], x=6, y=10, effect=EFFECT)
        assert first["data"]["input_sent"] and first["data"]["effect_verified"]
        assert 0 < first["lease_remaining_ms"] < 1000
        spare = await observe()
        desktop.now = 1.01
        later = dict(frame_id=spare["frame_id"], x=14, y=10, effect=EFFECT)
        expired, _ = await call("act_checked", **later)
        assert expired["error"] in {"control_lease_required", "control_lease_expired"}
        assert expired["data"]["input_sent"] is False and expired["lease_remaining_ms"] == 0
        renewal, _ = await call("control_lease_acquire", renew_token=desktop.token)
        assert renewal["data"]["reason"] == "expired"

        desktop.window = {**desktop.window, "hwnd": 11}
        new_lease, _ = await call("control_lease_acquire", owner="second", ttl_ms=2000)
        new_token = new_lease["data"]["lease"]["token"]
        assert new_token != desktop.token
        desktop.token = new_token
        stale, _ = await call("act_checked", **later)
        assert stale["error"] in {"target_mismatch", "stale_frame"}
        assert stale["data"]["input_sent"] is False
        assert desktop.events == [("click", (-34, 10))]

        foreground, _ = await call("active_window")
        assert foreground["data"]["window"]["hwnd"] == 11
        desktop.pixels[8:12, 24:28] = 0
        fresh, _ = await call("observe", hwnd=11)
        later["frame_id"] = fresh["data"]["frame_id"]
        second, _ = await call("act_checked", **later)
        assert second["data"]["input_sent"] and second["data"]["effect_verified"]
        released, _ = await call("control_lease_release", token=new_token)
        assert released["data"]["status"] == "released" and released["lease_remaining_ms"] == 0
        assert desktop.events == [("click", (-34, 10)), ("click", (-26, 10))]

    run(desktop, scenario)
