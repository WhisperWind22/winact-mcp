from __future__ import annotations

import asyncio

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.registry import exposed_specs
from winact_mcp.server import AppConfig, create_app


async def _tools(profile: str):
    app = create_app(AppConfig(tool_profile=profile))
    async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
        await session.initialize()
        return (await session.list_tools()).tools


def test_default_full_profile_preserves_existing_tool_surface() -> None:
    assert exposed_specs() == exposed_specs(tool_profile="full")
    assert len(asyncio.run(_tools("full"))) == 51


def test_desktop_profile_contains_control_and_cleanup_without_extensions_or_files() -> None:
    full = {tool.name: tool for tool in asyncio.run(_tools("full"))}
    desktop = {tool.name: tool for tool in asyncio.run(_tools("desktop"))}
    assert 20 <= len(desktop) <= 25
    assert {"click", "type_text", "screenshot", "uia_snapshot", "batch",
            "control_lease_acquire", "control_lease_release", "control_lease_status",
            "stop_all_input"} <= desktop.keys()
    assert {"get_file", "list_dir", "uac_respond", "ufo_run", "play_script"}.isdisjoint(desktop)
    for name, tool in desktop.items():
        assert tool.inputSchema == full[name].inputSchema
        assert tool.outputSchema == full[name].outputSchema


def test_observe_profile_has_only_explicit_non_mutating_tools() -> None:
    names = {tool.name for tool in asyncio.run(_tools("observe"))}
    assert names == {
        "server_info", "screen_info", "screenshot", "uia_snapshot", "window_list",
        "active_window", "hit_test", "input_status", "control_lease_status",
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


def test_semantic_opt_in_cannot_be_served_over_http_or_sse() -> None:
    extensions = frozenset({"semantic"})
    for transport, profile in (("streamable-http", "observe"), ("sse", "observe"), ("stdio", "full")):
        with pytest.raises(ValueError, match="semantic_requires_stdio_observe"):
            create_app(AppConfig(transport=transport, tool_profile=profile, enabled_extensions=extensions))
    app = create_app(AppConfig(transport="stdio", tool_profile="observe", enabled_extensions=extensions))
    with pytest.raises(ValueError, match="semantic_requires_stdio_observe"):
        app.streamable_http_app()
    with pytest.raises(ValueError, match="semantic_requires_stdio_observe"):
        app.sse_app()
