"""Public MCP gestures against a negative-origin desktop, without real input."""

import asyncio
from contextlib import AsyncExitStack
from threading import Event

import pytest

from tests.integration.test_checked_tools import Desktop, GUARD, rect, run
from tests.unit.test_dual_lifecycle_regressions import call as transport_call, clients, start
from winact_mcp.core.action_engine import ActionDeliveryError
from winact_mcp.core.operation_cancel import operation_cancelled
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
                               end={"x": 28, "y": 8}, duration_ms=200, button="left",
                               modifier_lead_ms=500, modifier_tail_ms=500)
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


class DragDesktop(GestureDesktop):
    name = "sendinput"

    def move_to(self, x, y, duration):
        if self.response == "move_error" and self.events:
            raise RuntimeError("move failed")
        super().move_to(x, y, duration)
        self.events.append(("move", self.cursor))

    def key_down(self, key):
        super().key_down(key)
        if self.response == "guard_changed":
            self.pixels[0, 0] = 99

    def mouse_down(self, *, button):
        if self.response == "button_not_inserted":
            raise ActionDeliveryError("INPUT_BLOCKED_OR_UIPI", requested=1, inserted=0, stage="mouse_down")
        super().mouse_down(button=button)


_DRAG = {"start": {"x": 4, "y": 8}, "end": {"x": 28, "y": 8}}


@pytest.mark.parametrize("case", ["turn", "hud_changed", "obscured", "wrong_button", "overlap", "lost_focus"])
def test_camera_turn_keeps_hud_exact_and_checks_start_but_not_drop_pixels(case):
    desktop = DragDesktop()

    def move_rel(dx, dy, duration):
        desktop.events.append(("delta", dx, dy))
        if case == "lost_focus":
            desktop.window["hwnd"] = 99

    desktop.move_rel = move_rel

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        desktop.pixels[8, 28] ^= 127
        desktop.pixels[8, 4] ^= 32 if case == "obscured" else 1
        if case == "hud_changed":
            desktop.pixels[0, 0] ^= 1
        result, _ = await call("drag_checked", **args, **_DRAG, motion="camera", duration_ms=140,
                               button="left" if case == "wrong_button" else "right",
                               guard=rect(3, 6) if case == "overlap" else GUARD)
        if case not in ("turn", "lost_focus"):
            assert result["status"] == "error" and not desktop.events
            return
        events = [event[0] for event in desktop.events]
        assert events[:2] == ["move", "down"] and events[-1] == "up"
        assert events[2:-1] and set(events[2:-1]) == {"delta"}
        if case == "lost_focus":
            assert result["status"] == "error" and events.count("delta") == 1
        else:
            assert result["status"] == "ok", result
            assert result["data"]["drag"]["sent_delta"] == [24, 0]
        assert result["data"]["action_receipt"]["cleanup"]["remaining_count"] == 0

    run(desktop, scenario)


@pytest.mark.parametrize("case", ["walk", "lost_focus", "too_long", "non_camera"])
def test_camera_walk_holds_right_mouse_through_forward_step(case):
    desktop = DragDesktop()
    desktop.move_rel = lambda dx, dy, duration: desktop.events.append(("delta", dx, dy))
    press = desktop.key_down

    def key_down(key):
        press(key)
        if case == "lost_focus":
            desktop.window["hwnd"] = 99

    desktop.key_down = key_down

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        result, _ = await call("drag_checked", **args, **_DRAG, button="right", guard=GUARD,
                               motion="absolute" if case == "non_camera" else "camera",
                               duration_ms=150, forward_ms=4851 if case == "too_long" else 400)
        if case in ("too_long", "non_camera"):
            assert result["error"] == "invalid_camera_forward_duration" and not desktop.events
            return
        events = desktop.events
        assert events[1][0] == "down" and events[-4][0] == "delta"
        assert events[-3] == ("key_down", "w")
        assert ("key_up", "w") in events[-2:] and any(e[0] == "up" for e in events[-2:])
        assert result["data"]["action_receipt"]["cleanup"]["remaining_count"] == 0
        if case == "lost_focus":
            assert result["status"] == "error" and desktop.now < .3
        else:
            assert result["status"] == "ok" and events[-1][0] == "up"
            assert desktop.now == pytest.approx(.55)

    run(desktop, scenario)


@pytest.mark.parametrize("response", ["locked", "lost_focus", "guard_changed", "outside"])
def test_relative_drag_reports_counts_without_assuming_absolute_cursor(response):
    desktop = DragDesktop()

    def move_rel(dx, dy, duration):
        desktop.events.append(("delta", dx, dy))
        if response == "lost_focus":
            desktop.window["hwnd"] = 99
        elif response == "outside":
            desktop.cursor = (1, 1)

    desktop.move_rel = move_rel

    async def scenario(observe, call):
        args = desktop.args(await observe(), "strict")
        if response == "guard_changed":
            desktop.pixels[8, 5] ^= 1
        result, _ = await call("drag_checked", **args, **_DRAG, motion="relative",
                               guard=rect(2, 5, 8, 8), duration_ms=100)
        if response == "guard_changed":
            assert result["error"] == "guard_changed" and not desktop.events
            return
        deltas = [event[1:] for event in desktop.events if event[0] == "delta"]
        assert [e[0] for e in desktop.events].count("up") == 1
        if response == "locked":
            assert result["status"] == "ok", result
            assert sum(x for x, _ in deltas) == 24 and desktop.cursor == (-36, 8)
            assert result["data"]["drag"]["sent_delta"] == [24, 0]
            assert result["data"]["drag"]["released"]
        else:
            assert result["status"] == "error" and len(deltas) == 1, result
            assert result["data"]["action_receipt"]["cleanup"]["remaining_count"] == 0

    run(desktop, scenario)


@pytest.mark.parametrize("transport,profile", [(0, "full"), (1, "poe2")], ids=["http", "sse"])
@pytest.mark.parametrize("edge", ["lead", "move", "tail"])
def test_alt_drag_over_dual_server_and_stopped_from_other_transport(monkeypatch, transport, profile, edge):
    desktop = DragDesktop()
    pressed = Event()
    interrupt = Event()

    def sleep_until_stopped(seconds):
        if not interrupt.is_set():
            desktop.sleep(seconds)
            return
        cancelled = operation_cancelled.get()
        assert cancelled is not None
        pressed.set()
        assert cancelled.wait(2)

    async def scenario():
        context = desktop.context()
        context.backends["sleep"] = sleep_until_stopped
        extensions = frozenset({"checked"}) if profile == "full" else frozenset()
        server, servers = start(monkeypatch, context, enabled_extensions=extensions, tool_profile=profile)

        async def exercise():
            async with AsyncExitStack() as stack:
                peers = await clients(servers, stack)
                dragger, other = peers[transport], peers[1 - transport]
                frame = (await transport_call(dragger, "observe", {"hwnd": 10}))["data"]
                args = {**desktop.args(frame, "strict"), **_DRAG, "modifiers": ["Alt"]}
                result = await transport_call(dragger, "drag_checked", {**args, "duration_ms": 0})
                assert result["status"] == "ok", result
                assert desktop.now == pytest.approx(0.2)
                assert desktop.events == [
                    ("move", (-36, 8)), ("key_down", "alt"), ("down", (-36, 8)),
                    ("move", (-12, 8)), ("up", (-12, 8)), ("key_up", "alt"),
                ]

                frame = (await transport_call(dragger, "observe", {"hwnd": 10}))["data"]
                desktop.events.clear()
                interrupt.set()
                pending = asyncio.create_task(transport_call(dragger, "drag_checked", {
                    **args, "frame_id": frame["frame_id"],
                    "duration_ms": 5000 if edge == "move" else 0,
                    "modifier_lead_ms": 500 if edge == "lead" else 0,
                    "modifier_tail_ms": 500 if edge == "tail" else 0,
                }))
                try:
                    assert await asyncio.to_thread(pressed.wait, 2)
                    tap = await transport_call(other, "tap", {"key": "alt"})
                    assert tap["error"] == "desktop_busy"
                    stop = await transport_call(other, "stop_all_input", {"release_common": False})
                    assert stop["data"]["status"] == "released"
                    assert (await pending)["error"] == "cancelled"
                finally:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                mouse = {
                    "lead": [],
                    "move": [("down", (-36, 8)), ("up", (-36, 8))],
                    "tail": [("down", (-36, 8)), ("move", (-12, 8)), ("up", (-12, 8))],
                }[edge]
                assert desktop.events == [("move", (-36, 8)), ("key_down", "alt"), *mouse, ("key_up", "alt")]

        try:
            await asyncio.to_thread(lambda: asyncio.run(exercise()))
        finally:
            server.cancel()
            await asyncio.gather(server, return_exceptions=True)

    asyncio.run(scenario())


@pytest.mark.parametrize("response,error,mouse_pressed", [
    ("move_error", "input_backend_error", True),
    ("focus_loss", "target_mismatch", True),
    ("expired", "control_lease_expired", True),
    ("guard_changed", "guard_changed", False),
    ("button_not_inserted", "input_blocked_or_uipi", False),
])
def test_interrupted_alt_drag_releases_only_tracked_inputs(response, error, mouse_pressed):
    desktop = DragDesktop(response)
    if response == "expired":
        desktop.lease.close()
        desktop.lease = ControlLeaseManager(clock=lambda: desktop.now)
        desktop.token = desktop.lease.acquire(owner="test", ttl_ms=1000)["lease"]["token"]

    async def scenario(observe, call):
        result, _ = await call("drag_checked", **desktop.args(await observe(), "strict"), **_DRAG,
                               modifiers=["alt"], duration_ms=2000, guard=rect(0, 0, 2, 2),
                               modifier_lead_ms=0)
        assert result["error"] == error, result
        assert result["data"]["input_sent"] is True
        assert result["data"]["action_receipt"]["cleanup"]["remaining_count"] == 0
        events = [event for event in desktop.events if event[0] != "move"]
        mouse = [("down", (-36, 8)), ("up", desktop.cursor)] if mouse_pressed else []
        assert events == [("key_down", "alt"), *mouse, ("key_up", "alt")]

    run(desktop, scenario)


@pytest.mark.parametrize("timing,lead,tail", [({}, 0.1, 0.1), (
    {"modifier_lead_ms": 25, "modifier_tail_ms": 170}, 0.025, 0.170,
), ({"modifier_lead_ms": 0, "modifier_tail_ms": 0}, 0, 0)])
def test_modifier_edges_allow_frame_polling_without_changing_move_duration(timing, lead, tail):
    desktop = DragDesktop()
    times = {}

    def record(method, event):
        def tracked(*args, **kwargs):
            times[event] = desktop.now
            method(*args, **kwargs)
        return tracked

    desktop.key_down = record(desktop.key_down, "alt_down")
    desktop.mouse_down = record(desktop.mouse_down, "button_down")
    desktop.mouse_up = record(desktop.mouse_up, "button_up")
    desktop.key_up = record(desktop.key_up, "alt_up")

    async def scenario(observe, call):
        result, _ = await call("drag_checked", **desktop.args(await observe(), "strict"), **_DRAG,
                               modifiers=["alt"], duration_ms=400, **timing)
        assert result["status"] == "ok", result
        assert times == pytest.approx({
            "alt_down": 0, "button_down": lead, "button_up": lead + 0.4, "alt_up": lead + 0.4 + tail,
        })

    run(desktop, scenario)


@pytest.mark.parametrize("edge,last_event", [("lead", "key_down"), ("tail", "up")])
def test_focus_loss_at_edge_does_not_finish_wait_or_repeat_mouse_up(edge, last_event):
    desktop = DragDesktop()
    sleep = desktop.sleep

    def interrupt(seconds):
        sleep(seconds)
        if desktop.events[-1][0] == last_event:
            desktop.window["hwnd"] = 11

    desktop.sleep = interrupt

    async def scenario(observe, call):
        result, _ = await call("drag_checked", **desktop.args(await observe()), **_DRAG,
                               modifiers=["alt"], duration_ms=0,
                               modifier_lead_ms=500, modifier_tail_ms=500)
        assert result["error"] == "target_mismatch", result
        assert result["data"]["input_sent"] is True
        assert result["data"]["action_receipt"]["cleanup"]["remaining_count"] == 0
        assert desktop.now == pytest.approx(0.05 if edge == "lead" else 0.55)
        mouse = ["down", "move", "up"] if edge == "tail" else []
        assert [event[0] for event in desktop.events] == ["move", "key_down", *mouse, "key_up"]

    run(desktop, scenario)


@pytest.mark.parametrize("backend,modifiers,error", [
    ("sendinput", ["alt", "ALT"], "duplicate_modifier"),
    ("sendinput", ["f1"], "unsupported_modifier"),
    ("pyautogui", ["alt"], "sendinput_required"),
])
def test_invalid_alt_drag_refused_before_pointer_or_input(backend, modifiers, error):
    desktop = DragDesktop()
    desktop.name = backend

    async def scenario(observe, call):
        result, _ = await call("drag_checked", **desktop.args(await observe()), **_DRAG, modifiers=modifiers)
        assert result["error"] == error, result
        assert result["data"]["input_sent"] is False
        assert desktop.events == []

    run(desktop, scenario)
