"""An expected transition proves only a fresh destination state, not input success."""

import json

import pytest

from tests.integration.test_checked_target_transition import BrowserDesktop
from tests.integration.test_checked_tools import EFFECT, GUARD, rect, run
from winact_mcp.state.control_state import ControlLeaseManager


def destination(hwnd, marker, *, x=0):
    return {"hwnd": hwnd, "pid": 51, "condition": {
        "kind": "panel", "region": GUARD,
        "samples": [{"x": x, "y": 0, "rgb": [marker] * 3}, {"x": 3, "y": 3, "rgb": [0] * 3}],
    }}


@pytest.mark.parametrize("mode", ["strict", "relaxed"])
@pytest.mark.parametrize("kind", ["button", "ctrl_t"])
def test_tab_opt_in_confirms_fresh_destination_and_preserves_original_refusal(mode, kind):
    desktop = BrowserDesktop()

    async def scenario(observe, call):
        frame = await observe()
        args = desktop.args(frame, mode)
        expected = destination(10, 123, x=1)
        if kind == "button":
            result, _ = await call("act_checked", **args, x=10, y=10, effect=EFFECT,
                                   return_frame=True, verify_transition=expected)
            assert desktop.events == [("click", (-30, 10))]
        else:
            result, _ = await call("keypress_checked", **args, key="t", modifiers=["ctrl"], duration_ms=60,
                                   guard=GUARD, return_frame=True, verify_transition=expected)
            assert desktop.events[:2] == [("key_down", "ctrl"), ("key_down", "t")]
            assert sorted(desktop.events[2:]) == [("key_up", "ctrl"), ("key_up", "t")]
        data = result["data"]
        assert desktop.tab_count == 2
        assert result["error"] == "window_or_display_changed"
        assert data["input_sent"] and not data["effect_verified"] and data["task_result"] == "verified"
        assert data["transition_verification"] == {"status": "verified", "hwnd": 10}
        assert data["result_frame_status"] == "not_captured" and "frame_id" not in data
        receipt, _ = await call("operation_status", frame_id=args["frame_id"], control_lease_token=desktop.token)
        assert receipt["data"]["task_result"] == "verified" and receipt["data"]["state"] == "sent_unverified"
        assert "private-" not in json.dumps(result)

    run(desktop, scenario)


@pytest.mark.parametrize("transition,status,error", [
    ("tab", "verified", "window_or_display_changed"),
    ("title_only", "mismatch", "window_or_display_changed"),
    ("foreign", "unknown", "target_mismatch"),
    ("none", "unknown", "target_transition_not_observed"),
])
def test_sequence_never_continues_on_the_old_target_after_opt_in_step(transition, status, error):
    desktop = BrowserDesktop(transition)

    async def scenario(observe, call):
        args = desktop.args(await observe(), "relaxed")
        step = {"type": "keypress", "key": "t", "modifiers": ["ctrl"], "duration_ms": 0,
                "verify_transition": destination(10, 123, x=1)}
        result, _ = await call("action_sequence", **args, stop_on_error=False, require_effect=True,
                               actions=[step, {"type": "click", "x": 10, "y": 10, "effect": EFFECT}],
                               return_frame=True)
        data = result["data"]
        assert result["error"] == error
        first, = data["steps"]
        assert first["input_sent"] and not first["effect_verified"] and first["task_result"] == status
        assert first["transition_verification"]["status"] == status
        assert data["transition_verification"] == {"step_index": 0, **first["transition_verification"]}
        assert "frame_id" not in data and "private-" not in json.dumps(result)
        replay, _ = await call("action_sequence", **args, actions=[step])
        assert replay["error"] == "stale_frame" and replay["data"]["input_sent"] is False
        assert desktop.events == [("key_down", "ctrl"), ("key_down", "t"),
                                  ("key_up", "t"), ("key_up", "ctrl")]

    run(desktop, scenario)


def test_dialog_open_and_decline_need_fresh_authorizing_observation():
    desktop = BrowserDesktop("open")

    async def scenario(observe, call):
        parent = await observe()
        spare = await observe()
        opened, _ = await call("act_checked", **desktop.args(parent, "strict"), x=10, y=10,
                               effect=EFFECT, effect_space="window", verify_transition=destination(11, 200))
        assert opened["error"] == "target_mismatch"
        assert opened["data"]["transition_verification"] == {"status": "verified", "hwnd": 11}
        stale, _ = await call("act_checked", **desktop.args(spare), x=10, y=10,
                              effect=EFFECT, verify_transition=destination(10, 50))
        assert stale["error"] == "stale_frame" and stale["data"]["input_sent"] is False
        assert desktop.events == [("click", (-30, 10))]

        dialog, _ = await call("observe", hwnd=11)
        desktop.transition = "decline"
        declined, _ = await call("act_checked", **desktop.args(dialog["data"], "strict"), x=10, y=10,
                                 effect=EFFECT, effect_space="window", verify_transition=destination(10, 50))
        assert declined["error"] == "target_mismatch"
        assert declined["data"]["transition_verification"] == {"status": "verified", "hwnd": 10}
        assert desktop.declined == 1 and desktop.events == [("click", (-30, 10))] * 2

    run(desktop, scenario)


def test_transition_cannot_be_verified_if_lease_expires_in_destination_capture():
    desktop = BrowserDesktop()
    desktop.lease.close()
    desktop.lease = ControlLeaseManager(clock=lambda: desktop.now)
    desktop.token = desktop.lease.acquire(owner="test", ttl_ms=1000)["lease"]["token"]
    capture = desktop.capture

    def expire_after_capture(*, region, **kwargs):
        result = capture(region=region, **kwargs)
        if desktop.tab_count == 2:
            desktop.now = 2
        return result

    desktop.capture = expire_after_capture

    async def scenario(observe, call):
        result, _ = await call("act_checked", **desktop.args(await observe(), "strict"), x=10, y=10,
                               effect=EFFECT, return_frame=True, verify_transition=destination(10, 123, x=1))
        data = result["data"]
        assert result["error"] == "window_or_display_changed"
        assert data["transition_verification"] == {"status": "unknown", "reason": "control_lease_expired"}
        assert data["task_result"] == "unknown" and "frame_id" not in data
        assert desktop.events == [("click", (-30, 10))] and desktop.tab_count == 2

    run(desktop, scenario)


@pytest.mark.parametrize("phase", ["unobstructed", "before_capture", "after_capture"])
def test_expected_transition_checks_rgb_samples_with_clear_center(phase):
    desktop = BrowserDesktop("open")
    capture = desktop.capture
    hit_test = desktop.hit_test
    click = desktop.click
    sample_screen = (-36, 1)
    expected = destination(11, 200)
    expected["condition"]["region"] = rect(4, 1, 5, 5)

    def show_dialog(x, y, **kwargs):
        click(x, y, **kwargs)
        desktop.pixels[1, 4] = 200

    def is_sample_occluded(x, y):
        if desktop.window["hwnd"] == 11 and phase == "before_capture" and (x, y) == sample_screen:
            return {"window": desktop.foreign}
        return hit_test(x, y)

    def cover_after_capture(*, region, **kwargs):
        frame = capture(region=region, **kwargs)
        if desktop.window["hwnd"] == 11 and phase == "after_capture":
            desktop.obstruction = sample_screen
        return frame

    desktop.click = show_dialog
    desktop.hit_test = is_sample_occluded
    desktop.capture = cover_after_capture

    async def scenario(observe, call):
        result, _ = await call("act_checked", **desktop.args(await observe(), "strict"), x=10, y=10,
                               effect=EFFECT, verify_transition=expected)
        assert result["error"] == "target_mismatch"
        data = result["data"]
        assert data["input_sent"] and not data["effect_verified"]
        if phase == "unobstructed":
            assert data["task_result"] == "verified"
            assert data["transition_verification"] == {"status": "verified", "hwnd": 11}
        else:
            assert data["task_result"] == "unknown"
            assert data["transition_verification"] == {"status": "unknown", "reason": "target_mismatch"}
        assert desktop.events == [("click", (-30, 10))]

    run(desktop, scenario)


@pytest.mark.parametrize("change", ["hwnd", "title"])
@pytest.mark.parametrize("named", [False, True])
def test_return_frame_diagnoses_preflight_identity_change(change, named):
    desktop = BrowserDesktop("open")

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        if change == "hwnd":
            desktop.window = desktop.dialog.copy()
        else:
            desktop.window["title"] = "private-new-title"
        captures = desktop.captures
        extra = {"return_regions": [{"id": "panel", **GUARD}]} if named else {}
        result, _ = await call("act_checked", **args, x=10, y=10, effect=EFFECT, return_frame=True,
                               verify_transition=destination(11, 200), **extra)
        assert result["error"] == ("target_mismatch" if change == "hwnd" else "window_or_display_changed"), result
        data = result["data"]
        assert data.get("target_transition", {}).get("stage") == "preflight", result
        assert data["target_transition"][f"{change}_changed"]
        assert data["result_frame_status"] == "not_captured" and "frame_id" not in data
        assert not data["input_sent"] and data["transition_verification"]["reason"] == "input_not_confirmed"
        assert desktop.events == [] and desktop.captures == captures

    run(desktop, scenario)


def test_early_frame_guard_reports_target_change_without_transition_capture():
    desktop = BrowserDesktop("open")

    async def scenario(_observe, call):
        frame, _ = await call("observe", hwnd=10, capture_mode="id_only")
        args = desktop.args(frame["data"], "strict")
        desktop.window = desktop.foreign.copy()
        captures = desktop.captures
        result, _ = await call("act_checked", **args, x=10, y=10, effect=EFFECT,
                               verify_transition=destination(11, 200))
        data = result["data"]
        assert result["error"] == "target_mismatch"
        assert data["target_transition"]["stage"] == "preflight" and data["target_transition"]["process_changed"]
        assert data["transition_verification"] == {"status": "unknown", "reason": "input_not_confirmed"}
        assert data["task_result"] == "not_checked" and not data["input_sent"]
        assert desktop.captures == captures and not desktop.events

    run(desktop, scenario)
