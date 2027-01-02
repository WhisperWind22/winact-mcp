from __future__ import annotations

import asyncio

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.extensions import BUILTIN_EXTENSIONS
from winact_mcp.registry import exposed_specs
from winact_mcp.server import AppConfig, create_app


async def _tools(profile: str, *extensions: str):
    app = create_app(AppConfig(tool_profile=profile, enabled_extensions=frozenset(extensions)))
    async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
        await session.initialize()
        return (await session.list_tools()).tools


def test_default_full_profile_preserves_existing_tool_surface() -> None:
    assert exposed_specs() == exposed_specs(tool_profile="full")
    assert {t.name for t in asyncio.run(_tools("full"))} == {s.name for s in exposed_specs()}


def test_desktop_profile_contains_control_and_cleanup_without_extensions_or_files() -> None:
    full = {tool.name: tool for tool in asyncio.run(_tools("full"))}
    desktop = {tool.name: tool for tool in asyncio.run(_tools("desktop"))}
    assert desktop.keys() == {spec.name for spec in exposed_specs(tool_profile="desktop")} | {"tool_help"}
    assert {"click", "type_text", "screenshot", "uia_snapshot", "batch",
            "control_lease_acquire", "control_lease_release", "control_lease_status",
            "stop_all_input"} <= desktop.keys()
    assert {"get_file", "list_dir", "uac_respond", "ufo_run", "play_script"}.isdisjoint(desktop)
    assert "tool_help" not in full
    assert desktop["tool_help"].inputSchema["required"] == ["name"]
    click = desktop["click"]
    assert {"x", "y", "options"} <= click.inputSchema["properties"].keys()
    assert click.inputSchema.get("required", []) == full["click"].inputSchema.get("required", [])
    assert len(click.inputSchema["properties"]) < len(full["click"].inputSchema["properties"])
    assert click.outputSchema != full["click"].outputSchema


@pytest.mark.parametrize(("profile", "gates"), [
    ("poe2", {"poe2", "inventory", "checked"}), ("wow", {"wow"}),
    ("gw2", {"gw2", "checked"}),
])
def test_game_profile_opts_into_only_its_own_tools_and_dependencies(profile, gates):
    names = {tool.name for tool in asyncio.run(_tools(profile))}
    mixed = asyncio.run(_tools(profile, "game", "poe2", "ufo", "native"))
    assert {tool.name for tool in mixed} == names
    assert {"server_info", "control_lease_acquire", "control_lease_release", "control_lease_status",
            "stop_all_input", "input_status", "active_window", "window_list", "window_activate",
            "tap", "tool_help"} <= names
    assert {"get_file", "set_clipboard", "uac_respond", "launch_app", "batch"}.isdisjoint(names)
    for gate, extension in BUILTIN_EXTENSIONS.items():
        for tool in extension.tools:
            assert (tool.name in names) == (gate in gates)
    if profile in {"poe2", "gw2"}:
        assert {"click", "drag", "hotkey", "type_text"}.isdisjoint(names)
    else:
        assert {"screenshot", "click", "hotkey", "mouse_move_relative"} <= names


def test_diagnostics_exposes_only_read_only_probes_and_no_exports():
    names = {tool.name for tool in asyncio.run(_tools("diagnostics", "wow", "poe2", "ufo"))}
    assert names == {
        "server_info", "screen_info", "capture_diagnostics", "input_status",
        "control_lease_status", "diagnostics_log_status", "diagnostics_log_tail",
        "diagnostics_metrics", "tool_help", "session_metrics",
    }


def test_observe_profile_has_only_explicit_non_mutating_tools() -> None:
    names = {tool.name for tool in asyncio.run(_tools("observe"))}
    assert names == {
        "server_info", "screen_info", "screenshot", "uia_snapshot", "window_list",
        "active_window", "hit_test", "input_status", "control_lease_status", "session_metrics",
    }
    assert {"click", "batch", "control_lease_acquire", "window_activate"}.isdisjoint(names)


def test_profile_applies_to_registration_and_batch_dispatch() -> None:
    async def scenario():
        app = create_app(AppConfig(tool_profile="desktop"))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            direct = await session.call_tool("get_file", {"path": "example.txt"})
            assert direct.isError
            batched = await session.call_tool("batch", {"steps": [{"tool": "get_file", "args": {"path": "example.txt"}}]})
            assert not batched.isError
            assert batched.structuredContent["data"]["steps"][0]["error"] == "unknown_tool"
    asyncio.run(scenario())


def test_unknown_profile_fails_before_registering_tools() -> None:
    with pytest.raises(ValueError, match="unknown tool profile"):
        create_app(AppConfig(tool_profile="typo"))


def test_optional_extension_does_not_escape_selected_profile() -> None:
    specs = exposed_specs(tool_profile="observe", enabled_extensions=("wow", "ufo", "native"))
    assert {spec.name for spec in specs} == {spec.name for spec in exposed_specs(tool_profile="observe")}


def test_semantic_mutations_require_explicit_desktop_stdio_and_do_not_expand_observe():
    extension = frozenset({"semantic_actions"})
    for transport, profile in (("stdio", "observe"), ("stdio", "full"), ("stdio", "gw2"),
                               ("sse", "desktop"), ("streamable-http", "desktop")):
        with pytest.raises(ValueError, match="semantic_actions_requires_stdio_desktop"):
            create_app(AppConfig(transport=transport, tool_profile=profile, enabled_extensions=extension))
    with pytest.raises(ValueError, match="semantic_requires_stdio_observe"):
        create_app(AppConfig(transport="stdio", tool_profile="desktop", enabled_extensions=frozenset({"semantic"})))
    app = create_app(AppConfig(transport="stdio", tool_profile="desktop", enabled_extensions=extension))
    names = {tool.name: tool.annotations.readOnlyHint for tool in asyncio.run(app.list_tools())
             if tool.name.startswith("ui_")}
    assert names == {"ui_snapshot": True, "ui_find": True, "ui_read": True, "ui_wait": True,
                     "ui_invoke": False, "ui_select": False, "ui_toggle": False, "ui_fill": False}
    for serve in (app.sse_app, app.streamable_http_app):
        with pytest.raises(ValueError, match="semantic_actions_requires_stdio_desktop"):
            serve()


def test_semantic_opt_in_cannot_be_served_over_http_or_sse() -> None:
    extensions = frozenset({"semantic"})
    for transport, profile in (("streamable-http", "observe"), ("sse", "observe"), ("stdio", "full"),
                               ("stdio", "poe2"), ("stdio", "gw2"), ("stdio", "wow"), ("stdio", "diagnostics")):
        with pytest.raises(ValueError, match="semantic_requires_stdio_observe"):
            create_app(AppConfig(transport=transport, tool_profile=profile, enabled_extensions=extensions))
    app = create_app(AppConfig(transport="stdio", tool_profile="observe", enabled_extensions=extensions))
    with pytest.raises(ValueError, match="semantic_requires_stdio_observe"):
        app.streamable_http_app()
    with pytest.raises(ValueError, match="semantic_requires_stdio_observe"):
        app.sse_app()
