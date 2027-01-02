"""Dual loopback transport serving one desktop runtime and control state."""

from __future__ import annotations

import asyncio
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, nullcontext, suppress
from dataclasses import replace
import logging
import signal
import socket
import threading
from typing import Any, Callable, Iterator

import uvicorn

from .config.settings import is_loopback_host
from .desktop_dispatch import DesktopDispatch
from .server import AppConfig, create_app
from .tools.context import ToolContext

_LOG = logging.getLogger(__name__)


class _Server(uvicorn.Server):
    # The launcher owns one signal handler for both listeners.
    def capture_signals(self) -> Any:
        return nullcontext()


@contextmanager
def _shutdown_signals(servers: list[uvicorn.Server]) -> Iterator[None]:
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def stop(_number: int, _frame: Any) -> None:
        for server in servers:
            server.should_exit = True

    previous = {number: signal.signal(number, stop) for number in (signal.SIGINT, signal.SIGTERM)}
    try:
        yield
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _close_context(context: ToolContext) -> None:
    from .tools.input import stop_all_input
    from .state.control_state import ControlLeaseManager

    seen: set[int] = set()
    if context.backends.setdefault("_closed_backend_ids", seen) is not seen:
        return
    lease = context.backends.get("control_lease")
    if isinstance(lease, ControlLeaseManager):
        # Stop idle cleanup before the final release sweep and backend disposal.
        seen.add(id(lease))
        try:
            lease.close()
        except Exception as exc:
            _LOG.error("Control lease shutdown cleanup failed (%s)", type(exc).__name__)

    try:
        result = stop_all_input(context, release_common=False).data
        remaining = sum(result["held_after"]["counts"].values())
        if remaining or result["release_error_count"]:
            _LOG.error("Held-input shutdown cleanup incomplete: remaining=%d errors=%d",
                       remaining, result["release_error_count"])
    except Exception as exc:
        _LOG.error("Held-input shutdown cleanup failed (%s)", type(exc).__name__)
    for backend in list(context.backends.values()):
        if id(backend) in seen:
            continue
        seen.add(id(backend))
        close = getattr(backend, "close", None)
        if callable(close):
            try:
                close()
            except Exception as exc:
                _LOG.error("Backend shutdown cleanup failed (%s)", type(exc).__name__)


async def _serve_listeners(
    servers: list[uvicorn.Server], listeners: list[socket.socket], desktop: DesktopDispatch,
) -> None:
    tasks = [asyncio.create_task(server.serve(sockets=[listener]))
             for server, listener in zip(servers, listeners)]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
        if any(not server.started for server in servers):
            raise RuntimeError("dual_transport_startup_failed")
    finally:
        desktop.stop_admission()
        for server in servers:
            server.should_exit = True
            for listener in getattr(server, "servers", ()):
                listener.close()
        _, pending = await asyncio.wait(tasks, timeout=7)
        if pending:
            _LOG.warning("Dual listener grace period expired; closing listeners")
            for task in pending:
                task.cancel()
        for task in tasks:
            if task.done() and not task.cancelled():
                task.exception()


async def _drain_context(context: ToolContext, desktop: DesktopDispatch) -> None:
    cleanup = asyncio.create_task(desktop.drain())
    cancelled = False
    while not cleanup.done():
        try:
            await asyncio.shield(cleanup)
        except asyncio.CancelledError:
            cancelled = True
    cleanup.result()
    _close_context(context)
    if cancelled:
        raise asyncio.CancelledError


async def serve_single(context: ToolContext, config: AppConfig) -> None:
    """Keep desktop resources on the caller thread for every CLI transport."""
    if config.transport != "stdio":
        await _serve_http(context, (config,))
        return

    desktop = DesktopDispatch(context)
    stop_network: Future[Callable[[], None]] = Future()

    def run_network() -> None:
        async def serve() -> None:
            loop = asyncio.get_running_loop()
            task = asyncio.current_task()
            assert task is not None
            def stop() -> None:
                loop.call_soon_threadsafe(task.cancel)

            stop_network.set_result(stop)
            try:
                app = create_app(config, context=context, desktop=desktop)
                await app.run_stdio_async()
            finally:
                desktop.stop_admission()
        asyncio.run(serve())

    try:
        network = asyncio.create_task(asyncio.to_thread(run_network))
        try:
            await asyncio.shield(network)
        except asyncio.CancelledError:
            with suppress(RuntimeError):
                stop = await asyncio.wrap_future(stop_network)
                stop()
            await asyncio.gather(network, return_exceptions=True)
            raise
    finally:
        await _drain_context(context, desktop)


async def serve_dual(
    context: ToolContext,
    *,
    host: str = "127.0.0.1",
    http_port: int = 8767,
    sse_port: int = 8766,
    enabled_extensions: frozenset[str] = frozenset(),
    tool_profile: str = "full",
) -> None:
    """Own both listeners and dispose the shared desktop context on every exit.

    Both sockets are reserved before either transport starts. A failed listener
    stops its sibling; cancellation waits for bounded graceful ASGI shutdown.
    The production CLI acquires desktop ownership before composing this context.
    Direct callers supplying their own context own that admission decision.
    """
    await _serve_http(context, tuple(
        AppConfig(host=host, port=port, transport=transport, enabled_extensions=enabled_extensions, tool_profile=tool_profile)
        for transport, port in (("streamable-http", http_port), ("sse", sse_port))
    ))


async def _serve_http(context: ToolContext, configs: tuple[AppConfig, ...]) -> None:
    servers: list[uvicorn.Server] = []
    desktop = DesktopDispatch(context)
    try:
        if any(not is_loopback_host(config.host) for config in configs):
            raise ValueError("remote_http_mode_unsupported_without_auth_tls")
        fixed = [config.port for config in configs if config.port]
        if len(set(fixed)) != len(fixed):
            raise ValueError("dual_transport_ports_must_differ")
        with ExitStack() as stack:
            listeners = []
            for config in configs:
                host, port, transport = config.host, config.port, config.transport
                family = socket.AF_INET6 if ":" in host else socket.AF_INET
                listener = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
                # Windows exclusive binding prevents another process sharing the
                # elevated endpoint. Never enable SO_REUSEADDR on Windows.
                if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                    listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                listener.bind((host, port))
                listener.listen(128)
                listener.setblocking(False)
                app = create_app(
                    replace(config, port=listener.getsockname()[1]),
                    context=context,
                    desktop=desktop,
                )
                asgi = app.streamable_http_app() if transport == "streamable-http" else app.sse_app()
                servers.append(_Server(uvicorn.Config(
                    asgi, host=host, port=listener.getsockname()[1],
                    log_level="info", timeout_graceful_shutdown=5,
                )))
                listeners.append(listener)
            # Keep creation, use and disposal of MSS/Win32 capture on the
            # caller's desktop thread; both HTTP listeners share one I/O loop.
            with _shutdown_signals(servers):
                def run_network() -> None:
                    asyncio.run(_serve_listeners(servers, listeners, desktop))

                network = asyncio.create_task(asyncio.to_thread(run_network))
                try:
                    await asyncio.shield(network)
                except asyncio.CancelledError:
                    for server in servers:
                        server.should_exit = True
                    while not network.done():
                        try:
                            await asyncio.shield(network)
                        except asyncio.CancelledError:
                            continue
                        except Exception:
                            break
                    if not network.cancelled():
                        network.exception()
                    raise
    finally:
        # A native call cannot be interrupted safely. Network admission is
        # closed, but its desktop thread must return before disposing resources.
        await _drain_context(context, desktop)
