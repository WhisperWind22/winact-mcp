"""Closed, payload-free Phase 5 desktop-E2E evidence models.

This package deliberately models only declared classifications.  It has no
Windows probe, transport client, fixture control, or production imports, so a
portable test can exercise refusal policy without fabricating desktop delivery.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import Enum
import json
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, TypeAlias

from winact_mcp.registry import get_tool_spec


class TerminalStatusV1(str, Enum):
    """The only terminal statuses that Phase 5 evidence may express."""

    PASSED = "passed"
    UNAVAILABLE = "unavailable"
    BLOCKED = "blocked"
    FAILED = "failed"


class TerminalReasonV1(str, Enum):
    """Closed terminal-reason vocabulary in taxonomy precedence order."""

    OBSERVED_FACTS_UNKNOWN = "observed_facts_unknown"
    OBSERVED_FACTS_CONFLICT = "observed_facts_conflict"
    HOST_PROFILE_MISMATCH = "host_profile_mismatch"
    UNSUPPORTED_PLATFORM = "unsupported_platform"
    INTERACTIVE_SESSION_UNAVAILABLE = "interactive_session_unavailable"
    DESKTOP_LOCKED = "desktop_locked"
    SECURE_INPUT_DESKTOP = "secure_input_desktop"
    INPUT_DESKTOP_UNAVAILABLE = "input_desktop_unavailable"
    FIXTURE_UNAVAILABLE = "fixture_unavailable"
    PUBLIC_SERVER_UNAVAILABLE = "public_server_unavailable"
    LEGACY_ORACLE_UNAVAILABLE = "legacy_oracle_unavailable"
    RDP_DELIVERY_UNAVAILABLE = "rdp_delivery_unavailable"
    UIPI_TARGET_HIGHER_INTEGRITY = "uipi_target_higher_integrity"
    INTEGRITY_RELATION_UNAVAILABLE = "integrity_relation_unavailable"
    DECLARED_CAPABILITY_UNAVAILABLE = "declared_capability_unavailable"
    SCHEMA_CONTRACT_INVALID = "schema_contract_invalid"
    FIXTURE_OBSERVATION_MISMATCH = "fixture_observation_mismatch"
    PRODUCT_BEHAVIOR_FAILED = "product_behavior_failed"
    CLEANUP_INCOMPLETE = "cleanup_incomplete"
    NORMAL_DELIVERY_VERIFIED = "normal_delivery_verified"
    RDP_DELIVERY_VERIFIED = "rdp_delivery_verified"
    ELEVATED_DELIVERY_VERIFIED = "elevated_delivery_verified"
    TERMINAL_TAXONOMY_NO_MATCH = "terminal_taxonomy_no_match"


class HostStateProfile(str, Enum):
    """Sanitized host profiles selected by the versioned scenario corpus."""

    NORMAL = "normal"
    RDP = "rdp"
    ELEVATED = "elevated"
    LOCKED = "locked"
    UNAVAILABLE = "unavailable"


class ServerTargetIntegrityRelation(str, Enum):
    """The only newly observed server-to-fixture integrity relations.

    Probe implementations reduce transient token information to this enum before
    returning to the serial runner.  Legacy aliases remain readable only so the
    frozen Plan 01 portable fixtures retain their original contract.
    """

    SAME_INTEGRITY = "same_integrity"
    SERVER_LOWER_THAN_TARGET = "server_lower_than_target"
    SERVER_HIGHER_THAN_TARGET = "server_higher_than_target"
    UNAVAILABLE = "integrity_relation_unavailable"


SafeScalar: TypeAlias = str | int | bool | None
SafeNormalizedValue: TypeAlias = SafeScalar | tuple[str, ...]
TerminalOutcome: TypeAlias = tuple[TerminalStatusV1, TerminalReasonV1]

_IDENTIFIER_RE = re.compile(r"[a-z][a-z0-9_-]{0,63}\Z")
_WHEEL_VERSION_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
_WHEEL_VERSION_CATEGORIES = frozenset(
    {"available", "installed", "not_applicable", "not_checked", "unknown", "unavailable"}
)
_SAFE_VALUE_CLASSES = frozenset(
    {
        "available",
        "unavailable",
        "not_applicable",
        "not_checked",
        "unknown",
        "valid",
        "invalid",
        "started",
        "not_started",
        "verified",
        "matched",
        "mismatch",
        "passed",
        "failed",
        "blocked",
        "normal",
        "rdp",
        "elevated",
        "completed",
        "incomplete",
        "bounded",
        "time_bucket",
        "opaque_handle",
        "opaque_process",
        "opaque_session",
        "opaque_transport",
        "fixture_region",
        "mean_absolute_error",
        "pixel_ratio",
        "exact",
    }
    | frozenset(item.value for item in TerminalStatusV1)
    | frozenset(item.value for item in TerminalReasonV1)
)
_SAFE_NORMALIZED_FIELDS = frozenset(
    {
        "capability",
        "capabilities",
        "cleanup",
        "delivery",
        "fixture_state",
        "handle_category",
        "image_height",
        "image_mask",
        "image_matched",
        "image_metric",
        "image_tolerance_class",
        "image_width",
        "product_behavior",
        "process_category",
        "schema_contract",
        "session_category",
        "terminal_reason",
        "terminal_status",
        "time_bucket",
        "transport",
        "transport_category",
    }
)
_SAFE_DIFF_CATEGORIES = frozenset({"behavior", "capability", "cleanup", "contract"})
_IMAGE_NORMALIZED_FIELDS = frozenset(
    {
        "image_width",
        "image_height",
        "image_mask",
        "image_metric",
        "image_tolerance_class",
        "image_matched",
    }
)


@dataclass(frozen=True, slots=True)
class TerminalOutcomeRule:
    """One ordered, named terminal outcome from the authoritative taxonomy."""

    precedence: int
    identifier: str
    status: TerminalStatusV1
    reason: TerminalReasonV1


def _rule(
    precedence: int, status: TerminalStatusV1, reason: TerminalReasonV1
) -> TerminalOutcomeRule:
    return TerminalOutcomeRule(precedence, reason.value, status, reason)


TERMINAL_OUTCOME_TAXONOMY_V1: tuple[TerminalOutcomeRule, ...] = (
    _rule(1, TerminalStatusV1.FAILED, TerminalReasonV1.OBSERVED_FACTS_UNKNOWN),
    _rule(2, TerminalStatusV1.FAILED, TerminalReasonV1.OBSERVED_FACTS_CONFLICT),
    _rule(3, TerminalStatusV1.BLOCKED, TerminalReasonV1.HOST_PROFILE_MISMATCH),
    _rule(4, TerminalStatusV1.BLOCKED, TerminalReasonV1.UNSUPPORTED_PLATFORM),
    _rule(
        5,
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.INTERACTIVE_SESSION_UNAVAILABLE,
    ),
    _rule(6, TerminalStatusV1.BLOCKED, TerminalReasonV1.DESKTOP_LOCKED),
    _rule(7, TerminalStatusV1.BLOCKED, TerminalReasonV1.SECURE_INPUT_DESKTOP),
    _rule(
        8,
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.INPUT_DESKTOP_UNAVAILABLE,
    ),
    _rule(9, TerminalStatusV1.BLOCKED, TerminalReasonV1.FIXTURE_UNAVAILABLE),
    _rule(
        10,
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.PUBLIC_SERVER_UNAVAILABLE,
    ),
    _rule(
        11,
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.LEGACY_ORACLE_UNAVAILABLE,
    ),
    _rule(
        12,
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.RDP_DELIVERY_UNAVAILABLE,
    ),
    _rule(
        13,
        TerminalStatusV1.UNAVAILABLE,
        TerminalReasonV1.UIPI_TARGET_HIGHER_INTEGRITY,
    ),
    _rule(
        14,
        TerminalStatusV1.BLOCKED,
        TerminalReasonV1.INTEGRITY_RELATION_UNAVAILABLE,
    ),
    _rule(
        15,
        TerminalStatusV1.UNAVAILABLE,
        TerminalReasonV1.DECLARED_CAPABILITY_UNAVAILABLE,
    ),
    _rule(
        16,
        TerminalStatusV1.FAILED,
        TerminalReasonV1.SCHEMA_CONTRACT_INVALID,
    ),
    _rule(
        17,
        TerminalStatusV1.FAILED,
        TerminalReasonV1.FIXTURE_OBSERVATION_MISMATCH,
    ),
    _rule(
        18,
        TerminalStatusV1.FAILED,
        TerminalReasonV1.PRODUCT_BEHAVIOR_FAILED,
    ),
    _rule(19, TerminalStatusV1.FAILED, TerminalReasonV1.CLEANUP_INCOMPLETE),
    _rule(
        20,
        TerminalStatusV1.PASSED,
        TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
    ),
    _rule(
        21,
        TerminalStatusV1.PASSED,
        TerminalReasonV1.RDP_DELIVERY_VERIFIED,
    ),
    _rule(
        22,
        TerminalStatusV1.PASSED,
        TerminalReasonV1.ELEVATED_DELIVERY_VERIFIED,
    ),
    _rule(
        23,
        TerminalStatusV1.FAILED,
        TerminalReasonV1.TERMINAL_TAXONOMY_NO_MATCH,
    ),
)

_OUTCOMES_BY_REASON = {
    rule.reason: (rule.status, rule.reason) for rule in TERMINAL_OUTCOME_TAXONOMY_V1
}


@dataclass(frozen=True, slots=True)
class HostPreflight:
    """Sanitized host facts supplied by a native probe or host supervisor."""

    platform: str
    interactive_session: str
    input_desktop: str
    fixture: str
    public_server: str
    legacy_oracle: str
    rdp_delivery: str
    integrity_relation: str
    declared_capability: str
    observed_profile: str
    facts_consistency: str

    def to_dict(self) -> dict[str, str]:
        validate_preflight(self)
        return {
            "platform": self.platform,
            "interactive_session": self.interactive_session,
            "input_desktop": self.input_desktop,
            "fixture": self.fixture,
            "public_server": self.public_server,
            "legacy_oracle": self.legacy_oracle,
            "rdp_delivery": self.rdp_delivery,
            "integrity_relation": self.integrity_relation,
            "declared_capability": self.declared_capability,
            "observed_profile": self.observed_profile,
            "facts_consistency": self.facts_consistency,
        }


@dataclass(frozen=True, slots=True)
class ScenarioDefinition:
    """A generic, serial corpus declaration without private endpoint data."""

    scenario_id: str
    tool_name: str
    tool_arguments: Mapping[str, SafeScalar]
    transport: str
    coverage_group: str
    required_capabilities: tuple[str, ...]
    requested_profile: HostStateProfile
    required_observed_facts: ScenarioObservation
    fixture_reset: str
    fixture_observation: str
    terminal_outcomes: tuple[TerminalOutcome, ...]
    cleanup_assertion: str
    normalization_profile: Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ScenarioCorpus:
    """The closed, versioned scenario corpus used by both differential adapters."""

    version: str
    scenarios: tuple[ScenarioDefinition, ...]

    def validate_resolved_outcome(
        self, scenario_id: str, outcome: TerminalOutcome
    ) -> TerminalOutcome:
        """Reject a resolver result that the checked-in row did not declare."""

        scenario = next(
            (item for item in self.scenarios if item.scenario_id == scenario_id),
            None,
        )
        if scenario is None:
            raise ValueError("scenario_id_unknown")
        if outcome not in scenario.terminal_outcomes:
            raise ValueError("scenario_terminal_outcome_undeclared")
        return outcome


@dataclass(frozen=True, slots=True)
class CleanupAudit:
    """The only persisted cleanup shape: fixed counts and bounded classes."""

    held_keys: int | None
    held_buttons: int | None
    active_leases: int | None
    sidecar_live: bool | None
    sidecar_quarantined: bool | None
    fixture_reset: str

    def to_dict(self) -> dict[str, SafeScalar]:
        _validate_cleanup_facts(self)
        return {
            "held_keys": self.held_keys,
            "held_buttons": self.held_buttons,
            "active_leases": self.active_leases,
            "sidecar_live": self.sidecar_live,
            "sidecar_quarantined": self.sidecar_quarantined,
            "fixture_reset": self.fixture_reset,
        }


@dataclass(frozen=True, slots=True)
class ScenarioObservation:
    """Only declared action/fixture/comparison fact classes, never payloads."""

    delivery: str
    schema_contract: str
    fixture_observation: str
    product_behavior: str
    comparison: str
    scenario_id: str = "host_preflight"

    def to_dict(self) -> dict[str, str]:
        _validate_observation(self)
        return {
            "scenario_id": self.scenario_id,
            "delivery": self.delivery,
            "schema_contract": self.schema_contract,
            "fixture_observation": self.fixture_observation,
            "product_behavior": self.product_behavior,
            "comparison": self.comparison,
        }


@dataclass(frozen=True, slots=True)
class NormalizedObservation:
    """A validated scalar field from a declared scenario observation."""

    scenario_id: str
    field: str
    value: SafeNormalizedValue

    def to_dict(self) -> dict[str, Any]:
        validate_normalized_observation(self)
        return {
            "scenario_id": self.scenario_id,
            "field": self.field,
            "value": list(self.value) if isinstance(self.value, tuple) else self.value,
        }


@dataclass(frozen=True, slots=True)
class DiffEntry:
    """A sorted, payload-free public versus legacy comparison difference."""

    scenario_id: str
    category: str
    field: str
    public: SafeNormalizedValue
    legacy: SafeNormalizedValue

    def to_dict(self) -> dict[str, Any]:
        validate_diff_entry(self)
        return {
            "scenario_id": self.scenario_id,
            "category": self.category,
            "field": self.field,
            "public": list(self.public) if isinstance(self.public, tuple) else self.public,
            "legacy": list(self.legacy) if isinstance(self.legacy, tuple) else self.legacy,
        }


@dataclass(frozen=True, slots=True)
class ScenarioRecord:
    """One fully re-resolvable, payload-free matrix result."""

    scenario_id: str
    transport: str
    profile: str
    preflight: HostPreflight
    observation: ScenarioObservation
    cleanup: CleanupAudit
    status: TerminalStatusV1
    reason: TerminalReasonV1

    def to_dict(
        self,
        *,
        require_public_server: bool = True,
        require_legacy_oracle: bool = True,
    ) -> dict[str, Any]:
        validate_scenario_record(
            self,
            require_public_server=require_public_server,
            require_legacy_oracle=require_legacy_oracle,
        )
        return {
            "scenario_id": self.scenario_id,
            "transport": self.transport,
            "profile": self.profile,
            "preflight": self.preflight.to_dict(),
            "observation": self.observation.to_dict(),
            "cleanup": self.cleanup.to_dict(),
            "status": self.status.value,
            "reason": self.reason.value,
        }


@dataclass(frozen=True, slots=True)
class DesktopE2EReport:
    """The Phase 5 report aggregate.  Validation is added before persistence."""

    version: str
    wheel_version: str
    transport: str
    profile: str
    status: TerminalStatusV1
    reason: TerminalReasonV1
    preflight: HostPreflight
    observations: tuple[ScenarioObservation, ...]
    normalized_observations: tuple[NormalizedObservation, ...]
    differences: tuple[DiffEntry, ...]
    cleanup: CleanupAudit
    mode: str | None = None
    installed_wheel_version: str | None = None
    contract_match: bool | None = None
    comparison_state: str | None = None
    scenario_records: tuple[ScenarioRecord, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "version": self.version,
            "wheel_version": self.wheel_version,
            "transport": self.transport,
            "profile": self.profile,
            "status": self.status.value,
            "reason": self.reason.value,
            "preflight": self.preflight.to_dict(),
            "observations": [item.to_dict() for item in self.observations],
            "normalized_observations": [
                item.to_dict()
                for item in sorted(
                    self.normalized_observations,
                    key=lambda item: (item.scenario_id, item.field),
                )
            ],
            "differences": [
                item.to_dict()
                for item in sorted(
                    self.differences,
                    key=lambda item: (item.scenario_id, item.category, item.field),
                )
            ],
            "cleanup": self.cleanup.to_dict(),
        }
        if self.version == "desktop-e2e/v2" or self.mode is not None:
            require_public_server = self.mode != "legacy"
            require_legacy_oracle = self.mode != "public"
            payload.pop("wheel_version")
            payload.update(
                {
                    "mode": self.mode,
                    "installed_wheel_version": self.installed_wheel_version,
                    "contract_match": self.contract_match,
                    "comparison_state": self.comparison_state,
                    "scenario_records": [
                        item.to_dict(
                            require_public_server=require_public_server,
                            require_legacy_oracle=require_legacy_oracle,
                        )
                        for item in sorted(
                            self.scenario_records,
                            key=lambda item: item.scenario_id,
                        )
                    ],
                }
            )
        return payload


def _allowed(value: str, choices: frozenset[str], error: str) -> None:
    if value not in choices:
        raise ValueError(error)


def _identifier(value: object, error: str) -> str:
    if not isinstance(value, str) or _IDENTIFIER_RE.fullmatch(value) is None:
        raise ValueError(error)
    return value


def _safe_scalar(value: object, error: str) -> SafeScalar:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        if 0 <= value <= 1_000_000:
            return value
        raise ValueError(error)
    if isinstance(value, str) and value in _SAFE_VALUE_CLASSES:
        return value
    raise ValueError(error)


def _safe_normalized_value(value: object, error: str) -> SafeNormalizedValue:
    if isinstance(value, (tuple, list)):
        if not value or any(not isinstance(item, str) or item not in _SAFE_VALUE_CLASSES for item in value):
            raise ValueError(error)
        return tuple(value)
    return _safe_scalar(value, error)


def validate_installed_wheel_version(value: object) -> str:
    """Return the exact clean-venv distribution version or reject a category.

    This stricter ingress validator is intentionally used by the installed-wheel
    supervisor.  Existing Plan 01 report fixtures use the historical ``installed``
    marker solely to exercise the report envelope and remain compatible.
    """

    if (
        not isinstance(value, str)
        or _WHEEL_VERSION_RE.fullmatch(value) is None
        or value.casefold() in _WHEEL_VERSION_CATEGORIES
    ):
        raise ValueError("installed_wheel_version")
    return value


def validate_preflight(preflight: HostPreflight) -> None:
    """Reject non-classified or privacy-unsafe host facts before resolution."""

    if not isinstance(preflight, HostPreflight):
        raise ValueError("preflight_type")
    _allowed(preflight.platform, frozenset({"windows", "not_windows", "unknown"}), "preflight_platform")
    _allowed(
        preflight.interactive_session,
        frozenset({"available", "unavailable", "unknown", "not_checked"}),
        "preflight_interactive_session",
    )
    _allowed(
        preflight.input_desktop,
        frozenset({"available", "locked", "secure", "unavailable", "unknown", "not_checked"}),
        "preflight_input_desktop",
    )
    for name in ("fixture", "public_server", "legacy_oracle"):
        _allowed(
            getattr(preflight, name),
            frozenset({"available", "unavailable", "unknown", "not_checked"}),
            f"preflight_{name}",
        )
    _allowed(
        preflight.rdp_delivery,
        frozenset({"not_rdp", "available", "unavailable", "unknown", "not_checked"}),
        "preflight_rdp_delivery",
    )
    _allowed(
        preflight.integrity_relation,
        frozenset(
            {
                *(item.value for item in ServerTargetIntegrityRelation),
                "non_restricted",
                "target_higher",
                "unavailable",
                "unknown",
                "not_checked",
            }
        ),
        "preflight_integrity_relation",
    )
    _allowed(
        preflight.declared_capability,
        frozenset({"available", "unavailable", "unknown", "not_checked"}),
        "preflight_declared_capability",
    )
    _allowed(
        preflight.observed_profile,
        frozenset(profile.value for profile in HostStateProfile) | {"unknown"},
        "preflight_observed_profile",
    )
    _allowed(
        preflight.facts_consistency,
        frozenset({"consistent", "conflict", "unknown"}),
        "preflight_facts_consistency",
    )


def _validate_observation(observation: ScenarioObservation) -> None:
    if not isinstance(observation, ScenarioObservation):
        raise ValueError("observation_type")
    _identifier(observation.scenario_id, "observation_scenario_id")
    _allowed(
        observation.delivery,
        frozenset({"not_started", "started", "verified", "unknown"}),
        "observation_delivery",
    )
    _allowed(
        observation.schema_contract,
        frozenset({"valid", "invalid", "not_applicable", "unknown"}),
        "observation_schema_contract",
    )
    _allowed(
        observation.fixture_observation,
        frozenset({"matches", "mismatch", "not_applicable", "unknown"}),
        "observation_fixture_observation",
    )
    _allowed(
        observation.product_behavior,
        frozenset({"passed", "failed", "not_applicable", "unknown"}),
        "observation_product_behavior",
    )
    _allowed(
        observation.comparison,
        frozenset({"matches", "mismatch", "not_applicable", "unknown"}),
        "observation_comparison",
    )


def _validate_cleanup_facts(cleanup: CleanupAudit) -> None:
    if not isinstance(cleanup, CleanupAudit):
        raise ValueError("cleanup_type")
    for name in ("held_keys", "held_buttons", "active_leases"):
        value = getattr(cleanup, name)
        if value is not None and (not isinstance(value, int) or isinstance(value, bool) or value < 0):
            raise ValueError(f"cleanup_{name}")
    for name in ("sidecar_live", "sidecar_quarantined"):
        value = getattr(cleanup, name)
        if value is not None and not isinstance(value, bool):
            raise ValueError(f"cleanup_{name}")
    _allowed(cleanup.fixture_reset, frozenset({"completed", "incomplete", "unknown"}), "cleanup_fixture_reset")


def validate_normalized_observation(observation: NormalizedObservation) -> None:
    """Validate one scalar result before it joins persisted report evidence."""

    if not isinstance(observation, NormalizedObservation):
        raise ValueError("normalized_observation_type")
    _identifier(observation.scenario_id, "normalized_observation_scenario_id")
    _allowed(
        observation.field,
        _SAFE_NORMALIZED_FIELDS,
        "normalized_observation_field",
    )
    _safe_normalized_value(observation.value, "normalized_observation_value")


def validate_diff_entry(entry: DiffEntry) -> None:
    """Validate one public, normalized comparison difference."""

    if not isinstance(entry, DiffEntry):
        raise ValueError("diff_entry_type")
    _identifier(entry.scenario_id, "diff_entry_scenario_id")
    _allowed(entry.category, _SAFE_DIFF_CATEGORIES, "diff_entry_category")
    _allowed(entry.field, _SAFE_NORMALIZED_FIELDS, "diff_entry_field")
    _safe_normalized_value(entry.public, "diff_entry_public")
    _safe_normalized_value(entry.legacy, "diff_entry_legacy")


_SCENARIO_VERSION = "desktop-e2e/v1"
_SCENARIO_TRANSPORTS = frozenset({"streamable_http", "sse"})
_SCENARIO_COVERAGE_GROUPS = frozenset(
    {
        "transport",
        "input",
        "uia",
        "capture",
        "clipboard",
        "sidecar",
        "coordinates",
        "topology",
        "environment",
        "recovery",
    }
)
_SCENARIO_REQUIRED_IDS = frozenset(
    {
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
    }
)
_PRIVATE_SCENARIO_KEY_TERMS = frozenset(
    {
        "endpoint",
        "exception",
        "hash",
        "legacy",
        "path",
        "pixel",
        "screenshot",
        "text",
        "token",
        "url",
    }
)
_NORMALIZATION_TRANSFORMS = frozenset(
    {
        "class",
        "timestamp_bucket",
        "opaque_identity",
        "image_metadata",
        "unordered_array",
        "remove_local_path",
    }
)
_SUCCESS_FACTS = {
    "delivery": "verified",
    "schema_contract": "valid",
    "fixture_observation": "matches",
    "product_behavior": "passed",
    "comparison": "matches",
}


def _scenario_request_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and -1_000_000 <= value <= 1_000_000


def _validate_scenario_public_request(
    tool_name: str, arguments: Mapping[str, SafeScalar]
) -> None:
    """Apply the fixed corpus allowlist before a host process sees a request."""

    def exact_keys(*allowed: str, required: tuple[str, ...] = ()) -> None:
        if set(arguments) - set(allowed) or not set(required) <= set(arguments):
            raise ValueError("scenario_tool_schema")

    if tool_name in {
        "server_info",
        "uia_snapshot",
        "capture_diagnostics",
        "get_clipboard",
        "screen_info",
    }:
        exact_keys()
        return
    if tool_name == "click":
        exact_keys("x", "y", "button", required=("x", "y"))
        if not _scenario_request_integer(arguments["x"]) or not _scenario_request_integer(
            arguments["y"]
        ):
            raise ValueError("scenario_tool_schema")
        if "button" in arguments and arguments["button"] not in {"left", "middle", "right"}:
            raise ValueError("scenario_tool_schema")
        return
    if tool_name == "drag":
        exact_keys(
            "start_x",
            "start_y",
            "end_x",
            "end_y",
            "button",
            "duration",
            required=("start_x", "start_y", "end_x", "end_y"),
        )
        if not all(
            _scenario_request_integer(arguments[name])
            for name in ("start_x", "start_y", "end_x", "end_y")
        ):
            raise ValueError("scenario_tool_schema")
        if "button" in arguments and arguments["button"] not in {"left", "middle", "right"}:
            raise ValueError("scenario_tool_schema")
        if "duration" in arguments and not _scenario_request_integer(arguments["duration"]):
            raise ValueError("scenario_tool_schema")
        return
    if tool_name == "type_text":
        exact_keys("text", "clear_first", "method", required=("text",))
        if arguments["text"] not in {"A", "😀"}:
            raise ValueError("scenario_tool_schema")
        if "clear_first" in arguments and not isinstance(arguments["clear_first"], bool):
            raise ValueError("scenario_tool_schema")
        if "method" in arguments and arguments["method"] != "unicode":
            raise ValueError("scenario_tool_schema")
        return
    raise ValueError("scenario_tool_schema")


def _scenario_mapping(
    value: object, keys: frozenset[str], error: str
) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise ValueError(error)
    return value


def _scenario_identifier(value: object, error: str) -> str:
    return _identifier(value, error)


def _scenario_public_key(value: object, error: str) -> str:
    result = _scenario_identifier(value, error)
    if any(term in result.casefold() for term in _PRIVATE_SCENARIO_KEY_TERMS):
        raise ValueError(error)
    return result


def _scenario_template_value(value: object, error: str) -> SafeScalar:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int) and not isinstance(value, bool) and -1_000_000 <= value <= 1_000_000:
        return value
    if isinstance(value, str):
        # These are the only literal values sent to the disposable fixture.
        # They are deliberately bounded, checked-in test tokens rather than
        # desktop-derived text.  The supplementary character exercises the
        # public Unicode input contract without retaining user data.
        if value in {"A", "😀"}:
            return value
        return _scenario_public_key(value, error)
    raise ValueError(error)


def _scenario_tool_arguments(
    tool_name: str, value: object
) -> Mapping[str, SafeScalar]:
    """Validate a concrete corpus request against its public allowlisted schema.

    The registry proves that a tool is publicly declared, while the local
    request schema proves the corpus row has supported names, types, ranges,
    and enum values before execution reaches a host.
    """

    if not isinstance(value, Mapping):
        raise ValueError("scenario_tool_arguments")
    arguments: dict[str, SafeScalar] = {}
    for name, template_value in value.items():
        arguments[_scenario_identifier(name, "scenario_tool_argument")] = (
            _scenario_template_value(template_value, "scenario_tool_argument_value")
        )
    try:
        get_tool_spec(tool_name)
        _validate_scenario_public_request(tool_name, arguments)
    except (KeyError, ValueError) as exc:
        raise ValueError("scenario_tool_schema") from exc
    return MappingProxyType(arguments)


def _scenario_observation_facts(
    scenario_id: str, value: object
) -> ScenarioObservation:
    mapping = _scenario_mapping(
        value,
        frozenset(
            {
                "delivery",
                "schema_contract",
                "fixture_observation",
                "product_behavior",
                "comparison",
            }
        ),
        "scenario_required_facts_keys",
    )
    if any(not isinstance(item, str) for item in mapping.values()):
        raise ValueError("scenario_required_facts_values")
    facts = ScenarioObservation(scenario_id=scenario_id, **mapping)  # type: ignore[arg-type]
    _validate_observation(facts)
    return facts


def _scenario_terminal_fits_facts(
    outcome: TerminalOutcome, facts: ScenarioObservation
) -> bool:
    status, reason = outcome
    fact_values = facts.to_dict()
    if status is TerminalStatusV1.PASSED:
        return fact_values.items() >= _SUCCESS_FACTS.items() and reason in {
            TerminalReasonV1.NORMAL_DELIVERY_VERIFIED,
            TerminalReasonV1.RDP_DELIVERY_VERIFIED,
            TerminalReasonV1.ELEVATED_DELIVERY_VERIFIED,
        }
    if reason is TerminalReasonV1.SCHEMA_CONTRACT_INVALID:
        # A malformed response is an alternate failure path even for a row
        # whose required successful observation declares a valid schema.
        return True
    if reason is TerminalReasonV1.FIXTURE_OBSERVATION_MISMATCH:
        return facts.fixture_observation == "mismatch"
    if reason is TerminalReasonV1.PRODUCT_BEHAVIOR_FAILED:
        return facts.product_behavior == "failed" or facts.comparison == "mismatch"
    if reason is TerminalReasonV1.OBSERVED_FACTS_UNKNOWN:
        return "unknown" in fact_values.values()
    return True


def _scenario_terminal_outcomes(value: object, facts: ScenarioObservation) -> tuple[TerminalOutcome, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError("scenario_terminal_outcomes")
    taxonomy_pairs = {
        (rule.status, rule.reason) for rule in TERMINAL_OUTCOME_TAXONOMY_V1
    }
    outcomes: list[TerminalOutcome] = []
    for item in value:
        mapping = _scenario_mapping(
            item,
            frozenset({"status", "reason"}),
            "scenario_terminal_keys",
        )
        status_value = mapping["status"]
        reason_value = mapping["reason"]
        try:
            status = TerminalStatusV1(status_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("scenario_terminal_status") from exc
        try:
            reason = TerminalReasonV1(reason_value)
        except (TypeError, ValueError) as exc:
            raise ValueError("scenario_terminal_reason") from exc
        outcome = (status, reason)
        if outcome not in taxonomy_pairs:
            raise ValueError("scenario_terminal_pair")
        if outcome in outcomes:
            raise ValueError("scenario_terminal_duplicate")
        if not _scenario_terminal_fits_facts(outcome, facts):
            raise ValueError("scenario_terminal_facts")
        outcomes.append(outcome)
    return tuple(outcomes)


def _scenario_normalization_profile(value: object) -> Mapping[str, object]:
    profile = _scenario_mapping(
        value,
        frozenset({"allowed_fields", "unordered_fields", "image_tolerance"}),
        "scenario_normalization_profile_keys",
    )
    allowed_fields = profile["allowed_fields"]
    if not isinstance(allowed_fields, Mapping) or not allowed_fields:
        raise ValueError("scenario_normalization_allowed_fields")
    for field, transform in allowed_fields.items():
        _scenario_public_key(field, "scenario_normalization_field")
        if not isinstance(transform, str) or transform not in _NORMALIZATION_TRANSFORMS:
            raise ValueError("scenario_normalization_transform")
    unordered = profile["unordered_fields"]
    if not isinstance(unordered, list) or len(unordered) != len(set(unordered)):
        raise ValueError("scenario_normalization_unordered_fields")
    for field in unordered:
        field_name = _scenario_public_key(field, "scenario_normalization_unordered_field")
        if allowed_fields.get(field_name) != "unordered_array":
            raise ValueError("scenario_normalization_unordered_field")
    unordered_transforms = {
        field for field, transform in allowed_fields.items() if transform == "unordered_array"
    }
    if set(unordered) != unordered_transforms:
        raise ValueError("scenario_normalization_unordered_field")
    image_transforms = {
        field for field, transform in allowed_fields.items() if transform == "image_metadata"
    }
    if image_transforms not in (set(), {"image_result"}):
        raise ValueError("scenario_image_tolerance_field")
    tolerance = profile["image_tolerance"]
    requires_image_tolerance = image_transforms == {"image_result"}
    if tolerance is None:
        if requires_image_tolerance:
            raise ValueError("scenario_image_tolerance_required")
        return {
            "allowed_fields": dict(allowed_fields),
            "unordered_fields": tuple(unordered),
            "image_tolerance": None,
        }
    metadata = _scenario_mapping(
        tolerance,
        frozenset({"metric", "threshold", "mask_id", "tolerance_class"}),
        "scenario_image_tolerance_keys",
    )
    if not requires_image_tolerance:
        raise ValueError("scenario_image_tolerance_field")
    if metadata["metric"] not in {"mean_absolute_error", "pixel_ratio"}:
        raise ValueError("scenario_image_tolerance_metric")
    threshold = metadata["threshold"]
    if not isinstance(threshold, int) or isinstance(threshold, bool) or not 0 <= threshold <= 1_000_000:
        raise ValueError("scenario_image_tolerance_threshold")
    _scenario_public_key(metadata["mask_id"], "scenario_image_tolerance_mask")
    if metadata["tolerance_class"] not in {"exact", "bounded"}:
        raise ValueError("scenario_image_tolerance_class")
    return {
        "allowed_fields": dict(allowed_fields),
        "unordered_fields": tuple(unordered),
        "image_tolerance": dict(metadata),
    }


def _scenario_from_mapping(value: object) -> ScenarioDefinition:
    row = _scenario_mapping(
        value,
        frozenset(
            {
                "id",
                "tool",
                "transport",
                "coverage_group",
                "required_capabilities",
                "requested_profile",
                "required_observed_facts",
                "fixture",
                "terminal_outcomes",
                "cleanup_assertion",
                "normalization_profile",
            }
        ),
        "scenario_keys",
    )
    scenario_id = _scenario_identifier(row["id"], "scenario_id")
    tool = _scenario_mapping(
        row["tool"], frozenset({"name", "arguments"}), "scenario_tool_keys"
    )
    tool_name = tool["name"]
    if not isinstance(tool_name, str):
        raise ValueError("scenario_tool_name")
    try:
        get_tool_spec(tool_name)
    except (KeyError, ValueError) as exc:
        raise ValueError("scenario_tool_name") from exc
    arguments = _scenario_tool_arguments(tool_name, tool["arguments"])
    transport = row["transport"]
    if not isinstance(transport, str) or transport not in _SCENARIO_TRANSPORTS:
        raise ValueError("scenario_transport")
    coverage_group = row["coverage_group"]
    if not isinstance(coverage_group, str) or coverage_group not in _SCENARIO_COVERAGE_GROUPS:
        raise ValueError("scenario_coverage_group")
    capabilities = row["required_capabilities"]
    if not isinstance(capabilities, list) or not capabilities or len(capabilities) != len(set(capabilities)):
        raise ValueError("scenario_required_capabilities")
    required_capabilities = tuple(
        _scenario_identifier(item, "scenario_required_capability")
        for item in capabilities
    )
    try:
        requested_profile = HostStateProfile(row["requested_profile"])
    except (TypeError, ValueError) as exc:
        raise ValueError("scenario_requested_profile") from exc
    required_observed_facts = _scenario_observation_facts(
        scenario_id, row["required_observed_facts"]
    )
    fixture = _scenario_mapping(
        row["fixture"], frozenset({"reset", "observation"}), "scenario_fixture_keys"
    )
    if fixture["reset"] != "required":
        raise ValueError("scenario_fixture_reset")
    fixture_observation = _scenario_identifier(
        fixture["observation"], "scenario_fixture_observation"
    )
    terminal_outcomes = _scenario_terminal_outcomes(
        row["terminal_outcomes"], required_observed_facts
    )
    if row["cleanup_assertion"] != "zero_state":
        raise ValueError("scenario_cleanup_assertion")
    normalization_profile = _scenario_normalization_profile(row["normalization_profile"])
    return ScenarioDefinition(
        scenario_id=scenario_id,
        tool_name=tool_name,
        tool_arguments=arguments,
        transport=transport,
        coverage_group=coverage_group,
        required_capabilities=required_capabilities,
        requested_profile=requested_profile,
        required_observed_facts=required_observed_facts,
        fixture_reset="required",
        fixture_observation=fixture_observation,
        terminal_outcomes=terminal_outcomes,
        cleanup_assertion="zero_state",
        normalization_profile=normalization_profile,
    )


def load_scenario_corpus(path: str | Path) -> ScenarioCorpus:
    """Load one exact, generic v1 corpus before any fixture or client starts."""

    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("scenario_corpus_invalid") from exc
    corpus = _scenario_mapping(raw, frozenset({"version", "scenarios"}), "scenario_corpus_keys")
    if corpus["version"] != _SCENARIO_VERSION:
        raise ValueError("scenario_corpus_version")
    raw_scenarios = corpus["scenarios"]
    if not isinstance(raw_scenarios, list) or not raw_scenarios:
        raise ValueError("scenario_corpus_scenarios")
    scenarios = tuple(_scenario_from_mapping(item) for item in raw_scenarios)
    identifiers = [scenario.scenario_id for scenario in scenarios]
    if len(identifiers) != len(set(identifiers)):
        raise ValueError("scenario_duplicate_id")
    coverage = {scenario.coverage_group for scenario in scenarios}
    if coverage != _SCENARIO_COVERAGE_GROUPS:
        raise ValueError("scenario_coverage_missing")
    if not _SCENARIO_REQUIRED_IDS.issubset(identifiers):
        raise ValueError("scenario_coverage_missing")
    if {scenario.transport for scenario in scenarios} != _SCENARIO_TRANSPORTS:
        raise ValueError("scenario_transport_coverage")
    if {scenario.requested_profile for scenario in scenarios} != set(HostStateProfile):
        raise ValueError("scenario_profile_coverage")
    return ScenarioCorpus(version=_SCENARIO_VERSION, scenarios=scenarios)


def _outcome(reason: TerminalReasonV1) -> TerminalOutcome:
    return _OUTCOMES_BY_REASON[reason]


def _preflight_has_unknown(
    preflight: HostPreflight,
    *,
    require_public_server: bool,
    require_legacy_oracle: bool,
) -> bool:
    if preflight.platform == "unknown" or preflight.facts_consistency == "unknown":
        return True
    if preflight.observed_profile == "unknown":
        return True
    if preflight.platform != "windows" or preflight.interactive_session != "available":
        return False
    if preflight.input_desktop != "available":
        return preflight.input_desktop == "unknown"
    values = [
        preflight.fixture,
        preflight.integrity_relation,
        preflight.declared_capability,
    ]
    if require_public_server:
        values.append(preflight.public_server)
    if require_legacy_oracle:
        values.append(preflight.legacy_oracle)
    if any(value in {"unknown", "not_checked"} for value in values):
        return True
    return (
        preflight.observed_profile == HostStateProfile.RDP.value
        and preflight.rdp_delivery in {"unknown", "not_checked"}
    )


def _delivery_has_unknown(observation: ScenarioObservation, cleanup: CleanupAudit) -> bool:
    if observation.delivery == "unknown":
        return True
    if observation.delivery not in {"started", "verified"}:
        return False
    if "unknown" in {
        observation.schema_contract,
        observation.fixture_observation,
        observation.product_behavior,
        observation.comparison,
        cleanup.fixture_reset,
    }:
        return True
    return any(
        getattr(cleanup, name) is None
        for name in (
            "held_keys",
            "held_buttons",
            "active_leases",
            "sidecar_live",
            "sidecar_quarantined",
        )
    )


def resolve_terminal_outcome(
    preflight: HostPreflight,
    observation: ScenarioObservation,
    cleanup: CleanupAudit,
    *,
    requested_profile: str | HostStateProfile,
    require_public_server: bool = True,
    require_legacy_oracle: bool = True,
) -> TerminalOutcome:
    """Return the first matching terminal pair from the frozen taxonomy.

    Inputs are closed fact classes, not probe output, exception messages,
    endpoints, desktop material, or arbitrary feature values.  No caller can
    select a terminal status independently of these facts.
    """

    validate_preflight(preflight)
    _validate_observation(observation)
    _validate_cleanup_facts(cleanup)
    requested = (
        requested_profile.value
        if isinstance(requested_profile, HostStateProfile)
        else requested_profile
    )
    _allowed(requested, frozenset(profile.value for profile in HostStateProfile), "requested_profile")

    if not isinstance(require_public_server, bool) or not isinstance(require_legacy_oracle, bool):
        raise ValueError("terminal_requirement_flags")
    if _preflight_has_unknown(
        preflight,
        require_public_server=require_public_server,
        require_legacy_oracle=require_legacy_oracle,
    ) or _delivery_has_unknown(observation, cleanup):
        return _outcome(TerminalReasonV1.OBSERVED_FACTS_UNKNOWN)
    if preflight.facts_consistency == "conflict":
        return _outcome(TerminalReasonV1.OBSERVED_FACTS_CONFLICT)
    if requested != preflight.observed_profile:
        return _outcome(TerminalReasonV1.HOST_PROFILE_MISMATCH)
    if preflight.platform == "not_windows":
        return _outcome(TerminalReasonV1.UNSUPPORTED_PLATFORM)
    if preflight.interactive_session == "unavailable":
        return _outcome(TerminalReasonV1.INTERACTIVE_SESSION_UNAVAILABLE)
    if preflight.input_desktop == "locked":
        return _outcome(TerminalReasonV1.DESKTOP_LOCKED)
    if preflight.input_desktop == "secure":
        return _outcome(TerminalReasonV1.SECURE_INPUT_DESKTOP)
    if preflight.input_desktop == "unavailable":
        return _outcome(TerminalReasonV1.INPUT_DESKTOP_UNAVAILABLE)
    if preflight.fixture == "unavailable":
        return _outcome(TerminalReasonV1.FIXTURE_UNAVAILABLE)
    if require_public_server and preflight.public_server == "unavailable":
        return _outcome(TerminalReasonV1.PUBLIC_SERVER_UNAVAILABLE)
    if require_legacy_oracle and preflight.legacy_oracle == "unavailable":
        return _outcome(TerminalReasonV1.LEGACY_ORACLE_UNAVAILABLE)
    if (
        preflight.observed_profile == HostStateProfile.RDP.value
        and preflight.rdp_delivery == "unavailable"
    ):
        return _outcome(TerminalReasonV1.RDP_DELIVERY_UNAVAILABLE)
    if preflight.integrity_relation in {
        "target_higher",
        ServerTargetIntegrityRelation.SERVER_LOWER_THAN_TARGET.value,
    }:
        return _outcome(TerminalReasonV1.UIPI_TARGET_HIGHER_INTEGRITY)
    if preflight.integrity_relation in {
        "unavailable",
        ServerTargetIntegrityRelation.UNAVAILABLE.value,
    }:
        return _outcome(TerminalReasonV1.INTEGRITY_RELATION_UNAVAILABLE)
    if preflight.declared_capability == "unavailable":
        return _outcome(TerminalReasonV1.DECLARED_CAPABILITY_UNAVAILABLE)
    if observation.schema_contract == "invalid":
        return _outcome(TerminalReasonV1.SCHEMA_CONTRACT_INVALID)
    if observation.fixture_observation == "mismatch":
        return _outcome(TerminalReasonV1.FIXTURE_OBSERVATION_MISMATCH)
    if observation.product_behavior == "failed" or observation.comparison == "mismatch":
        return _outcome(TerminalReasonV1.PRODUCT_BEHAVIOR_FAILED)
    if (
        cleanup.held_keys != 0
        or cleanup.held_buttons != 0
        or cleanup.active_leases != 0
        or cleanup.sidecar_live is not False
        or cleanup.sidecar_quarantined is not False
        or cleanup.fixture_reset != "completed"
    ):
        return _outcome(TerminalReasonV1.CLEANUP_INCOMPLETE)
    if (
        observation.delivery == "verified"
        and observation.schema_contract == "valid"
        and observation.fixture_observation == "matches"
        and observation.product_behavior == "passed"
        and observation.comparison == "matches"
    ):
        if preflight.observed_profile == HostStateProfile.RDP.value:
            return _outcome(TerminalReasonV1.RDP_DELIVERY_VERIFIED)
        if preflight.observed_profile == HostStateProfile.ELEVATED.value:
            return _outcome(TerminalReasonV1.ELEVATED_DELIVERY_VERIFIED)
        if preflight.observed_profile == HostStateProfile.NORMAL.value:
            return _outcome(TerminalReasonV1.NORMAL_DELIVERY_VERIFIED)
    return _outcome(TerminalReasonV1.TERMINAL_TAXONOMY_NO_MATCH)


def _exact_mapping(value: object, keys: frozenset[str], error: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise ValueError(error)
    return value


def _preflight_from_mapping(value: object) -> HostPreflight:
    mapping = _exact_mapping(
        value,
        frozenset(
            {
                "platform",
                "interactive_session",
                "input_desktop",
                "fixture",
                "public_server",
                "legacy_oracle",
                "rdp_delivery",
                "integrity_relation",
                "declared_capability",
                "observed_profile",
                "facts_consistency",
            }
        ),
        "report_preflight_keys",
    )
    if any(not isinstance(item, str) for item in mapping.values()):
        raise ValueError("report_preflight_values")
    preflight = HostPreflight(**mapping)  # type: ignore[arg-type]
    validate_preflight(preflight)
    return preflight


def _observation_from_mapping(value: object) -> ScenarioObservation:
    mapping = _exact_mapping(
        value,
        frozenset(
            {
                "scenario_id",
                "delivery",
                "schema_contract",
                "fixture_observation",
                "product_behavior",
                "comparison",
            }
        ),
        "report_observation_keys",
    )
    if any(not isinstance(item, str) for item in mapping.values()):
        raise ValueError("report_observation_values")
    observation = ScenarioObservation(**mapping)  # type: ignore[arg-type]
    _validate_observation(observation)
    return observation


def _cleanup_from_mapping(value: object) -> CleanupAudit:
    mapping = _exact_mapping(
        value,
        frozenset(
            {
                "held_keys",
                "held_buttons",
                "active_leases",
                "sidecar_live",
                "sidecar_quarantined",
                "fixture_reset",
            }
        ),
        "report_cleanup_keys",
    )
    cleanup = CleanupAudit(**mapping)  # type: ignore[arg-type]
    _validate_cleanup_facts(cleanup)
    return cleanup


def _normalized_from_mapping(value: object) -> NormalizedObservation:
    mapping = _exact_mapping(
        value,
        frozenset({"scenario_id", "field", "value"}),
        "report_normalized_observation_keys",
    )
    observation = NormalizedObservation(**mapping)  # type: ignore[arg-type]
    validate_normalized_observation(observation)
    return observation


def _diff_from_mapping(value: object) -> DiffEntry:
    mapping = _exact_mapping(
        value,
        frozenset({"scenario_id", "category", "field", "public", "legacy"}),
        "report_difference_keys",
    )
    entry = DiffEntry(**mapping)  # type: ignore[arg-type]
    validate_diff_entry(entry)
    return entry


def validate_scenario_record(
    record: ScenarioRecord,
    *,
    require_public_server: bool = True,
    require_legacy_oracle: bool = True,
) -> None:
    """Re-resolve a single row from only its serialized safe facts."""

    if not isinstance(record, ScenarioRecord):
        raise ValueError("scenario_record_type")
    _identifier(record.scenario_id, "scenario_record_id")
    _allowed(record.transport, _SCENARIO_TRANSPORTS, "scenario_record_transport")
    _allowed(
        record.profile,
        frozenset(profile.value for profile in HostStateProfile),
        "scenario_record_profile",
    )
    validate_preflight(record.preflight)
    _validate_observation(record.observation)
    _validate_cleanup_facts(record.cleanup)
    if record.observation.scenario_id != record.scenario_id:
        raise ValueError("scenario_record_observation_id")
    expected = resolve_terminal_outcome(
        record.preflight,
        record.observation,
        record.cleanup,
        requested_profile=record.profile,
        require_public_server=require_public_server,
        require_legacy_oracle=require_legacy_oracle,
    )
    if (record.status, record.reason) != expected:
        raise ValueError("scenario_record_terminal_outcome")


def _scenario_record_from_mapping(
    value: object,
    *,
    require_public_server: bool = True,
    require_legacy_oracle: bool = True,
) -> ScenarioRecord:
    mapping = _exact_mapping(
        value,
        frozenset(
            {
                "scenario_id",
                "transport",
                "profile",
                "preflight",
                "observation",
                "cleanup",
                "status",
                "reason",
            }
        ),
        "scenario_record_keys",
    )
    scenario_id = _identifier(mapping["scenario_id"], "scenario_record_id")
    transport = mapping["transport"]
    profile = mapping["profile"]
    if not isinstance(transport, str) or not isinstance(profile, str):
        raise ValueError("scenario_record_environment")
    try:
        status = TerminalStatusV1(mapping["status"])
        reason = TerminalReasonV1(mapping["reason"])
    except (TypeError, ValueError) as exc:
        raise ValueError("scenario_record_terminal_values") from exc
    record = ScenarioRecord(
        scenario_id=scenario_id,
        transport=transport,
        profile=profile,
        preflight=_preflight_from_mapping(mapping["preflight"]),
        observation=_observation_from_mapping(mapping["observation"]),
        cleanup=_cleanup_from_mapping(mapping["cleanup"]),
        status=status,
        reason=reason,
    )
    validate_scenario_record(
        record,
        require_public_server=require_public_server,
        require_legacy_oracle=require_legacy_oracle,
    )
    return record


def _record_matches_scenario_facts(
    record: ScenarioRecord, scenario: ScenarioDefinition
) -> bool:
    expected = scenario.required_observed_facts
    actual = record.observation
    return (
        actual.delivery == expected.delivery
        and actual.schema_contract == expected.schema_contract
        and actual.fixture_observation == expected.fixture_observation
        and actual.product_behavior == expected.product_behavior
        and actual.comparison == expected.comparison
    )


def _cleanup_is_zero_state(cleanup: CleanupAudit) -> bool:
    return (
        cleanup.held_keys == 0
        and cleanup.held_buttons == 0
        and cleanup.active_leases == 0
        and cleanup.sidecar_live is False
        and cleanup.sidecar_quarantined is False
        and cleanup.fixture_reset == "completed"
    )


def _declared_normalized_fields(scenario: ScenarioDefinition) -> frozenset[str]:
    allowed = scenario.normalization_profile["allowed_fields"]
    if not isinstance(allowed, Mapping):
        raise ValueError("report_differential_normalization_profile")
    fields: set[str] = set()
    for field, transform in allowed.items():
        if transform == "image_metadata":
            fields.update(_IMAGE_NORMALIZED_FIELDS)
        elif transform != "remove_local_path":
            fields.add(field)
    return frozenset(fields)


def _validate_differential_evidence(
    *,
    normalized: tuple[NormalizedObservation, ...],
    differences: tuple[DiffEntry, ...],
    records: tuple[ScenarioRecord, ...],
    scenarios_by_id: Mapping[str, ScenarioDefinition],
    comparison_state: str,
) -> None:
    expected_fields = {
        (record.scenario_id, field)
        for record in records
        for field in _declared_normalized_fields(scenarios_by_id[record.scenario_id])
    }
    normalized_fields = tuple((item.scenario_id, item.field) for item in normalized)
    if (
        len(normalized_fields) != len(set(normalized_fields))
        or set(normalized_fields) != expected_fields
    ):
        raise ValueError("report_differential_normalized_coverage")
    difference_fields = tuple((item.scenario_id, item.field) for item in differences)
    if len(difference_fields) != len(set(difference_fields)):
        raise ValueError("report_differential_difference_duplicate")
    if any(field not in expected_fields for field in difference_fields):
        raise ValueError("report_differential_difference_scope")
    derived_state = "mismatched" if differences else "matched"
    if comparison_state != derived_state:
        raise ValueError("report_comparison_state")


def _ordered(
    values: tuple[NormalizedObservation, ...] | tuple[DiffEntry, ...],
    key: Any,
) -> bool:
    return list(values) == sorted(values, key=key)


def _report_payload(report: DesktopE2EReport | Mapping[str, object]) -> Mapping[str, object]:
    if isinstance(report, DesktopE2EReport):
        if not _ordered(
            report.normalized_observations,
            lambda item: (item.scenario_id, item.field),
        ):
            raise ValueError("report_normalized_observations_order")
        if not _ordered(
            report.differences,
            lambda item: (item.scenario_id, item.category, item.field),
        ):
            raise ValueError("report_differences_order")
        return report.to_dict()
    if not isinstance(report, Mapping):
        raise ValueError("report_type")
    return report


def validate_report(
    report: DesktopE2EReport | Mapping[str, object],
    *,
    scenario_corpus: ScenarioCorpus | None = None,
) -> None:
    """Validate report ingress with allowlists before any serialization.

    This intentionally builds a new set of typed, bounded records.  It never
    accepts arbitrary mappings and then attempts to redact them later.
    """

    payload = _report_payload(report)
    if payload.get("version") == "desktop-e2e/v2":
        if scenario_corpus is None:
            raise ValueError("report_scenario_corpus_required")
        validate_final_report(payload, scenario_corpus=scenario_corpus)
        return
    expected_keys = frozenset(
        {
            "version",
            "wheel_version",
            "transport",
            "profile",
            "status",
            "reason",
            "preflight",
            "observations",
            "normalized_observations",
            "differences",
            "cleanup",
        }
    )
    payload = _exact_mapping(payload, expected_keys, "report_keys")
    if payload["version"] != "desktop-e2e/v1":
        raise ValueError("report_version")
    wheel_version = payload["wheel_version"]
    if not isinstance(wheel_version, str) or _WHEEL_VERSION_RE.fullmatch(wheel_version) is None:
        raise ValueError("report_wheel_version")
    transport = payload["transport"]
    profile = payload["profile"]
    if not isinstance(transport, str) or not isinstance(profile, str):
        raise ValueError("report_environment_values")
    _allowed(transport, frozenset({"streamable_http", "sse"}), "report_transport")
    _allowed(
        profile,
        frozenset(profile.value for profile in HostStateProfile),
        "report_profile",
    )
    try:
        status = TerminalStatusV1(payload["status"])
        reason = TerminalReasonV1(payload["reason"])
    except (TypeError, ValueError) as exc:
        raise ValueError("report_terminal_values") from exc
    preflight = _preflight_from_mapping(payload["preflight"])

    raw_observations = payload["observations"]
    if not isinstance(raw_observations, list) or len(raw_observations) != 1:
        raise ValueError("report_observations")
    observations = tuple(_observation_from_mapping(item) for item in raw_observations)

    raw_normalized = payload["normalized_observations"]
    if not isinstance(raw_normalized, list):
        raise ValueError("report_normalized_observations")
    normalized = tuple(_normalized_from_mapping(item) for item in raw_normalized)
    if not _ordered(normalized, lambda item: (item.scenario_id, item.field)):
        raise ValueError("report_normalized_observations_order")

    raw_differences = payload["differences"]
    if not isinstance(raw_differences, list):
        raise ValueError("report_differences")
    differences = tuple(_diff_from_mapping(item) for item in raw_differences)
    if not _ordered(differences, lambda item: (item.scenario_id, item.category, item.field)):
        raise ValueError("report_differences_order")

    cleanup = _cleanup_from_mapping(payload["cleanup"])
    expected_outcome = resolve_terminal_outcome(
        preflight,
        observations[0],
        cleanup,
        requested_profile=profile,
    )
    if (status, reason) != expected_outcome:
        raise ValueError("report_terminal_outcome")


def validate_final_report(
    report: DesktopE2EReport | Mapping[str, object],
    *,
    scenario_corpus: ScenarioCorpus,
    allow_scoped: bool = False,
) -> None:
    """Validate a complete aggregate, or one explicitly scoped host report.

    ``allow_scoped`` is intentionally opt-in.  A single host invocation may
    validate its requested transport/profile slice, but artifact promotion
    continues to call this function with its default and therefore requires
    the separately assembled complete matrix.
    """

    if not isinstance(scenario_corpus, ScenarioCorpus) or not scenario_corpus.scenarios:
        raise ValueError("report_scenario_corpus")
    scenarios_by_id = {
        scenario.scenario_id: scenario for scenario in scenario_corpus.scenarios
    }
    if len(scenarios_by_id) != len(scenario_corpus.scenarios):
        raise ValueError("report_scenario_corpus")

    payload = _report_payload(report)
    expected_keys = frozenset(
        {
            "version",
            "mode",
            "installed_wheel_version",
            "transport",
            "profile",
            "status",
            "reason",
            "preflight",
            "observations",
            "normalized_observations",
            "differences",
            "cleanup",
            "contract_match",
            "comparison_state",
            "scenario_records",
        }
    )
    payload = _exact_mapping(payload, expected_keys, "report_keys")
    if payload["version"] != "desktop-e2e/v2":
        raise ValueError("report_version")
    validate_installed_wheel_version(payload["installed_wheel_version"])

    mode = payload["mode"]
    transport = payload["transport"]
    profile = payload["profile"]
    comparison_state = payload["comparison_state"]
    if (
        not isinstance(mode, str)
        or not isinstance(transport, str)
        or not isinstance(profile, str)
        or not isinstance(comparison_state, str)
    ):
        raise ValueError("report_environment_values")
    _allowed(mode, frozenset({"public", "legacy", "differential"}), "report_mode")
    _allowed(transport, _SCENARIO_TRANSPORTS, "report_transport")
    _allowed(
        profile,
        frozenset(item.value for item in HostStateProfile),
        "report_profile",
    )
    _allowed(
        comparison_state,
        frozenset({"matched", "mismatched", "not_compared"}),
        "report_comparison_state",
    )
    require_public_server = mode != "legacy"
    require_legacy_oracle = mode != "public"
    if not isinstance(payload["contract_match"], bool):
        raise ValueError("report_contract_match")
    try:
        status = TerminalStatusV1(payload["status"])
        reason = TerminalReasonV1(payload["reason"])
    except (TypeError, ValueError) as exc:
        raise ValueError("report_terminal_values") from exc
    preflight = _preflight_from_mapping(payload["preflight"])

    raw_observations = payload["observations"]
    if not isinstance(raw_observations, list) or len(raw_observations) != 1:
        raise ValueError("report_observations")
    observations = tuple(_observation_from_mapping(item) for item in raw_observations)
    cleanup = _cleanup_from_mapping(payload["cleanup"])
    expected_outcome = resolve_terminal_outcome(
        preflight,
        observations[0],
        cleanup,
        requested_profile=profile,
        require_public_server=require_public_server,
        require_legacy_oracle=require_legacy_oracle,
    )
    if (status, reason) != expected_outcome:
        raise ValueError("report_terminal_outcome")

    raw_normalized = payload["normalized_observations"]
    if not isinstance(raw_normalized, list):
        raise ValueError("report_normalized_observations")
    normalized = tuple(_normalized_from_mapping(item) for item in raw_normalized)
    if not _ordered(normalized, lambda item: (item.scenario_id, item.field)):
        raise ValueError("report_normalized_observations_order")

    raw_differences = payload["differences"]
    if not isinstance(raw_differences, list):
        raise ValueError("report_differences")
    differences = tuple(_diff_from_mapping(item) for item in raw_differences)
    if not _ordered(differences, lambda item: (item.scenario_id, item.category, item.field)):
        raise ValueError("report_differences_order")

    raw_records = payload["scenario_records"]
    if not isinstance(raw_records, list) or not raw_records:
        raise ValueError("report_required_scenarios")
    records = tuple(
        _scenario_record_from_mapping(
            item,
            require_public_server=require_public_server,
            require_legacy_oracle=require_legacy_oracle,
        )
        for item in raw_records
    )
    if list(records) != sorted(records, key=lambda item: item.scenario_id):
        raise ValueError("report_scenario_records_order")
    record_ids = tuple(record.scenario_id for record in records)
    if len(record_ids) != len(set(record_ids)):
        raise ValueError("report_scenario_records_duplicate")
    scoped_scenarios = {
        scenario_id
        for scenario_id, scenario in scenarios_by_id.items()
        if scenario.transport == transport and scenario.requested_profile.value == profile
    }
    expected_record_ids = scoped_scenarios if allow_scoped else set(scenarios_by_id)
    if not expected_record_ids or set(record_ids) != expected_record_ids:
        raise ValueError("report_required_scenarios")
    for record in records:
        scenario = scenarios_by_id[record.scenario_id]
        if record.transport != scenario.transport:
            raise ValueError("scenario_record_transport_declaration")
        if record.profile != scenario.requested_profile.value:
            raise ValueError("scenario_record_profile_declaration")
        if (record.status, record.reason) not in scenario.terminal_outcomes:
            raise ValueError("scenario_record_terminal_declaration")
        if (
            (record.status, record.reason) == scenario.terminal_outcomes[0]
            and not _record_matches_scenario_facts(record, scenario)
        ):
            raise ValueError("scenario_record_observation_declaration")

    if status is TerminalStatusV1.PASSED and any(
        record.status is TerminalStatusV1.FAILED
        and record.reason in {
            TerminalReasonV1.SCHEMA_CONTRACT_INVALID,
            TerminalReasonV1.FIXTURE_OBSERVATION_MISMATCH,
        }
        for record in records
    ):
        raise ValueError("report_unexpected_scenario_failure")

    if mode == "differential":
        _validate_differential_evidence(
            normalized=normalized,
            differences=differences,
            records=records,
            scenarios_by_id=scenarios_by_id,
            comparison_state=comparison_state,
        )
    elif comparison_state != "not_compared" or normalized or differences:
        raise ValueError("report_comparison_state")

    if status is TerminalStatusV1.PASSED:
        if (
            mode == "legacy"
            or not payload["contract_match"]
            or any(
                not _cleanup_is_zero_state(record.cleanup)
                for record in records
            )
            or (mode == "differential" and comparison_state != "matched")
        ):
            raise ValueError("report_pass_requires_rows")


def validate_scoped_report(
    report: DesktopE2EReport | Mapping[str, object],
    *,
    scenario_corpus: ScenarioCorpus,
) -> None:
    """Validate one transport/profile run without promoting it as final proof."""

    validate_final_report(report, scenario_corpus=scenario_corpus, allow_scoped=True)


def canonical_report_json(
    report: DesktopE2EReport | Mapping[str, object],
    *,
    scenario_corpus: ScenarioCorpus | None = None,
) -> str:
    """Serialize one validated Phase 5 report deterministically."""

    validate_report(report, scenario_corpus=scenario_corpus)
    payload = _report_payload(report)
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
