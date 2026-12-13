"""Contract tests for the deliberately narrow external-provider boundary."""

from __future__ import annotations

from dataclasses import fields
import os
from pathlib import Path
from typing import Any
import json

import pytest

from winact_mcp.extensions.providers import (
    EXTERNAL_PROVIDER_API_VERSION,
    ExternalProviderConfig,
    ProviderLoader,
    ProviderRequest,
    ProviderResult,
    ProviderValidationError,
    validate_provider_allowlist,
)
from winact_mcp.config.settings import parse_external_provider_allowlist


class SyntheticProvider:
    provider_id = "synthetic"
    api_version = EXTERNAL_PROVIDER_API_VERSION

    def __init__(self) -> None:
        self.requests: list[ProviderRequest] = []

    def attach(self, request: ProviderRequest) -> ProviderResult:
        self.requests.append(request)
        return ProviderResult(
            provider_id=self.provider_id,
            installed="yes",
            compatible="yes",
            executable="yes",
            features=("snapshot",),
            contributions=(("snapshot", "ready"),),
        )


def _config(**changes: Any) -> ExternalProviderConfig:
    values: dict[str, Any] = {
        "module": "synthetic_provider",
        "provider_id": "synthetic",
        "api_version": EXTERNAL_PROVIDER_API_VERSION,
        "features": ("snapshot",),
        "enabled": True,
    }
    values.update(changes)
    return ExternalProviderConfig(**values)


def _loader(*configs: ExternalProviderConfig, provider: Any | None = None) -> ProviderLoader:
    selected = provider or SyntheticProvider()

    def run_provider(config: ExternalProviderConfig, request: ProviderRequest) -> bytes:
        del config
        result = selected.attach(request)
        if not isinstance(result, ProviderResult):
            return b'{"version":1,"status":"error","code":"provider_result_invalid"}'
        return json.dumps(
            {
                "version": 1,
                "status": "ok",
                "provider_id": result.provider_id,
                "installed": result.installed,
                "compatible": result.compatible,
                "executable": result.executable,
                "features": list(result.features),
                "contributions": [list(item) for item in result.contributions],
            }
        ).encode()

    return ProviderLoader(configs, run_provider=run_provider)


def test_allowlisted_versioned_provider_attaches_with_core_owned_five_state_report() -> None:
    provider = SyntheticProvider()
    attachment = _loader(_config(), provider=provider).attach()[0]

    assert provider.requests == [
        ProviderRequest(provider_id="synthetic", features=("snapshot",))
    ]
    assert attachment.provider_id == "synthetic"
    assert attachment.contributions == (("snapshot", "ready"),)
    assert attachment.capability.public_projection() == {
        "registered": "yes",
        "enabled": "yes",
        "installed": "yes",
        "compatible": "yes",
        "executable": "yes",
        "code": "CAPABILITY_READY",
        "features": [],
    }


def test_startup_status_is_inert_and_disabled_execution_is_a_no_op() -> None:
    called = False

    def run_provider(_: ExternalProviderConfig, __: ProviderRequest) -> bytes:
        nonlocal called
        called = True
        raise AssertionError("provider execution is deferred")

    loader = ProviderLoader((_config(enabled=False),), run_provider=run_provider)
    attachment = loader.startup_statuses()[0]

    assert called is False
    assert attachment.capability.public_projection()["code"] == "CAPABILITY_DISABLED"
    assert attachment.contributions == ()
    assert loader.execute("synthetic").capability.code == "CAPABILITY_DISABLED"
    assert called is False


def test_failed_provider_attempts_are_terminal_and_truthful() -> None:
    def timed_out(_: ExternalProviderConfig, __: ProviderRequest) -> bytes:
        raise ProviderValidationError("provider_attach_failed")

    timeout_attachment = ProviderLoader((_config(),), run_provider=timed_out).execute(
        "synthetic"
    )
    assert timeout_attachment.attempted is True
    assert timeout_attachment.capability.public_projection()["code"] == "CAPABILITY_NOT_EXECUTED"

    def execution_failed(_: ExternalProviderConfig, __: ProviderRequest) -> bytes:
        return b'{"version":1,"status":"error","code":"provider_execution_failed"}'

    failed_attachment = ProviderLoader(
        (_config(),), run_provider=execution_failed
    ).execute("synthetic")
    assert failed_attachment.attempted is True
    assert failed_attachment.capability.public_projection()["code"] == "CAPABILITY_EXECUTION_FAILED"


def test_enabled_provider_executes_in_a_child_process_over_bounded_ipc(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module_name = "isolated_provider_for_test"
    (tmp_path / f"{module_name}.py").write_text(
        "import os\n"
        "from winact_mcp.extensions.providers import ProviderResult\n"
        "class Provider:\n"
        "    provider_id = 'synthetic'\n"
        "    api_version = '1'\n"
        "    def attach(self, request):\n"
        "        return ProviderResult('synthetic', 'yes', 'yes', 'yes', (), (('pid', str(os.getpid())),))\n"
        "provider = Provider()\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    loader = ProviderLoader((_config(module=module_name),))

    startup = loader.startup_statuses()[0].capability.public_projection()
    assert startup["installed"] == "not_checked"
    assert startup["compatible"] == "not_checked"
    assert startup["code"] == "CAPABILITY_NOT_EXECUTED"
    attachment = loader.execute("synthetic")

    assert attachment.capability.code == "CAPABILITY_READY"
    assert attachment.contributions[0][0] == "pid"
    assert int(attachment.contributions[0][1]) != os.getpid()


@pytest.mark.parametrize(
    ("config", "provider", "code"),
    [
        (_config(module="other_provider"), object(), "provider_protocol_invalid"),
        (_config(provider_id="other"), SyntheticProvider(), "provider_identity_mismatch"),
        (_config(api_version="999"), SyntheticProvider(), "provider_api_mismatch"),
        (_config(features=("private",)), SyntheticProvider(), "provider_result_feature_disallowed"),
    ],
)
def test_invalid_provider_configuration_or_identity_fails_closed(
    config: ExternalProviderConfig, provider: Any, code: str
) -> None:
    if code == "provider_api_mismatch":
        with pytest.raises(ProviderValidationError, match=code):
            _loader(config, provider=provider)
        return
    attachment = _loader(config, provider=provider).execute(config.provider_id)
    assert attachment.capability.code in {
        "CAPABILITY_NOT_INSTALLED",
        "CAPABILITY_INCOMPATIBLE",
        "CAPABILITY_EXECUTION_FAILED",
        "CAPABILITY_NOT_EXECUTED",
    }, code


def test_unknown_duplicate_and_malformed_provider_entries_are_rejected_before_attachment() -> None:
    with pytest.raises(ProviderValidationError, match="provider_duplicate_identity"):
        validate_provider_allowlist((_config(), _config(module="synthetic_provider_two")))

    with pytest.raises(ValueError, match="provider_record_invalid"):
        ExternalProviderConfig.from_mapping({"module": "synthetic_provider"})

    class MalformedProvider(SyntheticProvider):
        def attach(self, request: ProviderRequest) -> object:
            del request
            return {"provider_id": "synthetic"}

    assert (
        _loader(_config(), provider=MalformedProvider()).execute("synthetic").capability.code
        == "CAPABILITY_INCOMPATIBLE"
    )


def test_provider_allowlist_rejects_entries_beyond_public_status_capacity() -> None:
    records = [
        {
            "module": f"provider_{index}",
            "provider_id": f"provider-{index}",
            "api_version": EXTERNAL_PROVIDER_API_VERSION,
        }
        for index in range(17)
    ]

    with pytest.raises(ValueError, match="provider_allowlist_too_large"):
        parse_external_provider_allowlist(records)


def test_provider_request_is_bounded_data_only_and_excludes_core_authority() -> None:
    assert {field.name for field in fields(ProviderRequest)} == {"provider_id", "features"}
    request = ProviderRequest(provider_id="synthetic", features=("snapshot",))
    for forbidden in (
        "tool_context",
        "registry",
        "policy",
        "topology",
        "redactor",
        "runtime_config",
        "sidecar",
        "path",
        "diagnostics",
    ):
        assert not hasattr(request, forbidden)


def test_result_features_and_contributions_are_bounded_to_configured_data() -> None:
    class DisallowedResultProvider(SyntheticProvider):
        def attach(self, request: ProviderRequest) -> ProviderResult:
            del request
            return ProviderResult(
                provider_id="synthetic",
                installed="yes",
                compatible="yes",
                executable="yes",
                features=("private",),
                contributions=(("private", "secret"),),
            )

    assert (
        _loader(_config(), provider=DisallowedResultProvider()).execute("synthetic").capability.code
        == "CAPABILITY_INCOMPATIBLE"
    )
