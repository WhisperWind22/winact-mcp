"""Pure allowlisted normalization for sanitized Phase 5 comparisons."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import re
from typing import TypeAlias

from .models import (
    DiffEntry,
    SafeNormalizedValue,
    ScenarioDefinition,
    TERMINAL_OUTCOME_TAXONOMY_V1,
    TerminalOutcome,
    TerminalReasonV1,
    TerminalStatusV1,
)


NormalizedValues: TypeAlias = dict[str, SafeNormalizedValue]


@dataclass(frozen=True, slots=True)
class DifferentialComparison:
    """A terminally safe differential decision with no raw response material."""

    state: str
    differences: tuple[DiffEntry, ...]

_CLASS_VALUES = frozenset(
    {
        "available",
        "bounded",
        "failed",
        "matched",
        "mismatch",
        "not_applicable",
        "not_started",
        "passed",
        "started",
        "valid",
        "verified",
    }
)
_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\Z")
_IDENTITY_TOKENS = {
    "handle_category": "opaque_handle",
    "process_category": "opaque_process",
    "session_category": "opaque_session",
    "transport_category": "opaque_transport",
}


def _mapping(value: object, *, keys: frozenset[str], error: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping) or set(value) != keys:
        raise ValueError(error)
    return value


def _normalization_parts(
    scenario: ScenarioDefinition,
) -> tuple[Mapping[str, object], tuple[str, ...], Mapping[str, object] | None]:
    profile = scenario.normalization_profile
    allowed = profile.get("allowed_fields")
    unordered = profile.get("unordered_fields")
    tolerance = profile.get("image_tolerance")
    if (
        not isinstance(allowed, Mapping)
        or not isinstance(unordered, tuple)
        or (tolerance is not None and not isinstance(tolerance, Mapping))
    ):
        raise ValueError("normalization_profile")
    unordered_transforms = {
        field for field, transform in allowed.items() if transform == "unordered_array"
    }
    if len(unordered) != len(set(unordered)) or set(unordered) != unordered_transforms:
        raise ValueError("normalization_unordered_fields")
    image_transforms = {
        field for field, transform in allowed.items() if transform == "image_metadata"
    }
    if image_transforms not in (set(), {"image_result"}):
        raise ValueError("normalization_image_tolerance_field")
    if (tolerance is None) == (image_transforms == {"image_result"}):
        raise ValueError("normalization_image_tolerance_required")
    return allowed, unordered, tolerance


def _terminal_pair(scenario: ScenarioDefinition, values: Mapping[str, object]) -> tuple[TerminalStatusV1, TerminalReasonV1]:
    try:
        outcome = (
            TerminalStatusV1(values["terminal_status"]),
            TerminalReasonV1(values["terminal_reason"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise ValueError("normalization_terminal_values") from exc
    if outcome not in {(rule.status, rule.reason) for rule in TERMINAL_OUTCOME_TAXONOMY_V1}:
        raise ValueError("normalization_terminal_pair")
    if outcome not in scenario.terminal_outcomes:
        raise ValueError("normalization_terminal_undeclared")
    return outcome


def _class_value(value: object) -> str:
    if not isinstance(value, str) or value not in _CLASS_VALUES:
        raise ValueError("normalization_class")
    return value


def _opaque_value(value: object, token: str) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("normalization_identity")
    if isinstance(value, int) and not 0 <= value <= 1_000_000_000:
        raise ValueError("normalization_identity")
    if isinstance(value, str) and (not value or len(value) > 256):
        raise ValueError("normalization_identity")
    return token


def _image_values(value: object, tolerance: Mapping[str, object]) -> dict[str, SafeNormalizedValue]:
    image = _mapping(
        value,
        keys=frozenset({"width", "height", "mask_id", "metric", "tolerance_class", "matched"}),
        error="normalization_image_keys",
    )
    dimensions: dict[str, int] = {}
    for dimension in ("width", "height"):
        number = image[dimension]
        if not isinstance(number, int) or isinstance(number, bool) or not 1 <= number <= 100_000:
            raise ValueError("normalization_image_dimensions")
        dimensions[dimension] = number
    mask_id = image["mask_id"]
    metric = image["metric"]
    tolerance_class = image["tolerance_class"]
    matched = image["matched"]
    if not isinstance(mask_id, str) or not isinstance(metric, str) or not isinstance(tolerance_class, str):
        raise ValueError("normalization_image_values")
    if mask_id != tolerance.get("mask_id"):
        raise ValueError("normalization_image_mask")
    if metric != tolerance.get("metric"):
        raise ValueError("normalization_image_metric")
    if tolerance_class != tolerance.get("tolerance_class"):
        raise ValueError("normalization_image_tolerance_class")
    if not isinstance(matched, bool):
        raise ValueError("normalization_image_matched")
    return {
        "image_width": dimensions["width"],
        "image_height": dimensions["height"],
        "image_mask": mask_id,
        "image_metric": metric,
        "image_tolerance_class": tolerance_class,
        "image_matched": matched,
    }


def normalize_observation(
    scenario: ScenarioDefinition, observation: Mapping[str, object]
) -> NormalizedValues:
    """Normalize exactly one declared observation without retaining raw desktop data."""

    allowed, unordered, tolerance = _normalization_parts(scenario)
    if set(observation) != set(allowed):
        raise ValueError("normalization_observation_keys")
    _terminal_pair(scenario, observation)
    normalized: NormalizedValues = {}
    for field, transform in allowed.items():
        value = observation[field]
        if transform == "class":
            if field == "terminal_status":
                normalized[field] = TerminalStatusV1(value).value
            elif field == "terminal_reason":
                normalized[field] = TerminalReasonV1(value).value
            else:
                normalized[field] = _class_value(value)
        elif transform == "timestamp_bucket":
            if not isinstance(value, str) or _TIMESTAMP_RE.fullmatch(value) is None:
                raise ValueError("normalization_timestamp")
            normalized[field] = "time_bucket"
        elif transform == "opaque_identity":
            try:
                token = _IDENTITY_TOKENS[field]
            except KeyError as exc:
                raise ValueError("normalization_identity_field") from exc
            normalized[field] = _opaque_value(value, token)
        elif transform == "unordered_array":
            if field not in unordered or not isinstance(value, list) or not value:
                raise ValueError("normalization_unordered_array")
            normalized[field] = tuple(sorted(_class_value(item) for item in value))
        elif transform == "image_metadata":
            if tolerance is None:
                raise ValueError("normalization_image_tolerance_required")
            normalized.update(_image_values(value, tolerance))
        elif transform == "remove_local_path":
            if not isinstance(value, str) or not value:
                raise ValueError("normalization_local_path")
        else:
            raise ValueError("normalization_transform")
    return dict(sorted(normalized.items()))


def _category(field: str) -> str:
    if field in {"terminal_status", "terminal_reason"}:
        return "contract"
    if field.startswith("image_") or field == "capabilities":
        return "capability"
    if field.startswith("cleanup"):
        return "cleanup"
    return "behavior"


def diff_normalized_observations(
    scenario: ScenarioDefinition,
    public: Mapping[str, SafeNormalizedValue],
    legacy: Mapping[str, SafeNormalizedValue],
) -> tuple[DiffEntry, ...]:
    """Create sorted differences only after both already-safe observations agree on shape."""

    if set(public) != set(legacy):
        raise ValueError("normalization_difference_fields")
    entries = [
        DiffEntry(
            scenario_id=scenario.scenario_id,
            category=_category(field),
            field=field,
            public=public[field],
            legacy=legacy[field],
        )
        for field in sorted(public)
        if public[field] != legacy[field]
    ]
    for entry in entries:
        entry.to_dict()
    return tuple(sorted(entries, key=lambda item: (item.scenario_id, item.category, item.field)))


def _validate_outcome(
    scenario: ScenarioDefinition, outcome: TerminalOutcome
) -> TerminalOutcome:
    if not isinstance(outcome, tuple) or len(outcome) != 2:
        raise ValueError("comparison_terminal_outcome")
    status, reason = outcome
    if not isinstance(status, TerminalStatusV1) or not isinstance(reason, TerminalReasonV1):
        raise ValueError("comparison_terminal_outcome")
    if outcome not in {(rule.status, rule.reason) for rule in TERMINAL_OUTCOME_TAXONOMY_V1}:
        raise ValueError("comparison_terminal_outcome")
    if outcome not in scenario.terminal_outcomes:
        raise ValueError("comparison_terminal_undeclared")
    return outcome


def compare_scenario_observations(
    scenario: ScenarioDefinition,
    *,
    public: Mapping[str, object] | None,
    legacy: Mapping[str, object] | None,
    public_outcome: TerminalOutcome | None,
    legacy_outcome: TerminalOutcome | None,
) -> DifferentialComparison:
    """Compare paired safe observations; missing evidence is never a match."""

    if (
        public is None
        or legacy is None
        or public_outcome is None
        or legacy_outcome is None
    ):
        return DifferentialComparison("not_compared", ())
    public_pair = _validate_outcome(scenario, public_outcome)
    legacy_pair = _validate_outcome(scenario, legacy_outcome)
    normalized_public = normalize_observation(scenario, public)
    normalized_legacy = normalize_observation(scenario, legacy)
    if (
        (normalized_public["terminal_status"], normalized_public["terminal_reason"])
        != (public_pair[0].value, public_pair[1].value)
        or (normalized_legacy["terminal_status"], normalized_legacy["terminal_reason"])
        != (legacy_pair[0].value, legacy_pair[1].value)
    ):
        raise ValueError("comparison_terminal_facts")
    differences = diff_normalized_observations(
        scenario, normalized_public, normalized_legacy
    )
    return DifferentialComparison(
        "matched" if public_pair == legacy_pair and not differences else "mismatched",
        differences,
    )
