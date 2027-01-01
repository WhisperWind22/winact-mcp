"""Native action geometry, bounded comparisons and read-only overview IDs."""

from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_gestures import GestureDesktop
from tests.integration.test_checked_tools import GUARD, rect, run
from tests.integration.test_frame_delivery import _pixels
from winact_mcp.core import frame_images, frame_target
from winact_mcp.state import frames
from winact_mcp.tools import checked, checked_images


class CounterDesktop(GestureDesktop):
    def regions_unoccluded(self, hwnd, regions):
        return True

    def click(self, x, y, **kwargs):
        super().click(x, y, **kwargs)
        self.pixels[8:12, 24:28] = (32, 110, 218)


@pytest.mark.parametrize("space", ["frame", "window"])
def test_native_point_effect_and_ttl_use_the_cropped_frame(space, monkeypatch):
    desktop = CounterDesktop()
    clock = SimpleNamespace(now=0.0)
    clock.monotonic = lambda: clock.now
    for module in (checked, checked_images, frames, frame_target):
        monkeypatch.setattr(module, "time", clock)

    async def scenario(observe, call):
        observation = await observe(region=rect(4, 5, 28, 16), ttl_seconds=1)
        assert observation["origin"] == [-36, 5]
        assert observation["region_in_window"] == rect(4, 5, 28, 16)
        assert observation["expires_in_ms"] == 1000
        clock.now = 0.25
        effect = rect(20, 3) if space == "frame" else rect(24, 8)
        result, _ = await call("act_checked", **desktop.args(observation, "strict"), x=10, y=9,
                               effect=effect, effect_space=space, timeout_ms=0)
        assert result["status"] == "ok", result
        data = result["data"]
        assert data["action_point"] == {"frame": [10, 9], "window": [14, 14], "screen": [-26, 14]}
        assert data["effect_coordinates"] == {"frame": rect(20, 3), "window": rect(24, 8), "screen": rect(-16, 8)}
        assert data["source_expires_in_ms"] == 750
        assert data["effect_verified"] and desktop.events == [("click", (-26, 14))]

        expired = await observe(region=rect(4, 5, 28, 16), ttl_seconds=1)
        clock.now = 1.25
        result, _ = await call("act_checked", **desktop.args(expired, "strict"), x=10, y=9,
                               effect=effect, effect_space=space)
        assert result["error"] == "stale_frame" and result["data"]["source_expires_in_ms"] == 0
        assert desktop.events == [("click", (-26, 14))]

    run(desktop, scenario)


@pytest.mark.parametrize("x,y,space,effect,regions,error", [
    (28, 9, "frame", rect(20, 3), None, "outside_frame"),
    (10, 16, "frame", rect(20, 3), None, "outside_frame"),
    (10, 9, "frame", rect(26, 3), None, "outside_frame"),
    (10, 9, "window", rect(38, 8), None, "outside_window"),
    (10, 9, "window", rect(24, 8), [{"id": "bad", **rect(38, 8)}], "outside_window"),
])
def test_invalid_native_points_and_regions_are_refused_before_pointer_move(x, y, space, effect, regions, error):
    desktop = CounterDesktop()

    async def scenario(observe, call):
        observation = await observe(region=rect(4, 5, 28, 16))
        result, _ = await call("act_checked", **desktop.args(observation, "strict"), x=x, y=y,
                               effect=effect, effect_space=space, return_regions=regions)
        assert result["error"] == error and result["data"]["input_sent"] is False
        assert not desktop.events and not desktop.moves

    run(desktop, scenario)


@pytest.mark.parametrize("comparable", [True, False])
def test_compact_named_pair_agrees_with_pixels_and_operation_receipt(comparable):
    desktop = CounterDesktop()
    desktop.pixels[8:12, 24:28] = 15
    desktop.pixels[6:9, 6:8] = 88

    async def scenario(observe, call):
        before = await observe(region=rect(4, 5, 24 if comparable else 16, 12))
        result, images = await call(
            "act_checked", **desktop.args(before, "strict"), x=10, y=9, compact=True,
            effect=rect(24, 8), effect_space="window", compare_regions=True, timeout_ms=0,
            return_regions=[{"id": "counter", **rect(24, 8)}, {"id": "header", **rect(6, 6, 2, 3)}],
        )
        assert result["status"] == "ok", result
        data = result["data"]
        assert data["effect_verified"] and data["input_sent"] and "action_receipt" not in data
        assert data["result_frame_status"] == "captured" and data["frame_id"] != before["frame_id"]
        pair = data["evidence_pair"]
        assert pair["operation_id"] == data["operation_id"]
        receipt, _ = await call("operation_status", frame_id=before["frame_id"], control_lease_token=desktop.token)
        assert {key: receipt["data"][key] for key in ("operation_id", "effect_verified", "input_sent")} == {
            key: data[key] for key in ("operation_id", "effect_verified", "input_sent")
        }
        if comparable:
            assert pair["status"] == "captured" and not pair["actionable"]
            rows = pair["regions"]
            assert [row["id"] for row in rows] == ["counter", "header"]
            assert rows[0]["origin"] == [-16, 8] and rows[0]["window_origin"] == [24, 8]
            assert rows[0]["before"] == {"frame_origin": [20, 3], "sheet": rect(0, 0)}
            assert rows[0]["after"] == {"frame_origin": [20, 3], "sheet": rect(4, 0)}
            sheet = _pixels(images)
            assert sheet.shape == (7, 8, 3)
            np.testing.assert_array_equal(sheet[:4, :4], 15)
            assert (sheet[:4, 4:] == [32, 110, 218]).all()
            np.testing.assert_array_equal(sheet[4:, [0, 1, 4, 5]], 88)
            assert not sheet[4:, [2, 3, 6, 7]].any()
        else:
            assert pair["status"] == "unavailable" and pair["reason"] == "before_not_comparable"
            assert "regions" not in pair and not any(image.type == "image" for image in images)

    run(desktop, scenario)


def test_pair_layout_must_fit_before_input(monkeypatch):
    desktop = CounterDesktop()
    monkeypatch.setattr(frame_images, "MAX_CAPTURE_WIDTH", 7)

    async def scenario(observe, call):
        before = await observe()
        result, _ = await call("act_checked", **desktop.args(before), x=10, y=9, effect=rect(24, 8),
                               compare_regions=True, return_regions=[{"id": "counter", **rect(24, 8)}])
        assert result["error"] == "regions_too_large" and not result["data"]["input_sent"]
        assert not desktop.moves and not desktop.events

    run(desktop, scenario)


def test_scroll_reports_the_native_point_in_a_crop():
    desktop = GestureDesktop()

    async def scenario(observe, call):
        before = await observe(region=rect(4, 5, 24, 12))
        result, _ = await call("scroll_checked", **desktop.args(before), x=10, y=9, direction="down")
        assert result["status"] == "ok", result
        assert result["data"]["action_point"] == {"frame": [10, 9], "window": [14, 14], "screen": [-26, 14]}
        assert desktop.events == [("down", (), (-26, 14))]

    run(desktop, scenario)


def test_named_overview_cannot_supply_an_input_id():
    desktop = CounterDesktop()

    async def scenario(_, call):
        result, _ = await call("observe_regions", hwnd=10, regions=[{"id": "counter", **rect(24, 8)}])
        data = result["data"]
        assert data["actionable"] is False and "frame_id" not in data
        assert data["regions"][0]["origin"] == [-16, 8]
        assert data["regions"][0]["window_origin"] == [24, 8]
        denied, _ = await call("act_checked", frame_id=data["capture_id"], x=10, y=9, guard=GUARD,
                               effect=rect(24, 8), timeout_ms=0)
        assert denied["error"] == "stale_frame" and not denied["data"]["input_sent"]
        assert not desktop.events and not desktop.moves

    run(desktop, scenario)


@pytest.mark.parametrize("tool,args", [
    ("keypress_checked", {"key": "esc", "duration_ms": 0}),
    ("action_sequence", {"actions": [{"type": "keypress", "key": "esc", "duration_ms": 0}]}),
])
def test_comparison_option_cannot_silently_ignore_missing_named_regions(tool, args):
    desktop = GestureDesktop()

    async def scenario(observe, call):
        before = await observe()
        result, _ = await call(tool, **desktop.args(before), compare_regions=True, **args)
        assert result["error"] == "comparison_requires_return_regions" and not result["data"]["input_sent"]
        assert not desktop.moves and not desktop.events

    run(desktop, scenario)
