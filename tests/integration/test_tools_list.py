from __future__ import annotations

import asyncio
import json

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import Tool

from winact_mcp.registry import ALL_TOOL_SPECS, TOOL_SPECS, exposed_specs
from winact_mcp.extensions.providers import (
    EXTERNAL_PROVIDER_API_VERSION,
    ExternalProviderConfig,
    ProviderLoader,
)
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools import validate_handler_collection


async def _list(config: AppConfig) -> list[Tool]:
    app = create_app(config)
    async with create_connected_server_and_client_session(
        app, raise_exceptions=True
    ) as session:
        await session.initialize()
        listed = await session.list_tools()
    return list(listed.tools)


def test_tools_list_uses_registry_metadata_and_advisory_annotations() -> None:
    tools = asyncio.run(_list(AppConfig()))
    by_name = {tool.name: tool for tool in tools}
    assert "session_metrics" in by_name
    get_file = by_name["get_file"]
    assert get_file.annotations is not None
    assert get_file.annotations.openWorldHint is True
    assert get_file.meta is not None
    policy = get_file.meta["winact_mcp"]["policy"]
    assert policy["annotations_are_advisory_only"] is True
    assert "allowed-root" in policy["security_gate"]
    launch = by_name["launch_app"]
    assert launch.annotations is not None
    assert launch.annotations.destructiveHint is True
    assert launch.meta is not None
    assert launch.meta["winact_mcp"]["policy"]["security_gate"]


def test_config_exposure_counts_and_extension_absence() -> None:
    default_tools = asyncio.run(_list(AppConfig()))
    default_names = {tool.name for tool in default_tools}
    assert default_names == {spec.name for spec in exposed_specs()}
    assert len(default_names) == len(default_tools)

    unguarded_tools = asyncio.run(_list(AppConfig(include_guarded=False)))
    unguarded_names = {tool.name for tool in unguarded_tools}
    assert unguarded_names == {
        spec.name for spec in exposed_specs(include_guarded=False)
    }
    assert "session_metrics" in unguarded_names
    assert {
        "get_file",
        "set_clipboard",
        "launch_app",
        "window_close",
        "list_dir",
        "get_files_zip",
    }.isdisjoint(unguarded_names)

    assert {"wow_drag_drop", "play_script", "ufo_run"}.isdisjoint(default_names)
    assert len({spec.name for spec in TOOL_SPECS}) == 52


def test_optional_behavior_gates_preserve_registry_order_and_schema_ownership() -> None:
    """Native/provider status stays inside existing envelopes, never ToolSpecs."""
    default_tools = asyncio.run(_list(AppConfig()))
    native_tools = asyncio.run(
        _list(AppConfig(enabled_extensions=frozenset({"native"})))
    )

    assert [tool.name for tool in native_tools] == [tool.name for tool in default_tools]
    assert [tool.outputSchema for tool in native_tools] == [
        tool.outputSchema for tool in default_tools
    ]
    assert len(TOOL_SPECS) == 52


def test_default_handler_collection_is_canonical_and_deterministic() -> None:
    report = validate_handler_collection()
    expected = tuple(spec.name for spec in exposed_specs())
    assert report.expected == expected
    assert report.collected == expected
    assert report.duplicate_exports == {}


def test_handler_validation_builds_each_module_once(monkeypatch) -> None:
    from winact_mcp.registry import get_tool_spec
    from winact_mcp.tools import automation
    from winact_mcp.tools.context import ToolContext

    original_factory = automation.tool_handlers
    factory_contexts: list[ToolContext] = []

    def counting_factory(context: ToolContext):
        factory_contexts.append(context)
        return original_factory(context)

    monkeypatch.setattr(automation, "tool_handlers", counting_factory)
    context = ToolContext()
    report = validate_handler_collection(
        context=context,
        specs=(get_tool_spec("server_info"), get_tool_spec("screen_info")),
    )

    assert report.collected == ("server_info", "screen_info")
    assert factory_contexts == [context]


def test_provider_contributions_cannot_change_frozen_tool_registry() -> None:
    expected = tuple(spec.name for spec in TOOL_SPECS)
    expected_default = tuple(spec.name for spec in exposed_specs())
    loader = ProviderLoader(
        (ExternalProviderConfig(
            module="synthetic_provider", provider_id="synthetic",
            api_version=EXTERNAL_PROVIDER_API_VERSION, features=("snapshot",),
        ),),
        run_provider=lambda *_: json.dumps(
            {
                "version": 1,
                "status": "ok",
                "provider_id": "synthetic",
                "installed": "yes",
                "compatible": "yes",
                "executable": "yes",
                "features": ["snapshot"],
                "contributions": [["tool_name", "replacement"]],
            }
        ).encode(),
    )
    assert loader.attach()[0].capability.code == "CAPABILITY_INCOMPATIBLE"
    assert tuple(spec.name for spec in TOOL_SPECS) == expected
    assert tuple(spec.name for spec in exposed_specs()) == expected_default
    assert tuple(spec.name for spec in exposed_specs(enabled_extensions=("wow", "ufo"))) == tuple(
        spec.name for spec in ALL_TOOL_SPECS if spec.extension_gate in {None, "wow", "ufo"}
    )


def test_default_policy_fails_closed_for_guarded_writes_with_injected_backends() -> (
    None
):
    from winact_mcp.tools.clipboard import set_clipboard
    from winact_mcp.tools.context import ToolContext
    from winact_mcp.tools.windows import launch_app, window_close

    class Clipboard:
        text = "initial"

        def set_text(self, text: str) -> None:
            self.text = text

    class Windows:
        def launch_app(self, **kwargs: object) -> dict[str, object]:
            return {"launched": kwargs}

        def window_op(self, hwnd: int, op: str, **kwargs: object) -> dict[str, object]:
            return {"hwnd": hwnd, "op": op, **kwargs}

    clipboard = Clipboard()
    ctx = ToolContext(backends={"clipboard": clipboard, "windows": Windows()})
    assert set_clipboard(ctx, "new").status == "policy_denied"
    assert clipboard.text == "initial"
    assert launch_app(ctx, "fake.exe").status == "policy_denied"
    assert window_close(ctx, 1).status == "policy_denied"
