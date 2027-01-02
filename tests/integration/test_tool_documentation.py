"""Verify discovery help over MCP without requiring a Windows desktop."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Tool

from winact_mcp.contract import EXPOSURE_MODE_CONFIGS, load_committed_manifest
from winact_mcp.registry import ALL_TOOL_SPECS
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools.context import ToolContext


async def _list(mode: str) -> list[Tool]:
    app = create_app(EXPOSURE_MODE_CONFIGS[mode])
    async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
        await session.initialize()
        return (await session.list_tools()).tools


@pytest.fixture(scope="module")
def advertised() -> dict[str, list[Tool]]:
    return {mode: asyncio.run(_list(mode)) for mode in ("all", "semantic_stdio")}


def _without_descriptions(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_descriptions(item) for key, item in value.items() if key != "description"}
    if isinstance(value, list):
        return [_without_descriptions(item) for item in value]
    return value


def test_every_advertised_tool_and_parameter_has_actionable_help(advertised) -> None:
    tools = {tool.name: tool for group in advertised.values() for tool in group}
    # Compact discovery carries only constraints; retrieve detailed schemas via tool_help.
    async def action_help():
        app = create_app(EXPOSURE_MODE_CONFIGS["semantic_actions_stdio"])
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            for tool in (await session.list_tools()).tools:
                if tool.name.startswith("ui_") and tool.name not in tools:
                    result = await session.call_tool("tool_help", {"name": tool.name})
                    details = result.structuredContent["data"]
                    tool.inputSchema = details["inputSchema"]
                    tools[tool.name] = tool

    asyncio.run(action_help())
    assert set(tools) == {spec.name for spec in ALL_TOOL_SPECS}
    for name, tool in tools.items():
        assert tool.description and len(tool.description.split()) >= 8, name
        for parameter, schema in tool.inputSchema.get("properties", {}).items():
            if parameter == "options":
                assert all(field.get("description") for field in schema["properties"].values())
            else:
                assert schema.get("description"), (name, parameter)
        assert "context" not in tool.inputSchema.get("properties", {})

    assert "Accessibility name/type selectors are unsupported" in tools["click"].description
    assert "unsupported_selector" in tools["click"].inputSchema["properties"]["element_name"]["description"]
    assert "ignored" in tools["click"].inputSchema["properties"]["activate"]["description"]
    assert "case-sensitive" in tools["ui_find"].description
    assert "complete" in tools["ui_find"].description
    assert "stale_uia_ref" in tools["ui_read"].description
    assert "password" in tools["ui_read"].description
    assert "control_lease_token" in tools["control_lease_acquire"].description
    assert "always stop" in tools["batch"].description
    assert "data.lease.token" in tools["click"].inputSchema["properties"]["control_lease_token"]["description"]


def test_additive_schema_changes_preserve_committed_validation_and_outputs(advertised) -> None:
    """Legacy arguments are unchanged; new coordination arguments are optional."""
    added = {
        "control_lease_acquire": {"enqueue", "target_hwnd", "target_pid", "queue_ttl_ms",
                                  "claim_token", "cancel_token", "recovery_token"},
        "window_activate": {"control_lease_token"},
        "control_lease_release": {"acknowledge_manual_recovery"},
    }
    manifest = load_committed_manifest()
    for mode, tools in advertised.items():
        committed = manifest["exposure_modes"][mode]
        assert [tool.name for tool in tools] == [entry["name"] for entry in committed]
        for tool, previous in zip(tools, committed, strict=True):
            current = _without_descriptions(tool.inputSchema)
            prior = _without_descriptions(previous["inputSchema"])
            extra = added.get(tool.name, set()) - prior["properties"].keys()
            assert current["properties"].keys() - prior["properties"].keys() == extra, tool.name
            for name in extra:
                del current["properties"][name]
            assert current == prior, tool.name
            assert tool.outputSchema == previous["outputSchema"], tool.name


def test_described_tools_keep_sdk_validation_and_runtime_policy() -> None:
    async def scenario() -> None:
        policy_calls = []

        class DenyPolicy:
            def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
                policy_calls.append(name)
                return False

        app = create_app(AppConfig(tool_profile="desktop"), context=ToolContext(policy=DenyPolicy()))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            invalid = await session.call_tool("click", {"x": "invalid-coordinate", "y": 20})
            assert invalid.isError
            assert policy_calls == []
            denied = await session.call_tool("click", {"x": 10, "y": 20, "force": True})
            assert denied.structuredContent["status"] == "policy_denied"
            assert policy_calls == ["click"]
            hidden = await session.call_tool("get_file", {"path": "example.txt"})
            assert hidden.isError
            assert policy_calls == ["click"]

    asyncio.run(scenario())


@pytest.mark.parametrize("asynchronous", [False, True])
def test_help_wrapper_preserves_custom_sync_and_async_calls(asynchronous) -> None:
    calls = []

    def sync_handler(text: str, clear_first: bool = False) -> ToolResultEnvelope:
        calls.append((text, clear_first))
        return ToolResultEnvelope(status="ok", tool="type_text", text="received")

    async def async_handler(text: str, clear_first: bool = False) -> ToolResultEnvelope:
        return sync_handler(text, clear_first)

    original = async_handler if asynchronous else sync_handler

    async def scenario() -> None:
        app = create_app(handlers={"type_text": original})
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            tool = (await session.list_tools()).tools[0]
            assert tool.inputSchema["required"] == ["text"]
            assert tool.inputSchema["properties"]["clear_first"]["default"] is False
            result = await session.call_tool("type_text", {"text": "test text"})
            assert not result.isError
            assert result.structuredContent["status"] == "ok"

    asyncio.run(scenario())
    assert calls == [("test text", False)]
