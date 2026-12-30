"""Profile-scoped discovery and the boundary between direct and batched input."""

from __future__ import annotations

import asyncio

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from winact_mcp.backends.win32 import SendInputBackend
from winact_mcp.runtime import RuntimePolicy
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools import automation
from winact_mcp.tools.context import ToolContext


_CAPABILITIES = {"left_click", "right_click", "middle_click", "scroll", "keyboard", "unicode", "drag"}
_DIRECT_INPUT = ("scroll_checked", "keypress_checked", "type_text_checked", "drag_checked", "action_sequence")


def _context() -> ToolContext:
    # Use actual adapter capabilities and button validation without loading Win32.
    return ToolContext(backends={"input": object.__new__(SendInputBackend)},
                       policy=RuntimePolicy(input_enabled=True))


async def _discovery(app, supported):
    async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
        await session.initialize()
        info = await session.call_tool("server_info", {})
        assert not info.isError
        data = info.structuredContent["data"]
        assert data["available_tools"] == [tool.name for tool in (await session.list_tools()).tools]
        assert data["input_capabilities"] == {key: key in supported for key in _CAPABILITIES}
        return data["available_tools"]


def test_discovery_is_local_to_each_app_even_when_profiles_share_a_desktop():
    context = _context()
    expected = {
        "full": _CAPABILITIES,
        "desktop": _CAPABILITIES,
        "poe2": _CAPABILITIES,
        "wow": _CAPABILITIES - {"unicode"},
        "observe": set(),
        "diagnostics": set(),
    }
    apps = {profile: create_app(AppConfig(tool_profile=profile), context=context) for profile in expected}
    for profile, app in apps.items():
        names = asyncio.run(_discovery(app, expected[profile]))
        if profile == "poe2":
            assert {"act_checked", "tool_help", *_DIRECT_INPUT} <= set(names)


@pytest.mark.parametrize("profile", ["full", "poe2"])
def test_checked_discovery_advertises_rectangle_shapes_and_control_flow(profile):
    async def scenario():
        extensions = frozenset({"checked"}) if profile == "full" else frozenset()
        app = create_app(AppConfig(tool_profile=profile, enabled_extensions=extensions))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            tools = {tool.name: tool for tool in (await session.list_tools()).tools}
            click = tools["act_checked"]
            schema = click.inputSchema
            assert {"guard", "effect"} <= set(schema["required"])
            for name in ("guard", "effect"):
                rectangle = schema["properties"][name]
                if profile == "full":
                    assert rectangle["$ref"] == "#/$defs/Rectangle"
                    rectangle = schema["$defs"]["Rectangle"]
                else:
                    assert "$ref" not in rectangle
                assert rectangle["additionalProperties"] is False
                assert set(rectangle["required"]) == {"left", "top", "width", "height"}
                for field in ("left", "top", "width", "height"):
                    spec = rectangle["properties"][field]
                    assert spec["type"] == "integer"
                    assert spec["minimum" if field in ("left", "top") else "exclusiveMinimum"] == 0
            assert "original observe image" in click.description and "effect_space=window" in click.description
            lease = tools["control_lease_acquire"].description
            assert all(part in lease for part in ("ordinary lease", "enqueue=true", "target_hwnd",
                                                 "target_pid", "claim_token=data.queue.token", "separate"))
            observe = tools["observe"].description
            assert all(part in observe for part in ("same_as", "no new image", "target_mismatch", "loses focus"))
            if profile == "poe2":
                for name in ("act_checked", "control_lease_acquire", "observe"):
                    reply = await session.call_tool("tool_help", {"name": name})
                    assert not reply.isError
                    help_data = reply.structuredContent["data"]
                    assert help_data["description"] == tools[name].description
                    if name == "act_checked":
                        help_schema = help_data["inputSchema"]
                        assert help_schema["properties"]["guard"]["$ref"] == "#/$defs/Rectangle"
                        assert "effect_space" in help_schema["properties"]["effect"]["description"]

    asyncio.run(scenario())


def test_discovery_uses_registered_handlers_not_all_selected_specs():
    context = _context()
    app = create_app(AppConfig(tool_profile="desktop"), context=context,
                     handlers=automation.tool_handlers(context))
    names = asyncio.run(_discovery(app, set()))
    assert "tool_help" in names and "click" not in names


@pytest.mark.parametrize("disabled", ["backend", "policy", "config"])
def test_discovery_keeps_tools_but_never_claims_disabled_input(disabled):
    context = _context()
    if disabled == "backend":
        context.backends.clear()
    elif disabled == "policy":
        context.config["input"] = {"enabled": True}
        context.policy = RuntimePolicy(input_enabled=False)
    else:
        context.config["input"] = {"enabled": False}
    app = create_app(AppConfig(tool_profile="poe2"), context=context)
    assert "act_checked" in asyncio.run(_discovery(app, set()))


def test_checked_capabilities_require_supported_backend_methods_buttons_and_policy():
    class RestrictedPolicy:
        input_enabled = True

        def allow_tool(self, name, arguments):
            return name != "drag_checked"

    def left_only(button):
        if button != "left":
            raise ValueError("unsupported button")

    context = _context()
    context.policy = RestrictedPolicy()
    backend = context.backends["input"]
    backend.validate_button = left_only
    backend.unicode_available = False
    backend.wheel_step = None
    app = create_app(AppConfig(tool_profile="poe2"), context=context)
    asyncio.run(_discovery(app, {"left_click", "keyboard"}))


def test_batch_hides_checked_gestures_before_validating_child_arguments():
    async def scenario():
        app = create_app(AppConfig(enabled_extensions=frozenset({"checked"})))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            assert set(_DIRECT_INPUT) <= {tool.name for tool in (await session.list_tools()).tools}
            for tool in _DIRECT_INPUT:
                result = await session.call_tool("batch", {"stop_on_error": False, "steps": [
                    {"name": tool, "args": {"frame_id": "private-sentinel"}},
                    {"tool": "server_info"},
                ]})
                assert not result.isError
                data = result.structuredContent["data"]
                assert data["count"] == 1 and data["steps"][0]["error"] == "unknown_tool"
                assert "private-sentinel" not in str(data)

    asyncio.run(scenario())


def test_standalone_batch_cannot_inject_direct_only_handlers_or_relax_item_checks():
    received = []

    def child(**kwargs):
        received.append(kwargs)
        return ToolResultEnvelope(tool="inspect_item", status="ok", text="", data={
            "status": "unparsed", "raw_text": "private-sentinel", "usable": False,
        })

    context = ToolContext(backends={"tool_handlers": dict.fromkeys((*_DIRECT_INPUT, "inspect_item"), child)})
    forbidden = [(name, {}) for name in _DIRECT_INPUT] + [("inspect_item", args) for args in (
        {"guard_mode": "off"}, {"guard_mode": "relaxed"}, {"allow_ownerless": True},
        {"require_tooltip_match": False}, {"options": {"require_tooltip_match": False}}, {"return_frame": True},
    )]
    for name, args in forbidden:
        reply = automation.batch(context, [{"tool": name, "args": args}])
        assert reply.data["aggregate_status"] == "error"
    assert not received

    reply = automation.batch(context, [{"tool": "inspect_item", "repeat": 2}], stop_on_error=False)
    assert received == [{"guard_mode": "strict", "require_tooltip_match": True, "allow_ownerless": False}]
    assert reply.data["steps"][0]["error"] == "invalid_item_format"
    assert "private-sentinel" not in str(reply)
