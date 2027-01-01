"""Delivery, guard and effect evidence remain independent through the MCP reply."""

from base64 import b64decode
from io import BytesIO

import numpy as np
from PIL import Image

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import rect, run


def test_map_guard_names_the_changed_patch_and_returns_only_a_difference_mask():
    desktop = GestureDesktop("highlight")
    desktop.pixels[:] = [42, 19, 118]

    async def scenario(_, call):
        landmark = rect(1, 1, 4, 4)
        frame, _ = await call("observe", hwnd=10, region=rect(2, 3, 30, 18), capture_mode="id_only",
                              guard_regions=[landmark])
        observed, = frame["data"]["guard_regions"]
        assert observed["source"] == "explicit_landmark"
        assert observed["observed_region"]["window"] == rect(3, 4, 4, 4)
        result, images = await call("scroll_checked", **desktop.args(frame["data"], "strict"), x=15, y=10,
                                    direction="up", compact=True, id_only=True, image_format="jpeg")
        assert result["error"] == "guard_changed"
        receipt = result["data"]
        change = receipt["guard_check"]
        assert receipt["pointer_moved"] and not receipt["input_sent"] and not desktop.events
        assert change["stage"] == "preflight" and change["source"] == "action_point_patch"
        assert change["observed_region"] == change["checked_region"]
        assert change["checked_region"]["window"]["left"] == change["region"]["left"] + 2
        assert change["changed_pixels"] == change["changed_pixels_outside_landmarks"] == 1
        assert change["max_channel_delta"] == 80
        image, = images
        assert image.mimeType == "image/png"
        with Image.open(BytesIO(b64decode(image.data))) as mask:
            assert set(np.asarray(mask).flat) == {0, 255}
            assert np.count_nonzero(mask) == 1

    run(desktop, scenario)


def test_point_only_effect_warns_but_independent_window_effect_verifies_one_click():
    class CharacterSelection(GestureDesktop):
        def click(self, *args, **kwargs):
            super().click(*args, **kwargs)
            self.pixels[8:12, 24:28] += 64

    desktop = CharacterSelection()

    async def scenario(observe, call):
        options = dict(x=2, y=2, guard=rect(0, 0, 6, 6), timeout_ms=0)
        source = await observe(region=rect(2, 3, 8, 8))
        result, _ = await call("act_checked", frame_id=source["frame_id"], **options, effect=rect(2, 2, 1, 1))
        receipt = result["data"]
        assert result["error"] == "verification_failed"
        assert receipt["input_sent"] and not receipt["effect_verified"]
        assert receipt["effect_scope_warning"]["reason"] == "action_point_only"
        assert receipt["retry_guidance"] == "observe_outcome_before_any_further_input"
        assert len(desktop.events) == 1

        source = await observe(region=rect(2, 3, 8, 8))
        verified, _ = await call("act_checked", frame_id=source["frame_id"], **options,
                                 effect=rect(24, 8), effect_space="window")
        assert verified["data"]["effect_verified"] and "effect_scope_warning" not in verified["data"]
        assert len(desktop.events) == 2

    run(desktop, scenario)


def test_sequence_stops_on_focus_change_and_recovers_delivery_receipt_by_frame_id():
    class FocusChange(GestureDesktop):
        name = "sendinput"

        def click(self, *args, **kwargs):
            super().click(*args, **kwargs)
            self.window.update(hwnd=20, process_id=52, title="Search")

    desktop = FocusChange()

    async def scenario(observe, call):
        frame = await observe()
        result, _ = await call("action_sequence", **desktop.args(frame, "strict"), stop_on_error=False,
                               actions=[{"type": "click", "x": 4, "y": 4}, {"type": "click", "x": 5, "y": 5}])
        assert result["error"] == "target_mismatch"
        receipt = result["data"]
        assert receipt["stopped_step"] == 0 and receipt["stopped_at"] == "post_input"
        step, = receipt["steps"]
        assert step["input_sent"] and step["last_confirmed_step"] == "input_sent"
        assert step["confirmed_input_events"] == 2 and not step["effect_verified"]
        assert step["window_before"] == {"hwnd": 10, "process_id": 51}
        assert step["window_after"] == {"hwnd": 20, "process_id": 52}
        assert step["transition_outcome"] == "focus_lost"
        assert desktop.events == [("click", (-36, 4))]

        recovered, _ = await call("operation_status", frame_id=frame["frame_id"], control_lease_token=desktop.token,
                                  include_steps=True)
        assert recovered["data"]["state"] == "sent_unverified"
        saved, = recovered["data"]["steps"]
        assert saved["confirmed_input_events"] == 2 and saved["window_after"]["hwnd"] == 20
        assert saved["transition_outcome"] == "focus_lost"
        assert "action_point" not in saved and "Search" not in str(recovered)

    run(desktop, scenario)


def test_uncertain_later_step_does_not_hide_a_confirmed_earlier_delivery():
    desktop = GestureDesktop("backend_error")

    async def scenario(observe, call):
        frame = await observe()
        result, _ = await call("action_sequence", **desktop.args(frame), stop_on_error=False, actions=[
            {"type": "click", "x": 4, "y": 4},
            {"type": "type_text", "text": "private text"},
            {"type": "click", "x": 5, "y": 5},
        ])
        receipt = result["data"]
        first, failed = receipt["steps"]
        assert first["input_sent"] is True and failed["input_sent"] is None
        assert receipt["input_sent"] is True
        assert receipt["last_confirmed_step"] == "step_0" and receipt["stopped_step"] == 1
        assert receipt["stopped_at"] == "during_input"
        assert receipt["retry_guidance"] == "observe_outcome_before_any_further_input"
        assert "private text" not in str(result)

    run(desktop, scenario)


def test_visual_blocker_can_refuse_input_without_changing_the_hit_test_recipient():
    class ClickThroughOverlay(GestureDesktop):
        blocker = False

        def point_obstruction(self, hwnd, *points):
            assert hwnd == 10
            return {"hwnd": 60, "process_id": 70, "title": "Private overlay"} if self.blocker else None

    desktop = ClickThroughOverlay()

    async def scenario(observe, call):
        options = dict(x=4, y=4, direction="up")
        frame = await observe()
        desktop.blocker = True
        refused, _ = await call("scroll_checked", **desktop.args(frame), **options)
        assert refused["error"] == "target_mismatch"
        receipt = refused["data"]
        assert receipt["input_sent"] is False and not desktop.events
        route = receipt["target_transition"]
        assert route["visual_blocker"] == {"hwnd": 60, "process_id": 70}
        assert route["recipient_issue"] == "point_visually_obscured" and route["focus_lost"] is False
        assert "Private overlay" not in str(refused)

        desktop.blocker = False
        sent, _ = await call("scroll_checked", **desktop.args(await observe()), **options)
        assert sent["data"]["input_sent"] is True and len(desktop.events) == 1

    run(desktop, scenario)
