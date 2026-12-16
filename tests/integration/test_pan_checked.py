"""Exercise pan verification through MCP on a cropped, negative-origin desktop."""

import base64
import io

import numpy as np
from PIL import Image
import pytest

from tests.integration.test_checked_tools import Desktop, GUARD, rect, run


REGION = rect(2, 2, 36, 20)
LANDMARKS = [rect(5, 7, 5, 4), rect(19, 11, 4, 6)]
START, END = [27, 9], [13, 14]
DRAG = [("down", (-11, 11)), ("up", (-25, 16))]


def crop(image, box):
    x, y = box["left"], box["top"]
    return image[y:y + box["height"], x:x + box["width"]]


class MapDesktop(Desktop):
    def __init__(self, response):
        super().__init__()
        self.response = response
        self.pixels.fill(0)
        self.canvas = crop(self.pixels, REGION)
        self.landmarks = LANDMARKS
        rng = np.random.default_rng(97)
        for box in self.landmarks:
            patch = crop(self.canvas, box)
            patch[:] = rng.integers(8, 240, patch.shape, dtype=np.uint8)
        self.pending = False

    def move_to(self, x, y, duration):
        super().move_to(x, y, duration)
        if self.response == "hover_change":
            self.canvas[START[1], START[0]] = 99

    def mouse_down(self, *, button):
        self.events.append(("down", self.cursor))

    def mouse_up(self, *, button):
        self.events.append(("up", self.cursor))
        if self.response == "delayed":
            self.pending = True
        else:
            self.update_map()

    def sleep(self, seconds):
        self.now += seconds
        if self.pending:
            self.pending = False
            self.update_map()

    def update_map(self):
        self.canvas[19, 35] = 42  # unrelated animation is not a pan
        if self.response == "stationary":
            return
        dx, dy = (-6, 0) if self.response == "horizontal" else (6, -3)
        moved = [dict(box, left=box["left"] + dx, top=box["top"] + dy) for box in self.landmarks]
        if self.response == "disagree":
            moved[1]["left"] -= 2 * dx
        for i, (before, after) in enumerate(zip(self.landmarks, moved)):
            source = crop(self.canvas, before)
            if not (self.response == "missing" and i == 1):
                crop(self.canvas, after)[:] = source + 2
            source.fill(0)
        self.landmarks = moved
        if self.response == "duplicate":
            self.canvas[15:19, :5] = crop(self.canvas, moved[0])
        if self.response == "guard_change":
            self.canvas[0, 0] = 17
        if self.response == "focus_loss":
            self.window["hwnd"] = 11
        if self.response == "cursor_move":
            self.cursor = (-1, 1)

    def args(self, frame):
        return dict(frame_id=frame["frame_id"], start=START, end=END, guard=GUARD,
                    landmarks=self.landmarks, control_lease_token=self.token, timeout_ms=100)


def test_pan_measures_delayed_motion_not_drag_and_issues_matching_single_use_frame():
    desktop = MapDesktop("delayed")

    async def scenario(observe, call):
        original = desktop.args(await observe(region=REGION))
        result, content = await call("pan_checked", **original)
        data = result["data"]
        assert result["status"] == "ok" and data["effect_verified"] and data["input_sent"]
        assert (data["dx"], data["dy"]) == (6, -3)
        assert data["frame_id"] != original["frame_id"]
        with Image.open(io.BytesIO(base64.b64decode(content[0].data))) as image:
            np.testing.assert_array_equal(np.asarray(image), desktop.canvas)
        replay, _ = await call("pan_checked", **original)
        assert replay["error"] == "stale_frame" and desktop.events == DRAG

        desktop.response = "horizontal"
        again, _ = await call("pan_checked", **desktop.args(data))
        assert again["status"] == "ok"
        assert (again["data"]["dx"], again["data"]["dy"]) == (-6, 0)
        assert desktop.events == DRAG * 2

    run(desktop, scenario)


@pytest.mark.parametrize("response", [
    "stationary", "missing", "disagree", "duplicate", "guard_change", "focus_loss", "cursor_move",
])
def test_unverified_pan_never_replays_or_provides_coordinates_or_an_image(response):
    desktop = MapDesktop(response)

    async def scenario(observe, call):
        result, content = await call("pan_checked", **desktop.args(await observe(region=REGION)))
        data = result["data"]
        assert result["error"] and data["input_sent"] and not data["effect_verified"]
        assert not {"dx", "dy", "frame_id"}.intersection(data)
        assert all(item.type != "image" for item in content)
        assert desktop.events == DRAG

    run(desktop, scenario)


@pytest.mark.parametrize("response", [
    "flat", "ambiguous", "overlap", "one", "three", "guard_overlap", "same_point",
    "stale_landmark", "hover_change", "stale_endpoint", "blocked_endpoint",
])
def test_pan_rejects_weak_or_stale_original_evidence_before_press(response):
    desktop = MapDesktop(response)
    if response == "flat":
        crop(desktop.canvas, LANDMARKS[0]).fill(130)
    if response == "ambiguous":
        desktop.canvas[15:19, :5] = crop(desktop.canvas, LANDMARKS[0]) + 1

    async def scenario(observe, call):
        args = desktop.args(await observe(region=REGION))
        if response == "one":
            args["landmarks"] = LANDMARKS[:1]
        if response == "three":
            args["landmarks"] = [*LANDMARKS, rect(12, 3)]
        if response == "overlap":
            args["landmarks"] = [LANDMARKS[0], rect(8, 8)]
        if response == "guard_overlap":
            args["guard"] = LANDMARKS[0]
        if response == "same_point":
            args["end"] = START
        if response == "stale_landmark":
            crop(desktop.canvas, LANDMARKS[0])[0, 0] = 255
        if response == "stale_endpoint":
            desktop.canvas[END[1], END[0]] = 44
        if response == "blocked_endpoint":
            desktop.obstruction = DRAG[1][1]
        result, _ = await call("pan_checked", **args)
        assert result["error"] and not result["data"]["effect_verified"]
        assert desktop.events == []

    run(desktop, scenario)
