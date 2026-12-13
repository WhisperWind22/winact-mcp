from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
import socket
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
