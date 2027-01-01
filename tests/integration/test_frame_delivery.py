"""Post-input frames and image projections on the in-memory desktop."""

from base64 import b64decode
from io import BytesIO

import numpy as np
from PIL import Image

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import GUARD, rect, run


def _pixels(images):
    with Image.open(BytesIO(b64decode(images[0].data))) as image:
        return np.array(image)


def test_action_captures_named_crops_after_settling_and_supplies_a_one_shot_frame():
    class Deferred(GestureDesktop):
        def sleep(self, seconds):
            super().sleep(seconds)
            if self.now >= 0.1:
                self.pixels[8:12, 24:28] = 199

    desktop = Deferred()

    async def scenario(observe, call):
        before = await observe(region=rect(2, 3, 10, 10))
        options = dict(key="esc", duration_ms=0)
        result, images = await call(
            "keypress_checked", **desktop.args(before), **options, settle_ms=100,
            return_regions=[{"id": "counter", **rect(24, 8)}, {"id": "header", **rect(0, 0, 2, 3)}],
        )
        receipt = result["data"]
        assert result["status"] == "ok", result
        assert receipt["input_sent"] is True and receipt["effect_verified"] is False
        assert receipt["origin"] == [-40, 0]
        assert receipt["regions"][0]["frame_origin"] == [24, 8]
        assert receipt["regions"][0]["origin"] == [-16, 8]
        sheet = _pixels(images)
        assert sheet.shape == (7, 4, 3)
        np.testing.assert_array_equal(sheet[:4], 199)
        np.testing.assert_array_equal(sheet[4:], 0)
        assert "image_ref" not in receipt  # No reference to the unrequested intervening pixels.
        replay, _ = await call("keypress_checked", **desktop.args(before), **options)
        assert replay["error"] == "stale_frame"
        next_, _ = await call("keypress_checked", **desktop.args(receipt), **options)
        assert next_["status"] == "ok", next_
        assert desktop.events == [("key_down", "esc"), ("key_up", "esc")] * 2

    run(desktop, scenario)


def test_settle_losing_focus_keeps_delivery_separate_from_capture_failure():
    desktop = GestureDesktop("focus_loss")

    async def scenario(observe, call):
        frame = await observe()
        result, _ = await call("keypress_checked", **desktop.args(frame), key="esc", duration_ms=0, settle_ms=100)
        assert result["data"]["input_sent"] is True
        assert result["data"]["effect_verified"] is False
        assert result["data"]["result_frame_status"] == "target_mismatch"
        assert "frame_id" not in result["data"]
        assert desktop.events == [("key_down", "esc"), ("key_up", "esc")]

    run(desktop, scenario)


def test_implicit_id_only_refusal_identifies_whole_capture_and_exact_delta():
    desktop = GestureDesktop()
    desktop.pixels[2, 2] = (255, 0, 0)

    async def scenario(_, call):
        frame, _ = await call("observe", hwnd=10, capture_mode="id_only")
        desktop.pixels[2, 2] = (0, 1, 0)
        desktop.pixels[18, 30] = 2
        result, _ = await call("keypress_checked", **desktop.args(frame["data"], "strict"), key="esc")
        assert result["error"] == "guard_changed"
        assert result["data"]["input_sent"] is False and not desktop.events
        assert desktop.captures == 2  # Observation and one preflight capture, no retry.
        detail = result["data"]["guard_check"]
        assert detail["stage"] == "preflight"
        assert detail["source"] == "whole_capture"
        assert detail["region"] == rect(0, 0, 40, 24)
        assert detail["changed_pixels"] == 2 and detail["total_pixels"] == 40 * 24
        assert detail["changed_ratio"] == 2 / (40 * 24)
        assert detail["max_channel_delta"] == 255
        assert "guard_regions" in detail["guidance"] and "observe.region" in detail["guidance"]
        assert "candidate_guard_region" not in detail

    run(desktop, scenario)


def test_relaxed_id_only_warns_on_animation_but_still_enforces_landmarks_and_cursor():
    desktop = GestureDesktop()

    async def scenario(_, call):
        for change in ("animation", "landmark", "cursor"):
            guards = [GUARD] if change == "landmark" else None
            frame, _ = await call("observe", hwnd=10, capture_mode="id_only", guard_regions=guards)
            desktop.pixels[1, 1] ^= 255
            if change == "cursor":
                desktop.cursor = (-38, 2)
            result, _ = await call("keypress_checked", **desktop.args(frame["data"], "relaxed"),
                                   key="esc", duration_ms=0)
            if change == "animation":
                assert result["status"] == "ok"
                warning, = result["data"]["warnings"]
                assert warning["source"] == "whole_capture" and warning["changed_pixels"] == 1
            else:
                assert result["error"] == ("guard_changed" if change == "landmark" else "cursor_moved")
                assert not result["data"]["input_sent"]
            assert desktop.events == [("key_down", "esc"), ("key_up", "esc")]

    run(desktop, scenario)


def test_explicit_landmark_suggestion_requires_a_fresh_frame_and_stays_exact():
    desktop = GestureDesktop()
    landmark = rect(4, 2, 20, 20)
    desktop.pixels[10, 10] = (30, 40, 50)

    async def scenario(_, call):
        frame, _ = await call("observe", hwnd=10, capture_mode="id_only", guard_regions=[GUARD, landmark])
        desktop.pixels[6, 5] = 1
        original = desktop.args(frame["data"], "strict")
        refused, _ = await call("keypress_checked", **original, key="esc")
        assert refused["error"] == "guard_changed" and not desktop.events
        detail = refused["data"]["guard_check"]
        assert detail["guard_index"] == 1
        assert detail["source"] == "explicit_landmark"
        assert detail["region"] == landmark and detail["max_channel_delta"] == 1
        candidate = detail["candidate_guard_region"]
        assert candidate == rect(9, 7, 10, 10)

        replay, _ = await call("keypress_checked", **original, key="esc")
        assert replay["error"] == "stale_frame" and not desktop.events
        local, _ = await call("observe", hwnd=10, capture_mode="id_only", guard_regions=[GUARD, candidate])
        desktop.pixels[6, 5] = 2
        desktop.pixels[20, 30] = 100
        result, _ = await call("keypress_checked", **desktop.args(local["data"], "strict"), key="esc", id_only=True)
        assert result["status"] == "ok", result

        desktop.pixels[10, 10, 2] += 1
        refused, _ = await call("keypress_checked", **desktop.args(result["data"]), key="esc")
        assert refused["error"] == "guard_changed"
        assert refused["data"]["input_sent"] is False
        assert "candidate_guard_region" not in refused["data"]["guard_check"]
        assert desktop.events == [("key_down", "esc"), ("key_up", "esc")]

    run(desktop, scenario)


def test_id_only_frame_rejects_panel_change_even_with_local_guard_disabled():
    desktop = GestureDesktop()

    async def scenario(_, call):
        frame, images = await call("observe", hwnd=10, capture_mode="id_only", guard_regions=[GUARD])
        assert not any(image.type == "image" for image in images)
        desktop.pixels[1, 1] = 202
        result, _ = await call("keypress_checked", **desktop.args(frame["data"]), key="esc")
        assert result["error"] == "guard_changed"
        assert not desktop.events
        desktop.pixels[1, 1] = 0
        replay, _ = await call("keypress_checked", **desktop.args(frame["data"]), key="esc")
        assert replay["error"] == "stale_frame"

    run(desktop, scenario)


def test_explicit_landmarks_survive_result_frame_without_enabling_local_guards():
    desktop = GestureDesktop()

    async def scenario(_, call):
        frame, _ = await call("observe", hwnd=10, capture_mode="id_only", guard_regions=[GUARD])
        args = dict(key="esc", duration_ms=0, guard=rect(12, 8), id_only=True)
        result, _ = await call("keypress_checked", **desktop.args(frame["data"]), **args)
        desktop.pixels[9, 13] = 202
        next_result, _ = await call("keypress_checked", **desktop.args(result["data"]), **args)
        assert next_result["status"] == "ok"
        desktop.pixels[1, 1] = 202
        refused, _ = await call("keypress_checked", **desktop.args(next_result["data"]), **args)
        assert refused["error"] == "guard_changed" and not refused["data"]["input_sent"]
        assert desktop.events == [("key_down", "esc"), ("key_up", "esc")] * 2

    run(desktop, scenario)


def test_post_action_id_only_is_a_fresh_frame_without_pixels():
    desktop = GestureDesktop()

    async def scenario(observe, call):
        initial = await observe()
        options = dict(key="esc", duration_ms=0, guard=GUARD)
        first, images = await call("keypress_checked", **desktop.args(initial), **options, id_only=True)
        receipt = first["data"]
        assert receipt["result_frame_status"] == "captured"
        assert receipt["frame_id"] != initial["frame_id"]
        assert not any(image.type == "image" for image in images)
        second, _ = await call("keypress_checked", **desktop.args(receipt), **options)
        assert second["status"] == "ok", second
        assert desktop.events == [("key_down", "esc"), ("key_up", "esc")] * 2

    run(desktop, scenario)


def test_delta_crops_a_stable_counter_and_flags_flicker():
    class Flicker(GestureDesktop):
        def sleep(self, seconds):
            super().sleep(seconds)
            self.pixels[1:5, 30:35] = 0

    desktop = Flicker()

    async def scenario(observe, call):
        baseline = await observe()
        desktop.pixels[10:12, 20:23] = 135
        desktop.pixels[1:5, 30:35] = 255
        result, images = await call("observe", hwnd=10, capture_mode="delta", padding=2,
                                    baseline_frame_id=baseline["image_ref"])
        assert result["data"]["motion_filtered"]
        assert result["data"]["delta_status"] == "changed"
        assert result["data"]["regions"][0]["frame_origin"] == [18, 8]
        assert images[0].mimeType == "image/png"
        crop = _pixels(images)
        assert crop.shape == (6, 7, 3)
        np.testing.assert_array_equal(crop[2:4, 2:5], 135)
        assert not crop[:2].any()
        desktop.pixels[1:3, 1:3] = 200
        too_many, images = await call("observe", hwnd=10, capture_mode="delta", padding=0, max_regions=1,
                                      baseline_frame_id=baseline["image_ref"])
        assert too_many["data"]["delta_status"] == "ambiguous_changes"
        np.testing.assert_array_equal(_pixels(images), desktop.pixels)

    run(desktop, scenario)


def test_delta_ignores_pointer_art_when_cursor_moves_between_samples():
    class Pointer(GestureDesktop):
        def sleep(self, seconds):
            super().sleep(seconds)
            self.pixels[1, 1] = 0
            self.pixels[2, 2] = 255
            self.cursor = (-38, 2)

    desktop = Pointer()
    desktop.pixels[1, 1] = 255

    async def scenario(_, call):
        await call("observe", hwnd=10)
        desktop.pixels[10:12, 35:38] = 135
        delta, images = await call("observe", hwnd=10, capture_mode="delta", padding=0)
        assert delta["data"]["cursor_filtered"]
        assert delta["data"]["delta_status"] == "changed"
        assert delta["data"]["regions"][0]["frame_origin"] == [35, 10]
        np.testing.assert_array_equal(_pixels(images), 135)

    run(desktop, scenario)


def test_overview_deduplicates_and_retains_original_but_never_authorizes_input():
    desktop = GestureDesktop()
    desktop.pixels = np.zeros((60, 1440, 3), dtype=np.uint8)
    desktop.pixels[4, 144] = (200, 33, 67)
    desktop.window["rect"] = rect(-40, 0, 1440, 60)

    async def scenario(_, call):
        first, images = await call("observe", hwnd=10, capture_mode="overview", image_format="webp")
        assert images[0].mimeType == "image/webp"
        assert _pixels(images).shape == (40, 960, 3)
        receipt = first["data"]
        assert receipt["image_scale_x"] == 2 / 3
        second, images = await call("observe", hwnd=10, capture_mode="overview", image_format="webp")
        assert second["data"]["same_as"] == receipt["image_ref"]
        assert not any(image.type == "image" for image in images)
        assert "frame_id" not in receipt and receipt["actionable"] is False
        assert "frame_id" not in second["data"]
        denied, _ = await call("keypress_checked", frame_id=receipt["image_ref"],
                               control_lease_token=desktop.token, key="esc", duration_ms=0)
        assert denied["error"] == "stale_frame" and not denied["data"]["input_sent"]
        original, images = await call("observe", hwnd=10, original_ref=receipt["image_ref"])
        assert original["data"]["historical"] and "frame_id" not in original["data"]
        assert original["data"]["actionable"] is False and not desktop.events
        assert images[0].mimeType == "image/png"
        np.testing.assert_array_equal(_pixels(images), desktop.pixels)
        frame, _ = await call("observe", hwnd=10)
        used, _ = await call("keypress_checked", **desktop.args(frame["data"]), key="esc", duration_ms=0)
        assert used["status"] == "ok", used
        assert desktop.events == [("key_down", "esc"), ("key_up", "esc")]

    run(desktop, scenario)
