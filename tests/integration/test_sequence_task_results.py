"""Task proof must not be inferred from input delivery or a pixel change."""

import asyncio
import json
from types import SimpleNamespace

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from tests.integration.test_checked_sequences import Buttons
from tests.integration.test_checked_tools import EFFECT, rect, run
from winact_mcp.core import effect, sequence, vision_state
from winact_mcp.state.control_state import ControlLeaseManager

DESTINATION = rect(12, 8)
CLICK = {"type": "click", "x": 6, "y": 8}
FOLLOW = {"type": "click", "x": 14, "y": 9}
SECRET = "SYNTHETIC_PRIVATE_VALUE"  # pragma: allowlist secret -- Synthetic redaction sentinel.


def occupied():
    return {"kind": "panel", "region": DESTINATION,
            "samples": [{"x": n, "y": n, "rgb": [70, 70, 70]} for n in (0, 2)]}


class TransferDesktop(Buttons):
    def modified_click(self, button, modifiers):
        super().modified_click(button, modifiers)
        if self.response == "interrupted":
            self.window["title"] = "Different target"

    def sleep(self, seconds):
        self.now += seconds
        if self.response == "late" and self.events and self.now >= .1:
            self.pixels[8:12, 12:16].fill(70)


@pytest.mark.parametrize("case,task_result,error", [
    ("highlight_only", "mismatch", "state_not_confirmed"),
    ("late", "verified", None),
    ("unreadable", "unknown", "state_not_confirmed"),
])
def test_pixel_effect_does_not_authorize_following_input_without_task_proof(case, task_result, error):
    desktop = TransferDesktop(case)
    if case == "unreadable":
        desktop.extra_backends = {"region_ocr": lambda *_args, **_kwargs: dict(
            available=True, backend="fixture", text="RAW_OCR_PRIVATE_VALUE", confidence=.5)}
        condition = {"kind": "text", "region": DESTINATION, "text": SECRET}
    else:
        condition = occupied()

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        result, _ = await call("action_sequence", **args, stop_on_error=False, actions=[
            {**CLICK, "ctrl": True, "effect": EFFECT, "verify_state": condition,
             "timeout_ms": 225 if case == "late" else 0},
            {**FOLLOW, "when": occupied()},
        ])
        data = result["data"]
        assert result.get("error") == error
        initial = data["steps"][0]
        assert initial["input_sent"] and initial["effect_verified"]
        assert initial["task_result"] == data["task_result"] == task_result
        assert initial["task_expectation"]["kind"] == condition["kind"]
        assert initial["task_expectation"]["region"] == DESTINATION
        assert initial["task_evidence"]["state"] == ("confirmed" if case == "late" else task_result)
        assert data["task_evidence"]["step_index"] == 0
        assert SECRET not in json.dumps(result) and "RAW_OCR_PRIVATE_VALUE" not in json.dumps(result)
        assert desktop.events == [((-34, 8), "left", ("ctrl",))] + (
            [((-26, 9), "left", ())] if case == "late" else [])
        if case != "late":
            assert len(data["steps"]) == 1 and "frame_id" not in data
        else:
            assert initial["task_evidence"]["samples"] >= 2

    run(desktop, scenario)


@pytest.mark.parametrize("order", ["effect_first", "state_first", "state_disappears"])
def test_dual_verification_requires_current_task_state_at_the_late_effect(order, monkeypatch):
    desktop = TransferDesktop("timeout")

    def update():
        state = order != "effect_first" or desktop.now >= .075
        if order == "state_disappears" and desktop.now >= .05:
            state = False
        desktop.pixels[8:12, 12:16].fill(70 if state else 0)
        if order == "effect_first" or desktop.now >= .075:
            desktop.pixels[8:12, 24:28].fill(30)

    def click(button, modifiers):
        desktop.events.append((desktop.cursor, button, modifiers))
        update()

    def sleep(seconds):
        desktop.now += seconds
        if desktop.events:
            update()

    desktop.modified_click = click
    desktop.sleep = sleep
    clock = SimpleNamespace(monotonic=lambda: desktop.now)
    for module in (effect, sequence, vision_state):
        monkeypatch.setattr(module, "time", clock)

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        follow = {"type": "click", "x": 35, "y": 17}
        result, _ = await call("action_sequence", **args, stop_on_error=False, actions=[
            {**CLICK, "effect": EFFECT, "verify_state": occupied(), "timeout_ms": 225}, follow,
        ])
        first = result["data"]["steps"][0]
        assert first["input_sent"] and first["effect_verified"]
        if order == "state_disappears":
            assert result.get("error") == "state_timeout", result
            assert first["task_result"] == result["data"]["task_result"] == "mismatch"
            assert first["task_evidence"]["state"] == "mismatch"
            assert desktop.events == [((-34, 8), "left", ())]
            receipt, _ = await call("operation_status", frame_id=args["frame_id"], control_lease_token=desktop.token)
            assert receipt["data"]["task_result"] == "mismatch"
        else:
            assert result["status"] == "ok", result
            assert first["task_result"] == "verified"
            assert desktop.events == [((-34, 8), "left", ()), ((-5, 17), "left", ())]

    run(desktop, scenario)


def test_match_after_verification_deadline_is_unknown(monkeypatch):
    desktop = TransferDesktop()
    desktop.pixels[8:12, 12:16].fill(70)
    capture = desktop.capture

    def slow_capture(*, region, **kwargs):
        if desktop.events and region.left == -28:
            desktop.now += .100
        return capture(region=region, **kwargs)

    desktop.capture = slow_capture
    monkeypatch.setattr(vision_state, "time", SimpleNamespace(monotonic=lambda: desktop.now))

    async def scenario(observe, call):
        result, _ = await call("action_sequence", **desktop.args(await observe(), "strict"),
                               stop_on_error=False, actions=[
                                   {**CLICK, "verify_state": occupied(), "timeout_ms": 50}, FOLLOW,
                               ])
        assert result["error"] == "state_timeout" and result["data"]["task_result"] == "unknown"
        assert result["data"]["task_evidence"]["reason"] == "deadline_exceeded"
        assert desktop.events == [((-34, 8), "left", ())]

    run(desktop, scenario)


def test_visual_only_and_state_only_use_independent_result_fields():
    desktop = TransferDesktop()

    async def scenario(observe, call):
        result, _ = await call("action_sequence", **desktop.args(await observe(), "strict"),
                               require_effect=True, actions=[{**CLICK, "effect": EFFECT}])
        data = result["data"]
        assert data["input_sent"] and data["effect_verified"] and data["task_result"] == "not_checked"
        desktop.pixels[8:12, 12:16].fill(70)
        result, _ = await call("action_sequence", **desktop.args(await observe(), "strict"),
                               actions=[{"type": "check_state", "condition": occupied()}])
        data = result["data"]
        assert not data["input_sent"] and not data["effect_verified"] and data["task_result"] == "verified"
        assert len(desktop.events) == 1

    run(desktop, scenario)


def test_interrupted_postcondition_recovers_minimal_receipt_and_refuses_replay():
    desktop = TransferDesktop("interrupted")

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        actions = [{**CLICK, "effect": EFFECT, "verify_state": occupied()}, {**FOLLOW, "when": occupied()}]
        # Drop the first response, as a client disconnect would. Recover by
        # the original frame, not by resending the series.
        await call("action_sequence", **args, stop_on_error=False, return_frame=True, actions=actions)
        receipt, _ = await call("operation_status", frame_id=args["frame_id"], control_lease_token=desktop.token)
        data = receipt["data"]
        assert data["state"] == "sent_unverified" and data["input_sent"] is True
        assert data["effect_verified"] is False and data["task_result"] == "unknown"
        assert "task_expectation" not in data and "task_evidence" not in data and "steps" not in data
        replay, _ = await call("action_sequence", **args, actions=actions)
        assert replay["error"] == "stale_frame" and not replay["data"]["input_sent"]
        still, _ = await call("operation_status", frame_id=args["frame_id"], control_lease_token=desktop.token)
        assert still["data"] == data
        assert desktop.events == [((-34, 8), "left", ())]

    run(desktop, scenario)


def test_expired_lease_between_inputs_requires_new_lease_and_observation():
    desktop = TransferDesktop()
    desktop.lease.close()
    desktop.lease = ControlLeaseManager(clock=lambda: desktop.now)
    desktop.token = desktop.lease.acquire(owner="first", ttl_ms=1000)["lease"]["token"]

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        actions = [{**CLICK, "effect": EFFECT}, {"type": "wait", "ms": 1250}, FOLLOW]
        result, _ = await call("action_sequence", **args, stop_on_error=False, return_frame=True, actions=actions)
        data = result["data"]
        assert result["error"] == "control_lease_expired" and result["lease_remaining_ms"] == 0
        assert data["steps"][0]["effect_verified"] and not data["steps"][1]["input_sent"]
        assert data["result_frame_status"] == "not_captured" and len(data["steps"]) == 2
        assert desktop.events == [((-34, 8), "left", ())]

        desktop.token = desktop.lease.acquire(owner="second", ttl_ms=1000)["lease"]["token"]
        result, _ = await call("action_sequence", **{**args, "control_lease_token": desktop.token}, actions=[FOLLOW])
        assert result["error"] == "stale_frame" and desktop.events == [((-34, 8), "left", ())]
        result, _ = await call("action_sequence", **desktop.args(await observe(), "strict"), actions=[FOLLOW])
        assert result["data"]["input_sent"] and desktop.events == [((-34, 8), "left", ()), ((-26, 9), "left", ())]

    run(desktop, scenario)


@pytest.mark.parametrize("location,field", [("step", "actions[1].effect_space"),
                                           ("top", "actions[i].effect_space"),
                                           ("options", "actions[i].effect_space")])
@pytest.mark.parametrize("profile", ["full", "poe2"])
def test_invalid_effect_space_has_safe_action_path(location, field, profile):
    desktop = TransferDesktop()
    desktop.tool_profile = profile

    async def scenario():
        async with create_connected_server_and_client_session(desktop.app("checked"), raise_exceptions=True) as client:
            await client.initialize()
            observed = await client.call_tool("observe", {"hwnd": 10})
            args = desktop.args(observed.structuredContent["data"], "strict")
            if location == "top":
                args["effect_space"] = SECRET
            if location == "options":
                args["options"] = {"effect_space": SECRET}
            actions = [CLICK, {**FOLLOW, "effect": EFFECT}]
            if location == "step":
                actions[1]["effect_space"] = SECRET
            result = await client.call_tool("action_sequence", {**args, "actions": actions})
            assert result.isError
            assert result.structuredContent["data"]["field"] == field
            assert '"effect_space":"window"' in result.structuredContent["data"]["example"]
            assert SECRET not in result.model_dump_json() and desktop.token not in result.model_dump_json()
            assert not desktop.events

    try:
        asyncio.run(scenario())
    finally:
        desktop.lease.close()


def test_verified_panel_switch_does_not_authorize_a_click_from_the_previous_panel():
    class Tabs(Buttons):
        def modified_click(self, button, modifiers):
            super().modified_click(button, modifiers)
            self.pixels[:4, :4] = 155
            self.pixels[8:12, 12:16] = 70

    desktop = Tabs()

    async def scenario(observe, call):
        frame = await observe(guard_regions=[rect(0, 0)])
        result, _ = await call("action_sequence", **desktop.args(frame, "strict"), stop_on_error=False, actions=[
            {**CLICK, "verify_state": occupied()}, {"type": "click", "x": 32, "y": 18},
        ])
        assert result["error"] == "guard_changed"
        data = result["data"]
        assert data["input_sent"] and not data["effect_verified"]
        assert data["task_result"] == "unknown"
        assert data["last_confirmed_step"] == "step_0"
        switch, stale = data["steps"]
        assert switch["task_result"] == "verified" and switch["confirmation"] == "verified"
        assert stale["input_sent"] is False and stale["confirmation"] == "not_sent"
        assert stale["guard_check"]["source"] == "explicit_landmark"
        assert desktop.events == [((-34, 8), "left", ())]

    run(desktop, scenario)
