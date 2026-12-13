"""Integration contracts for the test-only Phase 3 loopback fixture."""

from __future__ import annotations

from collections.abc import Iterator
import copy
import socket
from threading import Thread
import time
from typing import Any

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
import pytest
from uvicorn import Config, Server

from tests.fixtures.phase3_loopback_fixture import (
    FIXTURE_VERSION,
    SCENARIOS,
    Phase3LoopbackFixture,
)
from winact_mcp.registry import exposed_specs
from winact_mcp.runtime import RuntimeConfig
from winact_mcp.server import create_app


@pytest.fixture
def fixture_server() -> Phase3LoopbackFixture:
    return Phase3LoopbackFixture(
        fixture_token="test-only-opaque-token",
        server_transport="http://127.0.0.1:9876/mcp",
    )


class _HttpFixture(Phase3LoopbackFixture):
    async def _call_public_mcp_tool(
        self, tool: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        async with httpx.AsyncClient(trust_env=False, timeout=5) as client:
            async with streamable_http_client(
                self.server_transport, http_client=client
            ) as (reader, writer, _):
                async with ClientSession(reader, writer) as session:
                    await session.initialize()
                    result = await session.call_tool(tool, arguments)
                    self.mcp_calls.append(tool)
                    return dict(result.structuredContent or {})


@pytest.fixture
def http_server() -> Iterator[Phase3LoopbackFixture]:
    # Keep the OS-assigned port reserved until Uvicorn takes over the socket.
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        host, port = listener.getsockname()
        fixture = _HttpFixture(
            fixture_token="test-only-opaque-token",
            server_transport=f"http://{host}:{port}/mcp",
        )
        server = Server(Config(
            fixture.app.streamable_http_app(), host=host, port=port, log_level="error"
        ))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 5
            while not server.started:
                if not thread.is_alive() or time.monotonic() >= deadline:
                    pytest.fail("Phase 3 MCP HTTP server did not start")
                thread.join(timeout=0.01)
            yield fixture
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            assert not thread.is_alive(), "Phase 3 MCP HTTP server did not stop"


def test_fixture_health_and_all_scenarios_are_bounded_and_reach_real_mcp(
    fixture_server: Phase3LoopbackFixture,
) -> None:
    _check_scenarios(fixture_server, "http://127.0.0.1:9876/mcp")


def test_all_scenarios_over_streamable_http(http_server: Phase3LoopbackFixture) -> None:
    _check_scenarios(http_server, http_server.server_transport)
    assert http_server.other_owner_snapshot == {"keys": 0, "buttons": 1}


def _check_scenarios(fixture_server: Phase3LoopbackFixture, endpoint: str) -> None:
    assert fixture_server.handle_control(
        method="GET", path="/phase3-fixture/v1/health", peer_host="127.0.0.1"
    ) == {
        "version": FIXTURE_VERSION,
        "ready": True,
        "server_transport": endpoint,
        "delivery_mode": "simulated",
    }

    expected_receipts = {
        "drag_left_60hz": ("COMPLETED", 4, 4),
        "unicode_bmp_utf16": ("COMPLETED", 2, 2),
        "unicode_supplementary_utf16": ("COMPLETED", 4, 4),
        "partial_delivery": ("INPUT_PARTIAL", 4, 2),
        "zero_delivery_target_higher": ("UIPI_DENIED", 2, 0),
        "cleanup_after_partial": ("INPUT_PARTIAL", 3, 2),
    }
    for scenario in SCENARIOS:
        response = fixture_server.handle_control(
            method="POST",
            path="/phase3-fixture/v1/run",
            peer_host="::1",
            payload={
                "version": FIXTURE_VERSION,
                "token": "test-only-opaque-token",
                "scenario": scenario,
            },
        )
        status, requested, inserted = expected_receipts[scenario]
        assert response["receipt"] == {
            "status": status,
            "requested_count": requested,
            "inserted_count": inserted,
        }
        assert set(response) == {
            "version",
            "scenario",
            "receipt",
            "integrity",
            "cadence",
            "cleanup",
        }

    assert fixture_server.mcp_calls == [
        "drag",
        "type_text",
        "type_text",
        "type_text",
        "type_text",
        "drag",
    ]


@pytest.mark.parametrize(
    ("peer_host", "payload"),
    [
        ("192.0.2.1", {"version": FIXTURE_VERSION, "token": "test-only-opaque-token", "scenario": "drag_left_60hz"}),
        ("127.0.0.1", {"version": FIXTURE_VERSION, "token": "wrong", "scenario": "drag_left_60hz"}),
        ("127.0.0.1", {"version": FIXTURE_VERSION, "token": "test-only-opaque-token", "scenario": "unknown"}),
        ("127.0.0.1", {"version": FIXTURE_VERSION, "token": "test-only-opaque-token", "scenario": "drag_left_60hz", "extra": True}),
    ],
)
def test_fixture_control_rejects_non_loopback_and_untrusted_requests(
    fixture_server: Phase3LoopbackFixture, peer_host: str, payload: dict[str, object]
) -> None:
    with pytest.raises(ValueError):
        fixture_server.handle_control(
            method="POST",
            path="/phase3-fixture/v1/run",
            peer_host=peer_host,
            payload=payload,
        )


def test_partial_cleanup_is_owner_scoped_and_uses_fixed_public_drag_call(
    fixture_server: Phase3LoopbackFixture,
) -> None:
    response = fixture_server.run_scenario("cleanup_after_partial")
    assert response["receipt"] == {
        "status": "INPUT_PARTIAL",
        "requested_count": 3,
        "inserted_count": 2,
    }
    assert response["cleanup"] == {
        "owner_scope": "action",
        "status": "ok",
        "attempted_count": 1,
        "released_count": 1,
        "remaining_count": 0,
    }
    assert fixture_server.last_tool_arguments == {
        "start_x": 100,
        "start_y": 100,
        "end_x": 101,
        "end_y": 100,
        "button": "left",
        "duration": 0.0,
        "activate": False,
        "dry_run": False,
        "hold_before": 0.0,
        "hold_after": 0.0,
        "move_steps": 1,
        "fail_on_mismatch": False,
    }
    assert fixture_server.other_owner_snapshot == {"keys": 0, "buttons": 1}


def test_fixture_is_absent_from_production_registry_and_runtime_configuration() -> None:
    assert all("fixture" not in spec.name for spec in exposed_specs())
    assert "fixture" not in RuntimeConfig.__dataclass_fields__
    app = create_app()
    assert "fixture" not in " ".join(app._tool_manager._tools)  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "mutate",
    [
        lambda receipt: receipt.update(status="COMPLETED"),
        lambda receipt: receipt["delivery"].update(requested=99),
        lambda receipt: receipt["delivery"].update(inserted=99),
        lambda receipt: receipt["integrity"].update(verdict="unknown"),
        lambda receipt: receipt["cadence"].update(hz=30),
        lambda receipt: receipt["cleanup"].update(remaining_count=1),
    ],
)
def test_bounded_response_rejects_mutated_captured_production_result(
    fixture_server: Phase3LoopbackFixture, mutate
) -> None:
    fixture_server.run_scenario("zero_delivery_target_higher")
    assert fixture_server.last_production_result is not None
    result = copy.deepcopy(fixture_server.last_production_result)
    mutate(result["data"]["action_receipt"])

    with pytest.raises(RuntimeError, match="fixture_public_"):
        Phase3LoopbackFixture._bounded_response(
            "zero_delivery_target_higher", result
        )
