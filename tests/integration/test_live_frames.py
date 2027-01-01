"""Public checked calls against several independent observations of one window."""

from types import SimpleNamespace

import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import Desktop, GUARD, MOVE, rect, run
from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.core import frame_target
from winact_mcp.state import frames
from winact_mcp.tools import checked_images


async def press(call, desktop, observation, **options):
    result, _ = await call("keypress_checked", **desktop.args(observation, "strict"),
                           guard=GUARD, key="esc", **options)
    return result


def test_latest_four_can_be_spent_out_of_order_but_never_replayed():
    desktop = GestureDesktop()

    async def scenario(observe, call):
        oldest, *live = [await observe() for _ in range(5)]
        assert (await press(call, desktop, oldest))["error"] == "stale_frame"
        first = await press(call, desktop, live[2], return_frame=True)
        assert first["status"] == "ok", first
        assert (await press(call, desktop, live[2]))["error"] == "stale_frame"
        for frame in (live[0], live[3], first["data"], live[1]):
            assert (await press(call, desktop, frame))["status"] == "ok"
        assert desktop.events == [("key_down", "esc"), ("key_up", "esc")] * 5

    run(desktop, scenario)


def test_older_crop_keeps_its_own_origin_pixels_and_cursor():
    desktop = GestureDesktop()

    async def scenario(observe, call):
        crop = await observe(region=rect(8, 4, 10, 10))
        desktop.pixels[4, 8] = 200
        before_move = await observe()
        changed = await press(call, desktop, crop)
        assert changed["error"] == "guard_changed"
        assert (await press(call, desktop, crop))["error"] == "stale_frame"
        desktop.cursor = (-37, 7)
        after_move = await observe()
        assert (await press(call, desktop, before_move))["error"] == "cursor_moved"
        assert not desktop.events
        assert (await press(call, desktop, after_move))["status"] == "ok"

    run(desktop, scenario)


@pytest.mark.parametrize("change", ["hwnd", "process_id", "title", "bounds", "dpi"])
def test_observed_window_change_permanently_retires_older_ids(change):
    desktop = GestureDesktop()

    async def scenario(observe, call):
        old = await observe()
        original = desktop.window.copy()
        if change == "bounds":
            desktop.window["rect"] = rect(-40, 0, 39, 24)
        elif change == "dpi":
            desktop.dpi += 24
        elif change == "title":
            desktop.window["title"] = "Other"
        else:
            desktop.window[change] += 1
        new, _ = await call("observe", hwnd=desktop.window["hwnd"])
        assert new["status"] == "ok", new
        desktop.window = original
        desktop.dpi = 96
        rejected = await press(call, desktop, old)
        assert rejected["error"] == "stale_frame"
        assert rejected["data"]["frame_invalid_reason"] == "window_or_display_changed"
        assert not desktop.events

    run(desktop, scenario)


def test_shorter_lifetime_does_not_extend_on_new_observe_or_evict_a_live_frame(monkeypatch):
    now = 0
    clock = SimpleNamespace(monotonic=lambda: now)
    monkeypatch.setattr(frame_target, "time", clock)
    monkeypatch.setattr(frames, "time", clock)
    desktop = GestureDesktop()

    async def scenario(observe, call):
        nonlocal now
        oldest = await observe(ttl_seconds=90)
        short = await observe(ttl_seconds=10)
        await observe()
        now = 9
        await observe()
        now = 10
        await observe()
        assert (await press(call, desktop, short))["error"] == "stale_frame"
        assert (await press(call, desktop, oldest))["status"] == "ok"

    run(desktop, scenario)


def test_byte_limit_counts_the_capture_retained_by_an_rgb_view(monkeypatch):
    class RgbaDesktop(GestureDesktop):
        def capture(self, *, region, **kwargs):
            stride = 4 * region.width
            return CaptureFrame("mss", region.width, region.height, stride, "RGBA8", bytes(stride * region.height))

    desktop = RgbaDesktop()
    # Room for two RGB images, but only one RGBA backing buffer.
    monkeypatch.setattr(frames, "_MAX_FRAME_BYTES", 2 * desktop.pixels.nbytes)

    async def scenario(observe, call):
        old = await observe()
        new = await observe()
        assert (await press(call, desktop, old))["error"] == "stale_frame"
        assert (await press(call, desktop, new))["status"] == "ok"

    run(desktop, scenario)


def test_image_encoding_failure_preserves_prior_evidence_but_focus_loss_does_not(monkeypatch):
    desktop = GestureDesktop()

    async def scenario(observe, call):
        first, second = await observe(), await observe()
        monkeypatch.setattr(checked_images, "_MAX_BINARY_BYTES", 1)
        failed, _ = await call("observe", hwnd=10, image_format="jpeg")
        assert failed["error"] == "image_unavailable"
        assert (await press(call, desktop, first))["status"] == "ok"
        desktop.window["hwnd"] = 11
        failed, _ = await call("observe", hwnd=10)
        assert failed["error"] == "target_mismatch"
        desktop.window["hwnd"] = 10
        assert (await press(call, desktop, second))["error"] == "stale_frame"

    run(desktop, scenario)


def test_pending_pickup_invalidates_every_other_observation():
    desktop = Desktop()
    desktop.response = "pickup"

    async def scenario(observe, call):
        spare, original = await observe(), await observe()
        picked, _ = await call("move_verified", frame_id=original["frame_id"], mode="pick", **MOVE)
        continuation = picked["data"]["continuation_id"]
        stale, _ = await call("move_verified", frame_id=spare["frame_id"], mode="pick", **MOVE)
        assert stale["error"] == "stale_frame"
        placed, _ = await call("move_verified", frame_id=continuation, mode="place", **MOVE)
        assert placed["data"]["last_confirmed_step"] == "placed", placed
        assert desktop.events == [("click", (-34, 10)), ("click", (-26, 10))]

    run(desktop, scenario, "inventory")
