"""Checked delivery and fresh-state verification on a synthetic browser desktop."""

import json

import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import EFFECT, GUARD, rect, run
from winact_mcp.core import gestures
from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
from winact_mcp.core.checked_action import CheckedAction
from winact_mcp.core.display_topology import CoordinateResolver, DisplayTopologyService
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.runtime import _action_engine_verify_fn
from winact_mcp.state.frames import FrameRefusal, Rectangle
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext


class BrowserDesktop(GestureDesktop):
    def __init__(self, transition="tab"):
        super().__init__()
        self.transition = transition
        self.window.update(process="browser.exe", title="private-parent")
        self.parent = self.window.copy()
        self.dialog = dict(self.parent, hwnd=11, title="private-dialog")
        self.foreign = dict(self.parent, hwnd=12, process_id=52, process="other.exe", title="private-other")
        self.tab_count = 1
        self.declined = 0
        self.capture_race = False

    def _change(self):
        if self.transition in {"tab", "title_only"}:
            self.window["title"] = "private-tab"
            if self.transition == "tab":
                self.tab_count += 1
                self.pixels[0, self.tab_count - 1] = 123
        elif self.transition == "geometry":
            self.window["rect"] = rect(-40, 0, 39, 24)
        elif self.transition == "display":
            self.dpi = 144
        elif self.transition == "open":
            self.window = self.dialog.copy()
            self.pixels[0, 0] = 200
        elif self.transition == "decline":
            self.window = self.parent.copy()
            self.declined += 1
            self.pixels[0, 0] = 50
        elif self.transition == "foreign":
            self.window = self.foreign.copy()
        elif self.transition == "occluded":
            self.obstruction = self.cursor

    def click(self, x, y, **kwargs):
        super().click(x, y, **kwargs)
        self._change()

    def key_down(self, key):
        super().key_down(key)
        if key == "t" or self.transition == "occluded":
            self._change()

    def capture(self, **kwargs):
        frame = super().capture(**kwargs)
        if self.capture_race:
            self.window = self.foreign.copy()
        return frame

    def action(self):
        topology = DisplayTopologyService(enumerate_fn=lambda: {
            "virtual": rect(-40, 0, 40, 24),
            "monitors": [{"bounds": (-40, 0, 0, 24), "dpi_x": self.dpi, "dpi_y": self.dpi}],
        })
        held = HeldInputRegistry()
        engine = VerifiedActionEngine(
            topology=topology, resolver=CoordinateResolver(), lease=self.lease, registry=held,
            target_guard=TargetGuard(active_window_fn=self.active_window, hit_test_fn=self.hit_test),
            verify_fn=_action_engine_verify_fn, clock=lambda: self.now, sleep_fn=self.sleep,
        )
        backends = {"active_window": self.active_window, "hit_test": self.hit_test, "windows": self,
                    "display_topology": topology, "input": self, "input_registry": held,
                    "control_lease": self.lease, "action_engine": engine, "sleep": self.sleep}
        context = ToolContext(policy=self.policy, config={}, backends=backends)
        target = FrameTarget(backends, lambda region: self.capture(region=region))
        frame = target.observe(self.window["hwnd"], None)
        return CheckedAction(context, target, frame, self.token, 1000,
                             {"input_sent": False, "last_confirmed_step": "none", "effect_verified": False})


@pytest.mark.parametrize("mode", ["strict", "relaxed"])
@pytest.mark.parametrize("gesture,duration,stage", [
    ("button", 0, "post_input"), ("ctrl_t", 0, "post_input"), ("ctrl_t", 60, "during_input"),
])
def test_browser_tab_change_preserves_delivery_without_claiming_effect(mode, gesture, duration, stage):
    desktop = BrowserDesktop()

    async def scenario(observe, call):
        args = desktop.args(await observe(), mode)
        if gesture == "button":
            result, _ = await call("act_checked", **args, x=10, y=10, effect=EFFECT)
            assert desktop.events == [("click", (-30, 10))]
        else:
            result, _ = await call("keypress_checked", **args, guard=GUARD, key="t",
                                   modifiers=["ctrl"], duration_ms=duration)
            assert desktop.events[:2] == [("key_down", "ctrl"), ("key_down", "t")]
            assert sorted(desktop.events[2:]) == [("key_up", "ctrl"), ("key_up", "t")]
        assert desktop.tab_count == 2
        assert result["error"] == "window_or_display_changed"
        data = result["data"]
        assert data["input_sent"] is True and data["effect_verified"] is False
        assert data["target_transition"] == {
            "from_hwnd": 10, "to_hwnd": 10, "stage": stage, "hwnd_changed": False,
            "title_changed": True, "focus_lost": False, "process_changed": False,
            "geometry_changed": False, "display_changed": False, "point_occluded": False,
        }
        assert "private-" not in json.dumps(data)

    run(desktop, scenario)


@pytest.mark.parametrize("change,flag", [("geometry", "geometry_changed"), ("display", "display_changed"),
                                         ("occluded", "point_occluded")])
def test_separate_geometry_display_and_point_occlusion(change, flag):
    desktop = BrowserDesktop(change)

    async def scenario(observe, call):
        args = desktop.args(await observe(), "relaxed")
        result, _ = await call("keypress_checked", **args, guard=GUARD, key="t", duration_ms=0)
        assert desktop.events == [("key_down", "t"), ("key_up", "t")]
        assert result["data"]["input_sent"] is True
        detail = result["data"]["target_transition"]
        assert {k for k, v in detail.items() if v is True} == {flag}

    run(desktop, scenario)


def test_dialog_round_trip_needs_fresh_frame_and_rejects_foreign_foreground():
    desktop = BrowserDesktop("open")

    async def scenario(observe, call):
        parent, spare = [await observe() for _ in range(2)]
        for source, source_hwnd, dest_hwnd in [(parent, 10, 11), (None, 11, 10)]:
            if source is None:
                dialog, _ = await call("observe", hwnd=11)
                source = dialog["data"]
                desktop.transition = "decline"
            result, _ = await call("act_checked", **desktop.args(source), x=10, y=10, effect=EFFECT,
                                   effect_space="window")
            assert result["error"] == "target_mismatch"
            assert result["data"]["input_sent"] and not result["data"]["effect_verified"]
            detail = result["data"]["target_transition"]
            assert (detail["from_hwnd"], detail["to_hwnd"], detail["stage"]) == (source_hwnd, dest_hwnd, "post_input")
            assert detail["focus_lost"] and detail["hwnd_changed"] and not detail["process_changed"]
            assert "private-" not in json.dumps(result)
        stale, _ = await call("act_checked", **desktop.args(spare), x=10, y=10, effect=EFFECT)
        assert stale["error"] == "stale_frame" and not stale["data"]["input_sent"]
        assert desktop.declined == 1
        assert desktop.events == [("click", (-30, 10))] * 2

        desktop.window = desktop.dialog.copy()
        dialog, _ = await call("observe", hwnd=11)
        desktop.window = desktop.foreign.copy()
        refused, _ = await call("act_checked", **desktop.args(dialog["data"], "relaxed"),
                                x=10, y=10, effect=EFFECT)
        assert refused["error"] == "target_mismatch" and not refused["data"]["input_sent"]
        detail = refused["data"]["target_transition"]
        assert detail["stage"] == "preflight" and detail["to_hwnd"] == 12 and detail["process_changed"]
        assert len(desktop.events) == 2

    run(desktop, scenario)


@pytest.mark.parametrize("transition,expected", [("tab", "verified"), ("title_only", "mismatch"),
                                                  ("foreign", "unknown"), ("race", "unknown"),
                                                  ("wrong_pid", "unknown")])
def test_explicit_destination_state_is_checked_on_fresh_pixels_without_input(transition, expected):
    desktop = BrowserDesktop("tab" if transition in {"race", "wrong_pid"} else transition)
    try:
        with desktop.lease.operation():
            op = desktop.action()
            region = Rectangle(**GUARD)
            with pytest.raises(FrameRefusal, match="window_or_display_changed|target_mismatch"):
                gestures.keypress(op, "t", ["ctrl"], 0, region, "strict")
            before = desktop.events.copy()
            captures = desktop.captures
            desktop.capture_race = transition == "race"
            op.verify_transition(hwnd=10, pid=52 if transition == "wrong_pid" else 51, region=region,
                                 matches=lambda pixels: int(pixels[0, 1, 0]) == 123)
            assert op.data["transition_verification"]["status"] == expected
            assert desktop.captures - captures == int(transition not in {"foreign", "wrong_pid"})
            assert op.data["input_sent"] and not op.data["effect_verified"]
            assert op.last is None and desktop.events == before
            assert sum(event == ("key_down", "t") for event in desktop.events) == 1
    finally:
        desktop.lease.close()


def test_explicit_dialog_state_checks_both_directions_without_issuing_frames():
    desktop = BrowserDesktop("open")
    try:
        with desktop.lease.operation():
            for hwnd, marker in [(11, 200), (10, 50)]:
                op = desktop.action()
                region = Rectangle(**GUARD)
                with pytest.raises(FrameRefusal, match="target_mismatch"):
                    op.point_input((10, 10), region, "strict", effect=Rectangle(**EFFECT), click=True)
                op.verify_transition(hwnd=hwnd, pid=51, region=region,
                                     matches=lambda pixels: int(pixels[0, 0, 0]) == marker)
                assert op.data["transition_verification"] == {"status": "verified", "hwnd": hwnd}
                assert op.last is None and not op.data["effect_verified"]
                desktop.transition = "decline"
            assert desktop.events == [("click", (-30, 10))] * 2
    finally:
        desktop.lease.close()
