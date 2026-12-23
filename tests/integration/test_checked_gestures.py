"""Public MCP gestures against a negative-origin desktop, without real input."""

import pytest

from tests.integration.test_checked_tools import Desktop, GUARD, rect, run
from winact_mcp.core.action_engine import ActionDeliveryError
from winact_mcp.state.control_state import ControlLeaseManager


class GestureDesktop(Desktop):
    def __init__(self, response="normal"):
        super().__init__()
        self.response = response
        self.captures = 0
        self.moves = []

    def capture(self, **kwargs):
        self.captures += 1
        return super().capture(**kwargs)

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        self.moves.append(self.cursor)
        if self.response == "highlight":
            self.pixels[y, x + 40] = 99

    def wheel_step(self, direction, modifiers):
        self.events.append((direction, modifiers, self.cursor))
        if self.response == "partial":
            raise ActionDeliveryError("INPUT_PARTIAL", requested=5, inserted=4, stage="wheel")
        self.pixels.fill(18)  # Wheel motion is allowed to change its own target.

    def key_down(self, key):
        self.events.append(("key_down", key))

    def key_up(self, key):
        self.events.append(("key_up", key))

    def set_text(self, text):
        self.events.append(("clipboard", text))

    def type_text(self, text):
        self.events.append(("unicode", text))
        if self.response == "backend_error":
            raise RuntimeError(text)

    def hotkey(self, *keys):
        super().hotkey(*keys)
        if self.response == "lost_selection":
            self.window["hwnd"] = 11

    def sleep(self, seconds):
        super().sleep(seconds)
        if self.response == "geometry":
            self.window["rect"]["left"] += 1
        elif self.response == "obstructed":
            self.obstruction = self.cursor
        elif self.response == "cursor":
            self.cursor = (-1, 20)

    def args(self, observation, mode="off"):
        return dict(frame_id=observation["frame_id"], guard_mode=mode, control_lease_token=self.token)


def test_horizontal_wheel_delivers_one_batch_per_notch_with_only_intervening_waits():
    desktop = GestureDesktop()

    async def scenario(observe, call):
        args = desktop.args(await observe(region=rect(2, 2, 36, 20)), "strict")
        result, _ = await call("scroll_checked", **args, x=8, y=8, direction="left", steps=3,
                               interval_ms=60, ctrl=True, shift=True)
        assert result["status"] == "ok", result
        assert desktop.events == [("left", ("ctrl", "shift"), (-30, 10))] * 3
        assert desktop.now == pytest.approx(0.12)

    run(desktop, scenario)


@pytest.mark.parametrize("response", ["focus_loss", "geometry", "cursor", "obstructed", "partial"])
def test_interrupted_scroll_does_not_repeat_or_continue(response):
    desktop = GestureDesktop(response)

    async def scenario(observe, call):
        result, _ = await call("scroll_checked", **desktop.args(await observe()), x=10, y=10,
                               direction="down", steps=4, interval_ms=100, ctrl=True, shift=True)
        assert result["status"] == "error", result
        expected = [("down", ("ctrl", "shift"), (-30, 10))]
        if response == "partial":
            # Four inserted events include the Shift release, not the Ctrl release.
            expected.append(("key_up", "ctrl"))
        assert desktop.events == expected
        assert desktop.captures == 1

    run(desktop, scenario)


@pytest.mark.parametrize("mode", ["strict", "relaxed", "off"])
def test_pointer_patch_rechecked_after_hover_and_off_never_captures(mode):
    desktop = GestureDesktop("highlight")

    async def scenario(observe, call):
        args = desktop.args(await observe(), mode)
        result, _ = await call("scroll_checked", **args, guard=GUARD, x=15, y=10, direction="up", steps=1)
        if mode == "strict":
            assert result["error"] == "guard_changed"
            assert desktop.events == []
        else:
            assert result["status"] == "ok", result
            assert desktop.events == [("up", (), (-25, 10))]
            if mode == "relaxed":
                assert result["data"]["warnings"][0]["changed_pixels"] == 1
            else:
                assert desktop.captures == 1

    run(desktop, scenario)


def test_chord_holds_then_releases_in_reverse_and_checks_explicit_keyboard_guard():
    desktop = GestureDesktop()

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        desktop.pixels[0, 0] = 1
        result, _ = await call("keypress_checked", **args, guard=GUARD, key="G")
        assert result["error"] == "guard_changed" and not desktop.events
        result, _ = await call("keypress_checked", **desktop.args(await observe()), key="P",
                               modifiers=["ctrl", "shift"], duration_ms=60)
        assert result["status"] == "ok", result
        assert desktop.now == pytest.approx(0.06)
        assert desktop.events == [("key_down", "ctrl"), ("key_down", "shift"), ("key_down", "p"),
                                  ("key_up", "p"), ("key_up", "shift"), ("key_up", "ctrl")]

    run(desktop, scenario)


@pytest.mark.parametrize("tool,args,expected", [
    ("keypress_checked", {"key": "p"}, [("key_down", "p"), ("key_up", "p")]),
    ("drag_checked", {"start": {"x": 4, "y": 8}, "end": {"x": 28, "y": 8}, "duration_ms": 0},
     [("down", (-36, 8)), ("up", (-12, 8))]),
])
@pytest.mark.parametrize("change,mode,error", [
    ("pixel", "off", None), ("pixel", "strict", "guard_changed"),
    ("cursor", "off", "cursor_moved"), ("focus", "off", "target_mismatch"),
    ("lease", "off", "control_lease_required"),
])
def test_id_only_frame_guard_mode_preserves_nonpixel_checks(tool, args, expected, change, mode, error):
    desktop = GestureDesktop()

    async def scenario(observe, call):
        frame, _ = await call("observe", hwnd=10, capture_mode="id_only")
        if change == "pixel":
            desktop.pixels[0, 0] = 99
        elif change == "cursor":
            desktop.cursor = (-38, 2)
        elif change == "focus":
            desktop.window["hwnd"] += 1
        else:
            assert desktop.lease.release(token=desktop.token)["released"]
        result, _ = await call(tool, **desktop.args(frame["data"], mode), **args)
        assert result["status"] == ("ok" if error is None else "error")
        assert result.get("error") == error
        assert result["data"]["input_sent"] is (error is None)
        assert desktop.events == ([] if error else expected)
        if mode == "off":
            assert desktop.captures == 1

    run(desktop, scenario)


@pytest.mark.parametrize("response", ["focus_loss", "expired"])
def test_hold_interruption_releases_key_and_modifier_without_waiting_for_full_duration(response):
    desktop = GestureDesktop(response)
    if response == "expired":
        desktop.lease.close()
        desktop.lease = ControlLeaseManager(clock=lambda: desktop.now)
        desktop.token = desktop.lease.acquire(owner="test", ttl_ms=1000)["lease"]["token"]

    async def scenario(observe, call):
        result, _ = await call("keypress_checked", **desktop.args(await observe()), key="F7",
                               modifiers=["alt"], duration_ms=2000)
        assert result["error"] == ("target_mismatch" if response == "focus_loss" else "control_lease_expired")
        assert desktop.now < 2
        assert desktop.events[:2] == [("key_down", "alt"), ("key_down", "f7")]
        assert sorted(desktop.events[2:]) == [("key_up", "alt"), ("key_up", "f7")]

    run(desktop, scenario)


@pytest.mark.parametrize("response", ["normal", "backend_error", "lost_selection"])
def test_unicode_never_submits_or_echoes_text_even_on_error(response):
    desktop = GestureDesktop(response)
    text = "Кольцо с рубином +25% / Amethyst"

    async def scenario(observe, call):
        result, content = await call("type_text_checked", **desktop.args(await observe()), text=text,
                                     method="unicode", clear_first=True)
        assert text not in str((result, content)) and desktop.token not in str((result, content))
        assert result["status"] == ("ok" if response == "normal" else "error")
        expected = [("ctrl", "a")]
        if response != "lost_selection":
            expected.append(("unicode", text))
        assert desktop.events == expected

    run(desktop, scenario)


def test_clipboard_policy_precedes_selection_then_authorized_write_and_single_paste():
    desktop = GestureDesktop()
    text = "Лунный камень 3"

    async def scenario(observe, call):
        for force in (False, True):
            result, content = await call("type_text_checked", **desktop.args(await observe()), text=text,
                                         method="clipboard", clear_first=True, force=force)
            assert text not in str((result, content))
            if not force:
                assert result["error"] == "policy_denied" and not desktop.events
            else:
                assert result["status"] == "ok", result
                assert desktop.events == [("clipboard", text), ("ctrl", "a"), ("ctrl", "v")]

    run(desktop, scenario)


@pytest.mark.parametrize("response", ["normal", "focus_loss", "obstructed"])
def test_drag_tracks_intermediate_points_and_releases_on_target_change(response):
    desktop = GestureDesktop(response)

    async def scenario(observe, call):
        result, _ = await call("drag_checked", **desktop.args(await observe()), start={"x": 4, "y": 8},
                               end={"x": 28, "y": 8}, duration_ms=200, button="left")
        if response == "normal":
            assert result["status"] == "ok", result
            assert desktop.now == pytest.approx(0.2)
            assert any(-36 < x < -12 for x, y in desktop.moves if y == 8)
            assert desktop.events == [("down", (-36, 8)), ("up", (-12, 8))]
        else:
            assert result["error"] == "target_mismatch"
            assert desktop.events == [("down", (-36, 8)), ("up", (-36, 8))]
        assert desktop.captures == 1

    run(desktop, scenario)
