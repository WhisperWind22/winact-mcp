"""Test-only, loopback-only evidence fixture for the Phase 3 Windows gate.

This module deliberately lives below ``tests``.  It is never imported by the
runtime, registry, package entry point, or production server configuration.
"""

from __future__ import annotations

import argparse
import asyncio
from collections import deque
import copy
from dataclasses import dataclass
import ipaddress
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Thread
from typing import Any
from urllib.parse import urlparse

from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.backends.desktop_security import evaluate_input_state
from winact_mcp.core.action_engine import ActionDeliveryError
from winact_mcp.core.display_topology import DisplayTopologyService
from winact_mcp.runtime import RuntimeConfig, RuntimePolicy, build_tool_context
from winact_mcp.server import AppConfig, create_app
from winact_mcp.state.input_state import HeldInputRegistry


FIXTURE_VERSION = "phase3-fixture/v1"
SCENARIOS = (
    "drag_left_60hz",
    "unicode_bmp_utf16",
    "unicode_supplementary_utf16",
    "partial_delivery",
    "zero_delivery_target_higher",
    "cleanup_after_partial",
)
_CONTROL_HEALTH = "/phase3-fixture/v1/health"
_CONTROL_RUN = "/phase3-fixture/v1/run"
_CLEANUP_OK = {
    "owner_scope": "action",
    "status": "ok",
    "attempted_count": 0,
    "released_count": 0,
    "remaining_count": 0,
}
_EXPECTED_RECEIPTS = {
    "drag_left_60hz": ("COMPLETED", 4, 4),
    "unicode_bmp_utf16": ("COMPLETED", 2, 2),
    "unicode_supplementary_utf16": ("COMPLETED", 4, 4),
    "partial_delivery": ("INPUT_PARTIAL", 4, 2),
    "zero_delivery_target_higher": ("UIPI_DENIED", 2, 0),
    "cleanup_after_partial": ("INPUT_PARTIAL", 3, 2),
}
_FIXED_CLEANUP_DRAG_ARGS = {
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


def _is_loopback_host(value: str) -> bool:
    try:
        return ipaddress.ip_address(str(value)).is_loopback
    except ValueError:
        return str(value).strip().casefold() == "localhost"


def _is_loopback_url(value: str) -> bool:
    parsed = urlparse(value)
    return parsed.scheme == "http" and bool(parsed.port) and _is_loopback_host(
        parsed.hostname or ""
    )


@dataclass(frozen=True, slots=True)
class _DeliveryStep:
    method: str
    requested: int
    inserted: int
    stage: str


class ScriptedCountAwareInputBackend:
    """A private backend that exposes only count/integrity behavior to handlers."""

    name = "phase3-scripted"
    unicode_available = True

    def __init__(self) -> None:
        self._schedule: deque[_DeliveryStep] = deque()
        self._integrity = {
            "injector": "unavailable",
            "target": "unavailable",
            "verdict": "unavailable",
        }

    def configure(
        self,
        schedule: tuple[_DeliveryStep, ...],
        *,
        integrity: dict[str, str] | None = None,
    ) -> None:
        self._schedule = deque(schedule)
        self._integrity = dict(
            integrity
            or {
                "injector": "unavailable",
                "target": "unavailable",
                "verdict": "unavailable",
            }
        )

    def compare_integrity(self, target_window: int | None = None) -> dict[str, str]:
        del target_window
        return dict(self._integrity)

    def assert_drained(self) -> None:
        if self._schedule:
            raise RuntimeError("fixture_schedule_not_consumed")

    def _deliver(self, method: str) -> None:
        if not self._schedule:
            raise RuntimeError("fixture_schedule_exhausted")
        step = self._schedule.popleft()
        if step.method != method:
            raise RuntimeError("fixture_schedule_method_mismatch")
        if step.inserted != step.requested:
            raise ActionDeliveryError(
                "INPUT_PARTIAL" if step.inserted else "INPUT_BLOCKED_OR_UIPI",
                requested=step.requested,
                inserted=step.inserted,
                stage=step.stage,
                integrity=self._integrity,
            )

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        del x, y, duration
        self._deliver("move_to")

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None:
        del dx, dy, duration
        self._deliver("move_rel")

    def click(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self._deliver("click")

    def mouse_down(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self._deliver("mouse_down")

    def mouse_up(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self._deliver("mouse_up")

    def scroll(self, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        self._deliver("scroll")

    def key_down(self, key: str) -> None:
        del key
        self._deliver("key_down")

    def key_up(self, key: str) -> None:
        del key
        self._deliver("key_up")

    def hotkey(self, *keys: str) -> None:
        del keys
        self._deliver("hotkey")

    def type_text(self, text: str) -> None:
        # Text is intentionally consumed and discarded here; neither this
        # backend's observable state nor any fixture response retains it.
        del text
        self._deliver("type_text")


def _scenario_schedule(scenario: str) -> tuple[_DeliveryStep, ...]:
    schedules = {
        "drag_left_60hz": (
            _DeliveryStep("move_to", 1, 1, "drag_start"),
            _DeliveryStep("mouse_down", 1, 1, "drag_down"),
            _DeliveryStep("move_to", 1, 1, "drag_endpoint"),
            _DeliveryStep("mouse_up", 1, 1, "drag_up"),
        ),
        "unicode_bmp_utf16": (_DeliveryStep("type_text", 2, 2, "unicode"),),
        "unicode_supplementary_utf16": (
            _DeliveryStep("type_text", 4, 4, "unicode"),
        ),
        "partial_delivery": (_DeliveryStep("type_text", 4, 2, "unicode"),),
        "zero_delivery_target_higher": (
            _DeliveryStep("type_text", 2, 0, "unicode"),
        ),
        "cleanup_after_partial": (
            _DeliveryStep("move_to", 1, 1, "drag_start"),
            _DeliveryStep("mouse_down", 1, 1, "drag_down"),
            _DeliveryStep("move_to", 1, 0, "drag_endpoint"),
            _DeliveryStep("mouse_up", 1, 1, "cleanup_release"),
        ),
    }
    return schedules[scenario]


def _scenario_integrity(scenario: str) -> dict[str, str] | None:
    if scenario == "zero_delivery_target_higher":
        return {"injector": "medium", "target": "high", "verdict": "proven"}
    return None


def _scenario_tool(scenario: str) -> tuple[str, dict[str, Any]]:
    if scenario == "drag_left_60hz":
        return (
            "drag",
            {
                "start_x": 100,
                "start_y": 100,
                "end_x": 101,
                "end_y": 100,
                "button": "left",
                "duration": 1 / 60,
                "activate": False,
                "dry_run": False,
                "hold_before": 0.0,
                "hold_after": 0.0,
                "move_steps": 0,
                "fail_on_mismatch": False,
            },
        )
    if scenario == "cleanup_after_partial":
        return "drag", dict(_FIXED_CLEANUP_DRAG_ARGS)
    # The private vectors are selected only to exercise the production UTF-16
    # path.  They never cross the fixture-control boundary.
    vectors = {
        "unicode_bmp_utf16": "\u03a9",
        "unicode_supplementary_utf16": "\U0001f600",
        "partial_delivery": "\u03a9\u03a9",
        "zero_delivery_target_higher": "\u03a9",
    }
    return "type_text", {"text": vectors[scenario], "clear_first": False}


def scripted_input_context(backend: Any) -> Any:
    """Keep both preflights on the same synthetic desktop as the input backend."""
    context = build_tool_context(RuntimeConfig(input_enabled=True, platform_name="Linux"))
    context.backends["input"] = backend
    context.backends["input_backends"] = {backend.name: backend}

    def preflight() -> None:
        identity = {"integrity_rid": 8192, "session_id": 1, "user_sid": "fixture", "elevated": False}
        evaluate_input_state({
            **identity, "target": identity, "input_desktop": "Default", "input_desktop_accessible": True,
        })

    context.backends["input_preflight"] = preflight
    context.backends["action_engine"]._input_preflight = preflight
    context.policy = RuntimePolicy(input_enabled=True)
    context.config["input"] = {"enabled": True, "require_control_lease": False}
    return context


class Phase3LoopbackFixture:
    """Runs the production MCP route with a test-process-only scripted backend."""

    def __init__(self, *, fixture_token: str, server_transport: str) -> None:
        if not fixture_token or len(str(fixture_token)) < 8:
            raise ValueError("fixture_token_required")
        if not _is_loopback_url(server_transport):
            raise ValueError("fixture_transport_must_be_loopback")
        self._fixture_token = str(fixture_token)
        self.server_transport = str(server_transport)
        self.backend = ScriptedCountAwareInputBackend()
        context = scripted_input_context(self.backend)
        context.backends["sleep"] = lambda _seconds: None
        engine = context.backends["action_engine"]
        # Geometry belongs to this isolated test desktop. Production must never
        # invent monitor bounds when Windows enumeration is unavailable.
        topology = DisplayTopologyService(enumerate_fn=lambda: {
            "virtual": {"left": 0, "top": 0, "width": 1920, "height": 1080},
            "monitors": [{
                "bounds": (0, 0, 1920, 1080),
                "work": (0, 0, 1920, 1080),
                "dpi_x": 96, "dpi_y": 96, "primary": True,
                "device": "phase3-fixture",
            }],
        })
        context.backends["display_topology"] = topology
        engine._topology = topology
        engine._verify_fn = lambda _before, _after, _settings: {"matched": True}
        self.context = context
        self.app = create_app(
            AppConfig(host="127.0.0.1", port=urlparse(server_transport).port or 0),
            context=context,
        )
        self.mcp_calls: list[str] = []
        self.last_tool_arguments: dict[str, Any] | None = None
        self.last_production_result: dict[str, Any] | None = None
        self.other_owner_snapshot = {"keys": 0, "buttons": 0}
        self._control_server: ThreadingHTTPServer | None = None
        self._control_thread: Thread | None = None
        self._mcp_server: Any | None = None
        self._mcp_thread: Thread | None = None

    def health(self) -> dict[str, Any]:
        return {
            "version": FIXTURE_VERSION,
            "ready": True,
            "server_transport": self.server_transport,
            "delivery_mode": "simulated",
        }

    def handle_control(
        self,
        *,
        method: str,
        path: str,
        peer_host: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not _is_loopback_host(peer_host):
            raise ValueError("fixture_peer_not_loopback")
        if method == "GET" and path == _CONTROL_HEALTH and payload is None:
            return self.health()
        if method != "POST" or path != _CONTROL_RUN or not isinstance(payload, dict):
            raise ValueError("fixture_unknown_route")
        if set(payload) != {"version", "token", "scenario"}:
            raise ValueError("fixture_request_keys_invalid")
        if payload["version"] != FIXTURE_VERSION or payload["token"] != self._fixture_token:
            raise ValueError("fixture_token_or_version_invalid")
        scenario = payload["scenario"]
        if not isinstance(scenario, str) or scenario not in SCENARIOS:
            raise ValueError("fixture_unknown_scenario")
        return self.run_scenario(scenario)

    def run_scenario(self, scenario: str) -> dict[str, Any]:
        if scenario not in SCENARIOS:
            raise ValueError("fixture_unknown_scenario")
        self.backend.configure(_scenario_schedule(scenario), integrity=_scenario_integrity(scenario))
        registry = self.context.backends["input_registry"]
        assert isinstance(registry, HeldInputRegistry)
        if scenario == "cleanup_after_partial":
            registry.mouse_down("right", self.backend.name, owner="fixture-other-owner")
        tool, arguments = _scenario_tool(scenario)
        self.last_tool_arguments = dict(arguments)
        result = asyncio.run(self._call_public_mcp_tool(tool, arguments))
        self.last_production_result = copy.deepcopy(result)
        self.backend.assert_drained()
        self.other_owner_snapshot = registry.snapshot(owner="fixture-other-owner")["counts"]
        response = self._bounded_response(scenario, result)
        if scenario == "cleanup_after_partial":
            registry.mouse_up("right", self.backend.name, owner="fixture-other-owner")
        return response

    async def _call_public_mcp_tool(
        self, tool: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        self.mcp_calls.append(tool)
        async with create_connected_server_and_client_session(
            self.app, raise_exceptions=True
        ) as session:
            await session.initialize()
            result = await session.call_tool(tool, arguments)
        return dict(result.structuredContent or {})

    @staticmethod
    def _bounded_response(scenario: str, result: dict[str, Any]) -> dict[str, Any]:
        data_value = result.get("data")
        data = data_value if isinstance(data_value, dict) else {}
        aggregate_value = data.get("action_receipt")
        aggregate = aggregate_value if isinstance(aggregate_value, dict) else {}
        delivery_value = aggregate.get("delivery")
        delivery = delivery_value if isinstance(delivery_value, dict) else None
        cleanup_value = aggregate.get("cleanup")
        cadence_value = aggregate.get("cadence")
        if (
            delivery is None
            or not isinstance(cleanup_value, dict)
            or not isinstance(cadence_value, dict)
            or not isinstance(aggregate.get("status"), str)
        ):
            raise RuntimeError("fixture_production_receipt_incomplete")
        required_delivery = {"requested", "inserted", "stage"}
        if set(delivery) != required_delivery:
            raise RuntimeError("fixture_production_receipt_invalid")
        if not isinstance(delivery.get("stage"), str):
            raise RuntimeError("fixture_production_receipt_invalid")
        integrity_value = aggregate.get("integrity")
        integrity: dict[str, str]
        if integrity_value is None:
            integrity = {"verdict": "not_applicable"}
        elif isinstance(integrity_value, dict) and set(integrity_value) == {
            "injector",
            "target",
            "verdict",
        }:
            integrity = {
                "injector_band": str(integrity_value["injector"]),
                "target_band": str(integrity_value["target"]),
                "verdict": (
                    "target_higher_proven"
                    if integrity_value["verdict"] == "proven"
                    else str(integrity_value["verdict"])
                ),
            }
        else:
            raise RuntimeError("fixture_production_integrity_invalid")
        response = {
            "version": FIXTURE_VERSION,
            "scenario": scenario,
            "receipt": {
                "status": str(aggregate["status"]),
                "requested_count": int(delivery["requested"]),
                "inserted_count": int(delivery["inserted"]),
            },
            "integrity": dict(integrity),
            "cadence": dict(cadence_value),
            "cleanup": dict(cleanup_value),
        }
        expected_status, expected_requested, expected_inserted = _EXPECTED_RECEIPTS[
            scenario
        ]
        expected_integrity = {"verdict": "not_applicable"}
        if scenario == "zero_delivery_target_higher":
            expected_integrity = {
                "injector_band": "medium",
                "target_band": "high",
                "verdict": "target_higher_proven",
            }
        expected_cadence = (
            {"hz": 60, "resolved_steps": 1}
            if scenario == "drag_left_60hz"
            else {}
        )
        expected_cleanup = dict(_CLEANUP_OK)
        if scenario == "cleanup_after_partial":
            expected_cleanup.update(attempted_count=1, released_count=1)
        if response["receipt"] != {
            "status": expected_status,
            "requested_count": expected_requested,
            "inserted_count": expected_inserted,
        }:
            raise RuntimeError("fixture_public_receipt_mismatch")
        if response["integrity"] != expected_integrity:
            raise RuntimeError("fixture_public_integrity_mismatch")
        if response["cadence"] != expected_cadence:
            raise RuntimeError("fixture_public_cadence_mismatch")
        if response["cleanup"] != expected_cleanup:
            raise RuntimeError("fixture_public_cleanup_mismatch")
        return response

    def start_control_server(self, *, host: str, port: int) -> str:
        if not _is_loopback_host(host):
            raise ValueError("fixture_control_must_be_loopback")
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                self._respond(None)

            def do_POST(self) -> None:  # noqa: N802
                raw = self.rfile.read(int(self.headers.get("content-length", "0")))
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self.send_error(400)
                    return
                self._respond(payload)

            def _respond(self, payload: dict[str, Any] | None) -> None:
                try:
                    body = fixture.handle_control(
                        method=self.command,
                        path=self.path,
                        peer_host=self.client_address[0],
                        payload=payload,
                    )
                except ValueError:
                    self.send_error(403)
                    return
                encoded = json.dumps(body, separators=(",", ":")).encode("utf-8")
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

            def log_message(self, _format: str, *args: Any) -> None:
                del args

        self._control_server = ThreadingHTTPServer((host, int(port)), Handler)
        self._control_thread = Thread(
            target=self._control_server.serve_forever, daemon=True
        )
        self._control_thread.start()
        control_host, control_port = self._control_server.server_address[:2]
        return f"http://{str(control_host)}:{control_port}"

    def start_mcp_server(self) -> None:
        """Serve the production FastMCP ASGI app on its declared loopback port."""
        if self._mcp_server is not None:
            return
        from uvicorn import Config, Server

        parsed = urlparse(self.server_transport)
        host = parsed.hostname or ""
        if not _is_loopback_host(host) or parsed.port is None:
            raise ValueError("fixture_transport_must_be_loopback")
        server = Server(
            Config(
                self.app.streamable_http_app(),
                host=host,
                port=parsed.port,
                log_level="warning",
            )
        )
        self._mcp_server = server
        self._mcp_thread = Thread(target=server.run, daemon=True)
        self._mcp_thread.start()

    def close(self) -> None:
        if self._control_server is not None:
            self._control_server.shutdown()
            self._control_server.server_close()
            self._control_server = None
        if self._mcp_server is not None:
            self._mcp_server.should_exit = True
            if self._mcp_thread is not None:
                self._mcp_thread.join(timeout=2)
            self._mcp_server = None
            self._mcp_thread = None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="test-only Phase 3 loopback fixture")
    parser.add_argument("--fixture-host", default="127.0.0.1")
    parser.add_argument("--fixture-port", type=int, default=9875)
    parser.add_argument("--server-port", type=int, default=9876)
    parser.add_argument("--fixture-token", required=True)
    args = parser.parse_args(argv)
    endpoint = f"http://127.0.0.1:{args.server_port}/mcp"
    fixture = Phase3LoopbackFixture(
        fixture_token=args.fixture_token, server_transport=endpoint
    )
    fixture.start_mcp_server()
    control = fixture.start_control_server(host=args.fixture_host, port=args.fixture_port)
    try:
        # The control listener owns scenario execution.  The FastMCP app is
        # created from the ordinary production factory and exercised through
        # its real in-memory MCP route for every scenario.
        print(control, flush=True)
        Event().wait()
    except KeyboardInterrupt:
        return 0
    finally:
        fixture.close()
    return 0


if __name__ == "__main__":  # pragma: no cover - operator entry point
    raise SystemExit(main())
