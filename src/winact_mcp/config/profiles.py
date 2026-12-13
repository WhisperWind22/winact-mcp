"""Generic execution profile primitives.

Bundled profiles are application-neutral. Product-specific target names and
profiles belong to optional extensions and are intentionally absent here.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

PROFILE_KEYS = (
    "verify",
    "retries",
    "settle_mode",
    "max_settle_ms",
    "diagnostic_level",
    "input_backend",
    "capture_backend",
    "expected_app",
    "expected_window",
    "control_lease_required",
)

PROFILES: dict[str, dict[str, Any]] = {
    "safe": {
        "verify": True,
        "retries": 3,
        "settle_mode": "fixed",
        "diagnostic_level": "normal",
        "input_backend": "auto",
        "capture_backend": "auto",
    },
    "balanced": {
        "verify": True,
        "retries": 1,
        "settle_mode": "adaptive",
        "max_settle_ms": 500,
        "diagnostic_level": "normal",
        "input_backend": "auto",
        "capture_backend": "auto",
    },
    "fast": {
        "verify": False,
        "retries": 0,
        "settle_mode": "adaptive",
        "max_settle_ms": 250,
        "diagnostic_level": "minimal",
        "input_backend": "auto",
        "capture_backend": "auto",
    },
}


def list_profiles() -> list[str]:
    """Return stable, sorted built-in profile names."""
    return sorted(PROFILES)


def get_profile(name: str | None) -> dict[str, Any]:
    """Return a copy of a built-in profile, or an empty mapping if unknown."""
    if not name:
        return {}
    return dict(PROFILES.get(str(name).strip().lower(), {}))


def is_known(name: str | None) -> bool:
    """Return whether ``name`` identifies a bundled generic profile."""
    return bool(name) and str(name).strip().lower() in PROFILES


def merge_value(default: Any, profile_value: Any, explicit: Any) -> Any:
    """Merge one setting with strict explicit > profile > default precedence."""
    if explicit is not None:
        return explicit
    if profile_value is not None:
        return profile_value
    return default


def merge_settings(
    defaults: Mapping[str, Any],
    profile_name: str | None,
    explicit: Mapping[str, Any],
) -> dict[str, Any]:
    """Resolve settings without mutating defaults, profile data, or arguments."""
    profile = get_profile(profile_name)
    return {
        key: merge_value(defaults.get(key), profile.get(key), explicit.get(key))
        for key in set(defaults) | set(profile) | set(explicit)
    }


def validate_profile(profile: Mapping[str, Any]) -> list[str]:
    """Return stable validation errors for an application-neutral profile."""
    errors: list[str] = []
    unknown = sorted(set(profile) - set(PROFILE_KEYS))
    errors.extend(f"unknown_key:{key}" for key in unknown)

    if "verify" in profile and not isinstance(profile["verify"], bool):
        errors.append("verify_must_be_bool")
    if "retries" in profile and (
        isinstance(profile["retries"], bool)
        or not isinstance(profile["retries"], int)
        or profile["retries"] < 0
    ):
        errors.append("retries_must_be_nonnegative_int")
    if "max_settle_ms" in profile and (
        isinstance(profile["max_settle_ms"], bool)
        or not isinstance(profile["max_settle_ms"], int)
        or profile["max_settle_ms"] < 0
    ):
        errors.append("max_settle_ms_must_be_nonnegative_int")
    if profile.get("settle_mode") not in {None, "fixed", "adaptive"}:
        errors.append("settle_mode_invalid")
    if profile.get("diagnostic_level") not in {
        None,
        "off",
        "minimal",
        "normal",
        "debug",
    }:
        errors.append("diagnostic_level_invalid")
    for key in ("input_backend", "capture_backend", "expected_app", "expected_window"):
        value = profile.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            errors.append(f"{key}_must_be_nonblank_string")
    lease_required = profile.get("control_lease_required")
    if lease_required is not None and not isinstance(lease_required, bool):
        errors.append("control_lease_required_must_be_bool")
    return errors


def validate_profiles(
    profiles: Mapping[str, Mapping[str, Any]],
) -> dict[str, list[str]]:
    """Validate a profile mapping and return only entries with errors."""
    result: dict[str, list[str]] = {}
    for name, profile in sorted(profiles.items()):
        errors = validate_profile(profile)
        if not str(name).strip():
            errors.insert(0, "profile_name_required")
        if errors:
            result[str(name)] = errors
    return result


__all__ = [
    "PROFILE_KEYS",
    "PROFILES",
    "get_profile",
    "is_known",
    "list_profiles",
    "merge_settings",
    "merge_value",
    "validate_profile",
    "validate_profiles",
]
