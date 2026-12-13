"""Cross-platform configuration and profile primitives."""

from .profiles import get_profile, list_profiles, merge_settings, validate_profile
from .settings import (
    CONFIG_FILENAME,
    load_toml,
    merge_config,
    validate_runtime_config,
)

__all__ = [
    "CONFIG_FILENAME",
    "get_profile",
    "list_profiles",
    "load_toml",
    "merge_config",
    "merge_settings",
    "validate_profile",
    "validate_runtime_config",
]
