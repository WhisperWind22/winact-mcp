"""Wave 0 lifecycle spike for the installed protected FastMCP SSE transport.

The recorded boundary is
``sse_starlette.sse.EventSourceResponse._listen_for_disconnect``.  The test
drives a real ``http.disconnect`` through ``create_app(...).sse_app()`` and
proves that closing the SSE read stream cancels an in-flight tool coroutine:
``disconnect -> CancelledError -> tool finally -> propagation``.
"""

from __future__ import annotations

import asyncio
import json
import re
from types import SimpleNamespace
from collections.abc import Awaitable, Callable
from typing import Any

from winact_mcp.desktop_dispatch import ActionDisconnectCoordinator, active_action_owner
from winact_mcp.server import AppConfig, create_app
from tests.fixtures.phase3_loopback_fixture import scripted_input_context
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import tool_handlers as input_tool_handlers


def _scope(*, method: str, path: str, query_string: bytes = b"") -> dict[str, Any]:
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "scheme": "http",
        "method": method,
        "path": path,
        "raw_path": path.encode(),
        "query_string": query_string,
        "headers": [
            (b"host", b"127.0.0.1:8767"),
            (b"origin", b"http://127.0.0.1:8767"),
        ],
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8767),
    }


async def _post_json(
    app: Callable[..., Awaitable[None]], *, path: str, payload: dict[str, Any]
) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    body = json.dumps(payload).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict[str, Any]) -> None:
        events.append(message)

    path, _, query = path.partition("?")
    scope = _scope(method="POST", path=path, query_string=query.encode())
    scope["headers"].extend(
        [
            (b"content-type", b"application/json"),
            (b"content-length", str(len(body)).encode()),
        ]
    )
    await app(scope, receive, send)
    return events


async def _run_disconnect_probe(
    *,
    context: ToolContext | None = None,
    on_tool_started: Callable[[], None] | None = None,
    tool_name: str = "sleep",
    tap_events: list[str] | None = None,
) -> tuple[list[str], list[dict[str, Any]]]:
    ordering: list[str] = []
    tool_started = asyncio.Event()
    tool_cancelled = asyncio.Event()

    async def sleep(seconds: float = 0) -> dict[str, str]:
        del seconds
        if on_tool_started is not None:
            on_tool_started()
        tool_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            ordering.append("cancelled")
            tool_cancelled.set()
            raise
        finally:
            ordering.append("finally")

    arguments: dict[str, Any]
    if tap_events is None:
        fastmcp = create_app(AppConfig(), context=context, handlers={tool_name: sleep})
        arguments = {"seconds": 0}
    else:
        assert context is not None
        loop = asyncio.get_running_loop()

        class Keyboard:
            name = "fixture"

            def key_down(self, key: str) -> None:
                tap_events.append("down:" + key)
                assert active_action_owner() is not None
                loop.call_soon_threadsafe(tool_started.set)

            def key_up(self, key: str) -> None:
                tap_events.append("up:" + key)
                loop.call_soon_threadsafe(tool_cancelled.set)

        context.backends["input"] = Keyboard()
        fastmcp = create_app(AppConfig(), context=context, handlers=input_tool_handlers(context))
        arguments = {"key": "shift", "duration_ms": 3000}
    app = fastmcp.sse_app()
    received: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    await received.put({"type": "http.request", "body": b"", "more_body": False})
    sent: list[dict[str, Any]] = []
    endpoint_ready = asyncio.Event()

    async def receive() -> dict[str, Any]:
        return await received.get()

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)
        if message.get(
            "type"
        ) == "http.response.body" and b"session_id=" in message.get("body", b""):
            endpoint_ready.set()

    scope = _scope(method="GET", path="/sse")
    scope["headers"].append((b"accept", b"text/event-stream"))

    async with asyncio.TaskGroup() as task_group:
        task_group.create_task(app(scope, receive, send))
        await asyncio.wait_for(endpoint_ready.wait(), timeout=1)
        sse_body = b"".join(event.get("body", b"") for event in sent)
        match = re.search(rb"session_id=([0-9a-f]+)", sse_body)
        assert match is not None
        message_path = f"/messages/?session_id={match.group(1).decode()}"

        initialize = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "disconnect-probe", "version": "1"},
            },
        }
        initialize_events = await _post_json(app, path=message_path, payload=initialize)
        assert initialize_events[0]["status"] == 202
        initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        assert (await _post_json(app, path=message_path, payload=initialized))[0][
            "status"
        ] == 202
        call = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": tool_name, "arguments": arguments},
        }
        assert (await _post_json(app, path=message_path, payload=call))[0][
            "status"
        ] == 202
        await asyncio.wait_for(tool_started.wait(), timeout=1)
        if tap_events is not None:
            assert tap_events == ["down:shift"]
        await received.put({"type": "http.disconnect"})
        await asyncio.wait_for(tool_cancelled.wait(), timeout=1)

    return ordering, sent


def test_sse_disconnect_listener_cancels_tool_after_finally_without_payload_response() -> (
    None
):
    ordering, sent = asyncio.run(_run_disconnect_probe())

    assert ordering == ["cancelled", "finally"]
    rendered = json.dumps(sent, default=str)
    assert "sleep" not in rendered
    assert '"id":2' not in rendered


def test_sse_disconnect_interrupts_real_tap_before_its_deadline() -> None:
    registry = HeldInputRegistry()
    context = ToolContext(backends={
        "input_registry": registry,
        "active_window": lambda: {"hwnd": 42},
    })
    events: list[str] = []
    _, sent = asyncio.run(_run_disconnect_probe(context=context, tool_name="tap", tap_events=events))
    assert events == ["down:shift", "up:shift"]
    assert registry.snapshot()["counts"] == {"keys": 0, "buttons": 0}
    assert '"id":2' not in json.dumps(sent, default=str)


def test_disconnect_coordinator_releases_only_the_cancelled_owner_with_safe_diagnostics() -> (
    None
):
    class _Backend:
        def __init__(self, *, fail: bool = False) -> None:
            self.fail = fail

        def key_up(self, key: str) -> None:
            if self.fail:
                raise RuntimeError("synthetic text sentinel")

        def mouse_up(self, *, button: str) -> None:
            if self.fail:
                raise RuntimeError("clipboard sentinel")

    registry = HeldInputRegistry()
    registry.key_down("a", "owner-a", owner="owner-a")
    registry.mouse_down("left", "owner-b", owner="owner-b")
    coordinator = ActionDisconnectCoordinator(
        registry=registry,
        backend_resolver=lambda name: _Backend(fail=name == "owner-a"),
    )

    diagnostics = coordinator.release_owner("owner-a")

    assert diagnostics == {
        "status": "partial",
        "released_count": 0,
        "error_types": ["RuntimeError"],
        "error_count": 1,
        "remaining_count": 1,
    }
    assert registry.snapshot(owner="owner-a")["counts"] == {"keys": 1, "buttons": 0}
    assert registry.snapshot(owner="owner-b")["counts"] == {"keys": 0, "buttons": 1}
    rendered = json.dumps(diagnostics)
    assert "synthetic text sentinel" not in rendered
    assert "clipboard sentinel" not in rendered


def test_real_sse_disconnect_releases_the_active_owner_but_not_another_owner() -> None:
    class _Backend:
        name = "fake"

        def __init__(self) -> None:
            self.released: list[str] = []

        def key_down(self, key: str) -> None:
            del key

        def key_up(self, key: str) -> None:
            self.released.append(key)

        def mouse_up(self, *, button: str) -> None:
            self.released.append(button)

    backend = _Backend()
    context = scripted_input_context(backend)
    context.backends["action_engine"]._verify_fn = lambda *_args: {"matched": True}
    # Explicit fixture geometry: production no longer fabricates a Linux display.
    context.backends["action_engine"]._topology = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(generation=1)
    )
    registry = context.backends["input_registry"]
    assert isinstance(registry, HeldInputRegistry)
    owner_b = "owner-b"
    registry.mouse_down("left", "fake", owner=owner_b)
    owners: list[str] = []

    def execute_owner_a_key_down() -> None:
        owner = active_action_owner()
        assert owner is not None
        owners.append(owner)
        result = input_tool_handlers(context)["key_down"]("a")
        assert result.status == "ok"
        assert registry.snapshot(owner=owner)["counts"] == {
            "keys": 1,
            "buttons": 0,
        }

    ordering, sent = asyncio.run(
        _run_disconnect_probe(
            context=context,
            on_tool_started=execute_owner_a_key_down,
            # The blocking MCP handler executes the production key_down tool
            # before awaiting disconnect; it does not register state directly.
            tool_name="sleep",
        )
    )

    assert ordering == ["cancelled", "finally"]
    assert registry.snapshot(owner=owners[0])["counts"] == {"keys": 0, "buttons": 0}
    assert registry.snapshot(owner=owner_b)["counts"] == {"keys": 0, "buttons": 1}
    assert backend.released == ["a"]
    rendered = json.dumps(sent, default=str)
    assert '"id":2' not in rendered
