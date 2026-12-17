"""Timed clicks through MCP with a synthetic clock and no native input."""

import pytest

from tests.integration.test_checked_sequences import Buttons
from tests.integration.test_checked_tools import EFFECT, run
from winact_mcp.core.action_engine import ActionDeliveryError
from winact_mcp.state.control_state import ControlLeaseManager


class PressDesktop(Buttons):
    def sleep(self, seconds):
        super().sleep(seconds)
        if self.response == "handoff":
            self.lease.acquire(owner="other", ttl_ms=30000, force=True)

    def key_down(self, key):
        if self.response == f"block_{key}":
            raise ActionDeliveryError("INPUT_BLOCKED_OR_UIPI", requested=1, inserted=0, stage="key")
        super().key_down(key)
        if self.response == "modifier_popup":
            self.obstruction = self.cursor

    def mouse_down(self, *, button):
        if self.response == "block_button":
            raise ActionDeliveryError("INPUT_BLOCKED_OR_UIPI", requested=1, inserted=0, stage="mouse")
        self.events.append(("down", button))
        self.pressed = self.now
        self.pixels[self.cursor[1], self.cursor[0] + 40] = 99
        if self.response == "uncertain_down":
            raise OSError("unknown delivery")

    def mouse_up(self, *, button):
        if self.response == "block_release":
            self.response = "normal"
            raise ActionDeliveryError("INPUT_BLOCKED_OR_UIPI", requested=1, inserted=0, stage="mouse")
        self.events.append(("up", button))
        self.released = self.now
        self.pixels[8:12, 24:28] += 30


def test_timed_act_keeps_chord_until_release_and_verifies_after_highlight():
    desktop = PressDesktop()

    async def scenario(observe, call):
        result, _ = await call("act_checked", **desktop.args(await observe(), "strict"), x=10, y=12,
                               button="right", ctrl=True, shift=True, alt=True, duration_ms=125,
                               effect=EFFECT, timeout_ms=0)
        assert result["data"]["effect_verified"], result
        assert desktop.released - desktop.pressed == pytest.approx(0.125)
        assert desktop.events == [("key_down", "ctrl"), ("key_down", "shift"), ("key_down", "alt"),
                                  ("down", "right"), ("up", "right"),
                                  ("key_up", "alt"), ("key_up", "shift"), ("key_up", "ctrl")]

    run(desktop, scenario)


def test_sequence_releases_before_next_step_and_zero_keeps_atomic_chord():
    desktop = PressDesktop()

    async def scenario(observe, call):
        result, _ = await call("action_sequence", **desktop.args(await observe()), actions=[
            dict(type="click", x=6, y=8, button="middle", duration_ms=5000),
            dict(type="click", x=10, y=12, button="right", shift=True, duration_ms=0),
        ])
        assert result["status"] == "ok", result
        assert desktop.released - desktop.pressed == pytest.approx(5)
        assert desktop.events == [("down", "middle"), ("up", "middle"), ((-30, 12), "right", ("shift",))]

    run(desktop, scenario)


@pytest.mark.parametrize("fault,error", [
    ("focus_loss", "target_mismatch"), ("obstructed", "target_mismatch"),
    ("geometry", "window_or_display_changed"), ("cursor", "cursor_moved"),
    ("expired", "control_lease_expired"), ("handoff", "control_lease_required"),
])
def test_interrupted_hold_releases_once_and_stops_sequence(fault, error):
    desktop = PressDesktop(fault)
    if fault == "expired":
        desktop.lease.close()
        desktop.lease = ControlLeaseManager(clock=lambda: desktop.now)
        desktop.token = desktop.lease.acquire(owner="test", ttl_ms=1000)["lease"]["token"]

    async def scenario(observe, call):
        result, _ = await call("action_sequence", **desktop.args(await observe()), stop_on_error=False,
                               actions=[dict(type="click", x=6, y=8, ctrl=True, duration_ms=2000),
                                        dict(type="click", x=10, y=12)])
        assert result["error"] == error and result["data"]["input_sent"], result
        assert desktop.now < 2
        assert desktop.events[:2] == [("key_down", "ctrl"), ("down", "left")]
        assert sorted(desktop.events[2:]) == [("key_up", "ctrl"), ("up", "left")]

    run(desktop, scenario)


def test_timed_click_refuses_non_native_backend_before_moving():
    desktop = PressDesktop()
    desktop.name = "pyautogui"

    async def scenario(observe, call):
        result, _ = await call("act_checked", **desktop.args(await observe()), x=10, y=12,
                               duration_ms=100, effect=EFFECT)
        assert result["error"] == "sendinput_required", result
        assert not desktop.moves and not desktop.events

    run(desktop, scenario)


@pytest.mark.parametrize("fault,error,pressed", [
    ("block_ctrl", "input_blocked_or_uipi", ()),
    ("modifier_popup", "target_mismatch", ("ctrl",)),
    ("block_shift", "input_partial", ("ctrl",)),
    ("block_button", "input_partial", ("ctrl", "shift")),
    ("uncertain_down", "input_backend_error", ("ctrl", "shift", "right")),
    ("block_release", "input_partial", ("ctrl", "shift", "right")),
])
def test_failed_click_only_releases_outstanding_downs(fault, error, pressed):
    desktop = PressDesktop(fault)

    async def scenario(observe, call):
        result, _ = await call("act_checked", **desktop.args(await observe()), x=10, y=12, button="right",
                               ctrl=True, shift=True, duration_ms=75, effect=EFFECT)
        assert result["error"] == error, result
        assert result["data"]["input_sent"] is bool(pressed)
        downs = [("down" if key == "right" else "key_down", key) for key in pressed]
        ups = [("up" if key == "right" else "key_up", key) for key in pressed]
        assert desktop.events[:len(downs)] == downs
        assert sorted(desktop.events[len(downs):]) == sorted(ups)

    run(desktop, scenario)
