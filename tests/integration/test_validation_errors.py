"""Invalid tool arguments get safe, actionable errors before execution."""

import asyncio

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools.checked import _Checked

SECRET_FIELD = "private_parameter_123"  # pragma: allowlist secret -- Synthetic redaction sentinel.
SECRET_VALUE = "private_value_456"  # pragma: allowlist secret -- Synthetic redaction sentinel.
TOKEN = "test-lease"
RECTANGLE = {"left": 0, "top": 0, "width": 4, "height": 4}
POINT = {"id": "one", "x": 0, "y": 0}
CLICK = {"type": "click", "x": 0, "y": 0}
SCROLL = {"type": "scroll", "x": 0, "y": 0, "direction": "down"}
SEQUENCE_CASES = [
    ({"actions": [CLICK, {"kind": SECRET_VALUE}]}, "actions[1].type", "missing_discriminator"),
    ({"actions": [{"type": SECRET_VALUE}]}, "actions[0].type", "invalid_discriminator"),
    ({"actions": [{**SCROLL, "direction": SECRET_VALUE}]}, "actions[0].direction", "invalid_choice"),
    ({"actions": [CLICK, {**SCROLL, "steps": 31}]}, "actions[1].steps", "out_of_range"),
    ({"actions": [{**SCROLL, "interval_ms": SECRET_VALUE}]}, "actions[0].interval_ms", "expected_integer"),
    ({"actions": [{**CLICK, "when": {"kind": SECRET_VALUE}}]}, "actions[0].when.kind", "invalid_discriminator"),
    ({"actions": [{**CLICK, "when": {"kind": "stable", "region": {**RECTANGLE, "width": SECRET_VALUE}}}]},
     "actions[0].when.region.width", "expected_integer"),
    ({"actions": [{**CLICK, "when": {"kind": "text", "region": RECTANGLE,
                                    "comparison": "changed", "text": SECRET_VALUE}}]},
     "actions[0].when", "invalid_value"),
    ({"actions": [{**CLICK, SECRET_FIELD: SECRET_VALUE}]}, "actions[0]", "unexpected_field"),
    ({"actions": [CLICK], "guard_mode": SECRET_VALUE}, "guard_mode", "invalid_choice"),
]


@pytest.fixture
def execution_calls(monkeypatch):
    calls = []

    def no_execution(*args, **kwargs):
        calls.append(True)
        pytest.fail("invalid arguments reached checked execution")

    monkeypatch.setattr(_Checked, "_run", no_execution)
    monkeypatch.setattr(_Checked, "_scan", no_execution)
    return calls


async def assert_refusal(client, tool, args, field, reason):
    result = await client.call_tool(tool, args)
    assert result.isError
    assert result.structuredContent["error"] == "validation_failed"
    serialized = result.model_dump_json()
    assert all(private not in serialized for private in (SECRET_FIELD, SECRET_VALUE, TOKEN,
                                                           "changed establishes its own baseline"))
    assert result.structuredContent["data"] == {"field": field, "reason": reason}


@pytest.mark.parametrize("profile", ["full", "poe2"])
def test_sequence_validation_paths(profile, execution_calls):
    async def scenario():
        app = create_app(AppConfig(tool_profile=profile, enabled_extensions=frozenset({"checked"})))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            for args, field, reason in SEQUENCE_CASES:
                await assert_refusal(client, "action_sequence",
                                     {"frame_id": "unused", "control_lease_token": TOKEN, **args}, field, reason)

    asyncio.run(scenario())
    assert not execution_calls


@pytest.mark.parametrize("profile,tool", [("full", "hover_scan"), ("poe2", "inspect_many")])
def test_scan_validation_paths(profile, tool, execution_calls):
    async def scenario():
        app = create_app(AppConfig(tool_profile=profile, enabled_extensions=frozenset({"checked"})))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            required = {"frame_id": "unused", "control_lease_token": TOKEN, "points": [POINT]}
            args = {**required, "guard": RECTANGLE}
            await assert_refusal(client, tool, required, "guard", "required")
            await assert_refusal(client, tool, {**args, "guard_mode": SECRET_VALUE}, "guard_mode", "invalid_choice")
            await assert_refusal(client, tool, {**args, "points": [POINT, {**POINT, "x": -1}]},
                                 "points[1].x", "out_of_range")
            await assert_refusal(client, tool, {**args, "points": [{**POINT, SECRET_FIELD: SECRET_VALUE}]},
                                 "points[0]", "unexpected_field")
            if profile == "poe2":
                await assert_refusal(client, tool, {**args, "options": {"delay_ms": SECRET_VALUE}},
                                     "options.delay_ms", "expected_integer")
            else:
                await assert_refusal(client, tool, {**args, "delay_ms": SECRET_VALUE},
                                     "delay_ms", "expected_integer")

    asyncio.run(scenario())
    assert not execution_calls


def test_ambiguous_or_untrusted_validation_path_reports_only_the_parent():
    async def scenario():
        app = create_app(AppConfig(tool_profile="desktop"))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            await assert_refusal(client, "server_info", {"known_schemas": {SECRET_FIELD: 123}},
                                 "known_schemas", "invalid_value")
            await assert_refusal(client, "screenshot", {"target": [SECRET_VALUE]}, "target", "invalid_value")

    asyncio.run(scenario())
