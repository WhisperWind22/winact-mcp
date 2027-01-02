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
from winact_mcp.desktop_dispatch import DesktopDispatch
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
                    busy = (await b.call_tool("control_lease_acquire", {})).structuredContent["data"]
                    assert busy["status"] == "busy" and "enqueue" in busy["guidance"]
                    queued = await b.call_tool("control_lease_acquire", {
                        "enqueue": True, "target_hwnd": 20, "target_pid": 120,
                    })
                    assert queued.structuredContent["data"]["status"] == "queued"
                    ticket = queued.structuredContent["data"]["queue"]["token"]
                    claim = await b.call_tool("control_lease_acquire", {"claim_token": ticket})
                    assert claim.structuredContent["data"]["status"] == "busy"
                    assert "guidance" not in claim.structuredContent["data"]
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


@pytest.mark.parametrize("denial", [None, "policy_denied", "control_lease_required"])
def test_desktop_dispatch_serializes_live_results_and_rechecks_authorization(denial):
    from winact_mcp.tools.checked_operations import OperationTools
    from winact_mcp.tools.checked_session import CheckedSession

    async def run():
        policy = Mock()
        policy.allow_tool.return_value = True
        context = ToolContext(policy=policy)
        checked = CheckedSession(context)
        operations = OperationTools(checked)
        try:
            token = checked.lease.acquire(owner="scan", ttl_ms=10_000)["lease"]["token"]
            scan = checked.scans.begin("frame", token, "inspect_many", 49)
            scan.texts.update((f"text:{i}", f"item {i}") for i in range(49))
            pages = [list(scan.texts)[i:i + 20] for i in (0, 20, 40)]
            entered, release = asyncio.Event(), asyncio.Event()
            active = False
            delivered = []

            async def read(**kwargs):
                nonlocal active
                assert not active
                active = True
                try:
                    delivered.append(kwargs["refs"][0])
                    result = operations.operation_results(**kwargs)
                    if kwargs["refs"] == pages[0]:
                        entered.set()
                        await release.wait()
                    # Expose overlap even on the queued pages.
                    await asyncio.sleep(0)
                    return result
                finally:
                    active = False

            results = DesktopDispatch(context).wrap("operation_results", read)
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                def page(refs):
                    return tasks.create_task(results(frame_id=scan.frame_id, refs=refs, control_lease_token=token))

                first = page(pages[0])
                await entered.wait()
                pending = [page(refs) for refs in pages[1:]]
                await asyncio.sleep(0)
                assert all(not call.done() for call in pending)
                if denial == "policy_denied":
                    policy.allow_tool.side_effect = lambda name, _: name != "get_clipboard"
                elif denial == "control_lease_required":
                    assert checked.lease.release(token=token)["released"]
                release.set()
                for call, refs in zip([first, *pending], pages, strict=True):
                    result = await call
                    if call is not first and denial is not None:
                        assert result.error == denial
                    else:
                        assert [row["text_ref"] for row in result.data["results"]] == refs
            assert sorted(delivered) == sorted(refs[0] for refs in pages)
        finally:
            checked.lease.close()

    asyncio.run(run())


@pytest.mark.parametrize("interrupt", ["cancel", "timeout"])
def test_desktop_dispatch_reclaims_bounded_live_results_backlog(monkeypatch, interrupt):
    monkeypatch.setattr(DesktopDispatch, "_MAX_RESULTS_WAITERS", 1)

    async def run():
        dispatch = DesktopDispatch()
        entered, release = asyncio.Event(), asyncio.Event()
        delivered = []

        async def read(*, frame_id, offset):
            delivered.append(offset)
            if offset == 0:
                entered.set()
                await release.wait()
            return offset

        results = dispatch.wrap("operation_results", read)
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(results(frame_id="frame", offset=0))
            await entered.wait()
            if interrupt == "timeout":
                monkeypatch.setattr(dispatch, "_RESULTS_WAIT_SECONDS", 0)
            pending = tasks.create_task(results(frame_id="frame", offset=20))
            await asyncio.sleep(0)
            if interrupt == "cancel":
                assert not pending.done()
                assert (await results(frame_id="frame", offset=40)).error == "desktop_busy"
                pending.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await pending
            else:
                assert (await pending).error == "desktop_busy"
                monkeypatch.delattr(dispatch, "_RESULTS_WAIT_SECONDS")
            assert not first.done()
            fresh = tasks.create_task(results(frame_id="frame", offset=60))
            await asyncio.sleep(0)
            release.set()
            assert await fresh == 60
        assert delivered == [0, 60]

    asyncio.run(run())


@pytest.mark.parametrize("interrupt, error", [("recovery", "desktop_busy"), ("shutdown", "desktop_stopping")])
def test_desktop_dispatch_wakes_live_results_waiter_before_blocker_drains(monkeypatch, interrupt, error):
    monkeypatch.setattr(DesktopDispatch, "_RESULTS_WAIT_SECONDS", 10)

    async def run():
        dispatch = DesktopDispatch()
        entered, release = asyncio.Event(), asyncio.Event()

        async def read(*, frame_id):
            assert frame_id == "first"
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                # Model desktop work that must still drain after interruption.
                await release.wait()
            return "first"

        results = dispatch.wrap("operation_results", read)
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            first = tasks.create_task(results(frame_id="first"))
            await entered.wait()
            try:
                pending = tasks.create_task(results(frame_id="queued"))
                await asyncio.sleep(0)
                assert not pending.done()
                if interrupt == "shutdown":
                    dispatch.stop_admission()
                else:
                    recover = dispatch.wrap("stop_all_input", lambda: "released")
                    recovery = tasks.create_task(recover())
                assert (await pending).error == error
                assert (await results(frame_id="new")).error == error
                assert not first.done()
            finally:
                release.set()
            if interrupt == "recovery":
                assert await recovery == "released"

    asyncio.run(run())


@pytest.mark.parametrize("blocker", ["tap", "operation_status", "archive", "export", "overtaking_control"])
def test_desktop_dispatch_does_not_wait_on_other_work(monkeypatch, blocker):
    monkeypatch.setattr(DesktopDispatch, "_RESULTS_WAIT_SECONDS", 10)

    async def run():
        dispatch = DesktopDispatch()
        entered, hand_off, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def hold(**kwargs):
            entered.set()
            await release.wait()

        def unexpected(**kwargs):
            pytest.fail("busy request must not reach its handler")

        results = dispatch.wrap("operation_results", unexpected)
        control = dispatch.wrap("operation_status", hold)

        async def first_then_control():
            async def first_page(**kwargs):
                entered.set()
                await hand_off.wait()

            await dispatch.wrap("operation_results", first_page)(frame_id="frame")
            # Claim the now-free slot before the woken results waiter runs.
            await control()

        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            if blocker == "overtaking_control":
                tasks.create_task(first_then_control())
            elif blocker in {"archive", "export"}:
                tasks.create_task(dispatch.wrap("operation_results", hold)(
                    operation_id="archived", export_json=blocker == "export"))
            else:
                tasks.create_task(dispatch.wrap(blocker, hold)())
            await entered.wait()
            pending = tasks.create_task(results(frame_id="frame"))
            if blocker == "overtaking_control":
                await asyncio.sleep(0)
                assert not pending.done()
                hand_off.set()
            assert (await pending).error == "desktop_busy"
            release.set()

    asyncio.run(run())


def test_desktop_dispatch_does_not_queue_archive_or_other_control_behind_live_results(monkeypatch):
    monkeypatch.setattr(DesktopDispatch, "_RESULTS_WAIT_SECONDS", 10)

    async def run():
        dispatch = DesktopDispatch()
        entered, release = asyncio.Event(), asyncio.Event()

        async def hold(**kwargs):
            entered.set()
            await release.wait()

        def unexpected(**kwargs):
            pytest.fail("busy request must not reach its handler")

        results = dispatch.wrap("operation_results", unexpected)
        status = dispatch.wrap("operation_status", unexpected)
        async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
            tasks.create_task(dispatch.wrap("operation_results", hold)(frame_id="frame"))
            await entered.wait()
            assert (await results(operation_id="archived")).error == "desktop_busy"
            assert (await results(operation_id="archived", export_json=True)).error == "desktop_busy"
            assert (await status()).error == "desktop_busy"
            release.set()

    asyncio.run(run())


@pytest.mark.parametrize("transport", ["stdio", "streamable-http", "sse"])
@pytest.mark.parametrize("failure", [None, "create", "run"])
def test_single_transport_releases_input_after_serving_or_failure(monkeypatch, transport, failure):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from winact_mcp.server import AppConfig
    from winact_mcp.state.input_state import HeldInputRegistry

    registry = HeldInputRegistry()
    registry.key_down("shift", "sendinput")
    desktop_thread = get_ident()
    closes = []
    backend = Mock(close=lambda: closes.append(get_ident()))
    backend.name = "sendinput"
    context = ToolContext(backends={"input_registry": registry, "input": backend})
    config = AppConfig(host="::1", port=9123, transport=transport)
    app = Mock(run_stdio_async=AsyncMock())
    create = Mock(return_value=app)
    listener = MagicMock(close=Mock(return_value=None))
    listener.__enter__.return_value = listener
    listener.__exit__.side_effect = lambda *_: listener.close()
    listener.getsockname.return_value = ("::1", config.port, 0, 0)
    sock = Mock(return_value=listener)
    asgi_server = SimpleNamespace(serve=AsyncMock(), should_exit=False, started=True)
    make_server = Mock(return_value=asgi_server)
    if failure == "create":
        create.side_effect = RuntimeError("startup failed")
    elif failure == "run":
        runner = app.run_stdio_async if transport == "stdio" else asgi_server.serve
        runner.side_effect = RuntimeError("listener failed")
    monkeypatch.setattr(deployment, "create_app", create)
    monkeypatch.setattr(deployment, "_Server", make_server)
    monkeypatch.setattr(deployment, "socket", SimpleNamespace(
        socket=sock, AF_INET=socket.AF_INET, AF_INET6=socket.AF_INET6, SOCK_STREAM=socket.SOCK_STREAM,
    ))

    async def run():
        async with asyncio.timeout(3):
            if failure is None:
                await deployment.serve_single(context, config)
            else:
                with pytest.raises(RuntimeError, match="startup failed" if failure == "create" else "listener failed"):
                    await deployment.serve_single(context, config)

    asyncio.run(run())
    create.assert_called_once()
    assert create.call_args.args == (config,)
    assert create.call_args.kwargs["context"] is context
    if transport == "stdio":
        sock.assert_not_called()
        make_server.assert_not_called()
        if failure != "create":
            app.run_stdio_async.assert_awaited_once_with()
    else:
        sock.assert_called_once_with(socket.AF_INET6, socket.SOCK_STREAM)
        listener.bind.assert_called_once_with(("::1", 9123))
        listener.listen.assert_called_once_with(128)
        listener.close.assert_called_once_with()
        app.run_stdio_async.assert_not_awaited()
        if failure != "create":
            asgi = app.streamable_http_app if transport == "streamable-http" else app.sse_app
            asgi.assert_called_once_with()
            asgi_server.serve.assert_awaited_once_with(sockets=[listener])
    backend.key_up.assert_called_once_with("shift")
    assert registry.snapshot()["counts"]["keys"] == 0
    assert closes == [desktop_thread]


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
