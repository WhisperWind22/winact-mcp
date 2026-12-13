"""Core-owned, privacy-safe optional capability status records.

Availability describes whether a compatibility backend may be attached.  A
``CapabilityReport`` is deliberately separate: it records the independent
evidence needed to describe an optional feature without claiming that startup
has executed it.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Final, Literal

CapabilityValue = Literal["yes", "no", "not_checked"]

_DIMENSIONS: Final = (
    "registered",
    "enabled",
    "installed",
    "compatible",
    "executable",
)
_VALID_VALUES: Final = frozenset({"yes", "no", "not_checked"})
_EXECUTION_VALUES: Final = frozenset({"yes", "no"})

# Capability identity and public feature labels are defined by core, never by
# a backend diagnostic or an external adapter.
CAPABILITY_FEATURE_ALLOWLIST: Final[dict[str, frozenset[str]]] = {
    "capture": frozenset({"desktop", "monitor", "region"}),
    "windows": frozenset(
        {"active_window", "hit_test", "launch_app", "list_windows", "uia_snapshot", "window_op"}
    ),
    "display_topology": frozenset({"monitors", "physical_coordinates"}),
    "clipboard": frozenset({"unicode_read", "unicode_write"}),
    "input": frozenset(
        {"keyboard", "mouse", "release_all", "unicode_input"}
    ),
    # External providers do not control public feature labels. Their bounded
    # internal attachments use this shared identity with an intentionally empty
    # public feature set.
    "external_provider": frozenset(),
}


@dataclass(frozen=True, slots=True)
class CapabilityReport:
    """Five independent capability dimensions and their stable public code.

    A failed prerequisite makes every later field ``not_checked``.  This keeps
    missing metadata, platform incompatibility, and an actual execution result
    distinguishable without carrying raw probe diagnostics into public output.
    """

    feature: str
    registered: CapabilityValue
    enabled: CapabilityValue = "not_checked"
    installed: CapabilityValue = "not_checked"
    compatible: CapabilityValue = "not_checked"
    executable: CapabilityValue = "not_checked"
    features: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.feature not in CAPABILITY_FEATURE_ALLOWLIST:
            raise ValueError("capability_feature_not_allowlisted")

        values = tuple(getattr(self, dimension) for dimension in _DIMENSIONS)
        if any(value not in _VALID_VALUES for value in values):
            raise ValueError("invalid_capability_value")
        if self.registered == "not_checked":
            raise ValueError("registration_must_be_checked")

        first_unverified = next(
            (index for index, value in enumerate(values) if value != "yes"), None
        )
        if first_unverified is not None and any(
            value != "not_checked" for value in values[first_unverified + 1 :]
        ):
            raise ValueError("unchecked_capability_prerequisite")

        allowed_features = CAPABILITY_FEATURE_ALLOWLIST[self.feature]
        if any(not isinstance(value, str) or value not in allowed_features for value in self.features):
            raise ValueError("capability_detail_not_allowlisted")

    @property
    def code(self) -> str:
        """Return the stable code for the first unmet capability stage."""
        if self.registered == "no":
            return "CAPABILITY_UNREGISTERED"
        if self.enabled == "no":
            return "CAPABILITY_DISABLED"
        if self.installed == "no":
            return "CAPABILITY_NOT_INSTALLED"
        if self.compatible == "no":
            return "CAPABILITY_INCOMPATIBLE"
        if self.executable == "yes":
            return "CAPABILITY_READY"
        if self.executable == "no":
            return "CAPABILITY_EXECUTION_FAILED"
        return "CAPABILITY_NOT_EXECUTED"

    def with_execution(self, result: Literal["yes", "no"]) -> CapabilityReport:
        """Record a result from a bounded explicit execution operation only."""
        if result not in _EXECUTION_VALUES:
            raise ValueError("invalid_execution_result")
        if any(
            value != "yes"
            for value in (self.registered, self.enabled, self.installed, self.compatible)
        ):
            raise ValueError("execution_prerequisites_not_ready")
        return replace(self, executable=result)

    def public_projection(self) -> dict[str, str | list[str]]:
        """Return the one bounded public representation of this identity."""
        return {
            "registered": self.registered,
            "enabled": self.enabled,
            "installed": self.installed,
            "compatible": self.compatible,
            "executable": self.executable,
            "code": self.code,
            "features": list(self.features),
        }


def public_capability_projection(
    feature: object, value: object
) -> dict[str, str | list[str]] | None:
    """Return an exact safe projection only for a core-owned report.

    The helper is intentionally strict for status serializer boundaries: a raw
    mapping, unknown feature, or adapter-provided diagnostics is never coerced
    into a public capability identity.
    """
    if not isinstance(feature, str) or feature not in CAPABILITY_FEATURE_ALLOWLIST:
        return None
    if isinstance(value, CapabilityReport):
        return value.public_projection() if value.feature == feature else None
    if not isinstance(value, Mapping):
        return None

    required = (*_DIMENSIONS, "code", "features")
    if any(key not in value for key in required):
        return None
    raw_features = value.get("features")
    if not isinstance(raw_features, list) or any(
        not isinstance(item, str) for item in raw_features
    ):
        return None
    try:
        report = CapabilityReport(
            feature=feature,
            registered=value["registered"],
            enabled=value["enabled"],
            installed=value["installed"],
            compatible=value["compatible"],
            executable=value["executable"],
            features=tuple(raw_features),
        )
    except (KeyError, TypeError, ValueError):
        return None
    projection = report.public_projection()
    return projection if value.get("code") == projection["code"] else None


__all__ = [
    "CAPABILITY_FEATURE_ALLOWLIST",
    "CapabilityReport",
    "CapabilityValue",
    "public_capability_projection",
]
