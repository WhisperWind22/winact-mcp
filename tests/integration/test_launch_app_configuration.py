from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from winact_mcp.runtime import RuntimeConfig, RuntimePolicy
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.windows import launch_app


class LaunchBackend:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def launch_app(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        return {"process_id": 42}


def _config(path: Path, targets: str) -> RuntimeConfig:
    path.write_text(f"[launch_app]\nallowed_targets = {targets}\n", encoding="utf-8")
    return RuntimeConfig.from_sources(config_path=path, environ={})


def test_exact_launch_target_survives_toml_runtime_and_policy(tmp_path: Path) -> None:
    chrome = tmp_path / "chrome.exe"
    other = tmp_path / "other.exe"
    shell = tmp_path / "cmd.exe"
    for path in (chrome, other, shell):
        path.write_text("fixture", encoding="utf-8")
    targets = json.dumps([str(chrome), str(shell)])
    cfg = _config(tmp_path / "config.toml", targets)
    backend = LaunchBackend()
    ctx = ToolContext(backends={"windows": backend}, policy=RuntimePolicy(), config=cfg.as_context_config())

    assert launch_app(ctx, str(chrome)).data["reason"] == "destructive_tool_policy_denied"
    assert launch_app(ctx, str(other), force=True).data["reason"] == "launch_allowlist_required"
    assert launch_app(ctx, str(shell), force=True).data["reason"] == "shell_targets_denied"
    assert backend.calls == []
    result = launch_app(ctx, str(chrome), args=["--profile-directory=LocalCart"], force=True)
    assert result.status == "ok"
    assert backend.calls == [{"target": str(chrome.resolve()), "args": ["--profile-directory=LocalCart"], "cwd": None, "force": True}]


@pytest.mark.parametrize("targets", ['"chrome.exe"', '42', 'true', '["ok", 42]', '[""]'])
def test_malformed_launch_allowlist_fails_closed(tmp_path: Path, targets: str) -> None:
    with pytest.raises(ValueError, match="launch_allowed_targets_invalid"):
        _config(tmp_path / "config.toml", targets)


def test_relative_launch_allowlist_never_grants_executable(tmp_path: Path) -> None:
    chrome = tmp_path / "chrome.exe"
    chrome.write_text("fixture", encoding="utf-8")
    cfg = _config(tmp_path / "config.toml", '["chrome.exe"]')
    backend = LaunchBackend()
    ctx = ToolContext(backends={"windows": backend}, policy=RuntimePolicy(), config=cfg.as_context_config())
    assert launch_app(ctx, str(chrome), force=True).data["reason"] == "launch_allowlist_required"
    assert backend.calls == []
