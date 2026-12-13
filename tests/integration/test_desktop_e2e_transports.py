"""Portable contract coverage for the serial public desktop-E2E matrix."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
import socket
from threading import Thread
import time
from typing import Iterator

import pytest
import desktop_e2e
from winact_mcp.schemas import ToolResultEnvelope

from desktop_e2e import (
    CleanupController,
    FixtureController,
    HostStateProfile,
    MatrixRuntime,
    TerminalReasonV1,
    TerminalStatusV1,
    audit_cleanup,
    execute_public_matrix,
    probe_windows_host_state,
    run_scenario,
)
from tests.desktop_e2e.models import CleanupAudit, HostPreflight, ScenarioObservation


_CORPUS = Path(__file__).parents[1] / "desktop_e2e" / "scenarios" / "v1.json"
_RUNBOOK = Path(__file__).parents[2] / "docs" / "windows-host-e2e.md"


@contextmanager
def _serve_public_asgi(transport: str, *, handlers: object = None) -> Iterator[str]:
    """Run the repository ASGI app on a temporary literal-loopback endpoint."""

    from uvicorn import Config, Server
    from winact_mcp.server import AppConfig, create_app

    if transport not in {"streamable_http", "sse"}:
        raise ValueError("test_transport_invalid")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = int(reservation.getsockname()[1])
    app = create_app(AppConfig(host="127.0.0.1", port=port), handlers=handlers)
    asgi = app.streamable_http_app() if transport == "streamable_http" else app.sse_app()
    server = Server(
        Config(asgi, host="127.0.0.1", port=port, access_log=False, log_level="error")
    )
    thread = Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                break
        except OSError:
            time.sleep(0.02)
    else:
        server.should_exit = True
        thread.join(timeout=2)
        raise RuntimeError("test_asgi_server_unavailable")
    try:
        path = "/mcp" if transport == "streamable_http" else "/sse"
        yield f"http://127.0.0.1:{port}{path}"
    finally:
        server.should_exit = True
        thread.join(timeout=2)


def _preflight_for(profile: HostStateProfile) -> HostPreflight:
    if profile is HostStateProfile.LOCKED:
        desktop = "locked"
        session = "console"
        target = "normal"
    elif profile is HostStateProfile.RDP:
        desktop = "available"
        session = "rdp"
        target = "normal"
    elif profile is HostStateProfile.ELEVATED:
        desktop = "available"
        session = "console"
        target = "elevated"
    elif profile is HostStateProfile.UNAVAILABLE:
        desktop = "unavailable"
        session = "noninteractive"
        target = "unavailable"
    else:
        desktop = "available"
        session = "console"
        target = "normal"

    class _Desktop:
        def open_input_desktop(self, _access: int) -> object:
            return object()

        def desktop_name(self, _handle: object) -> str:
            return {"available": "Default", "locked": "Winlogon"}.get(desktop, "Other")

        def close_desktop(self, _handle: object) -> None:
            return None

    return probe_windows_host_state(
        platform_name=lambda: "Windows",
        desktop_api=_Desktop(),
        session_class=lambda: session,
        fixture_foreground=lambda: profile not in {HostStateProfile.LOCKED, HostStateProfile.UNAVAILABLE},
        fixture_integrity=lambda: target,
        server_integrity=lambda: "normal",
        public_server="available",
        legacy_oracle="available",
        declared_capability="available",
        rdp_delivery="available" if profile is HostStateProfile.RDP else "not_rdp",
    )


@dataclass
class _Fixture(FixtureController):
    events: list[str] = field(default_factory=list)

    def reset(self, scenario_id: str) -> str:
        self.events.append(f"reset:{scenario_id}")
        return "completed"

    def ready(self, scenario_id: str) -> bool:
        self.events.append(f"ready:{scenario_id}")
        return True

    def matches(self, scenario_id: str, expected: str) -> bool:
        self.events.append(f"observe:{scenario_id}:{expected}")
        return True

    def recover(self, scenario_id: str) -> str:
        self.events.append(f"recover:{scenario_id}")
        return "completed"


@dataclass
class _Cleanup(CleanupController):
    events: list[str] = field(default_factory=list)
    held_keys: int = 0

    def release_owner(self, owner: str) -> None:
        self.events.append(f"release:{owner}")

    def snapshot(self) -> CleanupAudit:
        return CleanupAudit(
            held_keys=self.held_keys,
            held_buttons=0,
            active_leases=0,
            sidecar_live=False,
            sidecar_quarantined=False,
            fixture_reset="completed",
        )

    def reset_sidecar(self) -> bool:
        self.events.append("sidecar-reset")
        return True


class _Adapter:
    def __init__(self, transport: str, events: list[str]) -> None:
        self.transport = transport
        self.events = events

    def observe(
        self, scenario_id: str, *, tool_name: str, arguments: object
    ) -> ScenarioObservation:
        assert tool_name
        assert isinstance(arguments, dict)
        self.events.append(f"call:{self.transport}:{scenario_id}")
        failed = scenario_id in {"sidecar-timeout-reset", "recovery-injected-failure"}
        return ScenarioObservation(
            scenario_id=scenario_id,
            delivery="started" if failed else "verified",
            schema_contract="valid",
            fixture_observation="matches",
            product_behavior="failed" if failed else "passed",
            comparison="mismatch" if failed else "matches",
        )


def test_public_matrix_runs_every_declared_case_in_fresh_transport_lifecycles() -> None:
    fixture = _Fixture()
    cleanup = _Cleanup()
    adapters: list[str] = []

    def adapter_factory(transport: str) -> _Adapter:
        adapters.append(transport)
        return _Adapter(transport, fixture.events)

    runtime = MatrixRuntime(
        fixture=fixture,
        cleanup=cleanup,
        adapter_factory=adapter_factory,
        profile_probe=_preflight_for,
    )

    results = execute_public_matrix(_CORPUS, runtime=runtime)

    assert adapters == ["streamable_http", "sse"]
    assert len(results) == 18
    assert [result.transport for result in results] == ["streamable_http"] * 17 + ["sse"]
    assert all(result.status in TerminalStatusV1 for result in results)
    assert all(result.reason in TerminalReasonV1 for result in results)
    assert cleanup.events and all(event.startswith("release:") for event in cleanup.events)
    assert not any("global" in event for event in cleanup.events)
    assert fixture.events[0].startswith("reset:transport-streamable-http-discovery")


def test_cleanup_failure_is_terminal_after_recovery_and_never_global_release() -> None:
    fixture = _Fixture()
    cleanup = _Cleanup(held_keys=1)
    runtime = MatrixRuntime(
        fixture=fixture,
        cleanup=cleanup,
        adapter_factory=lambda transport: _Adapter(transport, fixture.events),
        profile_probe=_preflight_for,
    )

    from tests.desktop_e2e.models import load_scenario_corpus

    scenario = load_scenario_corpus(_CORPUS).scenarios[0]
    result = run_scenario(
        scenario,
        transport="streamable_http",
        adapter=_Adapter("streamable_http", fixture.events),
        runtime=runtime,
    )

    assert result.status is TerminalStatusV1.FAILED
    assert result.reason is TerminalReasonV1.CLEANUP_INCOMPLETE
    assert any(event.startswith("recover:") for event in fixture.events)
    assert cleanup.events.count("sidecar-reset") == 1


def test_cleanup_adapter_reduces_only_counts_and_closed_sidecar_facts() -> None:
    audit = audit_cleanup(
        {
            "status": "ok",
            "held_inputs": {"counts": {"keys": 0, "buttons": 0}},
        },
        {"status": "ok", "control_lease": {"active": False}},
        {"state": "down", "counters": {"quarantines": 0}},
        fixture_reset="completed",
    )

    assert audit == CleanupAudit(
        held_keys=0,
        held_buttons=0,
        active_leases=0,
        sidecar_live=False,
        sidecar_quarantined=False,
        fixture_reset="completed",
    )
    assert audit_cleanup(
        {"status": "ok", "held_inputs": {"keys": ["private"], "counts": {"keys": 0, "buttons": 0}}},
        {"status": "ok", "control_lease": {"active": False}},
        {"state": "down", "counters": {"quarantines": 0}},
        fixture_reset="completed",
    ) == audit


def test_windows_host_procedure_keeps_transport_profiles_and_evidence_boundary() -> None:
    runbook = _RUNBOOK.read_text(encoding="utf-8")

    for required in (
        "--transport streamable_http",
        "--transport sse",
        "--report-root <EXTERNAL_TEMP_REPORT_DIRECTORY>",
        "`tests.desktop_e2e.models.TERMINAL_OUTCOME_TAXONOMY_V1`",
        "--profile normal",
        "--profile elevated",
        "--profile locked",
        "--profile rdp",
        "--profile unavailable",
        "operator-approved elevated fixture",
        "server_lower_than_target",
        "blocked/host_profile_mismatch",
        "never perform a global input release",
        "never contain endpoints, tokens",
        "never `passed`",
    ):
        assert required in runbook


@pytest.mark.parametrize("transport", ("streamable_http", "sse"))
def test_runner_sdk_adapter_uses_real_asgi_loopback_lifecycle(transport: str) -> None:
    """The runner bridge must use the installed MCP SDK, never an Exchange fake."""

    with _serve_public_asgi(transport) as endpoint:
        adapter = desktop_e2e._RunnerPublicAdapter(endpoint, transport)
        observation = adapter.observe(
            "state-normal", tool_name="server_info", arguments={}
        )

    assert observation == ScenarioObservation(
        scenario_id="state-normal",
        delivery="verified",
        schema_contract="valid",
        fixture_observation="matches",
        product_behavior="passed",
        comparison="matches",
    )
    assert adapter.evidence_kind == "runner_sdk_non_attesting"


def test_portable_exchange_adapters_are_explicitly_non_attesting() -> None:
    from tests.desktop_e2e.adapters import PublicMcpAdapter, StreamableHttpSession

    adapter = PublicMcpAdapter(
        StreamableHttpSession("http://127.0.0.1:8767/mcp", lambda *_args: {"state": "ok"})
    )

    assert adapter.evidence_kind == "portable_non_attesting"


@pytest.mark.parametrize("transport", ("streamable_http", "sse"))
@pytest.mark.parametrize(
    "status,error,data",
    (
        ("policy_denied", "input_disabled", {}),
        ("unavailable", "backend_unavailable", {}),
        ("error", "input_backend_error", {}),
        ("error", "input_partial", {}),
        (
            "error",
            "input_partial",
            {
                "action_receipt": {
                    "status": "INPUT_PARTIAL",
                    "delivery": {"requested": 1, "inserted": 0, "stage": "drag"},
                }
            },
        ),
    ),
)
def test_sdk_fault_row_refuses_unrelated_denial_or_missing_delivery(
    transport, status, error, data
):
    def drag() -> ToolResultEnvelope:
        return ToolResultEnvelope(
            status=status, tool="drag", text="bounded", error=error, data=data
        )

    with _serve_public_asgi(transport, handlers={"drag": drag}) as endpoint:
        adapter = desktop_e2e._RunnerPublicAdapter(endpoint, transport)
        observation = adapter.observe(
            "recovery-injected-failure", tool_name="drag", arguments={}
        )
    assert observation.delivery == "not_started"
    assert observation.schema_contract == "invalid"


@pytest.mark.parametrize("transport", ("streamable_http", "sse"))
def test_sdk_partial_fault_requires_exact_counted_drag_receipt(transport):
    def drag() -> ToolResultEnvelope:
        return ToolResultEnvelope(
            status="error",
            tool="drag",
            text="bounded",
            error="input_partial",
            data={
                "status": "INPUT_PARTIAL",
                "action_receipt": {
                    "status": "INPUT_PARTIAL",
                    "delivery": {"requested": 2, "inserted": 1, "stage": "drag"},
                },
            },
        )

    with _serve_public_asgi(transport, handlers={"drag": drag}) as endpoint:
        observation = desktop_e2e._RunnerPublicAdapter(endpoint, transport).observe(
            "recovery-injected-failure", tool_name="drag", arguments={}
        )
    assert observation.delivery == "started"
    assert observation.product_behavior == "failed"


@pytest.mark.parametrize(
    "scenario,tool,data",
    (
        ("uia-snapshot", "uia_snapshot", {}),
        ("uia-snapshot", "uia_snapshot", {"status": "ok", "count": 0, "windows": []}),
        ("uia-snapshot", "uia_snapshot", {"status": "ok", "count": 1, "windows": [{}]}),
        ("capture-explicit", "capture_diagnostics", {}),
        ("capture-explicit", "capture_diagnostics", {"status": "ok", "backends": []}),
        (
            "capture-explicit",
            "capture_diagnostics",
            {"status": "ok", "backends": [{"width": 0, "height": 10}]},
        ),
        ("coordinates-mixed-dpi-negative-origin", "screen_info", {}),
        (
            "coordinates-mixed-dpi-negative-origin",
            "screen_info",
            {"status": "ok", "monitors": [{}]},
        ),
    ),
)
def test_sdk_structural_rows_refuse_empty_or_malformed_success(scenario, tool, data):
    def handler() -> ToolResultEnvelope:
        return ToolResultEnvelope(status="ok", tool=tool, text="bounded", data=data)

    with _serve_public_asgi("streamable_http", handlers={tool: handler}) as endpoint:
        observation = desktop_e2e._RunnerPublicAdapter(
            endpoint, "streamable_http"
        ).observe(scenario, tool_name=tool, arguments={})
    assert observation.schema_contract == "invalid"
    assert observation.delivery == "not_started"


@pytest.mark.parametrize(
    "monitors",
    (
        [{"left": 0, "top": 0, "width": 1920, "height": 1080}],
        [
            {"left": -1920, "top": 0, "width": 1920, "height": 1080},
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
        ],
        [
            {"left": -1920, "top": 0, "width": 1920, "height": 1080, "dpi": 96},
            {"left": 0, "top": 0, "width": 1920, "height": 1080, "dpi": 96},
        ],
    ),
)
def test_sdk_coordinate_row_is_unavailable_without_measured_mixed_dpi(monitors):
    def screen_info() -> ToolResultEnvelope:
        return ToolResultEnvelope(
            status="ok",
            tool="screen_info",
            text="bounded",
            data={"status": "ok", "monitors": monitors},
        )

    with _serve_public_asgi(
        "streamable_http", handlers={"screen_info": screen_info}
    ) as endpoint:
        observation = desktop_e2e._RunnerPublicAdapter(
            endpoint, "streamable_http"
        ).observe(
            "coordinates-mixed-dpi-negative-origin",
            tool_name="screen_info",
            arguments={},
        )
    assert observation.delivery == "not_started"
    assert observation.schema_contract == "not_applicable"


@pytest.mark.parametrize(
    "status,error,data,expected",
    (
        ("policy_denied", "capture_disabled", {}, "invalid"),
        ("unavailable", "capture_backend_unavailable", {}, "invalid"),
        ("error", "input_partial", {}, "invalid"),
        (
            "unavailable",
            "capture_unavailable",
            {"status": "unavailable", "error": "capture_unavailable"},
            "not_applicable",
        ),
    ),
)
def test_sdk_synthetic_timeout_never_attests_native_lifecycle(
    status, error, data, expected
):
    def capture_diagnostics() -> ToolResultEnvelope:
        return ToolResultEnvelope(
            status=status,
            tool="capture_diagnostics",
            text="bounded",
            error=error,
            data=data,
        )

    exchanges = []
    with _serve_public_asgi(
        "streamable_http", handlers={"capture_diagnostics": capture_diagnostics}
    ) as endpoint:
        adapter = desktop_e2e._RunnerPublicAdapter(
            endpoint,
            "streamable_http",
            on_verified_exchange=lambda *args: exchanges.append(args) or True,
        )
        observation = adapter.observe(
            "sidecar-timeout-reset", tool_name="capture_diagnostics", arguments={}
        )
    assert observation.delivery == "not_started"
    assert observation.schema_contract == expected
    assert exchanges == []


def _valid_uia_node(children=None):
    return {
        "control_type": "window" if children else "button",
        "class_name": "Fixture",
        "native_window_handle": 1,
        "process_id": 1,
        "bounding_rect": {"left": 0, "top": 0, "width": 100, "height": 100},
        "children": children or [],
        "is_enabled": True,
        "is_offscreen": False,
        "has_keyboard_focus": False,
        "truncated": False,
        "truncation_reasons": [],
    }


@pytest.mark.parametrize(
    "scenario,tool,data",
    (
        (
            "uia-snapshot",
            "uia_snapshot",
            {
                "status": "ok",
                "count": 1,
                "windows": [_valid_uia_node([_valid_uia_node()])],
            },
        ),
        (
            "capture-explicit",
            "capture_diagnostics",
            {
                "status": "ok",
                "backends": [{"backend": "mss", "width": 1920, "height": 1080}],
            },
        ),
        (
            "coordinates-mixed-dpi-negative-origin",
            "screen_info",
            {
                "status": "ok",
                "monitors": [
                    {"left": -1920, "top": 0, "width": 1920, "height": 1080, "dpi": 96},
                    {"left": 0, "top": 0, "width": 2560, "height": 1440, "dpi": 144},
                ],
            },
        ),
    ),
)
def test_sdk_structural_rows_accept_bounded_positive_evidence(scenario, tool, data):
    def handler() -> ToolResultEnvelope:
        return ToolResultEnvelope(status="ok", tool=tool, text="bounded", data=data)

    with _serve_public_asgi("streamable_http", handlers={tool: handler}) as endpoint:
        observation = desktop_e2e._RunnerPublicAdapter(
            endpoint, "streamable_http"
        ).observe(scenario, tool_name=tool, arguments={})
    assert observation.delivery == "verified"
    assert observation.schema_contract == "valid"
    assert observation.product_behavior == "passed"


@pytest.mark.parametrize(
    "scenario_id,tool,data,status,reason",
    (
        (
            "uia-snapshot",
            "uia_snapshot",
            {},
            TerminalStatusV1.FAILED,
            TerminalReasonV1.SCHEMA_CONTRACT_INVALID,
        ),
        (
            "coordinates-mixed-dpi-negative-origin",
            "screen_info",
            {
                "status": "ok",
                "monitors": [{"left": 0, "top": 0, "width": 1920, "height": 1080}],
            },
            TerminalStatusV1.UNAVAILABLE,
            TerminalReasonV1.DECLARED_CAPABILITY_UNAVAILABLE,
        ),
    ),
)
def test_sdk_bounded_evidence_maps_to_declared_matrix_outcome(
    scenario_id, tool, data, status, reason
):
    from tests.desktop_e2e.models import load_scenario_corpus

    corpus = load_scenario_corpus(_CORPUS)
    scenario = next(row for row in corpus.scenarios if row.scenario_id == scenario_id)

    def handler() -> ToolResultEnvelope:
        return ToolResultEnvelope(status="ok", tool=tool, text="bounded", data=data)

    fixture = _Fixture()
    with _serve_public_asgi("streamable_http", handlers={tool: handler}) as endpoint:
        adapter = desktop_e2e._RunnerPublicAdapter(endpoint, "streamable_http")
        runtime = MatrixRuntime(
            fixture=fixture,
            cleanup=_Cleanup(),
            adapter_factory=lambda _: adapter,
            profile_probe=_preflight_for,
            require_legacy_oracle=False,
        )
        result = run_scenario(
            scenario, transport="streamable_http", adapter=adapter, runtime=runtime
        )
    assert (result.status, result.reason) == (status, reason)
    assert corpus.validate_resolved_outcome(scenario_id, (status, reason))
