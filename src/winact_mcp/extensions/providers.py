"""Isolated, allowlisted external capability-provider execution.

Provider modules are never imported by the MCP server process.  A short-lived
child process receives one versioned JSON request, returns one bounded JSON
result, and is discarded.  Core retains all authority, including status
projection, registry names, policy, topology, redaction, and serialization.
"""

from __future__ import annotations

import json
import multiprocessing
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from importlib import import_module
from typing import Any, Protocol, runtime_checkable

from winact_mcp.backends.capabilities import CapabilityReport, CapabilityValue
from winact_mcp.config.settings import (
    MAX_EXTERNAL_PROVIDER_COUNT,
    ExternalProviderSettings,
    parse_external_provider_allowlist,
)

EXTERNAL_PROVIDER_API_VERSION = "1"
ExternalProviderConfig = ExternalProviderSettings
_PROVIDER_IPC_VERSION = 1
_MAX_PROVIDER_MESSAGE_BYTES = 16 * 1024
_PROVIDER_TIMEOUT_SECONDS = 1.0
_MAX_CONTRIBUTIONS = 16
_MAX_CONTRIBUTION_VALUE = 128


class ProviderValidationError(ValueError):
    """Stable, safe rejection for a provider configuration or result."""


@dataclass(frozen=True, slots=True)
class ProviderRequest:
    """The complete provider input: immutable identity and approved features."""

    provider_id: str
    features: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ProviderResult:
    """Bounded data-only provider result; no clients, paths, or diagnostics."""

    provider_id: str
    installed: CapabilityValue
    compatible: CapabilityValue
    executable: CapabilityValue
    features: tuple[str, ...] = ()
    contributions: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class ProviderAttachment:
    """Core-owned validated provider data and common five-state identity."""

    provider_id: str
    capability: CapabilityReport
    contributions: tuple[tuple[str, str], ...]
    # This private lifecycle bit distinguishes inert startup status from an
    # attempted operation whose prerequisites could not be established.  It is
    # intentionally not part of the public five-state capability schema.
    attempted: bool = False


@runtime_checkable
class ExternalProvider(Protocol):
    provider_id: str
    api_version: str

    def attach(self, request: ProviderRequest) -> ProviderResult: ...


def validate_provider_allowlist(
    configs: Iterable[ExternalProviderConfig],
) -> tuple[ExternalProviderConfig, ...]:
    """Validate immutable, explicitly configured identity/module entries."""
    normalized = tuple(configs)
    if len(normalized) > MAX_EXTERNAL_PROVIDER_COUNT:
        raise ProviderValidationError("provider_allowlist_too_large")
    identities = [config.provider_id for config in normalized]
    modules = [config.module for config in normalized]
    if len(set(identities)) != len(identities) or len(set(modules)) != len(modules):
        raise ProviderValidationError("provider_duplicate_identity")
    for config in normalized:
        try:
            parsed = ExternalProviderConfig.from_mapping(
                {
                    "module": config.module,
                    "provider_id": config.provider_id,
                    "api_version": config.api_version,
                    "features": config.features,
                    "enabled": config.enabled,
                }
            )
        except (AttributeError, TypeError, ValueError) as exc:
            raise ProviderValidationError("provider_record_invalid") from exc
        if parsed != config:
            raise ProviderValidationError("provider_record_invalid")
        if config.api_version != EXTERNAL_PROVIDER_API_VERSION:
            raise ProviderValidationError("provider_api_mismatch")
    return normalized


def _disabled_attachment(config: ExternalProviderConfig) -> ProviderAttachment:
    return ProviderAttachment(
        provider_id=config.provider_id,
        capability=CapabilityReport(
            feature="external_provider", registered="yes", enabled="no"
        ),
        contributions=(),
    )


def _pending_attachment(config: ExternalProviderConfig) -> ProviderAttachment:
    """Record config-only startup evidence without importing the module."""
    return ProviderAttachment(
        provider_id=config.provider_id,
        capability=CapabilityReport(
            feature="external_provider",
            registered="yes",
            enabled="yes",
            # A configuration record only proves registration and enablement.
            # Import/protocol evidence is deferred to the isolated operation.
            installed="not_checked",
            compatible="not_checked",
            executable="not_checked",
        ),
        contributions=(),
    )


def _failure_attachment(config: ExternalProviderConfig, code: str) -> ProviderAttachment:
    if code == "provider_module_unavailable":
        capability = CapabilityReport(
            feature="external_provider", registered="yes", enabled="yes", installed="no"
        )
    elif code in {
        "provider_protocol_invalid",
        "provider_identity_mismatch",
        "provider_api_mismatch",
        "provider_result_invalid",
        "provider_result_feature_disallowed",
    }:
        capability = CapabilityReport(
            feature="external_provider",
            registered="yes",
            enabled="yes",
            installed="yes",
            compatible="no",
        )
    elif code == "provider_execution_failed":
        # Import and protocol validation completed before the provider's
        # attach operation failed, so the execution outcome is conclusive.
        capability = CapabilityReport(
            feature="external_provider",
            registered="yes",
            enabled="yes",
            installed="yes",
            compatible="yes",
            executable="no",
        )
    else:
        # A timeout or generic child failure may have occurred before import
        # completed, so it cannot prove either prerequisite.
        capability = CapabilityReport(
            feature="external_provider",
            registered="yes",
            enabled="yes",
            installed="not_checked",
            compatible="not_checked",
            executable="not_checked",
        )
    return ProviderAttachment(config.provider_id, capability, (), attempted=True)


def _validate_result(
    result: object,
    config: ExternalProviderConfig,
    reserved_tool_names: frozenset[str],
) -> ProviderAttachment:
    if not isinstance(result, ProviderResult):
        raise ProviderValidationError("provider_result_invalid")
    if result.provider_id != config.provider_id:
        raise ProviderValidationError("provider_identity_mismatch")
    if any(feature not in config.features for feature in result.features):
        raise ProviderValidationError("provider_result_feature_disallowed")
    if len(result.features) > len(config.features) or len(set(result.features)) != len(result.features):
        raise ProviderValidationError("provider_result_invalid")
    if (
        len(result.contributions) > _MAX_CONTRIBUTIONS
        or any(
            not isinstance(name, str)
            or not isinstance(value, str)
            or not name
            or len(name) > 32
            or len(value) > _MAX_CONTRIBUTION_VALUE
            or name == "tool_name"
            or name in reserved_tool_names
            for name, value in result.contributions
        )
    ):
        raise ProviderValidationError("provider_result_invalid")
    # A validated child reply proves the configured module was imported, its
    # versioned protocol was accepted, and its attach operation returned. Do
    # not let untrusted provider-controlled status fields dilute that core
    # evidence or fabricate a partial success.
    if (result.installed, result.compatible, result.executable) != ("yes", "yes", "yes"):
        raise ProviderValidationError("provider_result_invalid")
    capability = CapabilityReport(
        feature="external_provider",
        registered="yes",
        enabled="yes",
        installed="yes",
        compatible="yes",
        executable="yes",
    )
    return ProviderAttachment(
        provider_id=config.provider_id,
        capability=capability,
        contributions=tuple(result.contributions),
        attempted=True,
    )


def _encode_message(value: dict[str, Any]) -> bytes:
    encoded = json.dumps(value, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    if len(encoded) > _MAX_PROVIDER_MESSAGE_BYTES:
        raise ProviderValidationError("provider_protocol_invalid")
    return encoded


def _decode_message(raw: object) -> dict[str, Any]:
    if not isinstance(raw, bytes) or len(raw) > _MAX_PROVIDER_MESSAGE_BYTES:
        raise ProviderValidationError("provider_protocol_invalid")
    try:
        value = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProviderValidationError("provider_protocol_invalid") from exc
    if not isinstance(value, dict) or value.get("version") != _PROVIDER_IPC_VERSION:
        raise ProviderValidationError("provider_protocol_invalid")
    return value


def _result_to_message(result: ProviderResult) -> bytes:
    return _encode_message(
        {
            "version": _PROVIDER_IPC_VERSION,
            "status": "ok",
            "provider_id": result.provider_id,
            "installed": result.installed,
            "compatible": result.compatible,
            "executable": result.executable,
            "features": list(result.features),
            "contributions": [list(item) for item in result.contributions],
        }
    )


def _provider_worker_entry(connection: Any, module_name: str, request_raw: bytes) -> None:
    """Run untrusted provider code outside the MCP server process."""
    protocol_verified = False
    try:
        request = _decode_message(request_raw)
        if request.get("kind") != "attach":
            raise ProviderValidationError("provider_protocol_invalid")
        provider_request = ProviderRequest(
            provider_id=str(request["provider_id"]),
            features=tuple(request["features"]),
        )
        module = import_module(module_name)
        provider = getattr(module, "provider", None)
        if not isinstance(provider, ExternalProvider):
            raise ProviderValidationError("provider_protocol_invalid")
        if provider.provider_id != provider_request.provider_id:
            raise ProviderValidationError("provider_identity_mismatch")
        if provider.api_version != EXTERNAL_PROVIDER_API_VERSION:
            raise ProviderValidationError("provider_api_mismatch")
        protocol_verified = True
        result = provider.attach(provider_request)
        if not isinstance(result, ProviderResult):
            raise ProviderValidationError("provider_result_invalid")
        response = _result_to_message(result)
    except ModuleNotFoundError:
        response = _encode_message({"version": _PROVIDER_IPC_VERSION, "status": "error", "code": "provider_module_unavailable"})
    except ProviderValidationError as exc:
        response = _encode_message({"version": _PROVIDER_IPC_VERSION, "status": "error", "code": str(exc)})
    except BaseException:
        response = _encode_message(
            {
                "version": _PROVIDER_IPC_VERSION,
                "status": "error",
                "code": (
                    "provider_execution_failed"
                    if protocol_verified
                    else "provider_attach_failed"
                ),
            }
        )
    try:
        connection.send_bytes(response)
    finally:
        connection.close()


def _run_isolated_provider(config: ExternalProviderConfig, request: ProviderRequest) -> bytes:
    """Use one short-lived spawned process and bounded data-only IPC."""
    context = multiprocessing.get_context("spawn")
    parent, child = context.Pipe(duplex=False)
    payload = _encode_message(
        {
            "version": _PROVIDER_IPC_VERSION,
            "kind": "attach",
            "provider_id": request.provider_id,
            "features": list(request.features),
        }
    )
    process = context.Process(target=_provider_worker_entry, args=(child, config.module, payload))
    process.daemon = True
    process.start()
    child.close()
    try:
        if not parent.poll(_PROVIDER_TIMEOUT_SECONDS):
            process.terminate()
            raise ProviderValidationError("provider_attach_failed")
        return parent.recv_bytes()
    except (EOFError, OSError) as exc:
        raise ProviderValidationError("provider_attach_failed") from exc
    finally:
        parent.close()
        process.join(timeout=_PROVIDER_TIMEOUT_SECONDS)
        if process.is_alive():
            process.terminate()
            process.join(timeout=_PROVIDER_TIMEOUT_SECONDS)


def _message_to_result(raw: bytes) -> ProviderResult:
    message = _decode_message(raw)
    if message.get("status") != "ok":
        code = message.get("code")
        if not isinstance(code, str) or code not in {
            "provider_module_unavailable", "provider_protocol_invalid", "provider_identity_mismatch",
            "provider_api_mismatch", "provider_result_invalid", "provider_attach_failed",
            "provider_execution_failed",
        }:
            raise ProviderValidationError("provider_protocol_invalid")
        raise ProviderValidationError(code)
    raw_features = message.get("features", [])
    raw_contributions = message.get("contributions", [])
    if not isinstance(raw_features, list) or not isinstance(raw_contributions, list):
        raise ProviderValidationError("provider_protocol_invalid")
    try:
        return ProviderResult(
            provider_id=message["provider_id"],
            installed=message["installed"],
            compatible=message["compatible"],
            executable=message["executable"],
            features=tuple(raw_features),
            contributions=tuple(tuple(item) for item in raw_contributions),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ProviderValidationError("provider_protocol_invalid") from exc


class ProviderLoader:
    """Expose inert startup status and bounded isolated execution operations."""

    def __init__(
        self,
        configs: Iterable[ExternalProviderConfig] = (),
        *,
        reserved_tool_names: Iterable[str] = (),
        run_provider: Callable[[ExternalProviderConfig, ProviderRequest], bytes] = _run_isolated_provider,
    ) -> None:
        self._configs = validate_provider_allowlist(configs)
        self._reserved_tool_names = frozenset(reserved_tool_names)
        self._run_provider = run_provider

    def startup_statuses(self) -> tuple[ProviderAttachment, ...]:
        """Return config-only records; this deliberately imports nothing."""
        return tuple(
            _disabled_attachment(config) if not config.enabled else _pending_attachment(config)
            for config in self._configs
        )

    def execute(self, provider_id: str) -> ProviderAttachment:
        """Perform one explicit, isolated, time-bounded provider operation."""
        config = next((item for item in self._configs if item.provider_id == provider_id), None)
        if config is None:
            raise ProviderValidationError("provider_identity_mismatch")
        if not config.enabled:
            return _disabled_attachment(config)
        try:
            result = _message_to_result(
                self._run_provider(config, ProviderRequest(config.provider_id, config.features))
            )
            return _validate_result(result, config, self._reserved_tool_names)
        except ProviderValidationError as exc:
            return _failure_attachment(config, str(exc))
        except Exception:
            return _failure_attachment(config, "provider_attach_failed")

    def attach(self) -> tuple[ProviderAttachment, ...]:
        """Compatibility alias for an explicitly requested bounded execution."""
        return tuple(self.execute(config.provider_id) for config in self._configs)


__all__ = [
    "EXTERNAL_PROVIDER_API_VERSION",
    "ExternalProviderConfig",
    "ExternalProvider",
    "ProviderAttachment",
    "ProviderLoader",
    "ProviderRequest",
    "ProviderResult",
    "ProviderValidationError",
    "parse_external_provider_allowlist",
    "validate_provider_allowlist",
]
