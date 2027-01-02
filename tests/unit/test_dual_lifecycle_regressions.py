from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from threading import Event

import pytest
from mcp import ClientSession
from mcp.types import CancelledNotification, CancelledNotificationParams, ClientNotification
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client

from winact_mcp import deployment
from winact_mcp.runtime import RuntimePolicy
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext


class Input:
    name = 'test'

    def __init__(self):
        self.down = Event()
        self.events = []
        self.fail_release = False

    def key_down(self, key):
        self.events.append(('down', key))
        self.down.set()

    def key_up(self, key):
        if self.fail_release:
            raise OSError('release failed')
        self.events.append(('up', key))


def context_for(backend):
    window = {'hwnd': 10, 'process_id': 22, 'process': 'fixture', 'title': 'fixture'}
    return ToolContext(policy=RuntimePolicy(input_enabled=True), backends={
        'input': backend, 'input_registry': HeldInputRegistry(), 'control_lease': ControlLeaseManager(),
        'active_window': lambda: window, 'hit_test': lambda *_: {'window': window},
    })


async def clients(servers, stack):
    async with asyncio.timeout(3):
        while len(servers) != 2 or not all(s.started for s in servers):
            await asyncio.sleep(.01)
    h, s = [server.servers[0].sockets[0].getsockname()[1] for server in servers]
    http = await stack.enter_async_context(streamable_http_client(f'http://127.0.0.1:{h}/mcp'))
    sse = await stack.enter_async_context(sse_client(f'http://127.0.0.1:{s}/sse'))
    first = await stack.enter_async_context(ClientSession(*http[:2]))
    second = await stack.enter_async_context(ClientSession(*sse[:2]))
    await first.initialize()
    await second.initialize()
    return first, second


def start(monkeypatch, context, fail=None, **kwargs):
    servers = []
    base = deployment._Server

    class Server(base):
        def __init__(self, config):
            if fail is not None:
                config.timeout_graceful_shutdown = .2
            super().__init__(config)
            self.index = len(servers)
            servers.append(self)

        async def main_loop(self):
            if fail is not None and self.index == 0:
                while not fail.is_set() and not self.should_exit:
                    await asyncio.sleep(.01)
                if fail.is_set():
                    raise RuntimeError('listener lost')
            else:
                await super().main_loop()

    monkeypatch.setattr(deployment, '_Server', Server)
    return asyncio.create_task(deployment.serve_dual(context, http_port=0, sse_port=0, **kwargs)), servers


async def call(client, name, arguments):
    async with asyncio.timeout(2):
        return (await client.call_tool(name, arguments)).structuredContent


@pytest.mark.parametrize('action', ['release', 'release_failed', 'stop', 'batch', 'cancel_batch'])
def test_second_transport_can_stop_hold(monkeypatch, action):
    async def run():
        backend = Input()
        server, servers = start(monkeypatch, context_for(backend))

        async def exercise():
            async with AsyncExitStack() as stack:
                h, s = await clients(servers, stack)
                lease = (await call(h, 'control_lease_acquire', {}))['data']['lease']['token']
                tap = {'key': 'x', 'duration_ms': 5000, 'control_lease_token': lease}
                if action in {'batch', 'cancel_batch'}:
                    client = s if action == 'cancel_batch' else h
                    request_id = client._request_id  # SDK assigns this to the next request in this session.
                    first = asyncio.create_task(client.call_tool('batch', {'stop_on_error': False, 'steps': [
                        {'tool': 'tap', 'args': tap}, {'tool': 'tap', 'args': {**tap, 'key': 'y', 'duration_ms': 0}},
                    ]}))
                else:
                    first = asyncio.create_task(h.call_tool('tap', tap))
                try:
                    assert await asyncio.to_thread(backend.down.wait, 2)
                    if action in {'release', 'release_failed'}:
                        wrong = await call(s, 'control_lease_release', {'token': 'wrong'})
                        assert wrong['data']['status'] != 'released' and not first.done()
                        backend.fail_release = action == 'release_failed'
                        result = await call(s, 'control_lease_release', {'token': lease})
                        if backend.fail_release:
                            assert result['data']['status'] == 'not_released'
                            assert result['data']['reason'] == 'cleanup_incomplete'
                            assert backend.events == [('down', 'x')]
                            backend.fail_release = False
                            result = await call(s, 'control_lease_release', {'token': lease})
                        assert result['data']['status'] == 'released'
                    elif action == 'cancel_batch':
                        await s.send_notification(ClientNotification(CancelledNotification(
                            method='notifications/cancelled',
                            params=CancelledNotificationParams(requestId=request_id),
                        )))
                        # The SDK may return a cancellation error rather than a batch reply.
                        completed, _ = await asyncio.wait([first], timeout=2)
                        assert first in completed
                        await asyncio.gather(first, return_exceptions=True)
                    else:
                        result = await call(s, 'stop_all_input', {'release_common': False})
                        assert result['data']['status'] == 'released'
                    if action != 'cancel_batch':
                        await asyncio.wait_for(first, 2)
                    async with asyncio.timeout(2):
                        while (status := await call(h, 'input_status', {})).get('error') == 'desktop_busy':
                            await asyncio.sleep(.01)
                    assert status['data']['held_inputs']['counts']['keys'] == 0
                    assert backend.events == [('down', 'x'), ('up', 'x')]
                finally:
                    if not first.done():
                        first.cancel()
                        await asyncio.gather(first, return_exceptions=True)
        try:
            await asyncio.to_thread(lambda: asyncio.run(exercise()))
        finally:
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize('emergency', ['stop_all_input', 'control_lease_release'])
def test_blocked_observe_reports_pending_then_releases_on_desktop(monkeypatch, emergency):
    from winact_mcp.backends.capture import CaptureFrame
    from winact_mcp.core.display_topology import DisplayTopologyService

    entered, unblock = Event(), Event()

    class Capture:
        def capture(self, **_):
            entered.set()
            assert unblock.wait(4)
            return CaptureFrame('mss', 1, 1, 3, 'RGB8', bytes(3))

    async def run():
        backend = Input()
        context = context_for(backend)
        bounds = {'left': 0, 'top': 0, 'width': 1, 'height': 1}
        context.backends.update(
            capture=Capture(), windows=type('Windows', (), {'cursor_position': lambda _: (0, 0)})(),
            active_window=lambda: {'hwnd': 10, 'process_id': 22, 'process': 'fixture', 'title': 'fixture',
                                   'rect': bounds, 'visible': True},
            display_topology=DisplayTopologyService(enumerate_fn=lambda: {
                'virtual': bounds, 'monitors': [{'bounds': (0, 0, 1, 1), 'dpi_x': 96, 'dpi_y': 96}],
            }),
        )
        server, servers = start(monkeypatch, context, enabled_extensions=frozenset({'checked'}))

        async def exercise():
            async with AsyncExitStack() as stack:
                h, s = await clients(servers, stack)
                token = (await call(h, 'control_lease_acquire', {}))['data']['lease']['token']
                pressed = await call(h, 'key_down', {'key': 'x', 'control_lease_token': token})
                assert pressed['status'] == 'ok'
                capture = asyncio.create_task(h.call_tool('observe', {'hwnd': 10, 'capture_mode': 'id_only'}))
                try:
                    assert await asyncio.to_thread(entered.wait, 2)
                    args = {'token': token} if emergency == 'control_lease_release' else {'release_common': False}
                    result = await call(s, emergency, args)
                    assert result['error'] == 'desktop_cleanup_pending'
                    assert backend.events == [('down', 'x')]
                    assert (await call(s, 'tap', {'key': 'y'}))['error'] == 'desktop_busy'
                finally:
                    unblock.set()
                    await asyncio.wait_for(capture, 2)
                async with asyncio.timeout(2):
                    while (status := await call(s, 'input_status', {})).get('error') == 'desktop_busy':
                        await asyncio.sleep(.01)
                assert status['data']['held_inputs']['counts']['keys'] == 0
                assert backend.events == [('down', 'x'), ('up', 'x')]
        try:
            await asyncio.to_thread(lambda: asyncio.run(exercise()))
        finally:
            unblock.set()
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)

    asyncio.run(run())


def test_admitted_force_release_does_not_release_replacement_generation():
    from winact_mcp.desktop_dispatch import DesktopDispatch
    from winact_mcp.tools.input import control_lease_release

    async def run():
        context = ToolContext(backends={'control_lease': ControlLeaseManager()})
        manager = context.backends['control_lease']
        old = manager.acquire(owner='first', ttl_ms=30_000)['lease']
        dispatch = DesktopDispatch(context)

        async def clients_run():
            entered, proceed = Event(), Event()

            def replace():
                entered.set()
                assert proceed.wait(3)
                assert manager.release(token=old['token'])['released']
                assert manager.acquire(owner='second', ttl_ms=30_000)['acquired']

            active = asyncio.create_task(dispatch.wrap('observe', replace)())
            assert await asyncio.to_thread(entered.wait, 2)
            release = dispatch.wrap('control_lease_release', lambda **kw: control_lease_release(context, **kw))
            try:
                result = await release(force=True)
                assert result.error == 'desktop_cleanup_pending'
            finally:
                proceed.set()
                await active
            async with asyncio.timeout(2):
                status = dispatch.wrap('input_status', lambda: manager.status())
                while not isinstance(current := await status(), dict):
                    await asyncio.sleep(.01)
            assert current['lease']['owner'] == 'second'

        await asyncio.to_thread(lambda: asyncio.run(clients_run()))

    asyncio.run(run())


def test_lost_listener_stops_inflight_batch_without_replaying_input(monkeypatch):
    async def run():
        backend = Input()
        failure = Event()
        server, servers = start(monkeypatch, context_for(backend), fail=failure)

        async def exercise():
            async with AsyncExitStack() as stack:
                _, s = await clients(servers, stack)
                tap = {'key': 'x', 'duration_ms': 5000}
                batch = asyncio.create_task(s.call_tool('batch', {'stop_on_error': False, 'steps': [
                    {'tool': 'tap', 'args': tap}, {'tool': 'tap', 'args': {'key': 'y'}},
                ]}))
                try:
                    assert await asyncio.to_thread(backend.down.wait, 2)
                    failure.set()
                finally:
                    await asyncio.gather(batch, return_exceptions=True)

        client = asyncio.create_task(asyncio.to_thread(lambda: asyncio.run(exercise())))
        try:
            with pytest.raises(RuntimeError, match='listener lost'):
                await asyncio.wait_for(asyncio.shield(server), 3)
            await asyncio.wait_for(client, 2)
            assert backend.events == [('down', 'x'), ('up', 'x')]
        finally:
            if not server.done():
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)
            await asyncio.gather(client, return_exceptions=True)

    asyncio.run(run())


@pytest.mark.parametrize('failed_release', [False, True])
def test_listener_failure_drains_and_reports_cleanup(monkeypatch, caplog, failed_release):
    async def run():
        backend = Input()
        backend.fail_release = failed_release
        context = context_for(backend)
        failure = Event()
        server, servers = start(monkeypatch, context, fail=failure)
        try:
            async with AsyncExitStack() as stack:
                _, s = await clients(servers, stack)
                assert (await call(s, 'key_down', {'key': 'x'}))['status'] == 'ok'
                failure.set()
                with pytest.raises(RuntimeError, match='listener lost'):
                    await asyncio.wait_for(server, 3)
                assert all(not listener.servers[0].is_serving() for listener in servers)
                assert context.backends['input_registry'].snapshot()['counts']['keys'] == int(failed_release)
                assert [('down', 'x')] + ([] if failed_release else [('up', 'x')]) == backend.events
                assert ('Held-input shutdown cleanup incomplete' in caplog.text) == failed_release
        finally:
            if not server.done():
                server.cancel()
                await asyncio.gather(server, return_exceptions=True)

    asyncio.run(run())
