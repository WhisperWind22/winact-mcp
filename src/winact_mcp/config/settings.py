"""Pure layered configuration, path policy, and redaction helpers."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

_toml: Any
try:
    import tomllib as _toml
except ModuleNotFoundError:  # pragma: no cover - Python requirement is 3.11+
    _toml = None

CONFIG_FILENAME = "config.local.toml"
POLICY_MODES = frozenset({"require_force", "allow", "deny"})
SENSITIVE_KEYWORDS = (
    "token",
    "resume_id",
    "continuation_id",
    "secret",
    "password",
    "passwd",
    "api_key",
    "apikey",
    "authorization",
    "credential",
    "cookie",
    "auth",
)


_BEARER_RE = re.compile(r"""(?i)\bbearer[ \t]+[^\s,;"'\]}]+""")
_SECRET_KEY = (
    r"(?:[a-z0-9_-]+[_-])?token|(?:mcp[_-])?session[_-]id|resume[_-]id|continuation[_-]id|"
    r"secret|password|passwd|api[_-]?key|authorization|credential|cookie|auth"
)
_KEY_VALUE_RE = re.compile(
    rf"""(?ix)(?P<prefix>
        (?<![\w-]) (?:
            --(?:{_SECRET_KEY})(?:=|[ \t]+)
          | (?:{_SECRET_KEY})["']?[ \t]*[:=][ \t]*
        )
    )
    (?P<value>
        "[^"\\\r\n]*(?:\\[^\r\n][^"\\\r\n]*)*(?:"|$)
      | '[^'\\\r\n]*(?:\\[^\r\n][^'\\\r\n]*)*(?:'|$)
      | \[REDACTED\]
      | [^\s,;\]}}&#]+
    )""",
    re.MULTILINE,
)
_PRIVATE_PATH_RES = (
    re.compile(r"/Users/[^/\s]+"),
    re.compile(r"/home/[^/\s]+"),
    re.compile(r"(?i)\b[A-Z]:\\Users\\[^\\/\s]+"),
)

_PROVIDER_IDENTIFIER_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_PROVIDER_MODULE_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*$")
_PROVIDER_FEATURE_RE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
# Public status exposes every configured provider.  Keep configuration at the
# same bound so normal status requests cannot hide entries or fan out without
# limit.
MAX_EXTERNAL_PROVIDER_COUNT = 16


@dataclass(frozen=True, slots=True)
class ExternalProviderSettings:
    """One explicit external module target, never an import-discovery rule."""

    module: str
    provider_id: str
    api_version: str
    features: tuple[str, ...] = ()
    enabled: bool = True

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> ExternalProviderSettings:
        allowed = {"module", "provider_id", "api_version", "features", "enabled"}
        if set(values) - allowed:
            raise ValueError("provider_record_invalid")
        module = values.get("module")
        provider_id = values.get("provider_id")
        api_version = values.get("api_version")
        raw_features = values.get("features", ())
        enabled = values.get("enabled", True)
        if (
            not isinstance(module, str)
            or not _PROVIDER_MODULE_RE.fullmatch(module)
            or not isinstance(provider_id, str)
            or not _PROVIDER_IDENTIFIER_RE.fullmatch(provider_id)
            or not isinstance(api_version, str)
            or not api_version
            or not isinstance(enabled, bool)
            or not isinstance(raw_features, Sequence)
            or isinstance(raw_features, (str, bytes))
        ):
            raise ValueError("provider_record_invalid")
        features = tuple(raw_features)
        if (
            len(features) > 16
            or len(set(features)) != len(features)
            or any(
                not isinstance(feature, str)
                or not _PROVIDER_FEATURE_RE.fullmatch(feature)
                for feature in features
            )
        ):
            raise ValueError("provider_record_invalid")
        return cls(
            module=module,
            provider_id=provider_id,
            api_version=api_version,
            features=features,
            enabled=enabled,
        )


def parse_external_provider_allowlist(value: Any) -> tuple[ExternalProviderSettings, ...]:
    """Parse explicit TOML records, bounded to public status capacity."""
    if value is None:
        return ()
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes)):
        raise ValueError("provider_allowlist_invalid")
    if len(value) > MAX_EXTERNAL_PROVIDER_COUNT:
        raise ValueError("provider_allowlist_too_large")
    try:
        records = tuple(
            ExternalProviderSettings.from_mapping(item)
            for item in value
            if isinstance(item, Mapping)
        )
    except ValueError:
        raise
    if len(records) != len(value):
        raise ValueError("provider_record_invalid")
    identities = [record.provider_id for record in records]
    modules = [record.module for record in records]
    if len(set(identities)) != len(identities) or len(set(modules)) != len(modules):
        raise ValueError("provider_duplicate_identity")
    return records


def _has_control_or_space(value: str) -> bool:
    return any(ord(ch) <= 32 or ord(ch) == 127 for ch in value)


def redact_text(value: str, replacement: str = "[REDACTED]") -> str:
    """Redact secret-like unstructured text and private user-home paths."""
    def replace_value(match: re.Match[str]) -> str:
        first = match["value"][0]
        quote = first if first in "\"'" else ""
        return f"{match['prefix']}{quote}{replacement}{quote}"

    redacted = _BEARER_RE.sub(lambda _: f"Bearer {replacement}", value)
    redacted = _KEY_VALUE_RE.sub(replace_value, redacted)
    for pattern in _PRIVATE_PATH_RES:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _is_set(value: Any) -> bool:
    return value is not None and not (isinstance(value, str) and not value.strip())


def layer(default: Any, file_value: Any = None, env_value: Any = None) -> Any:
    """Merge one setting with environment > file > default precedence."""
    for candidate in (env_value, file_value):
        if _is_set(candidate):
            return candidate.strip() if isinstance(candidate, str) else candidate
    return default


def merge_config(
    defaults: Mapping[str, Any],
    file_config: Mapping[str, Any] | None = None,
    env_config: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge flat settings without mutating any source mapping."""
    file_values = file_config or {}
    env_values = env_config or {}
    return {
        key: layer(defaults.get(key), file_values.get(key), env_values.get(key))
        for key in set(defaults) | set(file_values) | set(env_values)
    }


def default_config_path(base_dir: str | os.PathLike[str]) -> Path:
    """Return the ignored local config path beneath ``base_dir``."""
    return Path(base_dir) / CONFIG_FILENAME


def load_toml(path: str | os.PathLike[str] | None) -> dict[str, Any]:
    """Load TOML or return an empty mapping for absent/unreadable input."""
    if path is None or _toml is None:
        return {}
    candidate = Path(path)
    if not candidate.is_file():
        return {}
    try:
        loaded = _toml.loads(candidate.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


def _normalize_for_match(path: Any) -> str:
    return str(path).replace("\\", "/").rstrip("/").lower()


def _is_unc(path: str) -> bool:
    return path.startswith("//")


def is_path_allowed(
    resolved_path: Any,
    allowed_roots: Sequence[Any],
    *,
    allow_unc: bool = False,
) -> bool:
    """Return whether a path equals or descends from a component-aware root.

    UNC paths fail closed unless an operator explicitly enables ``allow_unc``.
    """
    target = _normalize_for_match(resolved_path)
    if not target or (_is_unc(target) and not allow_unc):
        return False
    for root in allowed_roots:
        normalized_root = _normalize_for_match(root)
        if not normalized_root or (_is_unc(normalized_root) and not allow_unc):
            continue
        if target == normalized_root or target.startswith(normalized_root + "/"):
            return True
    return False


def split_roots(value: str | None, sep: str = ";") -> list[str]:
    """Parse a separated list of explicit allow roots."""
    if not value:
        return []
    return [part.strip() for part in str(value).split(sep) if part.strip()]


def default_allowed_roots(
    *,
    log_dir: str | os.PathLike[str],
    repo_dir: str | os.PathLike[str],
    home: str | os.PathLike[str] | None = None,
    system_drive: str | None = None,
) -> list[str]:
    """Return minimal generic roots required by the local package.

    ``home`` and ``system_drive`` remain accepted for call compatibility but do
    not expand access. User directories and application installs require
    explicit configuration.
    """
    del home, system_drive
    return resolve_allowed_roots([log_dir, repo_dir])


def resolve_allowed_roots(
    defaults: Sequence[Any],
    config_roots: Sequence[Any] | None = None,
    env_roots: Sequence[Any] | None = None,
) -> list[str]:
    """Union explicit root layers, preserving order and removing duplicates."""
    result: list[str] = []
    seen: set[str] = set()
    for source in (defaults, config_roots or (), env_roots or ()):
        for root in source:
            text = str(root).strip() if root is not None else ""
            normalized = _normalize_for_match(text)
            if not text or normalized in seen:
                continue
            seen.add(normalized)
            result.append(text)
    return result


def get_file_roots_from_config(file_config: Mapping[str, Any]) -> list[str]:
    """Extract ``[get_file].allowed_roots`` from parsed configuration."""
    section = file_config.get("get_file")
    if not isinstance(section, Mapping):
        return []
    roots = section.get("allowed_roots")
    if isinstance(roots, str):
        return [roots.strip()] if roots.strip() else []
    if isinstance(roots, Sequence):
        return [str(root).strip() for root in roots if str(root).strip()]
    return []


def normalize_policy_mode(value: Any, default: str = "require_force") -> str:
    """Normalize a destructive policy mode to a known fail-closed value."""
    text = str(value if value is not None else default).strip().lower().replace("-", "_")
    return text if text in POLICY_MODES else default


def destructive_policy_from_config(file_config: Mapping[str, Any]) -> str | None:
    """Extract ``[security].destructive_policy`` when present."""
    section = file_config.get("security")
    if not isinstance(section, Mapping):
        return None
    value = section.get("destructive_policy")
    return value.strip() if isinstance(value, str) and value.strip() else None


def destructive_policy_decision(
    tool: str,
    *,
    force: bool = False,
    mode: str = "require_force",
    risky_tools: set[str] | frozenset[str] | None = None,
) -> dict[str, Any]:
    """Return the pure allow/refuse decision for a potentially risky tool."""
    risky = bool(risky_tools and tool in risky_tools)
    normalized = normalize_policy_mode(mode)
    if not risky or normalized == "allow" or (normalized == "require_force" and force):
        return {"allowed": True, "status": "ok", "mode": normalized, "risky": risky}
    if normalized == "deny":
        reason = "destructive_tool_policy_denied"
        status = "POLICY_DENIED"
    else:
        reason = "destructive_tool_requires_force"
        status = "REQUIRES_APPROVAL"
    return {
        "allowed": False,
        "status": status,
        "mode": normalized,
        "risky": True,
        "reason": reason,
    }


def _host_name(value: Any) -> str:
    text = str(value or "").strip().lower()
    if not text:
        return ""
    if text == "::1":
        return text
    parsed = urlsplit(f"//{text}")
    return (parsed.hostname or "").lower()


def _serialized_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


def _parse_http_authority(value: Any, default_port: int | None = None, *, allow_bare_ipv6: bool = False) -> tuple[str, int | None] | None:
    text = str(value or "")
    if not text or text != text.strip() or _has_control_or_space(text):
        return None
    lowered = text.lower()
    if allow_bare_ipv6 and lowered == "::1" and default_port is not None:
        return "::1", default_port
    if "," in text or "://" in lowered or any(ch in text for ch in ("/", "?", "#")):
        return None
    parsed = urlsplit(f"//{lowered}")
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None
    if not parsed.hostname:
        return None
    try:
        port = parsed.port
    except ValueError:
        return None
    if port is None:
        port = default_port
    if port is not None and not (1 <= int(port) <= 65535):
        return None
    return parsed.hostname.lower(), port


def normalize_host_port(value: Any, default_port: int | None = None, *, allow_bare_ipv6: bool = False) -> str:
    """Normalize strict HTTP authority host[:port] for exact Host checks."""
    parsed = _parse_http_authority(value, default_port=default_port, allow_bare_ipv6=allow_bare_ipv6)
    if parsed is None:
        return ""
    host, port = parsed
    serialized = _serialized_host(host)
    return f"{serialized}:{port}" if port is not None else serialized


def normalize_origin(value: Any) -> str:
    """Normalize only exact serialized http(s) origins; reject non-origin URLs."""
    if value is None:
        return ""
    text = str(value)
    if not text or text != text.strip() or _has_control_or_space(text) or "," in text:
        return ""
    parsed = urlsplit(text.lower())
    if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return ""
    if parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment:
        return ""
    try:
        port = parsed.port
    except ValueError:
        return ""
    if port is None:
        port = 443 if parsed.scheme == "https" else 80
    if not (1 <= int(port) <= 65535):
        return ""
    return f"{parsed.scheme}://{_serialized_host(parsed.hostname.lower())}:{port}"


def is_loopback_host(host: Any) -> bool:
    """Return whether a bind/header host names a loopback interface."""
    return _host_name(host) in {"127.0.0.1", "localhost", "::1"}


def host_is_allowed(host: Any, allowed_hosts: Sequence[str], *, port: int | None = None) -> bool:
    """Validate a Host header against strict normalized HTTP authorities."""
    if port is None:
        candidate = _host_name(host)
        return bool(candidate) and candidate in {_host_name(item) for item in allowed_hosts}
    candidate = normalize_host_port(host, default_port=port)
    normalized = {normalize_host_port(item, default_port=port, allow_bare_ipv6=True) for item in allowed_hosts}
    return bool(candidate) and candidate in normalized


def origin_is_allowed(origin: Any, allowed_origins: Sequence[str]) -> bool:
    """Validate an Origin header against exact serialized scheme://host:port values.

    A missing Origin is accepted for native/non-browser MCP clients. A supplied
    blank or malformed Origin is rejected.
    """
    if origin is None:
        return True
    candidate = normalize_origin(origin)
    normalized = {normalize_origin(item) for item in allowed_origins}
    return bool(candidate) and candidate in normalized


def validate_runtime_config(
    *,
    bind_host: Any,
    sse_port: Any,
    streamable_http_port: Any,
    allowed_file_roots: Sequence[Any],
    destructive_policy: Any,
    auth_enabled: bool = False,
    tls_enabled: bool = False,
) -> dict[str, Any]:
    """Return a compact fail-closed validation report for runtime settings."""
    errors: list[str] = []
    warnings: list[str] = []
    del auth_enabled, tls_enabled
    localhost_only = is_loopback_host(bind_host)
    if not localhost_only:
        errors.append("bind_host_not_loopback_remote_unsupported")
    for label, value in (
        ("sse_port", sse_port),
        ("streamable_http_port", streamable_http_port),
    ):
        try:
            port = int(value)
        except (TypeError, ValueError):
            errors.append(f"{label}_invalid")
            continue
        if not 1 <= port <= 65535:
            errors.append(f"{label}_outside_tcp_range")
    if not allowed_file_roots:
        errors.append("allowed_file_roots_empty")
    normalized_policy = normalize_policy_mode(destructive_policy)
    provided = str(destructive_policy).strip().lower().replace("-", "_")
    if destructive_policy is not None and provided and normalized_policy != provided:
        warnings.append("destructive_policy_normalized_to_default")
    return {
        "status": "ok" if not errors else "error",
        "errors": errors,
        "warnings": warnings,
        "localhost_only": localhost_only,
        "auth_required": not localhost_only,
        "tls_required": not localhost_only,
        "destructive_policy": normalized_policy,
    }


def _is_sensitive_key(key: str, value: Any) -> bool:
    normalized = key.lower().replace("-", "_")
    # Windows logon session IDs are integers, not MCP session references.
    if normalized in ("auth", "mcp_session_id") or (
        normalized == "session_id" and isinstance(value, str)
    ):
        return True
    if any(marker in normalized for marker in SENSITIVE_KEYWORDS if marker != "auth"):
        return True
    return "auth" in {part for part in re.split(r"[^a-z0-9]+", normalized) if part}


def redact_sensitive(value: Any, replacement: str = "[REDACTED]") -> Any:
    """Recursively redact sensitive keyed values and nested unstructured strings."""
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            key_text = str(key)
            result[redact_text(key_text, replacement)] = (
                replacement
                if _is_sensitive_key(key_text, item)
                else redact_sensitive(item, replacement)
            )
        return result
    if isinstance(value, (list, tuple, set, frozenset)):
        return [redact_sensitive(item, replacement) for item in value]
    if isinstance(value, str):
        return redact_text(value, replacement)
    return value


def safe_error_code(exc: BaseException | str) -> str:
    """Return a stable, non-echoing error code for outward results."""
    if isinstance(exc, str):
        return exc.strip().lower().replace(" ", "_") or "error"
    return type(exc).__name__


__all__ = [
    "CONFIG_FILENAME",
    "POLICY_MODES",
    "SENSITIVE_KEYWORDS",
    "default_allowed_roots",
    "default_config_path",
    "destructive_policy_decision",
    "destructive_policy_from_config",
    "get_file_roots_from_config",
    "host_is_allowed",
    "is_loopback_host",
    "normalize_host_port",
    "normalize_origin",
    "is_path_allowed",
    "layer",
    "load_toml",
    "merge_config",
    "normalize_policy_mode",
    "origin_is_allowed",
    "redact_sensitive",
    "redact_text",
    "safe_error_code",
    "resolve_allowed_roots",
    "split_roots",
    "validate_runtime_config",
]
