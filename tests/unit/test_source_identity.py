from pathlib import Path

from winact_mcp import __repository__
from winact_mcp.provenance import source_identity
from winact_mcp.runtime import RuntimeConfig
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.observe import server_info


def test_source_identity_tracks_actual_code_without_private_paths(tmp_path: Path) -> None:
    file = tmp_path / "module.py"
    file.write_text("VALUE = 1\n")
    first = source_identity(tmp_path)
    assert first["repository"] == __repository__
    assert len(first["source_sha256"]) == 64
    assert str(tmp_path) not in str(first)
    assert source_identity(tmp_path) == first
    file.write_text("VALUE = 2\n")
    assert source_identity(tmp_path) != first


def test_broker_is_explicitly_disabled_by_default() -> None:
    assert RuntimeConfig.from_sources(environ={}).uac_broker_enabled is False
    config = RuntimeConfig.from_sources(environ={"WINACT_MCP_ENABLE_UAC_BROKER": "1"})
    assert config.as_context_config()["enable_uac_broker"] is True


def test_server_identity_and_desktop_diagnostics_are_repository_owned() -> None:
    context = ToolContext(backends={"desktop_security": lambda: {"supported": True}})
    info = server_info(context).data
    assert info["repository"] == __repository__
    assert info["implementation"] == "winact_mcp.package"
    assert info["desktop_security"] == {"supported": True}
    assert info["uac_broker"]["enabled"] is False
