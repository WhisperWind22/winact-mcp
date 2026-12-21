"""Dual loopback transport serving one desktop runtime and control state."""

from __future__ import annotations

import asyncio
from contextlib import ExitStack, contextmanager, nullcontext
import logging
import signal
import socket
import threading
from typing import Any, Iterator

import uvicorn

from .config.settings import is_loopback_host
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
        stop_all_input(context, release_common=False)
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
    tasks: list[asyncio.Task[None]] = []
    servers: list[uvicorn.Server] = []
    try:
        if not is_loopback_host(host):
            raise ValueError("remote_http_mode_unsupported_without_auth_tls")
        if http_port == sse_port and http_port != 0:
            raise ValueError("dual_transport_ports_must_differ")
        with ExitStack() as stack:
            listeners = []
            for transport, port in (("streamable-http", http_port), ("sse", sse_port)):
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
                    AppConfig(
                        host=host,
                        port=listener.getsockname()[1],
                        transport=transport,
                        enabled_extensions=enabled_extensions,
                        tool_profile=tool_profile,
                    ),
                    context=context,
                )
                asgi = app.streamable_http_app() if transport == "streamable-http" else app.sse_app()
                servers.append(_Server(uvicorn.Config(
                    asgi, host=host, port=listener.getsockname()[1],
                    log_level="info", timeout_graceful_shutdown=5,
                )))
                listeners.append(listener)
            with _shutdown_signals(servers):
                tasks = [asyncio.create_task(server.serve(sockets=[listener]))
                         for server, listener in zip(servers, listeners)]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                    if any(not server.started for server in servers):
                        raise RuntimeError("dual_transport_startup_failed")
                finally:
                    for server in servers:
                        server.should_exit = True
                    try:
                        await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=7)
                    except (TimeoutError, asyncio.CancelledError):
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
    finally:
        _close_context(context)
