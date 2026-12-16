from __future__ import annotations

from winact_mcp.config.profiles import (
    PROFILES,
    get_profile,
    list_profiles,
    merge_settings,
    validate_profile,
)
from winact_mcp.config.settings import (
    default_allowed_roots,
    destructive_policy_decision,
    host_is_allowed,
    is_path_allowed,
    load_toml,
    merge_config,
    origin_is_allowed,
    redact_sensitive,
    validate_runtime_config,
)


def test_config_precedence_and_toml_loading(tmp_path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_text('mode = "file"\ncount = 2\n', encoding="utf-8")
    file_config = load_toml(config_path)
    merged = merge_config(
        {"mode": "default", "count": 1, "stable": True},
        file_config,
        {"mode": "environment", "count": ""},
    )
    assert merged == {"mode": "environment", "count": 2, "stable": True}
    assert load_toml(tmp_path / "missing.toml") == {}


def test_toml_loading_accepts_utf8_bom_from_windows_powershell(tmp_path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_bytes(
        b"\xef\xbb\xbf[runtime]\noutput_roots = [\"C:/Public/Output\"]\n"
    )

    assert load_toml(config_path) == {
        "runtime": {"output_roots": ["C:/Public/Output"]}
    }


def test_default_roots_are_minimal_and_generic(tmp_path) -> None:
    roots = default_allowed_roots(
        log_dir=tmp_path / "logs",
        repo_dir=tmp_path / "repo",
        home=tmp_path / "person",
        system_drive="Z:",
    )
    assert roots == [str(tmp_path / "logs"), str(tmp_path / "repo")]


def test_path_allowlist_is_component_aware_and_unc_fails_closed() -> None:
    roots = [r"C:\Public\Logs"]
    assert is_path_allowed(r"C:\Public\Logs\trace.jsonl", roots)
    assert not is_path_allowed(r"C:\Public\Logs-Evil\trace.jsonl", roots)
    assert not is_path_allowed(r"\\server\share\file.txt", [r"\\server\share"])
    assert is_path_allowed(
        r"\\server\share\file.txt", [r"\\server\share"], allow_unc=True
    )


def test_runtime_host_origin_and_bind_validation_fail_closed() -> None:
    assert host_is_allowed("localhost:8000", ["localhost", "127.0.0.1"])
    assert host_is_allowed("::1", ["::1"])
    assert not host_is_allowed("attacker.example", ["localhost"])
    assert origin_is_allowed(None, ["http://localhost:8000"])
    assert not origin_is_allowed(
        "http://localhost:8000/", ["http://localhost:8000"]
    )
    assert not origin_is_allowed("http://attacker.example", ["http://localhost:8000"])
    invalid = validate_runtime_config(
        bind_host="0.0.0.0",
        sse_port=8000,
        streamable_http_port=8001,
        allowed_file_roots=["/tmp/public"],
        destructive_policy="require_force",
    )
    assert invalid["status"] == "error"
    assert invalid["errors"] == ["bind_host_not_loopback_remote_unsupported"]
    protected = validate_runtime_config(
        bind_host="0.0.0.0",
        sse_port=8000,
        streamable_http_port=8001,
        allowed_file_roots=["/tmp/public"],
        destructive_policy="allow",
        auth_enabled=True,
        tls_enabled=True,
    )
    assert protected["status"] == "error"
    assert protected["errors"] == ["bind_host_not_loopback_remote_unsupported"]


def test_destructive_policy_and_recursive_redaction() -> None:
    risky = {"close_window"}
    assert destructive_policy_decision("close_window", risky_tools=risky)["status"] == (
        "REQUIRES_APPROVAL"
    )
    assert destructive_policy_decision(
        "close_window", mode="deny", force=True, risky_tools=risky
    )["status"] == "POLICY_DENIED"
    assert destructive_policy_decision(
        "close_window", force=True, risky_tools=risky
    )["allowed"] is True
    redacted = redact_sensitive(
        {"session_token": "placeholder-value", "nested": {"password": "placeholder"}}  # pragma: allowlist secret -- Placeholder redaction fixture.
    )
    assert redacted == {
        "session_token": "[REDACTED]",
        "nested": {"password": "[REDACTED]"},
    }


def test_scan_and_transfer_capabilities_are_private():
    values = dict(resume_id="scan", continuation_id="held", renew_token="lease")
    assert redact_sensitive(values) == dict.fromkeys(values, "[REDACTED]")


def test_generic_profiles_validate_and_merge_without_product_defaults() -> None:
    assert list_profiles() == ["balanced", "fast", "safe"]
    assert all("wow" not in name and "game" not in name for name in PROFILES)
    assert all(validate_profile(profile) == [] for profile in PROFILES.values())
    assert validate_profile({"verify": "yes", "unknown": True}) == [
        "unknown_key:unknown",
        "verify_must_be_bool",
    ]
    merged = merge_settings(
        {"verify": False, "retries": 9, "timeout": 1},
        "safe",
        {"retries": 1, "verify": None},
    )
    assert merged["verify"] is True
    assert merged["retries"] == 1
    assert merged["timeout"] == 1
    assert get_profile("missing") == {}
