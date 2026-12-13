"""Portable no-false-parity contracts for the Phase 5 legacy oracle lane."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
import tempfile

import pytest
import desktop_e2e

from desktop_e2e import (
    HostMatrixConfig,
    MatrixRuntime,
    aggregate_scoped_reports,
    build_host_matrix_report,
    execute_configured_host_mode,
    execute_configured_host_scope,
    load_host_matrix_config,
    main,
    promote_validated_report,
    run_differential,
    run_legacy,
    write_validated_report,
)
from tests.desktop_e2e.adapters import (
    LegacyOracleAdapter,
    LegacyScenarioTranslator,
    StreamableHttpSession,
)
from tests.desktop_e2e import models as e2e_models
from tests.desktop_e2e.models import (
    CleanupAudit,
    DesktopE2EReport,
    DiffEntry,
    HostPreflight,
    HostStateProfile,
    NormalizedObservation,
    ScenarioRecord,
    ScenarioObservation,
    TerminalReasonV1,
    TerminalStatusV1,
    canonical_report_json,
    load_scenario_corpus,
    resolve_terminal_outcome,
    validate_final_report,
    validate_scoped_report,
)
from tests.desktop_e2e.normalizer import compare_scenario_observations


_CORPUS = Path(__file__).parents[1] / "desktop_e2e" / "scenarios" / "v1.json"
_SCENARIO_CORPUS = load_scenario_corpus(_CORPUS)


def _test_runner_attestation() -> object:
    """Exercise the private boundary without exposing a test production factory."""

    return desktop_e2e._RunnerEvidenceAttestation(
        desktop_e2e._RUNNER_EVIDENCE_CAPABILITY
    )


def _normal_values() -> dict[str, object]:
    return {
        "terminal_status": "passed",
        "terminal_reason": "normal_delivery_verified",
        "delivery": "verified",
        "fixture_state": "matched",
        "time_bucket": "2026-07-20T10:23:45Z",
        "handle_category": 1234,
        "process_category": 4321,
        "session_category": "session-opaque",
        "transport_category": "connection-opaque",
        "capabilities": ["bounded", "available"],
        "image_result": {
            "width": 640,
            "height": 480,
            "mask_id": "fixture_region",
            "metric": "mean_absolute_error",
            "tolerance_class": "exact",
            "matched": True,
        },
    }


def _normal_preflight(**overrides: str) -> HostPreflight:
    values = {
        "platform": "windows",
        "interactive_session": "available",
        "input_desktop": "available",
        "fixture": "available",
        "public_server": "available",
        "legacy_oracle": "available",
        "rdp_delivery": "not_rdp",
        "integrity_relation": "same_integrity",
        "declared_capability": "available",
        "observed_profile": "normal",
        "facts_consistency": "consistent",
    }
    values.update(overrides)
    return HostPreflight(**values)


def _zero_cleanup() -> CleanupAudit:
    return CleanupAudit(
        held_keys=0,
        held_buttons=0,
        active_leases=0,
        sidecar_live=False,
        sidecar_quarantined=False,
        fixture_reset="completed",
    )


class _GenericLegacySession:
    def __init__(self) -> None:
        self.endpoint = "http://127.0.0.1:8767/mcp"
        self.calls: list[tuple[str, dict[str, object]]] = []

    def execute(
        self, *, tool_name: str, arguments: dict[str, object]
    ) -> tuple[bool, bool, str, str]:
        self.calls.append((tool_name, arguments))
        return True, True, "matches", "passed"


def test_legacy_adapter_translates_only_generic_row_and_returns_public_shape() -> None:
    session = _GenericLegacySession()
    translator = LegacyScenarioTranslator(
        lambda _scenario_id, *, tool_name, arguments: (tool_name, dict(arguments))
    )
    adapter = LegacyOracleAdapter("http://127.0.0.1:8767/mcp", session, translator)

    observation = adapter.observe(
        "input-click", tool_name="click", arguments={"target": "fixture_primary"}
    )

    assert observation == ScenarioObservation(
        scenario_id="input-click",
        delivery="verified",
        schema_contract="valid",
        fixture_observation="matches",
        product_behavior="passed",
        comparison="matches",
    )
    assert session.calls == [("click", {"target": "fixture_primary"})]
    assert not hasattr(adapter, "registry")
    with pytest.raises(ValueError, match="endpoint_not_loopback"):
        LegacyOracleAdapter("http://legacy.example/mcp", session, translator)


def test_unavailable_oracle_resolves_to_authoritative_blocked_pair() -> None:
    session = StreamableHttpSession(
        "http://127.0.0.1:8767/mcp",
        lambda _endpoint, _method, _path, _payload: (_ for _ in ()).throw(
            ConnectionError()
        ),
    )
    adapter = LegacyOracleAdapter(
        "http://127.0.0.1:8767/mcp",
        session,
        LegacyScenarioTranslator(
            lambda _scenario_id, *, tool_name, arguments: (tool_name, dict(arguments))
        ),
    )

    observation = adapter.observe("input-click", tool_name="click", arguments={})
    assert observation.delivery == "not_started"
    assert resolve_terminal_outcome(
        _normal_preflight(legacy_oracle="unavailable"),
        observation,
        _zero_cleanup(),
        requested_profile="normal",
    ) == (TerminalStatusV1.BLOCKED, TerminalReasonV1.LEGACY_ORACLE_UNAVAILABLE)


def test_comparison_matches_only_equal_valid_normalized_observations_and_pairs() -> (
    None
):
    scenario = load_scenario_corpus(_CORPUS).scenarios[0]
    values = _normal_values()

    comparison = compare_scenario_observations(
        scenario,
        public=values,
        legacy=dict(values),
        public_outcome=(
            TerminalStatusV1.PASSED,
            TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
        ),
        legacy_outcome=(
            TerminalStatusV1.PASSED,
            TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
        ),
    )

    assert comparison.state == "matched"
    assert comparison.differences == ()


def test_missing_or_unobserved_oracle_is_not_compared_even_when_public_looks_successful() -> (
    None
):
    scenario = load_scenario_corpus(_CORPUS).scenarios[0]

    comparison = compare_scenario_observations(
        scenario,
        public=_normal_values(),
        legacy=None,
        public_outcome=(
            TerminalStatusV1.PASSED,
            TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
        ),
        legacy_outcome=None,
    )

    assert comparison.state == "not_compared"
    assert comparison.differences == ()


def test_mismatch_uses_only_sorted_safe_scalar_difference_records() -> None:
    scenario = load_scenario_corpus(_CORPUS).scenarios[0]
    legacy = _normal_values()
    legacy["fixture_state"] = "mismatch"

    comparison = compare_scenario_observations(
        scenario,
        public=_normal_values(),
        legacy=legacy,
        public_outcome=(
            TerminalStatusV1.PASSED,
            TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
        ),
        legacy_outcome=(
            TerminalStatusV1.PASSED,
            TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
        ),
    )

    assert comparison.state == "mismatched"
    assert [entry.to_dict() for entry in comparison.differences] == [
        {
            "scenario_id": "transport-streamable-http-discovery",
            "category": "behavior",
            "field": "fixture_state",
            "public": "matched",
            "legacy": "mismatch",
        }
    ]


@pytest.mark.parametrize(
    "mutator",
    [
        lambda values: values.update({"window_text": "private desktop text"}),
        lambda values: values["image_result"].update({"pixels": "private"}),
    ],
)
def test_malformed_or_private_legacy_material_cannot_become_parity(
    mutator: object,
) -> None:
    scenario = load_scenario_corpus(_CORPUS).scenarios[0]
    legacy = _normal_values()
    assert callable(mutator)
    mutator(legacy)

    with pytest.raises(ValueError):
        compare_scenario_observations(
            scenario,
            public=_normal_values(),
            legacy=legacy,
            public_outcome=(
                TerminalStatusV1.PASSED,
                TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
            ),
            legacy_outcome=(
                TerminalStatusV1.PASSED,
                TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
            ),
        )


def _final_report(**overrides: object) -> DesktopE2EReport:
    config = _matrix_config()
    scenario_corpus = _SCENARIO_CORPUS
    scopes = sorted(
        {
            (scenario.transport, scenario.requested_profile.value)
            for scenario in _SCENARIO_CORPUS.scenarios
        }
    )
    scoped_reports = [
        build_host_matrix_report(
            mode="public",
            transport=transport,
            profile=profile,
            config=config,
        )[0]
        for transport, profile in scopes
    ]
    report = aggregate_scoped_reports(
        scoped_reports,
        scenario_corpus=_SCENARIO_CORPUS,
        attestation=_test_runner_attestation(),
    )
    assert scenario_corpus == _SCENARIO_CORPUS
    return replace(report, **overrides)


def _differential_report(**overrides: object) -> DesktopE2EReport:
    report = _final_report(mode="differential", comparison_state="matched")
    normalized: list[NormalizedObservation] = []
    for record in report.scenario_records:
        scenario = next(
            item
            for item in _SCENARIO_CORPUS.scenarios
            if item.scenario_id == record.scenario_id
        )
        for field in e2e_models._declared_normalized_fields(scenario):
            value: object = (
                True
                if field == "image_matched"
                else 1
                if field in {"image_width", "image_height"}
                else "available"
            )
            normalized.append(NormalizedObservation(record.scenario_id, field, value))
    return replace(
        report,
        normalized_observations=tuple(
            sorted(normalized, key=lambda item: (item.scenario_id, item.field))
        ),
        **overrides,
    )


@pytest.mark.parametrize("version", ["", "installed", "available", "version/unsafe"])
def test_final_report_requires_exact_clean_wheel_version(version: str) -> None:
    with pytest.raises(ValueError, match="installed_wheel_version"):
        validate_final_report(
            _final_report(installed_wheel_version=version),
            scenario_corpus=_SCENARIO_CORPUS,
        )


def test_final_report_requires_every_declared_row_and_re_resolves_taxonomy_pairs() -> (
    None
):
    with pytest.raises(ValueError, match="report_required_scenarios"):
        validate_final_report(
            _final_report(scenario_records=()),
            scenario_corpus=_SCENARIO_CORPUS,
        )

    forged = _final_report(
        scenario_records=(
            ScenarioRecord(
                scenario_id="state-normal",
                transport="streamable_http",
                profile="normal",
                preflight=_normal_preflight(),
                observation=ScenarioObservation(
                    scenario_id="state-normal",
                    delivery="not_started",
                    schema_contract="not_applicable",
                    fixture_observation="not_applicable",
                    product_behavior="not_applicable",
                    comparison="not_applicable",
                ),
                cleanup=_zero_cleanup(),
                status=TerminalStatusV1.PASSED,
                reason=TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
            ),
        ),
    )
    with pytest.raises(ValueError, match="scenario_record_terminal_outcome"):
        validate_final_report(forged, scenario_corpus=_SCENARIO_CORPUS)


def test_final_report_binds_every_record_to_the_canonical_scenario_declaration() -> (
    None
):
    report = _final_report()

    transport_forgery = report.to_dict()
    transport_forgery["scenario_records"][0]["transport"] = "sse"
    with pytest.raises(ValueError, match="scenario_record_transport_declaration"):
        validate_final_report(transport_forgery, scenario_corpus=_SCENARIO_CORPUS)

    profile_forgery = report.to_dict()
    profile_record = next(
        record
        for record in profile_forgery["scenario_records"]
        if record["scenario_id"] == "state-normal"
    )
    profile_record["profile"] = "elevated"
    profile_record["status"] = "blocked"
    profile_record["reason"] = "host_profile_mismatch"
    with pytest.raises(ValueError, match="scenario_record_profile_declaration"):
        validate_final_report(profile_forgery, scenario_corpus=_SCENARIO_CORPUS)

    fact_forgery = report.to_dict()
    next(
        record
        for record in fact_forgery["scenario_records"]
        if record["scenario_id"] == "recovery-injected-failure"
    )["observation"]["comparison"] = "mismatch"
    with pytest.raises(ValueError, match="scenario_record_observation_declaration"):
        validate_final_report(fact_forgery, scenario_corpus=_SCENARIO_CORPUS)

    outcome_forgery = report.to_dict()
    negative_record = next(
        record
        for record in outcome_forgery["scenario_records"]
        if record["scenario_id"] == "recovery-injected-failure"
    )
    negative_record["status"] = "passed"
    negative_record["reason"] = "normal_delivery_verified"
    negative_record["observation"] = {
        "scenario_id": "recovery-injected-failure",
        "delivery": "verified",
        "schema_contract": "valid",
        "fixture_observation": "matches",
        "product_behavior": "passed",
        "comparison": "matches",
    }
    with pytest.raises(ValueError, match="scenario_record_terminal_declaration"):
        validate_final_report(outcome_forgery, scenario_corpus=_SCENARIO_CORPUS)


def test_differential_report_cannot_pass_without_a_valid_matched_comparison() -> None:
    with pytest.raises(ValueError, match="report_differential_normalized_coverage"):
        validate_final_report(
            _final_report(mode="differential", comparison_state="matched"),
            scenario_corpus=_SCENARIO_CORPUS,
        )

    mismatch = _final_report(
        mode="differential",
        comparison_state="mismatched",
        differences=(
            DiffEntry(
                "state-normal", "behavior", "fixture_state", "matched", "mismatch"
            ),
        ),
    )
    with pytest.raises(ValueError, match="report_differential_normalized_coverage"):
        validate_final_report(mismatch, scenario_corpus=_SCENARIO_CORPUS)


def test_differential_report_requires_complete_declared_comparison_evidence() -> None:
    report = _differential_report()
    validate_final_report(report, scenario_corpus=_SCENARIO_CORPUS)

    with pytest.raises(ValueError, match="report_differential_normalized_coverage"):
        validate_final_report(
            replace(report, normalized_observations=report.normalized_observations[1:]),
            scenario_corpus=_SCENARIO_CORPUS,
        )
    with pytest.raises(ValueError, match="report_differential_normalized_coverage"):
        validate_final_report(
            replace(
                report,
                normalized_observations=tuple(
                    sorted(
                        (
                            *report.normalized_observations,
                            report.normalized_observations[0],
                        ),
                        key=lambda item: (item.scenario_id, item.field),
                    )
                ),
            ),
            scenario_corpus=_SCENARIO_CORPUS,
        )
    with pytest.raises(ValueError, match="report_differential_difference_scope"):
        validate_final_report(
            replace(
                report,
                differences=(
                    DiffEntry(
                        "state-normal", "cleanup", "cleanup", "available", "unavailable"
                    ),
                ),
                comparison_state="mismatched",
            ),
            scenario_corpus=_SCENARIO_CORPUS,
        )
    with pytest.raises(ValueError, match="report_differential_difference_duplicate"):
        validate_final_report(
            replace(
                report,
                differences=(
                    DiffEntry(
                        "state-normal",
                        "behavior",
                        "fixture_state",
                        "available",
                        "unavailable",
                    ),
                    DiffEntry(
                        "state-normal",
                        "behavior",
                        "fixture_state",
                        "available",
                        "unavailable",
                    ),
                ),
                comparison_state="mismatched",
            ),
            scenario_corpus=_SCENARIO_CORPUS,
        )
    with pytest.raises(ValueError, match="report_comparison_state"):
        validate_final_report(
            replace(report, comparison_state="mismatched"),
            scenario_corpus=_SCENARIO_CORPUS,
        )


def test_final_report_serializes_only_validated_safe_fields() -> None:
    report = _final_report()
    validate_final_report(report, scenario_corpus=_SCENARIO_CORPUS)
    payload = __import__("json").loads(
        canonical_report_json(report, scenario_corpus=_SCENARIO_CORPUS)
    )

    assert payload["installed_wheel_version"] == "0.1.0"
    assert payload["comparison_state"] == "not_compared"
    assert set(payload["scenario_records"][0]) == {
        "cleanup",
        "observation",
        "preflight",
        "profile",
        "reason",
        "scenario_id",
        "status",
        "transport",
    }
    payload["scenario_records"][0]["legacy_payload"] = "private"
    with pytest.raises(ValueError, match="scenario_record_keys"):
        validate_final_report(payload, scenario_corpus=_SCENARIO_CORPUS)


def test_public_report_serializes_rows_without_an_unused_legacy_oracle() -> None:
    report = _final_report(
        preflight=_normal_preflight(legacy_oracle="not_checked"),
    )

    validate_final_report(report, scenario_corpus=_SCENARIO_CORPUS)
    assert (
        __import__("json").loads(
            canonical_report_json(report, scenario_corpus=_SCENARIO_CORPUS)
        )["mode"]
        == "public"
    )


def test_legacy_and_differential_preflight_modes_cannot_claim_parity_without_host_evidence(
    tmp_path: Path,
) -> None:
    legacy = run_legacy(
        requested_profile="unavailable",
        transport="streamable_http",
        report_root=tmp_path / "legacy-report",
        fixture_endpoint="http://127.0.0.1:8766/control",
        legacy_endpoint=None,
        lock_path=tmp_path / "legacy.lock",
        platform_name=lambda: "Darwin",
    )
    differential = run_differential(
        requested_profile="unavailable",
        transport="streamable_http",
        report_root=tmp_path / "differential-report",
        public_endpoint="http://127.0.0.1:8766/mcp",
        fixture_endpoint="http://127.0.0.1:8766/control",
        legacy_endpoint=None,
        lock_path=tmp_path / "differential.lock",
        platform_name=lambda: "Darwin",
    )

    assert legacy.outcome == (
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.UNSUPPORTED_PLATFORM,
    )
    assert differential.outcome == legacy.outcome
    assert differential.comparison_state == "not_compared"


def test_public_mode_does_not_require_a_legacy_oracle_to_resolve_its_own_host_result() -> (
    None
):
    observation = ScenarioObservation(
        scenario_id="state-normal",
        delivery="verified",
        schema_contract="valid",
        fixture_observation="matches",
        product_behavior="passed",
        comparison="matches",
    )

    assert resolve_terminal_outcome(
        _normal_preflight(legacy_oracle="not_checked"),
        observation,
        _zero_cleanup(),
        requested_profile="normal",
        require_legacy_oracle=False,
    ) == (
        TerminalStatusV1.PASSED,
        TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
    )


def test_unattested_external_report_cannot_be_promoted_to_an_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with tempfile.TemporaryDirectory(prefix="desktop-e2e-report-") as temporary:
        source = write_validated_report(
            _final_report(),
            report_root=Path(temporary),
            scenario_corpus=_SCENARIO_CORPUS,
            attestation=_test_runner_attestation(),
        )
        artifact = (
            tmp_path / "artifacts" / "validation" / "phase-05-windows-host-e2e.json"
        )
        monkeypatch.setattr(desktop_e2e, "_approved_artifact_path", lambda: artifact)
        with pytest.raises(ValueError, match="runner_evidence_attestation_required"):
            promote_validated_report(
                source,
                artifact=artifact,
                scenario_corpus=_SCENARIO_CORPUS,
            )
        assert not artifact.exists()


def test_unattested_final_report_cannot_be_written_to_external_evidence(
    tmp_path: Path,
) -> None:
    """A schema-valid synthetic matrix is not runner-owned evidence."""

    report_root = tmp_path / "external-reports"
    report_root.mkdir()

    with pytest.raises(ValueError, match="runner_evidence_attestation_required"):
        write_validated_report(
            _final_report(),
            report_root=report_root,
            scenario_corpus=_SCENARIO_CORPUS,
        )

    assert list(report_root.iterdir()) == []


def test_artifact_promotion_rejects_unapproved_paths_and_symlink_escapes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    with tempfile.TemporaryDirectory(prefix="desktop-e2e-report-") as temporary:
        source = write_validated_report(
            _final_report(),
            report_root=Path(temporary),
            scenario_corpus=_SCENARIO_CORPUS,
            attestation=_test_runner_attestation(),
        )
        with pytest.raises(ValueError, match="artifact_path_unsafe"):
            promote_validated_report(
                source,
                artifact=tmp_path / "unapproved.json",
                scenario_corpus=_SCENARIO_CORPUS,
                attestation=_test_runner_attestation(),
            )

    repository = tmp_path / "repository"
    script_path = repository / "scripts" / "desktop_e2e.py"
    script_path.parent.mkdir(parents=True)
    script_path.touch()
    outside = tmp_path / "outside"
    outside.mkdir()
    (repository / "artifacts").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(desktop_e2e, "__file__", str(script_path))
    with pytest.raises(ValueError, match="artifact_root_unsafe"):
        desktop_e2e._approved_artifact_path()


def test_windows_runbook_requires_ordered_differential_evidence_acceptance() -> None:
    runbook = (Path(__file__).parents[2] / "docs" / "windows-host-e2e.md").read_text(
        encoding="utf-8"
    )

    assert runbook.index("--transport streamable_http") < runbook.index(
        "--transport sse"
    )
    assert runbook.index("--transport sse") < runbook.index("--mode differential")
    for required in (
        "--legacy-url <LOOPBACK_LEGACY_ENDPOINT>",
        "--print-terminal-taxonomy",
        "TERMINAL_OUTCOME_TAXONOMY_V1",
        "installed_wheel_version",
        "artifacts/validation/phase-05-windows-host-e2e.json",
        "Do not hand-author, edit, or upgrade an artifact to `passed`.",
    ):
        assert required in runbook


class _MatrixFixture:
    def reset(self, _scenario_id: str) -> str:
        return "completed"

    def ready(self, _scenario_id: str) -> bool:
        return True

    def matches(self, _scenario_id: str, _expected: str) -> bool:
        return True

    def recover(self, _scenario_id: str) -> str:
        return "completed"


class _MatrixCleanup:
    def release_owner(self, _owner: str) -> None:
        return None

    def snapshot(self) -> CleanupAudit:
        return _zero_cleanup()

    def reset_sidecar(self) -> bool:
        return True


class _MatrixAdapter:
    def observe(
        self, scenario_id: str, *, tool_name: str, arguments: object
    ) -> ScenarioObservation:
        assert tool_name
        assert isinstance(arguments, dict)
        failed = scenario_id in {"sidecar-timeout-reset", "recovery-injected-failure"}
        return ScenarioObservation(
            scenario_id=scenario_id,
            delivery="started" if failed else "verified",
            schema_contract="valid",
            fixture_observation="matches",
            product_behavior="failed" if failed else "passed",
            comparison="matches",
        )


def _matrix_preflight(profile: object) -> HostPreflight:
    assert isinstance(profile, str) or hasattr(profile, "value")
    profile_value = getattr(profile, "value", profile)
    if profile_value == "elevated":
        return _normal_preflight(
            observed_profile="elevated", integrity_relation="server_lower_than_target"
        )
    if profile_value == "locked":
        return _normal_preflight(
            input_desktop="locked", fixture="unavailable", observed_profile="locked"
        )
    if profile_value == "rdp":
        return _normal_preflight(observed_profile="rdp", rdp_delivery="available")
    if profile_value == "unavailable":
        return _normal_preflight(
            interactive_session="unavailable",
            input_desktop="unavailable",
            fixture="unavailable",
            observed_profile="unavailable",
        )
    return _normal_preflight()


def _matrix_config(*, with_differential_normalizer: bool = True) -> HostMatrixConfig:
    runtime = MatrixRuntime(
        fixture=_MatrixFixture(),
        cleanup=_MatrixCleanup(),
        adapter_factory=lambda _transport: _MatrixAdapter(),
        profile_probe=_matrix_preflight,
        require_legacy_oracle=False,
    )
    legacy = MatrixRuntime(
        fixture=_MatrixFixture(),
        cleanup=_MatrixCleanup(),
        adapter_factory=lambda _transport: _MatrixAdapter(),
        profile_probe=_matrix_preflight,
        require_public_server=False,
    )
    return HostMatrixConfig(
        corpus_path=_CORPUS,
        installed_wheel_version="0.1.0",
        public_runtime=runtime,
        legacy_runtime=legacy,
        normalized_pair_factory=(
            (lambda _scenario, _public, _legacy: (_normal_values(), _normal_values()))
            if with_differential_normalizer
            else None
        ),
    )


def test_configured_matrix_scopes_one_transport_profile_before_aggregate_validation() -> (
    None
):
    report, scenario_corpus = build_host_matrix_report(
        mode="public",
        transport="streamable_http",
        profile="normal",
        config=_matrix_config(),
    )

    validate_scoped_report(report, scenario_corpus=scenario_corpus)
    assert {record.transport for record in report.scenario_records} == {
        "streamable_http"
    }
    assert {record.profile for record in report.scenario_records} == {"normal"}
    assert report.comparison_state == "not_compared"
    assert report.status is TerminalStatusV1.PASSED
    with pytest.raises(ValueError, match="report_required_scenarios"):
        validate_final_report(report, scenario_corpus=scenario_corpus)


def test_configured_public_execution_aggregates_then_attests_and_writes(
    tmp_path: Path,
) -> None:
    events: list[str] = []
    runner_runtime = _matrix_config().public_runtime

    class _Installed:
        version = "0.1.0"

    class _RunnerSession:
        installed_wheel = _Installed()
        public_runtime = runner_runtime

        def final_evidence_attestation(self, report: DesktopE2EReport) -> object:
            events.append("attest")
            assert {record.scenario_id for record in report.scenario_records} == {
                scenario.scenario_id for scenario in _SCENARIO_CORPUS.scenarios
            }
            return _test_runner_attestation()

    report_root = tmp_path / "external-report"
    report_root.mkdir()
    report = execute_configured_host_mode(
        mode="public",
        transport="streamable_http",
        profile="normal",
        report_root=report_root,
        config=_matrix_config(),
        runner_session=_RunnerSession(),  # type: ignore[arg-type]
    )

    assert events == ["attest"]
    assert report.status is TerminalStatusV1.PASSED
    assert (report_root / "phase-05-windows-host-e2e.json").is_file()


def test_configured_public_scope_runs_one_profile_without_attestation_or_report(
    tmp_path: Path,
) -> None:
    runner_runtime = _matrix_config().public_runtime

    class _Installed:
        version = "0.1.0"

    class _RunnerSession:
        installed_wheel = _Installed()
        public_runtime = runner_runtime

        def final_evidence_attestation(self, _report: DesktopE2EReport) -> object:
            raise AssertionError("a scoped diagnostic must not mint evidence")

    report_root = tmp_path / "external-report"
    report_root.mkdir()
    report = execute_configured_host_scope(
        mode="public",
        transport="streamable_http",
        profile="normal",
        report_root=report_root,
        config=_matrix_config(),
        runner_session=_RunnerSession(),  # type: ignore[arg-type]
    )

    assert report.status is TerminalStatusV1.PASSED
    assert {record.profile for record in report.scenario_records} == {"normal"}
    assert {record.transport for record in report.scenario_records} == {
        "streamable_http"
    }
    assert list(report_root.iterdir()) == []


def test_scoped_profile_mismatch_is_exact_but_remains_unpromotable(
    tmp_path: Path,
) -> None:
    config = _matrix_config()
    config = replace(
        config,
        public_runtime=replace(
            config.public_runtime,
            profile_probe=lambda _profile: _normal_preflight(),
        ),
    )

    class _Installed:
        version = "0.1.0"

    class _RunnerSession:
        installed_wheel = _Installed()
        public_runtime = config.public_runtime

        def final_evidence_attestation(self, _report: DesktopE2EReport) -> object:
            raise AssertionError("a profile mismatch must not mint evidence")

    with pytest.raises(ValueError, match="scenario_terminal_outcome_undeclared"):
        build_host_matrix_report(
            mode="public",
            transport="streamable_http",
            profile="elevated",
            config=config,
        )

    report_root = tmp_path / "diagnostic"
    report_root.mkdir()
    report = execute_configured_host_scope(
        mode="public",
        transport="streamable_http",
        profile="elevated",
        report_root=report_root,
        config=config,
        runner_session=_RunnerSession(),  # type: ignore[arg-type]
    )

    assert report.status is TerminalStatusV1.BLOCKED
    assert report.reason is TerminalReasonV1.HOST_PROFILE_MISMATCH
    assert report.contract_match is False
    assert all(
        record.reason is TerminalReasonV1.HOST_PROFILE_MISMATCH
        for record in report.scenario_records
    )
    assert list(report_root.iterdir()) == []


def test_configured_public_execution_rejects_a_scoped_pass_without_final_attestation(
    tmp_path: Path,
) -> None:
    runner_runtime = _matrix_config().public_runtime

    class _Installed:
        version = "0.1.0"

    class _RunnerSession:
        installed_wheel = _Installed()
        public_runtime = runner_runtime

        def final_evidence_attestation(self, _report: DesktopE2EReport) -> object:
            raise ValueError("runner_evidence_lifecycle_incomplete")

    report_root = tmp_path / "external-report"
    report_root.mkdir()
    with pytest.raises(ValueError, match="runner_evidence_lifecycle_incomplete"):
        execute_configured_host_mode(
            mode="public",
            transport="streamable_http",
            profile="normal",
            report_root=report_root,
            config=_matrix_config(),
            runner_session=_RunnerSession(),  # type: ignore[arg-type]
        )
    assert list(report_root.iterdir()) == []


def test_scope_only_unavailable_constructs_a_fixtureless_runner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    captured: dict[str, object] = {}

    class _Lock:
        def __enter__(self) -> _Lock:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    class _Installed:
        version = "0.1.0"

    class _Runner:
        installed_wheel = _Installed()
        fixture_endpoint = None
        public_runtime = _matrix_config().public_runtime

        def __init__(self, **kwargs: object) -> None:
            captured.update(kwargs)

        def __enter__(self) -> _Runner:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

    report = replace(
        _final_report(),
        profile="unavailable",
        status=TerminalStatusV1.BLOCKED,
        reason=TerminalReasonV1.INTERACTIVE_SESSION_UNAVAILABLE,
    )
    monkeypatch.setattr(desktop_e2e, "HostRunLock", _Lock)
    monkeypatch.setattr(desktop_e2e, "RunnerOwnedHostSession", _Runner)
    monkeypatch.setattr(
        desktop_e2e,
        "execute_configured_host_scope",
        lambda **_kwargs: report,
    )

    exit_code = desktop_e2e.main(
        [
            "--mode",
            "public",
            "--transport",
            "streamable_http",
            "--profile",
            "unavailable",
            "--scope-only",
            "--public-url",
            "http://127.0.0.1:18767/mcp",
            "--fixture-url",
            "http://127.0.0.1:18768/control",
            "--report-root",
            str(tmp_path / "reports"),
        ]
    )

    assert exit_code == 1
    assert captured["fixture_required"] is False


def test_runner_attestation_requires_one_verified_sdk_exchange_per_final_record() -> (
    None
):
    class _Installed:
        version = "0.1.0"

    session = desktop_e2e.RunnerOwnedHostSession(
        mode="public",
        transport="streamable_http",
        public_endpoint="http://127.0.0.1:8767/mcp",
    )
    session.installed_wheel = _Installed()  # type: ignore[assignment]
    session._fixture = object()
    session.fixture_endpoint = "http://127.0.0.1:8768/control"
    session.public_runtime = _matrix_config().public_runtime
    complete_report = _final_report()
    expected_records = {
        (record.scenario_id, record.transport, record.profile)
        for record in complete_report.scenario_records
    }
    delivery_eligible = {
        (record.scenario_id, record.transport, record.profile)
        for record in complete_report.scenario_records
        if desktop_e2e._preflight_allows_delivery(
            record.preflight,
            HostStateProfile(record.profile),
            require_public_server=True,
            require_legacy_oracle=False,
        )
    }
    session._runner_preflight_records = {
        identity: identity in delivery_eligible for identity in expected_records
    }
    session._wire_verified_records = {next(iter(delivery_eligible))}

    with pytest.raises(ValueError, match="runner_evidence_lifecycle_incomplete"):
        session.final_evidence_attestation(complete_report)

    session._wire_verified_records = delivery_eligible
    assert isinstance(
        session.final_evidence_attestation(complete_report),
        desktop_e2e._RunnerEvidenceAttestation,
    )


def test_runner_attestation_requires_wire_only_for_preflight_eligible_rows() -> None:
    class _Installed:
        version = "0.1.0"

    session = desktop_e2e.RunnerOwnedHostSession(
        mode="public",
        transport="streamable_http",
        public_endpoint="http://127.0.0.1:8767/mcp",
    )
    session.installed_wheel = _Installed()  # type: ignore[assignment]
    session._fixture = object()
    session.fixture_endpoint = "http://127.0.0.1:8768/control"
    session.public_runtime = _matrix_config().public_runtime
    complete_report = _final_report()
    blocked_identity = ("state-locked", "streamable_http", "locked")
    records = tuple(
        replace(
            record,
            preflight=_normal_preflight(),
            status=TerminalStatusV1.BLOCKED,
            reason=TerminalReasonV1.HOST_PROFILE_MISMATCH,
        )
        if (record.scenario_id, record.transport, record.profile) == blocked_identity
        else record
        for record in complete_report.scenario_records
    )
    report = replace(complete_report, scenario_records=records)
    report_records = {
        (record.scenario_id, record.transport, record.profile)
        for record in report.scenario_records
    }
    delivery_eligible = {
        (record.scenario_id, record.transport, record.profile)
        for record in report.scenario_records
        if desktop_e2e._preflight_allows_delivery(
            record.preflight,
            HostStateProfile(record.profile),
            require_public_server=True,
            require_legacy_oracle=False,
        )
    }
    session._runner_preflight_records = {
        identity: identity in delivery_eligible for identity in report_records
    }
    session._wire_verified_records = set(delivery_eligible)

    assert isinstance(
        session.final_evidence_attestation(report),
        desktop_e2e._RunnerEvidenceAttestation,
    )

    session._wire_verified_records.add(blocked_identity)
    with pytest.raises(ValueError, match="runner_evidence_lifecycle_incomplete"):
        session.final_evidence_attestation(report)


def test_differential_collection_precedes_attestation_but_cannot_write_evidence(
    tmp_path: Path,
) -> None:
    def matching_values(result: object) -> dict[str, object]:
        assert hasattr(result, "status") and hasattr(result, "reason")
        assert hasattr(result, "observation")
        values = _normal_values()
        values["terminal_status"] = result.status.value  # type: ignore[attr-defined]
        values["terminal_reason"] = result.reason.value  # type: ignore[attr-defined]
        values["delivery"] = result.observation.delivery  # type: ignore[attr-defined]
        values["fixture_state"] = "available"
        return values

    config = _matrix_config()
    config = replace(
        config,
        normalized_pair_factory=lambda _scenario, public, legacy: (
            matching_values(public),
            matching_values(legacy),
        ),
    )
    scopes = sorted(
        {
            (scenario.transport, scenario.requested_profile.value)
            for scenario in _SCENARIO_CORPUS.scenarios
        }
    )
    reports = [
        build_host_matrix_report(
            mode="differential",
            transport=transport,
            profile=profile,
            config=config,
        )[0]
        for transport, profile in scopes
    ]
    aggregate = aggregate_scoped_reports(reports, scenario_corpus=_SCENARIO_CORPUS)

    with pytest.raises(ValueError, match="runner_evidence_attestation_required"):
        write_validated_report(
            aggregate,
            report_root=tmp_path,
            scenario_corpus=_SCENARIO_CORPUS,
        )
    assert list(tmp_path.iterdir()) == []
    assert aggregate.comparison_state == "matched"


def test_missing_runtime_or_differential_comparison_proof_cannot_write_a_report(
    tmp_path: Path,
) -> None:
    report_root = tmp_path / "reports"
    report_root.mkdir()
    with pytest.raises(ValueError, match="differential_normalizer_required"):
        build_host_matrix_report(
            mode="differential",
            transport="streamable_http",
            profile="normal",
            config=_matrix_config(with_differential_normalizer=False),
        )
    assert list(report_root.iterdir()) == []


def test_missing_host_local_runtime_factory_is_a_no_artifact_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("WINACT_MCP_E2E_RUNTIME_FACTORY", raising=False)

    with pytest.raises(ValueError, match="host_runtime_unconfigured"):
        load_host_matrix_config(
            None,
            public_endpoint="http://127.0.0.1:8766/mcp",
            fixture_endpoint="http://127.0.0.1:8766/control",
            legacy_endpoint="http://127.0.0.1:8767/mcp",
            transport="streamable_http",
        )
    assert not (tmp_path / "phase-05-windows-host-e2e.json").exists()


def test_cli_missing_host_local_runtime_factory_never_writes_an_artifact(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("WINACT_MCP_E2E_RUNTIME_FACTORY", raising=False)
    report_root = tmp_path / "external-reports"
    artifact = tmp_path / "phase-05-windows-host-e2e.json"

    assert (
        main(
            [
                "--mode",
                "differential",
                "--transport",
                "streamable_http",
                "--profile",
                "normal",
                "--public-url",
                "http://127.0.0.1:8766/mcp",
                "--fixture-url",
                "http://127.0.0.1:8766/control",
                "--legacy-url",
                "http://127.0.0.1:8767/mcp",
                "--report-root",
                str(report_root),
                "--artifact",
                str(artifact),
            ]
        )
        == 1
    )
    assert not artifact.exists()
    assert list(report_root.iterdir()) == []


def test_non_windows_runner_rejects_a_factory_before_it_can_supply_runtime_facts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls: list[str] = []

    def fake_config(_factory_spec: str | None, **_kwargs: object) -> HostMatrixConfig:
        calls.append("factory")
        return _matrix_config()

    monkeypatch.setattr(desktop_e2e, "load_host_matrix_config", fake_config)

    assert (
        main(
            [
                "--mode",
                "public",
                "--transport",
                "streamable_http",
                "--profile",
                "normal",
                "--public-url",
                "http://127.0.0.1:8766/mcp",
                "--fixture-url",
                "http://127.0.0.1:8767/control",
                "--report-root",
                str(tmp_path / "external-reports"),
            ]
        )
        == 1
    )
    assert calls == []


def test_configured_execution_replaces_factory_public_runtime_with_runner_evidence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    runner_runtime = MatrixRuntime(
        fixture=_MatrixFixture(),
        cleanup=_MatrixCleanup(),
        adapter_factory=lambda _transport: _MatrixAdapter(),
        profile_probe=_matrix_preflight,
        require_legacy_oracle=False,
    )

    class _Installed:
        version = "0.1.0"

    class _RunnerSession:
        installed_wheel = _Installed()
        public_runtime = runner_runtime

    def capture(*, config: HostMatrixConfig, **_kwargs: object) -> object:
        assert config.public_runtime is runner_runtime
        assert config.installed_wheel_version == "0.1.0"
        raise ValueError("captured_runner_evidence")

    monkeypatch.setattr(desktop_e2e, "build_host_matrix_report", capture)
    with pytest.raises(ValueError, match="captured_runner_evidence"):
        execute_configured_host_mode(
            mode="public",
            transport="streamable_http",
            profile="normal",
            report_root=tmp_path / "external-reports",
            config=_matrix_config(),
            runner_session=_RunnerSession(),  # type: ignore[arg-type]
        )


def test_cli_holds_the_serial_host_lock_for_runtime_loading_and_report_promotion(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    events: list[str] = []

    class _RecordingLock:
        def __enter__(self) -> _RecordingLock:
            events.append("lock-enter")
            return self

        def __exit__(self, *_args: object) -> None:
            events.append("lock-exit")

    class _RecordingRunnerSession:
        fixture_endpoint = "http://127.0.0.1:8766"

        def __init__(self, **_kwargs: object) -> None:
            events.append("runner-init")

        def __enter__(self) -> _RecordingRunnerSession:
            events.append("runner-enter")
            return self

        def __exit__(self, *_args: object) -> None:
            events.append("runner-exit")

    config = _matrix_config()

    def runner_config(_runner: object) -> HostMatrixConfig:
        events.append("runner-config")
        return config

    def unexpected_host_factory(*_args: object, **_kwargs: object) -> HostMatrixConfig:
        raise AssertionError("public CLI must not require a host runtime factory")

    def execute_mode(**_kwargs: object) -> DesktopE2EReport:
        events.append("execute-and-promote")
        return _final_report()

    monkeypatch.setattr(desktop_e2e, "HostRunLock", _RecordingLock)
    monkeypatch.setattr(desktop_e2e, "RunnerOwnedHostSession", _RecordingRunnerSession)
    monkeypatch.setattr(desktop_e2e, "_runner_owned_public_config", runner_config)
    monkeypatch.setattr(desktop_e2e, "load_host_matrix_config", unexpected_host_factory)
    monkeypatch.setattr(desktop_e2e, "execute_configured_host_mode", execute_mode)

    assert (
        main(
            [
                "--mode",
                "public",
                "--transport",
                "streamable_http",
                "--profile",
                "normal",
                "--public-url",
                "http://127.0.0.1:8766/mcp",
                "--fixture-url",
                "http://127.0.0.1:8766/control",
                "--report-root",
                str(tmp_path / "external-reports"),
            ]
        )
        == 0
    )
    assert events == [
        "lock-enter",
        "runner-init",
        "runner-enter",
        "runner-config",
        "execute-and-promote",
        "runner-exit",
        "lock-exit",
    ]


def test_scoped_cli_cannot_pass_with_malformed_uia_row(monkeypatch, capsys, tmp_path):
    import json
    from contextlib import nullcontext

    class _MalformedUiaAdapter(_MatrixAdapter):
        def observe(self, scenario_id, *, tool_name, arguments):
            if scenario_id == "uia-snapshot":
                return ScenarioObservation(
                    scenario_id=scenario_id,
                    delivery="not_started",
                    schema_contract="invalid",
                    fixture_observation="not_applicable",
                    product_behavior="not_applicable",
                    comparison="not_applicable",
                )
            return super().observe(
                scenario_id, tool_name=tool_name, arguments=arguments
            )

    config = _matrix_config()
    runtime = replace(
        config.public_runtime, adapter_factory=lambda _: _MalformedUiaAdapter()
    )

    class _Installed:
        version = "0.1.0"

    class _Runner:
        installed_wheel = _Installed()
        public_runtime = runtime

    monkeypatch.setattr(desktop_e2e, "HostRunLock", lambda: nullcontext())
    monkeypatch.setattr(
        desktop_e2e, "RunnerOwnedHostSession", lambda **_: nullcontext(_Runner())
    )
    result = main(
        [
            "--mode",
            "public",
            "--scope-only",
            "--profile",
            "normal",
            "--report-root",
            str(tmp_path / "reports"),
            "--fixture-url",
            "http://127.0.0.1:9911",
            "--public-url",
            "http://127.0.0.1:9912/mcp",
        ]
    )
    assert result == 1
    assert json.loads(capsys.readouterr().out) == {
        "status": "failed",
        "reason": "schema_contract_invalid",
    }


def test_passed_final_report_rejects_hidden_malformed_uia_failure():
    forged = _final_report().to_dict()
    row = next(
        record
        for record in forged["scenario_records"]
        if record["scenario_id"] == "uia-snapshot"
    )
    row.update(status="failed", reason="schema_contract_invalid")
    row["observation"] = {
        "scenario_id": "uia-snapshot",
        "delivery": "not_started",
        "schema_contract": "invalid",
        "fixture_observation": "not_applicable",
        "product_behavior": "not_applicable",
        "comparison": "not_applicable",
    }
    with pytest.raises(ValueError, match="report_unexpected_scenario_failure"):
        validate_final_report(forged, scenario_corpus=_SCENARIO_CORPUS)
