from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import socket
from threading import Event, get_ident
from unittest.mock import Mock

import pytest
from mcp import ClientSession
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from winact_mcp import deployment
from winact_mcp.runtime import RuntimeConfig, RuntimePolicy, build_tool_context
from winact_mcp.tools.context import ToolContext


def test_dual_transport_shares_lease_and_context(monkeypatch):
    async def run():
        context = build_tool_context(RuntimeConfig(platform_name="Linux"))
        context.policy = RuntimePolicy(input_enabled=True)
        contexts = []
        servers = []
        create_app = deployment.create_app
        server_type = deployment._Server

        def capture_app(*args, **kwargs):
            contexts.append(kwargs["context"])
            return create_app(*args, **kwargs)

        def capture_server(*args, **kwargs):
            server = server_type(*args, **kwargs)
            servers.append(server)
            return server

        monkeypatch.setattr(deployment, "create_app", capture_app)
        monkeypatch.setattr(deployment, "_Server", capture_server)
        task = asyncio.create_task(deployment.serve_dual(context, http_port=0, sse_port=0))
        try:
            async with asyncio.timeout(10):
                while len(servers) != 2 or not all(server.started for server in servers):
                    if task.done():
                        task.result()
                    await asyncio.sleep(.01)
            ports = [server.servers[0].sockets[0].getsockname()[1] for server in servers]
            async with AsyncExitStack() as stack:
                http = await stack.enter_async_context(streamable_http_client(f"http://127.0.0.1:{ports[0]}/mcp"))
                sse = await stack.enter_async_context(sse_client(f"http://127.0.0.1:{ports[1]}/sse"))
                first = await stack.enter_async_context(ClientSession(http[0], http[1]))
                second = await stack.enter_async_context(ClientSession(sse[0], sse[1]))
                await first.initialize()
                await second.initialize()
                acquired = await first.call_tool("control_lease_acquire", {"owner": "http-owner"})
                denied = await second.call_tool("control_lease_acquire", {"owner": "sse-owner"})
                assert acquired.structuredContent["data"]["status"] == "acquired"
                assert denied.structuredContent["data"]["status"] == "busy"
                assert denied.structuredContent["data"]["lease"]["owner"] == "http-owner"
                assert "token" not in denied.structuredContent["data"]["lease"]
            assert contexts == [context, context]
            # Either listener exiting must also stop its sibling.
            servers[0].should_exit = True
            await asyncio.wait_for(task, 10)
            assert all(not server.servers[0].is_serving() for server in servers)
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())


def test_dual_queue_remains_responsive_during_native_capture(monkeypatch):
    from winact_mcp.backends.capture import CaptureFrame
    from winact_mcp.core.display_topology import DisplayTopologyService

    entered, release = Event(), Event()
    captures, closes, loops = [], [], []
    servers = []
    server_type = deployment._Server

    class Capture:
        def capture(self, **_):
            captures.append(get_ident())
            entered.set()
            assert release.wait(4), "capture blocked the network listeners"
            return CaptureFrame("mss", 1, 1, 3, "RGB8", bytes(3))

        def close(self):
            closes.append(get_ident())

    class Server(server_type):
        def __init__(self, config):
            super().__init__(config)
            servers.append(self)

        async def serve(self, sockets=None):
            loops.append(asyncio.get_running_loop())
            await super().serve(sockets=sockets)

    async def clients():
        async with asyncio.timeout(3):
            while len(servers) != 2 or not all(server.started for server in servers):
                await asyncio.sleep(0.01)
            assert len(loops) == 2 and loops[0] is loops[1]
            ports = [server.servers[0].sockets[0].getsockname()[1] for server in servers]
        async with AsyncExitStack() as stack:
            http = await stack.enter_async_context(streamable_http_client(f"http://127.0.0.1:{ports[0]}/mcp"))
            sse = await stack.enter_async_context(sse_client(f"http://127.0.0.1:{ports[1]}/sse"))
            a = await stack.enter_async_context(ClientSession(*http[:2]))
            b = await stack.enter_async_context(ClientSession(*sse[:2]))
            await a.initialize()
            await b.initialize()
            capture = asyncio.create_task(a.call_tool("observe", {"hwnd": 10, "capture_mode": "id_only"}))
            try:
                assert await asyncio.to_thread(entered.wait, 2)
                async with asyncio.timeout(2):
                    queued = await b.call_tool("control_lease_acquire", {
                        "enqueue": True, "target_hwnd": 20, "target_pid": 120,
                    })
                    assert queued.structuredContent["data"]["status"] == "queued"
                    ticket = queued.structuredContent["data"]["queue"]["token"]
                    claim = await b.call_tool("control_lease_acquire", {"claim_token": ticket})
                    assert claim.structuredContent["data"]["status"] == "busy"
                    denied = await b.call_tool("tap", {"key": "x"})
                    assert denied.structuredContent["error"] == "desktop_busy"
                    # The watchdog's HTTP probe reaches the protocol, but its
                    # runtime identity call needs the outstanding desktop slot.
                    assert "server_info" in {tool.name for tool in (await a.list_tools()).tools}
                    health = await a.call_tool("server_info", {})
                    assert health.structuredContent["error"] == "desktop_busy"
                    cancelled = await b.call_tool("control_lease_acquire", {"cancel_token": ticket})
                    assert cancelled.structuredContent["data"]["status"] == "cancelled"
                    assert not capture.done()
            finally:
                release.set()
                result = await asyncio.wait_for(capture, 3)
            assert result.structuredContent["status"] == "ok"
            queued = await b.call_tool("control_lease_acquire", {
                "enqueue": True, "target_hwnd": 20, "target_pid": 120,
            })
            claim = await b.call_tool("control_lease_acquire", {
                "claim_token": queued.structuredContent["data"]["queue"]["token"],
            })
            token = claim.structuredContent["data"]["lease"]["token"]
            try:
                # The old HTTP frame depicts HWND 10, not the assigned HWND 20.
                box = {"left": 0, "top": 0, "width": 1, "height": 1}
                refused = await a.call_tool("act_checked", {
                    "frame_id": result.structuredContent["data"]["frame_id"], "control_lease_token": token,
                    "x": 0, "y": 0, "guard": box, "effect": box,
                })
                assert refused.structuredContent["error"] == "target_mismatch"
                assert refused.structuredContent["data"]["input_sent"] is False
            finally:
                released = await b.call_tool("control_lease_release", {"token": token})
                assert released.structuredContent["data"]["status"] == "released"
            status = await b.call_tool("control_lease_status", {})
            assert status.structuredContent["data"]["queue"]["depth"] == 0
            assert status.structuredContent["data"]["control_lease"]["active"] is False

    async def run():
        monkeypatch.setattr(deployment, "_Server", Server)
        desktop_thread = get_ident()
        desktop_loop = asyncio.get_running_loop()
        bounds = {"left": 0, "top": 0, "width": 1, "height": 1}
        context = ToolContext(policy=RuntimePolicy(input_enabled=True), backends={
            "capture": Capture(),
            "active_window": lambda: {"hwnd": 10, "process_id": 110, "process": "fixture",
                                      "title": "fixture", "visible": True, "rect": bounds},
            "windows": Mock(cursor_position=lambda: (0, 0)),
            "display_topology": DisplayTopologyService(enumerate_fn=lambda: {
                "virtual": bounds, "monitors": [{"bounds": (0, 0, 1, 1), "dpi_x": 96, "dpi_y": 96}],
            }),
        })
        server = asyncio.create_task(deployment.serve_dual(
            context, http_port=0, sse_port=0, enabled_extensions=frozenset({"checked"}),
        ))
        try:
            await asyncio.to_thread(lambda: asyncio.run(clients()))
        finally:
            release.set()
            server.cancel()
            with pytest.raises(asyncio.CancelledError):
                await server
        assert loops[0] is not desktop_loop
        assert captures == closes == [desktop_thread]

    asyncio.run(run())


def test_desktop_dispatch_cancels_and_drains_before_reopening_admission():
    from contextvars import ContextVar

    from winact_mcp.server import DesktopDispatch

    owner = ContextVar("test_owner")
    entered, released = Event(), Event()

    async def scenario(dispatch):
        async def hold():
            assert owner.get() == "session-a"
            entered.set()
            try:
                await asyncio.Future()
            finally:
                await asyncio.sleep(0)
                released.set()

        owner.set("session-a")
        call = asyncio.create_task(dispatch.wrap("act_checked", hold)())
        assert await asyncio.to_thread(entered.wait, 2)
        another = dispatch.wrap("act_checked", lambda: "fresh")
        assert (await another()).error == "desktop_busy"
        call.cancel()
        with pytest.raises(asyncio.CancelledError):
            await call
        assert released.is_set()
        assert await another() == "fresh"

    async def run():
        dispatch = DesktopDispatch()
        await asyncio.to_thread(lambda: asyncio.run(scenario(dispatch)))

    asyncio.run(run())


def test_desktop_dispatch_drops_cancelled_call_before_start():
    from winact_mcp.server import DesktopDispatch

    entered, unblock = Event(), Event()
    calls = []

    def block():
        entered.set()
        assert unblock.wait(3)

    async def scenario(dispatch):
        capture = asyncio.create_task(dispatch.wrap("observe", block)())
        try:
            assert await asyncio.to_thread(entered.wait, 2)
            release = dispatch.wrap("stop_all_input", lambda: calls.append("release"))
            pending = asyncio.create_task(release())
            await asyncio.sleep(0)
            pending.cancel()
            await asyncio.sleep(0)
        finally:
            unblock.set()
        await capture
        with pytest.raises(asyncio.CancelledError):
            await pending
        assert calls == []
        await release()
        assert calls == ["release"]

    async def run():
        dispatch = DesktopDispatch()
        await asyncio.to_thread(lambda: asyncio.run(scenario(dispatch)))

    asyncio.run(run())


def test_bind_failure_closes_first_socket_and_context(monkeypatch):
    backend = Mock()
    context = ToolContext(backends={"backend": backend})
    bound_sockets = []
    real_socket = socket.socket

    def capture_socket(*args, **kwargs):
        listener = real_socket(*args, **kwargs)
        bound_sockets.append(listener)
        return listener

    with real_socket() as occupied:
        occupied.bind(("127.0.0.1", 0))
        occupied.listen()
        monkeypatch.setattr(deployment.socket, "socket", capture_socket)
        with pytest.raises(OSError):
            asyncio.run(deployment.serve_dual(context, http_port=0, sse_port=occupied.getsockname()[1]))
    backend.close.assert_called_once_with()
    assert all(listener.fileno() == -1 for listener in bound_sockets)


def test_dual_rejects_remote_binding_and_closes_context():
    backend = Mock()
    with pytest.raises(ValueError, match="remote_http_mode"):
        asyncio.run(deployment.serve_dual(ToolContext(backends={"backend": backend}), host="0.0.0.0"))
    backend.close.assert_called_once_with()


def test_dual_rejects_duplicate_ports():
    with pytest.raises(ValueError, match="ports_must_differ"):
        asyncio.run(deployment.serve_dual(ToolContext(), http_port=8767, sse_port=8767))


def test_listener_failure_stops_sibling_and_releases_tracked_input(monkeypatch):
    from winact_mcp.state.input_state import HeldInputRegistry

    registry = HeldInputRegistry()
    registry.key_down("shift", "sendinput")
    backend = Mock(name="input")
    backend.name = "sendinput"
    context = ToolContext(backends={"input_registry": registry, "input": backend})
    sibling_stopped = []

    class FakeServer:
        count = 0

        def __init__(self, _config):
            self.index = self.count
            type(self).count += 1
            self.should_exit = False
            self.started = True

        async def serve(self, sockets):
            if self.index == 0:
                await asyncio.sleep(.01)
                raise RuntimeError("listener failed")
            while not self.should_exit:
                await asyncio.sleep(.001)
            sibling_stopped.append(True)

    monkeypatch.setattr(deployment, "_Server", FakeServer)
    with pytest.raises(RuntimeError, match="listener failed"):
        asyncio.run(deployment.serve_dual(context, http_port=0, sse_port=0))
    assert sibling_stopped == [True]
    backend.key_up.assert_called_once_with("shift")
    assert registry.snapshot()["counts"]["keys"] == 0
    backend.close.assert_called_once_with()


def test_context_cleanup_closes_borrowed_and_lazy_capture_once():
    from winact_mcp.backends.capture import CaptureBackendSelector, CaptureFrame

    borrowed, owned = Mock(), Mock()
    owned.capture.return_value = CaptureFrame(
        backend="native", width=1, height=1, stride=3,
        pixel_format="RGB8", data=b"123",
    )
    selector = CaptureBackendSelector(
        configured_backend="mss", backends={"mss": borrowed},
        create_backend=lambda _name: owned,
    )
    context = ToolContext(backends={"capture": borrowed, "capture_alias": borrowed, "capture_selector": selector})
    selector.capture(requested_backend="native")
    deployment._close_context(context)
    deployment._close_context(context)
    borrowed.close.assert_called_once_with()
    owned.close.assert_called_once_with()
