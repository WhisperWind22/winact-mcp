"""Portable lifecycle coverage for the Phase 5 Windows-host supervisor."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from contextlib import nullcontext
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest

from desktop_e2e import (
    HostRunLock,
    InstalledWheel,
    InstalledWheelSupervisor,
    MatrixRuntime,
    ProcessSupervisor,
    canonical_terminal_taxonomy_json,
    ensure_external_report_root,
    ensure_loopback_url,
    probe_windows_host_state,
    run_public,
    run_scenario,
    safe_integrity_relation,
)
import desktop_e2e
from tests.desktop_e2e.fixture_app import FIXTURE_VERSION
from tests.desktop_e2e.adapters import (
    LegacyOracleAdapter,
    LegacyScenarioTranslator,
    LegacySseSession,
    PublicMcpAdapter,
    StreamableHttpSession,
)
from tests.desktop_e2e.models import (
    CleanupAudit,
    HostPreflight,
    HostStateProfile,
    ScenarioObservation,
    TerminalReasonV1,
    TerminalStatusV1,
    resolve_terminal_outcome,
    load_scenario_corpus,
)


class _DesktopApi:
    def __init__(self, name: str = "Default") -> None:
        self.name = name
        self.calls: list[object] = []

    def open_input_desktop(self, access: int) -> object:
        self.calls.append(("open", access))
        return object()

    def desktop_name(self, handle: object) -> str:
        self.calls.append(("name", handle))
        return self.name

    def close_desktop(self, handle: object) -> None:
        self.calls.append(("close", handle))


class _UnavailableDesktopApi:
    def open_input_desktop(self, access: int) -> object:
        del access
        raise OSError("input_desktop_unavailable")

    def desktop_name(self, handle: object) -> str:
        raise AssertionError(handle)

    def close_desktop(self, handle: object) -> None:
        raise AssertionError(handle)


class _ClosingProcess:
    def __init__(self, wait_results: Sequence[bool]) -> None:
        self.wait_results = list(wait_results)
        self.calls: list[str] = []

    def close_streams(self) -> None:
        self.calls.append("close")

    def wait(self, timeout: float) -> bool:
        self.calls.append("wait")
        return self.wait_results.pop(0)

    def terminate(self) -> None:
        self.calls.append("terminate")

    def terminate_tree(self) -> bool:
        self.calls.append("terminate-tree")
        return True

    def kill(self) -> None:
        self.calls.append("kill")


def _cleanup() -> CleanupAudit:
    return CleanupAudit(
        held_keys=0,
        held_buttons=0,
        active_leases=0,
        sidecar_live=False,
        sidecar_quarantined=False,
        fixture_reset="completed",
    )


def _blocked_observation() -> ScenarioObservation:
    return ScenarioObservation(
        scenario_id="state-unavailable",
        delivery="not_started",
        schema_contract="not_applicable",
        fixture_observation="not_applicable",
        product_behavior="not_applicable",
        comparison="not_applicable",
    )


def _runner_fixture_response(
    scenario_id: str, requirements: Mapping[str, object]
) -> dict[str, object]:
    observation: dict[str, object] = {
        "foreground": "fixture",
        "target_integrity": "normal",
        "text_length": 0,
        "text_hash": "empty",
        "toggle": "off",
        "target": "primary",
        "coordinate": "grid",
        "uia": "structural",
        "capture": "dimensions",
        "topology": "stable",
    }
    observation.update(requirements)
    return {
        "version": FIXTURE_VERSION,
        "scenario": scenario_id,
        "attestation": "verified",
        "observation": observation,
        "cleanup": {"fixture_state": "completed", "fault_budget_remaining": 4},
    }


class _RunnerFixture:
    def __init__(self, response: Mapping[str, object]) -> None:
        self.response = dict(response)

    def control_observation(self, _scenario_id: str) -> dict[str, object]:
        return self.response


@pytest.mark.parametrize(
    "scenario_id",
    [
        "transport-streamable-http-discovery",
        "transport-sse-discovery",
        "input-click",
        "input-generic-drag",
        "input-unicode-bmp",
        "input-unicode-supplementary",
        "uia-snapshot",
        "capture-explicit",
        "clipboard-lifecycle",
        "sidecar-timeout-reset",
        "coordinates-mixed-dpi-negative-origin",
        "topology-change-unavailable",
        "state-normal",
        "state-elevated",
        "state-locked",
        "state-rdp",
        "state-unavailable",
        "recovery-injected-failure",
    ],
)
def test_runner_fixture_match_binds_every_declared_observation(
    scenario_id: str,
) -> None:
    corpus = desktop_e2e.load_scenario_corpus(
        Path(__file__).parents[1] / "desktop_e2e" / "scenarios" / "v1.json"
    )
    scenario = next(
        item for item in corpus.scenarios if item.scenario_id == scenario_id
    )
    requirements = desktop_e2e._FIXTURE_OBSERVATION_REQUIREMENTS[
        scenario.fixture_observation
    ]
    fixture = _RunnerFixture(_runner_fixture_response(scenario_id, requirements))
    controller = desktop_e2e._RunnerFixtureController(fixture)

    assert controller.matches(scenario_id, scenario.fixture_observation) is True

    response = _runner_fixture_response(scenario_id, requirements)
    observation = response["observation"]
    assert isinstance(observation, dict)
    field, expected = next(iter(requirements.items()))
    observation[field] = expected + 1 if isinstance(expected, int) else "unavailable"
    fixture.response = response
    assert controller.matches(scenario_id, scenario.fixture_observation) is False


def test_non_windows_preflight_is_frozen_blocked_before_desktop_delivery() -> None:
    preflight = probe_windows_host_state(platform_name=lambda: "Darwin")

    assert preflight.platform == "not_windows"
    assert preflight.observed_profile == HostStateProfile.UNAVAILABLE.value
    assert resolve_terminal_outcome(
        preflight,
        _blocked_observation(),
        _cleanup(),
        requested_profile=HostStateProfile.UNAVAILABLE,
    ) == (
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.UNSUPPORTED_PLATFORM,
    )


def test_public_runner_keeps_macos_at_the_same_blocked_preflight(
    tmp_path: Path,
) -> None:
    result = run_public(
        requested_profile=HostStateProfile.UNAVAILABLE,
        transport="streamable_http",
        report_root=tmp_path / "reports",
        public_endpoint="http://127.0.0.1:8767/mcp",
        fixture_endpoint="http://127.0.0.1:8768/control",
        lock_path=tmp_path / "host.lock",
        platform_name=lambda: "Darwin",
    )

    assert result.outcome == (
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.UNSUPPORTED_PLATFORM,
    )


@pytest.mark.parametrize(
    ("desktop_name", "expected"),
    [
        ("Default", "available"),
        ("Winlogon", "locked"),
        ("Secure", "secure"),
    ],
)
def test_windows_input_desktop_is_reduced_and_always_closed(
    desktop_name: str, expected: str
) -> None:
    desktop = _DesktopApi(desktop_name)

    preflight = probe_windows_host_state(
        platform_name=lambda: "Windows",
        desktop_api=desktop,
        session_class=lambda: "console",
        fixture_foreground=lambda: True,
        fixture_integrity=lambda: "normal",
        server_integrity=lambda: "normal",
    )

    assert preflight.input_desktop == expected
    assert preflight.interactive_session == "available"
    assert preflight.observed_profile == (
        HostStateProfile.NORMAL.value
        if expected == "available"
        else HostStateProfile.LOCKED.value
    )
    assert [item[0] for item in desktop.calls] == ["open", "name", "close"]
    assert all(
        not isinstance(item, str) or item != desktop_name
        for item in preflight.to_dict().values()
    )


def test_unreachable_input_desktop_is_an_unavailable_runner_context() -> None:
    preflight = probe_windows_host_state(
        platform_name=lambda: "Windows",
        desktop_api=_UnavailableDesktopApi(),
        session_class=lambda: "console",
        session_lock_state=lambda: "unlocked",
        fixture_foreground=lambda: False,
        fixture_integrity=lambda: "unavailable",
        server_integrity=lambda: "normal",
    )

    assert preflight.interactive_session == "unavailable"
    assert preflight.input_desktop == "unavailable"
    assert preflight.observed_profile == HostStateProfile.UNAVAILABLE.value
    assert preflight.facts_consistency == "consistent"


def test_wts_lock_state_recovers_locked_profile_when_input_desktop_is_denied() -> None:
    preflight = probe_windows_host_state(
        platform_name=lambda: "Windows",
        desktop_api=_UnavailableDesktopApi(),
        session_class=lambda: "console",
        session_lock_state=lambda: "locked",
        fixture_foreground=lambda: False,
        fixture_integrity=lambda: "unavailable",
        server_integrity=lambda: "normal",
    )

    assert preflight.interactive_session == "available"
    assert preflight.input_desktop == "locked"
    assert preflight.observed_profile == HostStateProfile.LOCKED.value
    assert preflight.facts_consistency == "consistent"


def test_wts_lock_state_overrides_modern_lockapp_default_desktop() -> None:
    preflight = probe_windows_host_state(
        platform_name=lambda: "Windows",
        desktop_api=_DesktopApi("Default"),
        session_class=lambda: "console",
        session_lock_state=lambda: "locked",
        fixture_foreground=lambda: False,
        fixture_integrity=lambda: "unavailable",
        server_integrity=lambda: "normal",
    )

    assert preflight.interactive_session == "available"
    assert preflight.input_desktop == "locked"
    assert preflight.observed_profile == HostStateProfile.LOCKED.value


@pytest.mark.parametrize(
    ("session_id", "protocol", "expected"),
    [
        (0, 0, "noninteractive"),
        (1, 0, "console"),
        (1, 2, "rdp"),
        (None, 0, "noninteractive"),
        (1, None, "noninteractive"),
    ],
)
def test_windows_session_class_rejects_service_session_zero(
    session_id: int | None, protocol: int | None, expected: str
) -> None:
    assert desktop_e2e._classify_windows_session(session_id, protocol) == expected


@pytest.mark.parametrize(
    ("level", "current_session", "reported_session", "flags", "expected"),
    [
        (1, 1, 1, 0, "locked"),
        (1, 1, 1, 1, "unlocked"),
        (0, 1, 1, 0, "unavailable"),
        (1, 1, 2, 0, "unavailable"),
        (1, 1, 1, 2, "unavailable"),
    ],
)
def test_wts_lock_flag_is_reduced_without_retaining_session_identity(
    level: int,
    current_session: int,
    reported_session: int,
    flags: int,
    expected: str,
) -> None:
    assert (
        desktop_e2e._classify_wts_lock_state(
            level, current_session, reported_session, flags
        )
        == expected
    )


@pytest.mark.parametrize(
    ("server", "target", "expected"),
    [
        ("normal", "normal", "same_integrity"),
        ("normal", "elevated", "server_lower_than_target"),
        ("elevated", "normal", "server_higher_than_target"),
        ("unavailable", "normal", "integrity_relation_unavailable"),
    ],
)
def test_integrity_probe_reduces_raw_bands_to_allowlisted_relation(
    server: str, target: str, expected: str
) -> None:
    assert safe_integrity_relation(server, target) == expected


def test_requested_profile_cannot_author_a_terminal_outcome() -> None:
    preflight = probe_windows_host_state(
        platform_name=lambda: "Windows",
        desktop_api=_DesktopApi(),
        session_class=lambda: "console",
        fixture_foreground=lambda: True,
        fixture_integrity=lambda: "normal",
        server_integrity=lambda: "normal",
        public_server="available",
        legacy_oracle="available",
    )
    observation = ScenarioObservation(
        scenario_id="state-elevated",
        delivery="verified",
        schema_contract="valid",
        fixture_observation="matches",
        product_behavior="passed",
        comparison="matches",
    )

    assert resolve_terminal_outcome(
        preflight,
        observation,
        _cleanup(),
        requested_profile=HostStateProfile.ELEVATED,
    ) == (
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.HOST_PROFILE_MISMATCH,
    )


def test_terminal_taxonomy_is_serialized_only_from_the_canonical_table() -> None:
    rendered = canonical_terminal_taxonomy_json()

    assert "normal_delivery_verified" in rendered
    assert "invented_reason" not in rendered
    assert "server_lower_than_target" not in rendered


def test_lock_endpoint_and_report_root_rejections_are_fail_closed(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "serial.lock"
    first = HostRunLock(lock_path)
    first.acquire()
    try:
        with pytest.raises(ValueError, match="host_run_locked"):
            HostRunLock(lock_path).acquire()
    finally:
        first.release()

    assert (
        ensure_loopback_url("http://127.0.0.1:8767/mcp") == "http://127.0.0.1:8767/mcp"
    )
    assert ensure_loopback_url("http://[::1]:8767/mcp") == "http://[::1]:8767/mcp"
    for endpoint in (
        "http://localhost:8767/mcp",
        "http://127.0.0.2:8767/mcp",
        "http://192.0.2.1:8767/mcp",
    ):
        with pytest.raises(ValueError, match="endpoint_not_loopback"):
            ensure_loopback_url(endpoint)
    assert (
        ensure_external_report_root(tmp_path / "reports", temporary_root=tmp_path)
        == tmp_path / "reports"
    )
    with pytest.raises(ValueError, match="report_root_unsafe"):
        ensure_external_report_root(Path.cwd(), temporary_root=tmp_path)


def test_process_supervisor_uses_bounded_close_wait_terminate_wait_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(desktop_e2e.os, "name", "posix")
    process = _ClosingProcess([False, False, True])

    ProcessSupervisor(wait_timeout=0.01).dispose(process)

    assert process.calls == ["close", "wait", "terminate", "wait", "kill", "wait"]


def test_process_supervisor_refuses_to_report_cleanup_after_a_hung_kill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(desktop_e2e.os, "name", "posix")
    process = _ClosingProcess([False, False, False])

    with pytest.raises(RuntimeError, match="child_termination_incomplete"):
        ProcessSupervisor(wait_timeout=0.01).dispose(process)

    assert process.calls == ["close", "wait", "terminate", "wait", "kill", "wait"]


def test_process_supervisor_requires_windows_tree_termination_proof(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process = _ClosingProcess([True])
    monkeypatch.setattr(desktop_e2e.os, "name", "nt")

    ProcessSupervisor(wait_timeout=0.01).dispose(process)

    assert process.calls == ["close", "terminate-tree", "wait"]


def test_process_supervisor_fails_closed_when_windows_tree_termination_is_unproven(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _UnprovenTreeProcess(_ClosingProcess):
        def terminate_tree(self) -> bool:
            self.calls.append("terminate-tree")
            return False

    process = _UnprovenTreeProcess([])
    monkeypatch.setattr(desktop_e2e.os, "name", "nt")

    with pytest.raises(RuntimeError, match="child_tree_termination_incomplete"):
        ProcessSupervisor(wait_timeout=0.01).dispose(process)

    assert process.calls == ["close", "terminate-tree"]


def test_isolated_process_drops_source_tree_python_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    class _FakePopen:
        pid = 1234

    def fake_popen(*_args: object, **kwargs: object) -> _FakePopen:
        captured.update(kwargs)
        return _FakePopen()

    monkeypatch.setenv("PYTHONPATH", str(Path.cwd()))
    monkeypatch.setenv("PYTHONHOME", str(tmp_path / "source-python"))
    monkeypatch.setattr(desktop_e2e.subprocess, "Popen", fake_popen)

    desktop_e2e.launch_isolated_process(
        ("clean-wheel-command",),
        cwd=tmp_path,
        input_enabled=True,
        require_control_lease=False,
    )

    environment = captured["env"]
    assert isinstance(environment, dict)
    assert "PYTHONPATH" not in environment
    assert "PYTHONHOME" not in environment
    assert environment["PYTHONNOUSERSITE"] == "1"
    assert environment["WINACT_MCP_INPUT_ENABLED"] == "1"
    assert environment["WINACT_MCP_REQUIRE_CONTROL_LEASE"] == "0"


def test_windows_listener_ownership_script_avoids_read_only_pid_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    class _RunResult:
        returncode = 0

    def fake_run(command: object, **kwargs: object) -> _RunResult:
        captured["command"] = command
        captured.update(kwargs)
        return _RunResult()

    monkeypatch.setattr(desktop_e2e.os, "name", "nt")
    monkeypatch.setattr(desktop_e2e.subprocess, "run", fake_run)

    assert desktop_e2e._windows_listener_owned_by_process_tree(1234, 8767) is True

    command = captured["command"]
    assert isinstance(command, list)
    script = command[-1]
    assert isinstance(script, str)
    assert "$pid =" not in script.lower()
    assert "$candidatePid = [int]$listener.OwningProcess" in script
    assert "$candidatePid = $parents[$candidatePid]" in script
    assert captured["stdout"] is subprocess.DEVNULL
    assert captured["stderr"] is subprocess.DEVNULL


def test_runner_wait_requires_listener_owned_by_the_launched_child_tree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    class _BoundChild:
        def running(self) -> bool:
            return True

        def owns_listener(self, endpoint: str) -> bool:
            calls.append(endpoint)
            return True

    session = desktop_e2e.RunnerOwnedHostSession(
        mode="public",
        transport="streamable_http",
        public_endpoint="http://127.0.0.1:8767/mcp",
    )
    session._server = _BoundChild()  # type: ignore[assignment]
    monkeypatch.setattr(
        desktop_e2e.socket,
        "create_connection",
        lambda *_args, **_kwargs: nullcontext(),
    )

    session._wait_for_bound_server("http://127.0.0.1:8767/mcp")

    assert calls == ["http://127.0.0.1:8767/mcp"]


def test_runner_close_retries_tree_termination_without_losing_child_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = desktop_e2e.RunnerOwnedHostSession(
        mode="public",
        transport="streamable_http",
        public_endpoint="http://127.0.0.1:8767/mcp",
    )
    child = object()
    session._server = child  # type: ignore[assignment]
    session._active_public_endpoint = "http://127.0.0.1:8767/mcp"
    session._active_public_transport = "streamable_http"
    session._active_scenario_id = "state-normal"
    seen_children: list[object] = []

    class _FlakySupervisor:
        def dispose(self, process: object) -> None:
            seen_children.append(process)
            assert session._server is child
            if len(seen_children) == 1:
                raise RuntimeError("tree_termination_failed")

    monkeypatch.setattr(desktop_e2e, "ProcessSupervisor", _FlakySupervisor)
    monkeypatch.setattr(session, "_endpoint_unreachable", lambda _endpoint: True)

    session._close()

    assert seen_children == [child, child]
    assert session._server is None
    assert session._active_public_endpoint is None
    assert session._active_scenario_id is None


def test_profile_gating_records_preflight_blocked_rows_without_public_delivery() -> (
    None
):
    corpus = load_scenario_corpus(
        Path(__file__).parents[1] / "desktop_e2e" / "scenarios" / "v1.json"
    )
    normal = next(
        item for item in corpus.scenarios if item.scenario_id == "state-normal"
    )
    locked = next(
        item for item in corpus.scenarios if item.scenario_id == "state-locked"
    )
    observed_preflight: dict[str, bool] = {}
    adapter_calls: list[str] = []

    class _Fixture:
        def reset(self, _scenario_id: str) -> str:
            return "completed"

        def ready(self, _scenario_id: str) -> bool:
            return True

        def matches(self, _scenario_id: str, _expected: str) -> bool:
            return True

        def recover(self, _scenario_id: str) -> str:
            return "completed"

    class _Cleanup:
        def release_owner(self, _owner: str) -> None:
            return None

        def snapshot(self) -> CleanupAudit:
            return _cleanup()

        def reset_sidecar(self) -> bool:
            return True

    class _Adapter:
        def observe(
            self, scenario_id: str, *, tool_name: str, arguments: Mapping[str, object]
        ) -> ScenarioObservation:
            adapter_calls.append(scenario_id)
            assert tool_name
            assert isinstance(arguments, dict)
            return ScenarioObservation(
                scenario_id=scenario_id,
                delivery="verified",
                schema_contract="valid",
                fixture_observation="matches",
                product_behavior="passed",
                comparison="matches",
            )

    def normal_host_preflight(_profile: HostStateProfile) -> HostPreflight:
        return probe_windows_host_state(
            platform_name=lambda: "Windows",
            desktop_api=_DesktopApi(),
            session_class=lambda: "console",
            fixture_foreground=lambda: True,
            fixture_integrity=lambda: "normal",
            server_integrity=lambda: "normal",
            public_server="available",
        )

    runtime = MatrixRuntime(
        fixture=_Fixture(),
        cleanup=_Cleanup(),
        adapter_factory=lambda _transport: _Adapter(),
        profile_probe=normal_host_preflight,
        record_preflight=lambda scenario_id, _transport, _preflight, permitted: (
            observed_preflight.__setitem__(scenario_id, permitted) or True
        ),
        require_legacy_oracle=False,
    )
    adapter = runtime.adapter_factory("streamable_http")

    normal_result = run_scenario(
        normal,
        transport="streamable_http",
        adapter=adapter,
        runtime=runtime,
    )
    locked_result = run_scenario(
        locked,
        transport="streamable_http",
        adapter=adapter,
        runtime=runtime,
    )

    assert observed_preflight == {"state-normal": True, "state-locked": False}
    assert adapter_calls == ["state-normal"]
    assert normal_result.observation.delivery == "verified"
    assert locked_result.observation.delivery == "not_started"
    assert locked_result.reason is TerminalReasonV1.HOST_PROFILE_MISMATCH


def test_failed_product_row_recovers_fixture_before_matching_postcondition() -> None:
    corpus = load_scenario_corpus(
        Path(__file__).parents[1] / "desktop_e2e" / "scenarios" / "v1.json"
    )
    scenario = next(
        item
        for item in corpus.scenarios
        if item.scenario_id == "recovery-injected-failure"
    )
    events: list[str] = []

    class _Fixture:
        recovered = False

        def reset(self, _scenario_id: str) -> str:
            events.append("reset")
            return "completed"

        def ready(self, _scenario_id: str) -> bool:
            return True

        def matches(self, _scenario_id: str, _expected: str) -> bool:
            events.append("matches")
            return self.recovered

        def recover(self, _scenario_id: str) -> str:
            events.append("recover")
            self.recovered = True
            return "completed"

    class _Cleanup:
        def release_owner(self, _owner: str) -> None:
            return None

        def snapshot(self) -> CleanupAudit:
            return _cleanup()

        def reset_sidecar(self) -> bool:
            return True

    class _Adapter:
        def observe(
            self,
            scenario_id: str,
            *,
            tool_name: str,
            arguments: Mapping[str, object],
        ) -> ScenarioObservation:
            assert tool_name == "drag"
            assert arguments
            return ScenarioObservation(
                scenario_id=scenario_id,
                delivery="started",
                schema_contract="valid",
                fixture_observation="matches",
                product_behavior="failed",
                comparison="matches",
            )

    runtime = MatrixRuntime(
        fixture=_Fixture(),
        cleanup=_Cleanup(),
        adapter_factory=lambda _transport: _Adapter(),
        profile_probe=lambda _profile: probe_windows_host_state(
            platform_name=lambda: "Windows",
            desktop_api=_DesktopApi(),
            session_class=lambda: "console",
            fixture_foreground=lambda: True,
            fixture_integrity=lambda: "normal",
            server_integrity=lambda: "normal",
            public_server="available",
        ),
        require_legacy_oracle=False,
    )

    result = run_scenario(
        scenario,
        transport="streamable_http",
        adapter=runtime.adapter_factory("streamable_http"),
        runtime=runtime,
        tool_name=scenario.tool_name,
        arguments=scenario.tool_arguments,
    )

    assert events == ["reset", "recover", "matches"]
    assert result.status is TerminalStatusV1.FAILED
    assert result.reason is TerminalReasonV1.PRODUCT_BEHAVIOR_FAILED


@pytest.mark.parametrize(
    ("scenario_id", "fixture_fault", "server_fault"),
    (
        ("sidecar-timeout-reset", "sidecar_timeout_reset", "sidecar-timeout"),
        ("recovery-injected-failure", "partial_input", "partial-input"),
    ),
)
def test_runner_fault_rows_use_external_bootstrap_and_installed_wheel_python(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    scenario_id: str,
    fixture_fault: str,
    server_fault: str,
) -> None:
    calls: list[object] = []

    class _Fixture:
        def inject_fault(self, scenario: str, fault: str) -> dict[str, str]:
            calls.append(("inject", scenario, fault))
            return {"fault": "accepted"}

    class _Cleanup:
        def begin_row(self) -> None:
            calls.append("begin-row")

    child = object()

    def launch(command: Sequence[str], **kwargs: object) -> object:
        calls.append(("launch", tuple(command), kwargs))
        return child

    session = desktop_e2e.RunnerOwnedHostSession(
        mode="public",
        transport="streamable_http",
        public_endpoint="http://127.0.0.1:18767/mcp",
    )
    session.installed_wheel = InstalledWheel(
        root=tmp_path / "venv",
        python=tmp_path / "venv" / "Scripts" / "python.exe",
        command=tmp_path / "venv" / "Scripts" / "winact-mcp.exe",
        version="0.1.0",
    )
    session._fixture = _Fixture()
    session._fault_bootstrap = tmp_path / "fault_server.py"
    session._cleanup_controller = _Cleanup()  # type: ignore[assignment]
    monkeypatch.setattr(session, "_endpoint_unreachable", lambda _endpoint: True)
    monkeypatch.setattr(session, "_wait_for_bound_server", lambda _endpoint: None)
    monkeypatch.setattr(desktop_e2e, "launch_isolated_process", launch)

    assert session._start_row_server(scenario_id, "streamable_http") is True

    assert calls[0] == ("inject", scenario_id, fixture_fault)
    launch_call = calls[1]
    assert isinstance(launch_call, tuple)
    command = launch_call[1]
    assert command == (
        str(session.installed_wheel.python),
        str(session._fault_bootstrap),
        "--fault",
        server_fault,
        "--transport",
        "streamable-http",
        "--host",
        "127.0.0.1",
        "--port",
        "18767",
    )
    assert launch_call[2] == {
        "cwd": session.installed_wheel.root,
        "input_enabled": True,
        "require_control_lease": False,
    }
    assert calls[2] == "begin-row"
    assert session._server is child


def test_runner_adapter_attests_only_exact_partial_delivery_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _Result:
        isError = False
        structuredContent = {
            "status": "error", "tool": "drag", "error": "input_partial",
            "data": {"status": "INPUT_PARTIAL", "action_receipt": {
                "status": "INPUT_PARTIAL",
                "delivery": {"requested": 2, "inserted": 1, "stage": "drag"},
            }},
        }

    async def result(*_args: object, **_kwargs: object) -> object:
        return _Result()

    exchanges: list[tuple[str, str, str]] = []
    monkeypatch.setattr(desktop_e2e, "_runner_sdk_tool_result", result)
    adapter = desktop_e2e._RunnerPublicAdapter(
        "http://127.0.0.1:8767/mcp", "streamable_http",
        on_verified_exchange=lambda endpoint, transport, scenario: (
            exchanges.append((endpoint, transport, scenario)) or True
        ),
    )
    observation = adapter.observe("recovery-injected-failure", tool_name="drag", arguments={})
    assert observation.delivery == "started"
    assert observation.schema_contract == "valid"
    assert observation.product_behavior == "failed"
    assert exchanges == [("http://127.0.0.1:8767/mcp", "streamable_http", "recovery-injected-failure")]
    assert adapter.evidence_kind == "runner_sdk_attesting"


def test_runner_wire_proof_requires_the_active_supervisor_child_and_exact_endpoint() -> (
    None
):
    class _RunningChild:
        def __init__(self, running: bool) -> None:
            self._running = running

        def running(self) -> bool:
            return self._running

    session = desktop_e2e.RunnerOwnedHostSession(
        mode="public",
        transport="streamable_http",
        public_endpoint="http://127.0.0.1:8767/mcp",
    )
    session._active_public_endpoint = "http://127.0.0.1:8767/mcp"
    session._active_public_transport = "streamable_http"
    session._active_scenario_id = "transport-streamable-http-discovery"
    session._server = _RunningChild(True)  # type: ignore[assignment]

    assert (
        session._mark_wire_exchange_verified(
            "http://127.0.0.1:8767/mcp",
            "streamable_http",
            "transport-streamable-http-discovery",
        )
        is True
    )
    assert session._wire_verified_records == {
        ("transport-streamable-http-discovery", "streamable_http", "normal")
    }

    rejected = desktop_e2e.RunnerOwnedHostSession(
        mode="public",
        transport="streamable_http",
        public_endpoint="http://127.0.0.1:8767/mcp",
    )
    rejected._active_public_endpoint = "http://127.0.0.1:8767/mcp"
    rejected._active_public_transport = "streamable_http"
    rejected._active_scenario_id = "transport-streamable-http-discovery"
    rejected._server = _RunningChild(True)  # type: ignore[assignment]

    assert (
        rejected._mark_wire_exchange_verified(
            "http://127.0.0.1:8768/mcp",
            "streamable_http",
            "transport-streamable-http-discovery",
        )
        is False
    )
    assert (
        rejected._mark_wire_exchange_verified(
            "http://127.0.0.1:8767/sse", "sse", "transport-sse-discovery"
        )
        is False
    )
    rejected._server = _RunningChild(False)  # type: ignore[assignment]
    assert (
        rejected._mark_wire_exchange_verified(
            "http://127.0.0.1:8767/mcp",
            "streamable_http",
            "transport-streamable-http-discovery",
        )
        is False
    )
    assert rejected._wire_verified_records == set()


def test_runner_cleanup_reduces_public_counts_then_disposes_its_child(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    responses = {
        "input_status": [
            {"status": "ok", "held_inputs": {"counts": {"keys": 0, "buttons": 0}}}
        ],
        "control_lease_status": [{"status": "ok", "control_lease": {"active": False}}],
    }

    def call(_endpoint: str, _transport: str, tool: str, _arguments: object) -> object:
        calls.append(tool)
        return responses[tool].pop(0)

    monkeypatch.setattr(desktop_e2e, "_runner_sdk_structured_data", call)
    cleanup = desktop_e2e._RunnerCleanupController(
        endpoint_provider=lambda: "http://127.0.0.1:8767/mcp",
        transport_provider=lambda: "streamable_http",
        child_live=lambda: True,
        fixture_foreground=lambda: True,
        dispose_child=lambda: True,
    )
    cleanup.begin_row()

    assert cleanup.snapshot() == _cleanup()
    assert calls == ["input_status", "control_lease_status"]


def test_runner_cleanup_emergency_release_is_fixture_and_child_guarded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    responses = {
        "input_status": [
            {"status": "ok", "held_inputs": {"counts": {"keys": 1, "buttons": 0}}},
            {"status": "ok", "held_inputs": {"counts": {"keys": 0, "buttons": 0}}},
        ],
        "control_lease_status": [
            {"status": "ok", "control_lease": {"active": False}},
            {"status": "ok", "control_lease": {"active": False}},
        ],
        "stop_all_input": [{"status": "released"}],
    }

    def call(_endpoint: str, _transport: str, tool: str, _arguments: object) -> object:
        calls.append(tool)
        return responses[tool].pop(0)

    monkeypatch.setattr(desktop_e2e, "_runner_sdk_structured_data", call)
    cleanup = desktop_e2e._RunnerCleanupController(
        endpoint_provider=lambda: "http://127.0.0.1:8767/mcp",
        transport_provider=lambda: "streamable_http",
        child_live=lambda: True,
        fixture_foreground=lambda: True,
        dispose_child=lambda: True,
    )
    cleanup.begin_row()

    assert cleanup.snapshot() == _cleanup()
    assert calls == [
        "input_status",
        "control_lease_status",
        "stop_all_input",
        "input_status",
        "control_lease_status",
    ]


@pytest.mark.parametrize(
    ("fixture_foreground", "child_live", "disposed"),
    [(False, True, True), (True, False, True), (True, True, False)],
)
def test_runner_cleanup_unknown_or_guarded_failures_never_emit_zero_audit(
    monkeypatch: pytest.MonkeyPatch,
    fixture_foreground: bool,
    child_live: bool,
    disposed: bool,
) -> None:
    calls: list[str] = []

    def call(_endpoint: str, _transport: str, tool: str, _arguments: object) -> object:
        calls.append(tool)
        if tool == "input_status":
            return {
                "status": "ok",
                "held_inputs": {"counts": {"keys": 1, "buttons": 0}},
            }
        if tool == "control_lease_status":
            return {"status": "ok", "control_lease": {"active": False}}
        if tool == "stop_all_input":
            return {"status": "released"}
        raise AssertionError("unexpected cleanup tool")

    monkeypatch.setattr(desktop_e2e, "_runner_sdk_structured_data", call)
    cleanup = desktop_e2e._RunnerCleanupController(
        endpoint_provider=lambda: "http://127.0.0.1:8767/mcp",
        transport_provider=lambda: "streamable_http",
        child_live=lambda: child_live,
        fixture_foreground=lambda: fixture_foreground,
        dispose_child=lambda: disposed,
    )
    cleanup.begin_row()

    audit = cleanup.snapshot()

    assert audit != _cleanup()
    assert ("stop_all_input" in calls) is (fixture_foreground and child_live)
    assert audit.held_keys in {1, None}
    assert audit.sidecar_live is (False if disposed else None)
    assert audit.sidecar_quarantined is (False if disposed else None)


def test_isolated_wheel_supervisor_keeps_exact_installed_version_and_rejects_categories(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repository = tmp_path / "repository"
    temporary = tmp_path / "temporary"
    repository.mkdir()
    temporary.mkdir()
    wheel = tmp_path / "winact_mcp-0.1.0-py3-none-any.whl"
    wheel.touch()
    calls: list[tuple[str, ...]] = []
    environments: list[Mapping[str, str]] = []
    venv_paths: list[Path] = []

    def command_runner(command: Sequence[str], **kwargs: object) -> str:
        calls.append(tuple(command))
        environment = kwargs.get("env")
        assert isinstance(environment, Mapping)
        environments.append(environment)
        if "importlib.metadata" in " ".join(command):
            return "0.1.0\n"
        if "winact_mcp.__file__" in " ".join(command):
            return str(
                venv_paths[-1]
                / "Lib"
                / "site-packages"
                / "winact_mcp"
                / "__init__.py"
            )
        return ""

    def create_venv(path: Path) -> None:
        venv_paths.append(path)
        scripts = path / "Scripts"
        scripts.mkdir(parents=True)
        (scripts / "winact-mcp.exe").touch()

    supervisor = InstalledWheelSupervisor(
        repository_root=repository,
        temporary_root=temporary,
        wheel_builder=lambda _: wheel,
        venv_creator=create_venv,
        command_runner=command_runner,
    )

    installed = supervisor.prepare()

    assert installed.version == "0.1.0"
    assert installed.command.name == "winact-mcp.exe"
    assert any("[windows]" in " ".join(call) for call in calls)
    assert environments
    assert all("PYTHONPATH" not in environment for environment in environments)
    assert all("PYTHONHOME" not in environment for environment in environments)
    assert all(environment["PYTHONNOUSERSITE"] == "1" for environment in environments)

    def category_runner(command: Sequence[str], **_: object) -> str:
        if "winact_mcp.__file__" in " ".join(command):
            return str(
                venv_paths[-1]
                / "Lib"
                / "site-packages"
                / "winact_mcp"
                / "__init__.py"
            )
        return "installed\n"

    invalid = InstalledWheelSupervisor(
        repository_root=repository,
        temporary_root=temporary,
        wheel_builder=lambda _: wheel,
        venv_creator=create_venv,
        command_runner=category_runner,
    )
    with pytest.raises(ValueError, match="installed_wheel_version"):
        invalid.prepare()

    probe_calls: list[Mapping[str, str]] = []

    def probe_runner(_command: Sequence[str], **kwargs: object) -> str:
        environment = kwargs.get("env")
        assert isinstance(environment, Mapping)
        probe_calls.append(environment)
        return "normal\n"

    monkeypatch.setattr(desktop_e2e.os, "name", "nt")
    monkeypatch.setattr(desktop_e2e, "_run_checked", probe_runner)
    monkeypatch.setenv("PYTHONPATH", str(repository))
    monkeypatch.setenv("PYTHONHOME", str(repository))
    assert desktop_e2e.probe_clean_venv_integrity(installed) == "normal"
    assert probe_calls
    assert "PYTHONPATH" not in probe_calls[0]
    assert "PYTHONHOME" not in probe_calls[0]
    assert probe_calls[0]["PYTHONNOUSERSITE"] == "1"


@pytest.mark.skipif(
    sys.platform != "win32" or os.environ.get("WINACT_MCP_REAL_HOST") != "1",
    reason="requires a real Windows process token",
)
def test_real_windows_clean_venv_integrity_probe_is_available() -> None:
    scripts = Path(sys.executable).resolve().parent
    installed = InstalledWheel(
        root=Path(sys.prefix).resolve(),
        python=Path(sys.executable).resolve(),
        command=scripts / "winact-mcp.exe",
        version="0.1.0",
    )

    assert desktop_e2e.probe_clean_venv_integrity(installed) in {"normal", "elevated"}


class _LoopbackExchange:
    def __init__(self, *, fixture: str = "matches", result_code: str = "ok") -> None:
        self.fixture = fixture
        self.result_code = result_code
        self.calls: list[tuple[str, str, str, str]] = []

    def __call__(
        self,
        endpoint: str,
        method: str,
        path: str,
        payload: Mapping[str, Any] | None,
    ) -> Mapping[str, object]:
        message = "" if payload is None else str(payload.get("method", ""))
        self.calls.append((endpoint, method, path, message))
        if path == "/sse":
            return {
                "state": "ok",
                "message_path": "/messages?session_id=opaque-session",
            }
        if message in {"initialize", "notifications/initialized"}:
            return {"state": "ok"}
        if message == "tools/list":
            return {"state": "ok", "tool_count": 52, "manifest": "matched"}
        if message == "tools/call":
            return {
                "state": "ok",
                "result_code": self.result_code,
                "fixture": self.fixture,
                "product": "passed",
            }
        return {"state": "invalid"}


def test_streamable_http_adapter_uses_fresh_loopback_mcp_lifecycle() -> None:
    exchange = _LoopbackExchange()
    adapter = PublicMcpAdapter(
        StreamableHttpSession("http://127.0.0.1:8767/mcp", exchange)
    )

    observation = adapter.observe("state-normal")

    assert exchange.calls == [
        ("http://127.0.0.1:8767/mcp", "POST", "/mcp", "initialize"),
        ("http://127.0.0.1:8767/mcp", "POST", "/mcp", "tools/list"),
        ("http://127.0.0.1:8767/mcp", "POST", "/mcp", "tools/call"),
    ]
    assert observation.to_dict() == {
        "scenario_id": "state-normal",
        "delivery": "verified",
        "schema_contract": "valid",
        "fixture_observation": "matches",
        "product_behavior": "passed",
        "comparison": "matches",
    }


def test_sse_adapter_uses_negotiated_messages_route_and_initialized_notification() -> (
    None
):
    exchange = _LoopbackExchange()
    adapter = PublicMcpAdapter(LegacySseSession("http://127.0.0.1:8767/sse", exchange))

    observation = adapter.observe("state-rdp")

    assert [call[1:3] for call in exchange.calls] == [
        ("GET", "/sse"),
        ("POST", "/messages?session_id=opaque-session"),
        ("POST", "/messages?session_id=opaque-session"),
        ("POST", "/messages?session_id=opaque-session"),
        ("POST", "/messages?session_id=opaque-session"),
    ]
    assert [call[3] for call in exchange.calls] == [
        "",
        "initialize",
        "notifications/initialized",
        "tools/list",
        "tools/call",
    ]
    assert {call[0] for call in exchange.calls} == {"http://127.0.0.1:8767/sse"}
    assert "opaque-session" not in observation.to_dict().values()


@pytest.mark.parametrize(
    "session_factory",
    [
        lambda exchange: StreamableHttpSession("http://127.0.0.1:8767/mcp", exchange),
        lambda exchange: LegacySseSession("http://127.0.0.1:8767/sse", exchange),
    ],
)
def test_transport_refuses_an_exchange_targeted_at_another_endpoint(
    session_factory: object,
) -> None:
    assert callable(session_factory)

    def wrong_target(
        endpoint: str,
        _method: str,
        _path: str,
        _payload: Mapping[str, Any] | None,
    ) -> Mapping[str, object]:
        if endpoint not in {"http://127.0.0.1:8768/mcp", "http://127.0.0.1:8768/sse"}:
            raise ValueError("exchange_endpoint_mismatch")
        return {"state": "invalid"}

    observation = PublicMcpAdapter(session_factory(wrong_target)).observe(
        "state-normal"
    )

    assert observation.delivery == "not_started"
    assert observation.schema_contract == "not_applicable"


def test_adapter_fixture_mismatch_is_resolved_only_by_the_terminal_taxonomy() -> None:
    exchange = _LoopbackExchange(fixture="mismatch")
    observation = PublicMcpAdapter(
        StreamableHttpSession("http://127.0.0.1:8767/mcp", exchange)
    ).observe("state-normal")
    preflight = probe_windows_host_state(
        platform_name=lambda: "Windows",
        desktop_api=_DesktopApi(),
        session_class=lambda: "console",
        fixture_foreground=lambda: True,
        fixture_integrity=lambda: "normal",
        server_integrity=lambda: "normal",
        public_server="available",
        legacy_oracle="available",
    )

    assert resolve_terminal_outcome(
        preflight,
        observation,
        _cleanup(),
        requested_profile=HostStateProfile.NORMAL,
    ) == (
        TerminalStatusV1.FAILED,
        TerminalReasonV1.FIXTURE_OBSERVATION_MISMATCH,
    )


@pytest.mark.parametrize("result_code", ("failed", "unavailable"))
def test_adapter_rejects_non_success_result_codes_before_claiming_delivery(
    result_code: str,
) -> None:
    observation = PublicMcpAdapter(
        StreamableHttpSession(
            "http://127.0.0.1:8767/mcp", _LoopbackExchange(result_code=result_code)
        )
    ).observe("state-normal")

    assert observation.to_dict() == {
        "scenario_id": "state-normal",
        "delivery": "not_started",
        "schema_contract": "invalid",
        "fixture_observation": "not_applicable",
        "product_behavior": "not_applicable",
        "comparison": "not_applicable",
    }


@pytest.mark.parametrize(
    ("session_factory", "session_endpoint"),
    [
        (
            lambda exchange: StreamableHttpSession(
                "http://127.0.0.1:8768/mcp", exchange
            ),
            "http://127.0.0.1:8768/mcp",
        ),
        (
            lambda exchange: LegacySseSession("http://127.0.0.1:8768/sse", exchange),
            "http://127.0.0.1:8768/sse",
        ),
    ],
)
def test_legacy_oracle_rejects_sessions_bound_to_a_different_endpoint(
    session_factory: object, session_endpoint: str
) -> None:
    assert callable(session_factory)
    session = session_factory(_LoopbackExchange())

    with pytest.raises(ValueError, match="legacy_oracle_endpoint"):
        LegacyOracleAdapter(
            session_endpoint.replace(":8768", ":8767"),
            session,
            LegacyScenarioTranslator(
                lambda _scenario_id, *, tool_name, arguments: (
                    tool_name,
                    dict(arguments),
                )
            ),
        )


def test_direct_runner_cli_prints_only_the_canonical_table() -> None:
    result = subprocess.run(
        [
            sys.executable,
            str(Path(__file__).parents[2] / "scripts" / "desktop_e2e.py"),
            "--print-terminal-taxonomy",
        ],
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0
    table = __import__("json").loads(result.stdout)
    assert len(table) == 23
    assert set(table[0]) == {"precedence", "reason", "status"}


def test_synthetic_sidecar_fault_is_not_native_lifecycle_evidence():
    scenario = next(
        item
        for item in load_scenario_corpus(
            Path(__file__).parents[1] / "desktop_e2e" / "scenarios" / "v1.json"
        ).scenarios
        if item.scenario_id == "sidecar-timeout-reset"
    )
    runtime = MatrixRuntime(
        fixture=None,
        cleanup=None,
        adapter_factory=lambda _: None,
        profile_probe=lambda _: desktop_e2e._unknown_preflight(),
    )
    preflight = desktop_e2e._scenario_preflight(scenario, runtime)
    assert preflight.declared_capability == "unavailable"


@pytest.mark.parametrize(
    "failure",
    (
        "runner_public_tool_schema",
        "fixture_attestation_invalid",
        "host_runtime_factory_invalid",
        "legacy_private_bad_evidence",
        "unknown_validation_failure",
    ),
)
def test_cli_malformed_evidence_is_failed_not_prerequisite_blocked(
    monkeypatch, capsys, tmp_path, failure
):
    import json

    def invalid(_root):
        raise ValueError(failure)

    monkeypatch.setattr(desktop_e2e, "ensure_external_report_root", invalid)
    result = desktop_e2e.main(
        [
            "--mode",
            "public",
            "--report-root",
            str(tmp_path),
            "--fixture-url",
            "http://127.0.0.1:9901",
            "--public-url",
            "http://127.0.0.1:9902/mcp",
        ]
    )
    assert result == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed",
        "reason": "schema_contract_invalid",
    }
