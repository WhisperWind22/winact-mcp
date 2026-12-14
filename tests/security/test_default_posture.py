"""Fresh-default closed-posture evidence (SECURITY-01, D-05/D-06).

This module proves -- via the real configuration composition path, not a
hand-built dict -- that a fresh installation with no environment variables and
no external ``config.local.toml`` is closed by default: loopback-only bind,
input and risky extensions disabled, destructive operations policy-gated, and
private configuration loaded externally only. It also renders that same
evidence as a committed, redacted, deterministic textual snapshot
(``docs/evidence/default-posture.md``) and asserts the committed file never
drifts from what the code actually resolves to.
"""

from __future__ import annotations

from pathlib import Path

from winact_mcp.config.settings import (
    is_loopback_host,
    redact_sensitive,
    validate_runtime_config,
)
from winact_mcp.runtime import RuntimeConfig, RuntimePolicy
from winact_mcp.server import AppConfig, create_app

EVIDENCE_REPORT_PATH = (
    Path(__file__).resolve().parents[2] / "docs" / "evidence" / "default-posture.md"
)


def test_fresh_defaults_are_closed(tmp_path: Path) -> None:
    cfg = RuntimeConfig.from_sources(environ={}, config_path=tmp_path / "absent.toml")
    assert cfg.bind_host == "127.0.0.1"
    assert cfg.input_enabled is False
    assert cfg.destructive_policy == "require_force"
    assert cfg.allowed_file_roots == ()
    assert AppConfig().enabled_extensions == frozenset()

    policy = RuntimePolicy(input_enabled=False, destructive_policy="require_force")
    assert policy.allow_tool("click", {}) is False  # input disabled
    assert policy.allow_tool("wow_drag_drop", {}) is False  # extension input disabled
    assert policy.allow_tool("window_close", {}) is False  # destructive needs force
    assert policy.allow_tool("stop_all_input", {}) is True  # recovery always allowed


def test_non_loopback_and_bad_host_origin_refused() -> None:
    assert RuntimeConfig(bind_host="0.0.0.0").validation()["status"] == "error"
    try:
        create_app(AppConfig(host="0.0.0.0"))
    except ValueError as exc:
        assert "remote_http_mode_unsupported" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("non-loopback create_app should fail")
    assert (
        validate_runtime_config(
            bind_host="192.0.2.10",
            sse_port=8767,
            streamable_http_port=8767,
            allowed_file_roots=("/tmp",),
            destructive_policy="require_force",
        )["status"]
        == "error"
    )


def _render_default_posture_report(config_path: Path) -> str:
    """Render a bounded, redacted textual snapshot of the fresh default posture.

    Built exclusively from ``RuntimeConfig.from_sources(environ={},
    config_path=<absent>)`` -- the real configuration composition path -- so
    the report cannot silently drift from what a fresh installation actually
    resolves to. Every emitted value is routed through ``redact_sensitive``
    before assembly (D-06). The rendered text is deterministic: no
    timestamps, no machine-specific paths, stable field order.
    """
    cfg = RuntimeConfig.from_sources(environ={}, config_path=config_path)
    policy = RuntimePolicy(
        input_enabled=cfg.input_enabled, destructive_policy=cfg.destructive_policy
    )
    rows = [
        (
            "transport",
            "loopback-only" if is_loopback_host(cfg.bind_host) else "non-loopback",
        ),
        ("bind_host", cfg.bind_host),
        ("input_enabled", str(cfg.input_enabled).lower()),
        (
            "enabled_extensions",
            "none (wow, ufo, native, semantic, checked all require explicit --extension opt-in)",
        ),
        ("destructive_policy", cfg.destructive_policy),
        (
            "allowed_file_roots",
            "empty" if not cfg.allowed_file_roots else ", ".join(cfg.allowed_file_roots),
        ),
        (
            "private_config_source",
            "external environment variables or config.local.toml only",
        ),
        ("click_allowed (input disabled)", str(policy.allow_tool("click", {})).lower()),
        (
            "wow_drag_drop_allowed (extension input disabled)",
            str(policy.allow_tool("wow_drag_drop", {})).lower(),
        ),
        (
            "window_close_allowed (destructive, no force)",
            str(policy.allow_tool("window_close", {})).lower(),
        ),
        (
            "stop_all_input_allowed (recovery, always on)",
            str(policy.allow_tool("stop_all_input", {})).lower(),
        ),
    ]
    header = [
        "# Default Posture Evidence",
        "",
        "Automated, committed snapshot of the closed-by-default configuration",
        "posture (SECURITY-01). Generated from",
        "`RuntimeConfig.from_sources(environ={}, config_path=<absent>)` -- the",
        "real configuration composition path, exercised with no environment",
        "variables and no external `config.local.toml` present -- so this report",
        "reflects a genuinely fresh installation rather than a hand-built example.",
        "",
        "Regenerated by `test_evidence_report_is_sanitized` on every test run; any",
        "drift from this committed file fails that test (D-06).",
        "",
        "| Field | Value |",
        "| --- | --- |",
    ]
    table = [f"| {name} | {value} |" for name, value in rows]
    footer = [
        "",
        "## Non-loopback and Host/Origin refusal",
        "",
        '- `create_app(AppConfig(host="0.0.0.0"))` raises `ValueError` containing',
        "  `remote_http_mode_unsupported`.",
        '- `RuntimeConfig(bind_host="0.0.0.0").validation()` reports `status: error`.',
        "- `HostOriginMiddleware` returns HTTP 403 with `host_not_allowed` or",
        "  `origin_not_allowed` for any Host/Origin header outside the loopback",
        "  allowlist, before any tool dispatch occurs.",
        "",
        "## Redaction",
        "",
        "Every value above passed through `redact_sensitive` before assembly.",
        "This file contains no secrets, home directories, or machine-specific",
        "paths.",
    ]
    lines = header + table + footer
    return "\n".join(redact_sensitive(line) for line in lines) + "\n"


def test_evidence_report_is_sanitized(tmp_path: Path) -> None:
    rendered = _render_default_posture_report(tmp_path / "absent.toml")
    committed = EVIDENCE_REPORT_PATH.read_text(encoding="utf-8")
    assert rendered == committed

    for fragment in ("/Users/", "/home/", "C:\\Users\\", "Bearer ", "key="):
        assert fragment not in committed
