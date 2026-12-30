"""Queue and target isolation through real local MCP transports; no Windows input."""

import asyncio
from contextlib import AsyncExitStack, contextmanager
from hashlib import sha256
import json
import logging
import socket
from threading import Event, Thread

from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.memory import create_connected_server_and_client_session
import pytest
from uvicorn import Config, Server

from tests.integration.test_checked_tools import Desktop, EFFECT, GUARD, MOVE, _PROBE, _TransferDesktop
from winact_mcp.config.settings import redact_sensitive, redact_text
from winact_mcp.diagnostics.events import ActionEventLog
from winact_mcp.diagnostics.log_policy import private_transport_logs
from winact_mcp.state.control_state import ControlLeaseManager


class Windows(Desktop):
    def __init__(self, tmp_path):
        super().__init__()
        self.lease.close()
        self.lease = ControlLeaseManager(clock=lambda: self.now)
        self.rows = {n: {**self.window, "hwnd": n, "process_id": n + 100} for n in (10, 20, 30)}
        self.window = self.rows[10]
        self.extra_backends = {"event_log": ActionEventLog(tmp_path)}

    def list_windows(self, **kwargs):
        return list(self.rows.values())

    def window_state(self, hwnd):
        return {"hwnd": hwnd, "exists": hwnd in self.rows, "foreground": self.window["hwnd"] == hwnd}

    def window_op(self, hwnd, *, op, force=False):
        self.events.append((op, hwnd))
        self.window = self.rows[hwnd]
        return {"window": self.window}


@contextmanager
def serve(desktop, extension="checked"):
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        app = desktop.app(extension, port=port)
        http, sse = app.streamable_http_app(), app.sse_app()

        async def dual(scope, receive, send):
            transport = sse if scope.get("path", "").startswith(("/sse", "/messages")) else http
            await transport(scope, receive, send)

        server = Server(Config(dual, access_log=False, log_level="error", timeout_graceful_shutdown=1))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            desktop.lease.close()
            assert not thread.is_alive()


async def client(stack, base, transport):
    endpoints = await stack.enter_async_context(
        sse_client(base + "/sse") if transport == "sse" else streamable_http_client(base + "/mcp")
    )
    session = await stack.enter_async_context(ClientSession(*endpoints[:2]))
    await session.initialize()
    return session


async def call(peer, name, **args):
    return (await peer.call_tool(name, args)).structuredContent


def test_http_and_sse_tool_refusals_share_one_failure_journal(tmp_path):
    desktop = Windows(tmp_path)

    async def scenario(base):
        async with AsyncExitStack() as stack:
            for transport in ("streamable-http", "sse"):
                peer = await client(stack, base, transport)
                refused = await call(peer, "act_checked", frame_id="private-frame", guard=GUARD, effect=EFFECT,
                                     control_lease_token="private-token", x=5, y=5)
                assert refused["error"] == "control_lease_required"
                assert (await call(peer, "server_info"))["status"] == "ok"

    with private_transport_logs(), serve(desktop) as base:
        asyncio.run(scenario(base))
    records = [json.loads(row) for row in (tmp_path / "winact-mcp.jsonl").read_text().splitlines()]
    assert [(row["tool"], row["error_code"]) for row in records] == [
        ("act_checked", "control_lease_required"), ("act_checked", "control_lease_required"),
    ]
    assert "private" not in json.dumps(records)


async def enqueue(peer, hwnd, **args):
    result = await call(peer, "control_lease_acquire", enqueue=True, target_hwnd=hwnd,
                        target_pid=hwnd + 100, owner=f"agent-{hwnd}", **args)
    assert result["data"]["status"] == "queued", result
    return result["data"]["queue"]["token"]


async def claim(peer, ticket):
    return (await call(peer, "control_lease_acquire", claim_token=ticket))["data"]


async def click(peer, frame, token):
    return await call(peer, "act_checked", frame_id=frame, control_lease_token=token, x=6, y=10,
                      guard=GUARD, effect=EFFECT)


def test_fifo_window_handoff_across_http_and_sse(tmp_path, caplog):
    desktop = Windows(tmp_path)
    caplog.set_level(logging.DEBUG)
    marker = "synthetic-private-queue-marker"

    async def scenario(base):
        async with AsyncExitStack() as stack:
            a = await client(stack, base, "http")
            b = await client(stack, base, "sse")
            c = await client(stack, base, "http")
            schema = next(tool.inputSchema for tool in (await b.list_tools()).tools
                          if tool.name == "control_lease_acquire")
            for field in ("enqueue", "target_hwnd", "target_pid", "queue_ttl_ms", "claim_token", "cancel_token"):
                assert schema["properties"][field]["description"]
            old = (await call(a, "observe", hwnd=10))["data"]["frame_id"]
            ordinary = (await call(a, "control_lease_acquire", owner="first-client"))["data"]
            assert ordinary["status"] == "acquired"
            ordinary_token = ordinary["lease"]["token"]
            busy = (await call(b, "control_lease_acquire", owner="second-client"))["data"]
            assert busy["status"] == busy["reason"] == "busy" and busy["queue"]["depth"] == 0
            assert ordinary_token not in json.dumps(busy)
            assert all(hint in busy["guidance"] for hint in (
                "enqueue=true", "target_hwnd", "target_pid", "claim_token", "cancel_token",
                "expires_at", "control_lease_status",
            ))
            # Follow the queue guidance without a status round trip.
            ta = await enqueue(a, 10)
            tb = await enqueue(b, 20)
            tc = await enqueue(c, 30)
            assert (await call(a, "control_lease_release", token=ordinary_token))["data"]["status"] == "released"
            queue_busy = (await call(c, "control_lease_acquire"))["data"]
            assert queue_busy["status"] == "busy" and queue_busy["queue"]["depth"] == 3
            assert all(secret not in json.dumps(queue_busy) for secret in (ta, tb, tc, ordinary_token))
            refused = await claim(c, tc)
            assert refused["status"] == "busy" and tc not in json.dumps(refused)
            assert (await call(c, "control_lease_acquire", force=True))["data"]["status"] == "busy"
            results = await asyncio.gather(claim(a, ta), claim(b, tb), claim(a, ta))
            assert [r["status"] for r in results].count("acquired") == 1
            first = next(r["lease"]["token"] for r in results if r["status"] == "acquired")
            assert desktop.events == []
            public = await call(c, "control_lease_status")
            assert public["data"]["queue"]["depth"] == 2
            assert all(secret not in json.dumps(public) for secret in (ta, tb, tc, first))
            assert (await call(b, "control_lease_release", force=True))["data"]["status"] == "not_released"
            assert (await click(a, old, first))["error"] == "stale_frame"
            assert (await call(b, "window_activate", hwnd=20))["error"] == "control_lease_required"
            assert (await call(a, "window_activate", hwnd=20, control_lease_token=first))["error"] == "target_mismatch"
            for tool, args in [("click", {"x": -34, "y": 10, "control_lease_token": first}),
                               ("window_foreground", {"hwnd": 20}),
                               ("set_clipboard", {"text": "not written"})]:
                result = await call(a, tool, **args)
                assert result["error"] == "target_lease_requires_checked_input", result
            batch = await call(a, "batch", steps=[{"tool": "window_minimize", "args": {"hwnd": 10}}])
            assert batch["data"]["steps"][0]["error"] == "target_lease_requires_checked_input"
            denied = await call(b, "batch", steps=[{"tool": "control_lease_acquire", "args": {"claim_token": tb}}])
            assert denied["data"]["steps"][0]["status"] == "policy_denied"
            assert tb not in json.dumps(denied)
            assert (await call(a, "stop_all_input", release_common=False))["data"]["status"] == "released"
            assert desktop.events == []
            for peer in (a, b):
                for field in ("claim_token", "cancel_token"):
                    malformed = await peer.call_tool("control_lease_acquire", {field: [marker]})
                    assert malformed.isError and marker not in malformed.model_dump_json()
            renewed = await call(a, "control_lease_acquire", renew_token=first, ttl_ms=40_000)
            assert renewed["data"]["status"] == "renewed" and first not in json.dumps(renewed)
            assert (await call(a, "control_lease_release", token=first))["data"]["status"] == "released"
            second = (await claim(b, tb))["lease"]["token"]
            assert desktop.window["hwnd"] == 10 and desktop.events == []
            wrong = (await call(a, "observe", hwnd=10))["data"]["frame_id"]
            assert (await click(b, wrong, second))["error"] == "target_mismatch"
            desktop.rows[20]["process_id"] = 999
            assert (await call(b, "window_activate", hwnd=20, control_lease_token=second))["error"] == "target_mismatch"
            desktop.rows[20]["process_id"] = 120
            assert (await call(b, "window_activate", hwnd=20, control_lease_token=second))["status"] == "ok"
            stale = (await call(b, "observe", hwnd=20))["data"]["frame_id"]
            assert (await call(b, "window_activate", hwnd=20, control_lease_token=second))["status"] == "ok"
            assert (await click(b, stale, second))["error"] == "stale_frame"
            fresh = (await call(b, "observe", hwnd=20))["data"]["frame_id"]
            peer_frame = (await call(b, "observe", hwnd=20))["data"]["frame_id"]
            desktop.window = desktop.rows[10]
            assert (await click(b, peer_frame, second))["error"] == "target_mismatch"
            desktop.window = desktop.rows[20]
            assert (await click(b, fresh, second))["error"] == "stale_frame"
            fresh = (await call(b, "observe", hwnd=20))["data"]["frame_id"]
            assert (await click(b, fresh, second))["data"]["input_sent"] is True
            assert (await click(b, fresh, second))["error"] == "stale_frame"
            assert desktop.events == [("foreground", 20), ("foreground", 20), ("click", (-34, 10))]
            cancelled = await call(c, "control_lease_acquire", cancel_token=tc)
            assert cancelled["data"]["status"] == "cancelled" and tc not in json.dumps(cancelled)
            assert (await claim(c, tc))["reason"] == "queue_ticket_unavailable"
            assert (await call(b, "control_lease_release", token=second))["data"]["status"] == "released"
            assert (await call(a, "control_lease_status"))["data"]["queue"]["depth"] == 0
            return ordinary_token, ta, tb, tc, first, second

    with private_transport_logs(), serve(desktop) as base:
        credentials = asyncio.run(scenario(base))
    audit = (tmp_path / "winact-mcp.jsonl").read_text()
    assert all(secret not in audit + caplog.text for secret in (*credentials, marker))
    assert marker not in redact_text(f'--claim_token={marker} --cancel_token {marker}')
    assert marker not in json.dumps(redact_sensitive({"claim_token": marker, "cancel_token": marker,
                                                     "data": {"queue": {"token": marker}}}))


def test_queue_remains_available_during_operation_and_expires(tmp_path):
    desktop = Windows(tmp_path)
    entered, release = Event(), Event()

    def hold():
        with desktop.lease.operation():
            entered.set()
            assert release.wait(timeout=10)

    async def scenario(base):
        async with AsyncExitStack() as stack:
            a = await client(stack, base, "http")
            b = await client(stack, base, "sse")
            thread = Thread(target=hold)
            thread.start()
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                async with asyncio.timeout(2):
                    ta = await enqueue(a, 10, queue_ttl_ms=5)
                    tb = await enqueue(b, 20)
                    assert (await claim(a, ta))["status"] == "busy"
                    assert (await call(b, "control_lease_acquire", cancel_token=tb))["data"]["status"] == "cancelled"
            finally:
                release.set()
                thread.join(timeout=2)
            desktop.now = 0.006
            assert (await claim(a, ta))["reason"] == "queue_ticket_unavailable"
            tb = await enqueue(b, 20, ttl_ms=5)
            token = (await claim(b, tb))["lease"]["token"]
            ta = await enqueue(a, 10)
            desktop.now = 0.012
            assert (await call(b, "control_lease_acquire", renew_token=token))["data"]["reason"] == "expired"
            assert (await claim(a, ta))["status"] == "acquired"
            assert (await call(b, "window_activate", hwnd=20, control_lease_token=token))["error"] == "control_lease_required"
            assert desktop.events == []

    with private_transport_logs(), serve(desktop) as base:
        asyncio.run(scenario(base))


class Focus:
    epoch = 0

    def generation(self):
        return self.epoch

    def round_trip(self, desktop):
        initial = desktop.window
        desktop.window = desktop.rows[20]
        self.epoch += 1
        desktop.window = initial
        self.epoch += 1


def test_focus_event_round_trip_refuses_old_frame_but_foreign_overview_is_read_only(tmp_path):
    desktop = Windows(tmp_path)
    focus = Focus()
    desktop.extra_backends["foreground_events"] = focus

    async def scenario(base):
        async with AsyncExitStack() as stack:
            a = await client(stack, base, "http")
            b = await client(stack, base, "sse")
            token = (await claim(a, await enqueue(a, 10)))["lease"]["token"]
            old = (await call(a, "observe", hwnd=10))["data"]["frame_id"]
            focus.round_trip(desktop)
            refused = await click(a, old, token)
            assert refused["error"] == "stale_frame"
            assert refused["data"]["frame_invalid_reason"] == "foreground_changed"
            focus.epoch = None
            unavailable = await call(a, "observe", hwnd=10)
            assert unavailable["error"] == "foreground_monitor_unavailable"
            focus.epoch = 3
            desktop.window = desktop.rows[20]
            focus.epoch += 1
            overview = await call(b, "observe", hwnd=20, capture_mode="overview")
            assert overview["status"] == "ok", overview
            data = overview["data"]
            assert data["actionable"] is False and "frame_id" not in data
            original = await call(b, "observe", hwnd=20, original_ref=data["image_ref"])
            assert original["data"]["actionable"] is False
            assert (await click(b, data["image_ref"], token))["error"] == "stale_frame"
            assert desktop.events == []

    with private_transport_logs(), serve(desktop) as base:
        asyncio.run(scenario(base))


@pytest.mark.parametrize("resolution", ["verified", "focused_round_trip", "released", "expired", "ambiguous_pick"])
def test_unresolved_pickup_blocks_other_transport_until_verified_or_acknowledged(tmp_path, resolution):
    class InventoryWindows(Windows, _TransferDesktop):
        pass

    desktop = InventoryWindows(tmp_path)
    focus = Focus()
    desktop.extra_backends["foreground_events"] = focus
    if resolution == "ambiguous_pick":
        click_item = desktop.click

        def broken_input(*args, **kwargs):
            click_item(*args, **kwargs)
            raise OSError("synthetic failed reply after pickup")

        desktop.click = broken_input

    async def scenario(base):
        async with AsyncExitStack() as stack:
            a = await client(stack, base, "http")
            b = await client(stack, base, "sse")
            token = (await claim(a, await enqueue(a, 10)))["lease"]["token"]
            ticket = await enqueue(b, 20, queue_ttl_ms=60_000)
            credential = sha256(token.encode("ascii")).hexdigest()

            async def check_status(*, pending, active):
                for peer in (a, b):
                    for name in ("input_status", "control_lease_status"):
                        result = await peer.call_tool(name, {})
                        data = result.structuredContent["data"]
                        assert data["recovery_pending"] is pending
                        assert data["control_lease"]["active"] is active
                        serialized = result.model_dump_json()
                        assert all(secret not in serialized for secret in (token, ticket, credential))

            if resolution == "verified":
                frame = (await call(a, "observe", hwnd=10))["data"]["frame_id"]
                refused = await call(a, "move_verified", frame_id=frame, mode="pick",
                                     **MOVE, guard=GUARD, timeout_ms=0, control_lease_token=token)
                assert refused["error"] == "cursor_probe_required"
                assert refused["data"]["reason"] == "target_lease_requires_cursor_probe"
                assert refused["data"]["input_sent"] is False and desktop.events == []
                await check_status(pending=False, active=True)

            frame = (await call(a, "observe", hwnd=10))["data"]["frame_id"]
            transfer = dict(MOVE, cursor_probe=_PROBE, timeout_ms=0, guard=GUARD,
                            control_lease_token=token)
            picked = await call(a, "move_verified", frame_id=frame, mode="pick", **transfer)
            continuation = picked["data"].get("continuation_id")
            events = [("click", (-34, 10))]
            if resolution == "ambiguous_pick":
                events.append(("up", (-34, 10)))  # The engine cleans up an uncertain native press.
            assert desktop.events == events
            assert (await claim(b, ticket))["reason"] == "manual_recovery_required"
            await check_status(pending=True, active=True)
            if resolution == "verified":
                assert continuation
                # An unrelated image observation and an attempted misuse of the
                # continuation are not permission to delete the actual recovery.
                await call(a, "observe", hwnd=10, capture_mode="overview")
                assert (await click(a, continuation, token))["error"] == "invalid_continuation"
                observed = (await call(a, "observe", hwnd=10))["data"]["frame_id"]
                assert (await click(a, observed, token))["error"] == "manual_recovery_required"
                placed = await call(a, "move_verified", frame_id=continuation, mode="place", **transfer)
                assert placed["data"]["cursor_verified"] and placed["data"]["cursor_state"] == "empty", placed
                assert desktop.events[-1] == ("click", (-26, 10)) and len(desktop.events) == 2
                await check_status(pending=False, active=True)
            else:
                if resolution == "focused_round_trip":
                    focus.round_trip(desktop)
                    refused = await call(a, "move_verified", frame_id=continuation, mode="place", **transfer)
                    assert refused["error"] == "stale_frame"
                elif resolution == "released":
                    assert (await call(a, "control_lease_release", token=token))["data"]["status"] == "released"
                elif resolution == "expired":
                    desktop.now = 31
                else:
                    assert picked["error"] and continuation is None
                assert (await call(b, "stop_all_input", release_common=False))["data"]["status"] == "released"
                for fields in ({}, {"token": "unrelated"}, {"token": token, "force": True}):
                    rejected = await call(b, "control_lease_release", acknowledge_manual_recovery=True, **fields)
                    assert rejected["data"]["status"] != "manual_recovery_acknowledged"
                assert (await claim(b, ticket))["reason"] == "manual_recovery_required"
                active = resolution not in {"released", "expired"}
                await check_status(pending=True, active=active)
                # Simulate the operator manually resolving the application state.
                # The acknowledgment itself must not interact with the desktop.
                desktop.held = 0
                ack = await call(b, "control_lease_release", token=token, acknowledge_manual_recovery=True)
                assert ack["data"] == {"status": "manual_recovery_acknowledged", "reason": None}
                assert token not in json.dumps(ack) and desktop.events == events
                await check_status(pending=False, active=active)
                if continuation:
                    refused = await call(a, "move_verified", frame_id=continuation, mode="place", **transfer)
                    assert refused["error"] in {"stale_frame", "control_lease_required", "invalid_continuation"}
            if resolution not in {"expired", "released"}:
                assert (await call(a, "control_lease_release", token=token))["data"]["status"] == "released"
            acquired = await claim(b, ticket)
            assert acquired["status"] == "acquired", acquired
            replay = await call(b, "control_lease_release", token=token, acknowledge_manual_recovery=True)
            assert replay["data"]["status"] == "not_acknowledged"
            status = await call(b, "control_lease_status")
            assert status["data"]["control_lease"]["lease"]["owner"] == "agent-20"
            return token

    with private_transport_logs(), serve(desktop, "inventory") as base:
        token = asyncio.run(scenario(base))
    assert token not in (tmp_path / "winact-mcp.jsonl").read_text(encoding="utf-8")


@pytest.mark.parametrize(("args", "reason", "instructions"), [
    ({"target_hwnd": 87654321, "target_pid": 98765432},
     "target_requires_enqueue", ("enqueue=true", "claim_token", "ordinary unbound lease", "omit")),
    ({"target_hwnd": 87654321, "force": True},
     "target_requires_enqueue", ("enqueue=true", "ordinary unbound lease")),
    ({"cancel_token": "private-ticket-marker", "target_pid": 98765432},
     "target_requires_enqueue", ("cancel it without target fields",)),
    ({"queue_ttl_ms": 258731}, "queue_ttl_requires_enqueue", ("queue_ttl_ms", "enqueue=true", "Omit")),
    ({"claim_token": "private-ticket-marker", "queue_ttl_ms": 258731},
     "queue_ttl_requires_enqueue", ("Omit", "claim")),
    ({"enqueue": True, "target_hwnd": 87654321}, "enqueue_requires_target", ("target_hwnd", "target_pid")),
    ({"enqueue": True, "target_pid": 98765432}, "enqueue_requires_target", ("target_hwnd", "target_pid")),
    ({"enqueue": True, "target_hwnd": 65535, "target_pid": 98765432},
     "enqueue_target_is_broadcast", ("specific window handle", "window_list")),
    ({"enqueue": True, "claim_token": "private-ticket-marker", "target_hwnd": 10, "target_pid": 110},
     "conflicting_queue_modes", ("one queue operation", "enqueue", "claim_token", "cancel_token")),
    ({"claim_token": "private-ticket-marker", "cancel_token": "other-ticket-marker"},
     "conflicting_queue_modes", ("one queue operation", "claim_token", "cancel_token")),
    ({"enqueue": True, "force": True, "target_hwnd": 10, "target_pid": 110},
     "queue_mode_conflicts_with_force_or_renewal", ("Omit force",)),
    ({"claim_token": "private-ticket-marker", "renew_token": "private-lease-marker"},
     "queue_mode_conflicts_with_force_or_renewal", ("Omit force and renew_token", "separate call")),
    ({"enqueue": True, "target_hwnd": 10, "target_pid": 110, "queue_ttl_ms": 300_001}, None, ()),
    ({"enqueue": True, "target_hwnd": 10, "target_pid": 110, "queue_ttl_ms": 0}, None, ()),
    ({"claim_token": "null"}, None, ()),
    ({"cancel_token": None}, None, ()),
])
def test_bad_queue_options_cannot_fall_through_to_legacy_acquire(tmp_path, args, reason, instructions):
    desktop = Windows(tmp_path)

    async def scenario():
        async with create_connected_server_and_client_session(desktop.app("checked"), raise_exceptions=True) as a:
            await a.initialize()
            reply = await a.call_tool("control_lease_acquire", args)
            result = reply.structuredContent
            assert result["status"] == "error"
            assert result["error"] == ("validation_failed" if reason is None else "invalid_queue_options"), result
            if reason is not None:
                assert result["data"]["reason"] == reason
                assert all(hint in result["data"]["guidance"] for hint in instructions)
            serialized = reply.model_dump_json()
            for marker in ("87654321", "98765432", "258731", "65535",
                           "private-ticket-marker", "other-ticket-marker", "private-lease-marker"):
                assert marker not in serialized
            status = (await call(a, "control_lease_status"))["data"]
            assert status["queue"]["depth"] == 0 and not status["control_lease"]["active"]
            assert desktop.events == []

    try:
        asyncio.run(scenario())
    finally:
        desktop.lease.close()


def test_rejected_queue_calls_preserve_live_lease_and_ticket(tmp_path):
    desktop = Windows(tmp_path)

    async def scenario():
        async with create_connected_server_and_client_session(desktop.app("checked"), raise_exceptions=True) as a:
            await a.initialize()
            acquire = "control_lease_acquire"
            unbound = (await call(a, acquire, owner="unbound"))["data"]["lease"]
            assert "target_hwnd" not in unbound and "target_pid" not in unbound
            token = unbound["token"]
            ticket = await enqueue(a, 20, queue_ttl_ms=1000)
            before = (await call(a, "control_lease_status"))["data"]
            refused = await call(a, acquire, cancel_token=ticket, force=True)
            assert refused["error"] == "invalid_queue_options" and ticket not in json.dumps(refused)
            refused = await call(a, acquire, renew_token=token, target_hwnd=20, target_pid=120, ttl_ms=1)
            assert refused["error"] == "invalid_queue_options" and token not in json.dumps(refused)
            assert (await call(a, "control_lease_status"))["data"] == before
            released = await call(a, "control_lease_release", token=token)
            assert released["data"]["status"] == "released"

            refused = await call(a, acquire, claim_token=ticket, target_hwnd=20, target_pid=120)
            assert refused["error"] == "invalid_queue_options" and ticket not in json.dumps(refused)
            status = (await call(a, "control_lease_status"))["data"]
            assert status["queue"]["depth"] == 1 and not status["control_lease"]["active"]
            bound = await claim(a, ticket)
            assert bound["status"] == "acquired"
            assert (bound["lease"]["target_hwnd"], bound["lease"]["target_pid"]) == (20, 120)
            assert desktop.events == []

    try:
        asyncio.run(scenario())
    finally:
        desktop.lease.close()
