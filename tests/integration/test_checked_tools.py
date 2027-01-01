"""Exercise the public checked tools with a deterministic in-memory desktop."""

import asyncio
import base64
from contextlib import contextmanager
import io

import numpy as np
from PIL import Image
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.backends.clipboard import ClipboardUpdate, PyWin32ClipboardBackend
from winact_mcp.core.action_engine import ActionDeliveryError, TargetGuard, VerifiedActionEngine
from winact_mcp.core.display_topology import CoordinateResolver, DisplayTopologyService
from winact_mcp.runtime import RuntimeConfig, RuntimePolicy, _action_engine_verify_fn
from winact_mcp.server import AppConfig, create_app
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext


def rect(x, y, w=4, h=4):
    return {"left": x, "top": y, "width": w, "height": h}


GUARD = rect(0, 0)
EFFECT = rect(24, 8)
MOVE = dict(source=rect(4, 8), destination=rect(12, 8), empty_reference=rect(20, 8))
ITEM = "Item Class: Boots\nRarity: Rare\nQuiet Pace\nLaced Boots\n--------\nRequires: Level 32\n--------\nItem Level: 68"


class Desktop:
    name = "mss"
    tool_profile = "full"

    def __init__(self):
        self.pixels = np.zeros((24, 40, 3), dtype=np.uint8)
        self.pixels[8:12, 4:8] = 144
        self.window = dict(hwnd=10, process_id=51, process="PathOfExile.exe", title="Test",
                           visible=True, rect=rect(-40, 0, 40, 24))
        self.cursor = (-39, 2)
        self.events = []
        self.dpi = 96
        self.now = 0
        self.seq = 1
        self.copy = ITEM
        self.obstruction = None
        self.response = "delayed"
        self.lease = ControlLeaseManager()
        self.token = self.lease.acquire(owner="test", ttl_ms=30000)["lease"]["token"]
        self.policy = RuntimePolicy(input_enabled=True)
        self.config = {}

    def context(self):
        topology = DisplayTopologyService(enumerate_fn=lambda: {
            "virtual": rect(-40, 0, self.pixels.shape[1], self.pixels.shape[0]),
            "monitors": [{"bounds": (-40, 0, self.pixels.shape[1] - 40, self.pixels.shape[0]),
                          "dpi_x": self.dpi, "dpi_y": self.dpi}],
        })
        registry = HeldInputRegistry()
        guard = TargetGuard(active_window_fn=self.active_window, hit_test_fn=self.hit_test)
        engine = VerifiedActionEngine(topology=topology, resolver=CoordinateResolver(), target_guard=guard,
                                      registry=registry, lease=self.lease, verify_fn=_action_engine_verify_fn,
                                      clock=lambda: self.now, sleep_fn=self.sleep)
        return ToolContext(policy=self.policy, config=self.config, backends={
            "capture": self, "windows": self, "active_window": self.active_window, "hit_test": self.hit_test,
            "input": self, "input_registry": registry, "control_lease": self.lease, "clipboard": self,
            "display_topology": topology, "action_engine": engine, "sleep": self.sleep,
            **getattr(self, "extra_backends", {}),
        })

    def app(self, extension, *, port=8767):
        return create_app(AppConfig(port=port, enabled_extensions=frozenset({extension}),
                                    tool_profile=self.tool_profile), context=self.context())

    def active_window(self):
        return self.window

    def hit_test(self, x, y):
        return {"window": {"hwnd": 20, "process_id": 52} if self.obstruction == (x, y) else self.window}

    def cursor_position(self):
        return self.cursor

    def capture(self, *, region, **kwargs):
        y, x = region.top, region.left + 40
        crop = self.pixels[y:y + region.height, x:x + region.width]
        return CaptureFrame("mss", region.width, region.height, region.width * 3, "RGB8", crop.tobytes())

    def sleep(self, seconds):
        self.now += seconds
        if self.response == "delayed" and self.now >= 0.1:
            self.pixels[8:12, 24:28] = (20, 40, 60)
        if self.response == "focus_loss":
            self.window["hwnd"] = 11

    def move_to(self, x, y, duration):
        self.cursor = (x, y)
        if self.response == "popup":
            self.obstruction = self.cursor

    def click(self, x, y, **kwargs):
        self.events.append(("click", self.cursor))
        if self.response == "pickup":
            if self.cursor == (-34, 10):
                self.pixels[8:12, 4:8] = 0
            elif self.cursor == (-26, 10):
                self.pixels[8:12, 12:16] = 144

    def mouse_down(self, *, button):
        self.events.append(("down", self.cursor))
        self.pixels[8:12, 4:8] = 0

    def mouse_up(self, *, button):
        self.events.append(("up", self.cursor))
        self.pixels[8:12, 12:16] = 99 if self.response == "replacement" else 144

    def hotkey(self, *keys):
        self.events.append(keys)
        if self.copy is not None:
            self.seq += 1

    def sequence_number(self):
        return self.seq

    def read_updated_text(self, previous, expected_pid, *, allow_ownerless=False):
        assert expected_pid == 51
        if self.response == "foreign":
            raise RuntimeError("clipboard_owner_mismatch")
        if self.seq == previous:
            return None
        if self.response == "ownerless" and not allow_ownerless:
            raise RuntimeError("clipboard_owner_unavailable")
        return ClipboardUpdate(self.copy, self.response != "ownerless")


def run(desktop, scenario, extension="checked"):
    async def session():
        async with create_connected_server_and_client_session(desktop.app(extension), raise_exceptions=True) as client:
            await client.initialize()

            async def call(tool, **args):
                if tool in {"act_checked", "move_verified", "inspect_item", "inspect_many", "hover_scan", "pan_checked"}:
                    args.setdefault("control_lease_token", desktop.token)
                    args.setdefault("guard", GUARD)
                result = await client.call_tool(tool, args)
                assert not result.isError, result.content
                return result.structuredContent, result.content

            async def observe(**options):
                result, content = await call("observe", hwnd=10, **options)
                assert result["status"] == "ok", result
                assert content[0].type == "image"
                return result["data"]

            await scenario(observe, call)
    try:
        asyncio.run(session())
    finally:
        desktop.lease.close()


@pytest.mark.parametrize("case", ["null", "lookup", "stale", "missing_repeat", "hover", "strict", "server", "series"])
def test_notification_requires_a_new_copy_without_sequence(case):
    from tests.unit.test_clipboard_backend import FakeClipboardModule

    desktop = Desktop()
    desktop.response = "normal"
    module = FakeClipboardModule(ITEM)  # Even the stale clipboard is an exact match.
    module.sequence = 0
    module.owner = None if case == "lookup" else 0
    backend = PyWin32ClipboardBackend(platform_name="Windows", module=module)
    desktop.sequence_number = backend.sequence_number
    desktop.read_notified_text = backend.read_notified_text
    desktop.config["poe2_require_clipboard_owner"] = case == "server"
    opened, closed = [], []

    @contextmanager
    def watch():
        start = len(desktop.events)
        opened.append(start)
        pending = True

        def changed():
            nonlocal pending
            if case == "stale" or (case == "missing_repeat" and start) or (case == "series" and not start):
                return False
            if pending and (case == "hover" or len(desktop.events) > start):
                pending = False
                return True
            return False

        try:
            yield changed
        finally:
            closed.append(start)

    desktop.watch_updates = watch

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        if case == "series":
            result, _ = await call("inspect_many", frame_id=key, timeout_ms=0, delay_ms=0,
                                   points=[dict(id="a", x=6, y=10), dict(id="b", x=14, y=10)])
            first, second = result["data"]["results"]
            assert first["status"] == "no_update" and second["usable"] and second["text"] == ITEM
            assert len(desktop.events) == 3
            return
        result, _ = await call("inspect_item", frame_id=key, x=6, y=10,
                               timeout_ms=0, allow_ownerless=case != "strict")
        data = result["data"]
        if case in {"strict", "server", "hover"}:
            assert not desktop.events and not module.calls
            assert result["error"] == ("clipboard_sequence_changed" if case == "hover"
                                       else "clipboard_sequence_unavailable")
        elif case in {"missing_repeat", "stale"}:
            assert not data["usable"] and "text_ref" not in data and "text" not in data
            assert len(desktop.events) == (1 if case == "stale" else 2)
            if case == "stale":
                assert not module.calls
        else:
            assert data["fresh"] and data["freshness"] == "clipboard_update"
            assert not data["owner_verified"] and data["usable"]
            assert data["owner_status"] == ("owner_lookup_failed" if case == "lookup" else "null_owner")
            assert data["confirmation"] == "repeat_copy_confirmed"
            assert data["text"] == ITEM and data["text_ref"] == "text:item"
            assert desktop.events == [("ctrl", "c")] * 2

    run(desktop, scenario, "poe2")
    assert opened == closed


@pytest.mark.parametrize("case", ["stash", "inventory", "unsupported", "timeout", "popup", 0, 1, 2, 3, "exception"])
def test_checked_ctrl_click_never_replays_or_leaves_input_held(case):
    desktop = Desktop()
    desktop.response = case
    source, destination = (14, 6) if case == "inventory" else (6, 14)
    desktop.pixels[10, source] = 144
    desktop.pixels[10, destination] = 0
    released = []
    desktop.key_up = lambda key: released.append(key)
    desktop.mouse_up = lambda *, button: released.append(button)

    def chord():
        desktop.events.append(("ctrl_click", desktop.cursor))
        if isinstance(case, int):
            raise ActionDeliveryError("INPUT_PARTIAL", requested=4, inserted=case, stage="ctrl_click")
        if case == "exception":
            raise OSError
        if case != "timeout":
            desktop.pixels[10, destination] = desktop.pixels[10, source]
            desktop.pixels[10, source] = 0

    if case != "unsupported":
        desktop.ctrl_click = chord

    async def scenario(observe, call):
        result, _ = await call("act_checked", frame_id=(await observe())["frame_id"], x=source, y=10,
                               ctrl=True, effect=rect(source-2, 8), timeout_ms=50)
        data = result["data"]
        if case in {"unsupported", "popup"}:
            assert not desktop.events and data["input_sent"] is False
            if case == "unsupported":
                assert result["error"] == "atomic_click_unavailable" and desktop.cursor == (-39, 2)
            return
        assert desktop.events == [("ctrl_click", (source-40, 10))]
        assert data["effect_verified"] is (case in {"stash", "inventory"})
        if case in {"stash", "inventory"}:
            assert data["input_sent"] and desktop.pixels[10, destination, 0] == 144
        elif case == "timeout":
            assert data["input_sent"] and not released
        elif case == "exception":
            assert data["input_sent"] is None and sorted(released) == ["ctrl", "left"]
        else:
            assert data["input_sent"] is bool(case)
            assert sorted(released) == {0: [], 1: ["ctrl"], 2: ["ctrl", "left"], 3: ["ctrl"]}[case]

    run(desktop, scenario, "poe2")


def test_auto_grid_remeasures_on_resize_and_ui_scale_change():
    desktop = Desktop()

    async def scenario(observe, call):
        for w, h, left, top, side, size in [(1280, 720, 11, 84, 420, 24),
                                            (1920, 1080, 17, 126, 630, 12),
                                            (1920, 1080, 38, 200, 714, 12),
                                            (3440, 1440, 82, 106, 927, 24),
                                            (1600, 1200, 41, 115, 701, 24),
                                            (3840, 2160, 33, 252, 1260, 12)]:
            desktop.window["rect"] = rect(-40, 0, w, h)
            pixels = desktop.pixels = np.zeros((h, w, 3), dtype=np.uint8)
            for offset in range(size + 1):
                i = round(offset * side / size)
                pixels[top:top+side, left+i] = 42
                pixels[top+i, left:left+side] = 42
            # A large opaque item hides some internal rulings.
            pixels[top+2:top+side//3, left+3:left+side//3] = 130
            key = (await observe())["frame_id"]
            result, _ = await call("grid_scan", frame_id=key)
            assert result["status"] == "ok", result
            data = result["data"]
            assert data["grid"]["size"] == size
            assert "empty_cells" not in data and "points" not in data
            assert len(data["cell_centers"]) == size ** 2
            for j, point in enumerate(data["cell_centers"]):
                y, x = divmod(j, size)
                assert abs(point["x"] - (left + (x + .5) * side / size)) <= 2
                assert abs(point["y"] - (top + (y + .5) * side / size)) <= 2
        wrong, _ = await call("grid_scan", frame_id=key, size=24)
        assert wrong["error"] == "grid_size_mismatch"
        missing, _ = await call("grid_scan", frame_id=key, outline_rgb=[0, 0, 0])
        assert missing["error"] == "incomplete_grid_evidence"
        desktop.pixels.fill(0)
        blank, _ = await call("grid_scan", frame_id=(await observe())["frame_id"])
        assert blank["error"] == "grid_not_found"
        assert desktop.events == []

    run(desktop, scenario, "poe2")


def test_grid_points_reuse_the_observation_and_refuse_consumed_frames():
    desktop = Desktop()
    desktop.response = "normal"
    desktop.window["rect"] = rect(-40, 0, 96, 96)
    desktop.pixels = np.zeros((96, 96, 3), dtype=np.uint8)
    desktop.pixels[24:32, 24:32] = 200
    desktop.pixels[25:31, 25:31] = 40

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        args = dict(frame_id=key, region=rect(0, 0, 96, 96), size=12,
                    empty_reference=rect(0, 8, 8, 8), outline_rgb=[200, 200, 200])
        grid, _ = await call("grid_scan", **args)
        assert desktop.events == []
        points = grid["data"]["points"]
        assert points == [{"id": "c4r4", "x": 28, "y": 28}]
        scan, _ = await call("inspect_many", frame_id=key, points=points)
        row, = scan["data"]["results"]
        assert row["status"] == "ok", scan
        plan, _ = await call("plan_inventory", grid=grid["data"]["grid"],
                             footprints=grid["data"]["footprints"], empty_cells=grid["data"]["empty_cells"],
                             sort_items=[dict(id=row["id"], item_class=row["item"]["item_class"],
                                              required_level=row["item"]["required_level"])])
        assert plan["data"]["sort"]["moves"] == []
        assert plan["data"]["sort"]["targets"][0]["center"] == {"x": 28, "y": 28}
        stale, _ = await call("grid_scan", **args)
        assert stale["error"] == "stale_frame"
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


def test_cropped_signed_frame_delayed_color_and_one_shot_receipt():
    desktop = Desktop()

    async def scenario(observe, call):
        frame = await observe(region=rect(2, 2, 30, 16))
        assert frame["origin"] == [-38, 2] and frame["scale"] == 1
        desktop.pixels[16, 28] = 17  # outside the selected regions
        args = dict(frame_id=frame["frame_id"], x=4, y=8, effect=rect(22, 6), rgb=[20, 40, 60], response_mode="full")
        result, content = await call("act_checked", **args)
        assert result["status"] == "ok", result
        assert result["data"]["input_sent"] and result["data"]["effect_verified"]
        assert result["data"]["observation"]["samples"] == 3
        with Image.open(io.BytesIO(base64.b64decode(content[0].data))) as image:
            assert image.size == (4, 4) and image.getpixel((0, 0)) == (20, 40, 60)
        replay, _ = await call("act_checked", **args)
        assert replay["error"] == "stale_frame"
        receipt, _ = await call("operation_status", frame_id=frame["frame_id"], control_lease_token=desktop.token)
        assert receipt["data"]["state"] == "verified"
        assert receipt["data"]["operation_id"] == result["data"]["operation_id"]
        assert desktop.events == [("click", (-34, 10))]
    run(desktop, scenario)


@pytest.mark.parametrize("change", ["focus", "layout", "dpi", "tab", "popup", "cursor", "outside", "wrong_lease", "disabled"])
def test_stale_or_untrusted_target_never_pressed(change):
    desktop = Desktop()
    if change == "disabled":
        desktop.policy = RuntimePolicy(input_enabled=False)

    async def scenario(observe, call):
        frame = await observe()
        if change == "focus":
            desktop.window["hwnd"] += 1
        elif change == "layout":
            desktop.window["rect"]["height"] -= 1
        elif change == "dpi":
            desktop.dpi += 24
        elif change == "tab":
            desktop.pixels[1, 1] = 8
        elif change == "popup":
            desktop.response = "popup"
        elif change == "cursor":
            desktop.cursor = (-20, 9)
        result, _ = await call("act_checked", frame_id=frame["frame_id"], x=40 if change == "outside" else 6,
                               y=10, effect=EFFECT, control_lease_token="wrong" if change == "wrong_lease" else desktop.token)
        assert result["error"] and result["data"]["input_sent"] is False
        assert desktop.events == []
    run(desktop, scenario)


@pytest.mark.parametrize("tool", ["act_checked", "hover_scan"])
@pytest.mark.parametrize("mode", ["strict", "relaxed", "off"])
def test_animated_label_pixel_policy(tool, mode):
    desktop = Desktop()
    desktop.tool_profile = "poe2"

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        desktop.pixels[6:10, 10:19] = 190  # 36 of 81 pixels behind the label
        args = (dict(x=14, y=10, effect=EFFECT) if tool == "act_checked" else
                dict(points=[dict(id="stash", x=14, y=10)], options=dict(delay_ms=0, timeout_ms=0)))
        result, _ = await call(tool, frame_id=key, guard_mode=mode, **args)
        data = result["data"]
        assert data["guard_mode"] == mode
        if mode == "strict":
            assert result["error"] == "guard_changed" and not data["input_sent"]
            assert desktop.cursor == (-39, 2) and not desktop.events
        else:
            assert result["status"] == "ok" and data["input_sent"], result
            assert desktop.cursor == (-26, 10)
            if tool == "act_checked":
                assert data["effect_verified"] and desktop.events == [("click", desktop.cursor)]
            else:
                assert data["processed"] == 1 and not desktop.events
        if mode == "off":
            assert not data.get("warnings")
            return
        if mode == "relaxed":
            detail, = data["warnings"]
        else:
            detail = data
        assert detail["suspected_reason"] == "item_patch_changed"
        assert detail["region"] == rect(10, 6, 9, 9)
        assert detail["changed_pixels"] == 36 and detail["total_pixels"] == 81
        assert detail["changed_ratio"] == pytest.approx(36 / 81)
        if tool == "hover_scan":
            assert detail["point_id"] == "stash"

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("tool", ["act_checked", "hover_scan"])
@pytest.mark.parametrize("mode", ["relaxed", "off"])
def test_independent_guard_and_window_checks(tool, mode):
    desktop = Desktop()

    async def scenario(observe, call):
        for change in ("process", "focus", "resize", "bounds", "cursor", "hit", "guard"):
            frame = await observe()
            x = 40 if change == "bounds" else 14
            args = (dict(x=x, y=10, effect=EFFECT) if tool == "act_checked" else
                    dict(points=[dict(id="a", x=x, y=10)], delay_ms=0, timeout_ms=0))
            if change == "process":
                desktop.window["process_id"] += 1
            elif change == "focus":
                desktop.window["hwnd"] += 1
            elif change == "resize":
                desktop.window["rect"]["height"] -= 1
            elif change == "cursor":
                desktop.cursor = (-38, 2)
            elif change == "hit":
                desktop.obstruction = (-26, 10)
            elif change == "guard":
                desktop.pixels[1, 1] = 123
            cursor = desktop.cursor
            result, _ = await call(tool, frame_id=frame["frame_id"], guard_mode=mode, **args)
            if change == "guard" and (mode == "off" or tool == "act_checked"):
                assert result["data"]["input_sent"] and desktop.cursor == (-26, 10)
                if mode == "relaxed":
                    assert result["data"]["warnings"][0]["suspected_reason"] == "control_changed"
            else:
                assert result["error"] and result["data"]["input_sent"] is False, (change, result)
                assert not desktop.events and desktop.cursor == cursor
                if change == "guard":
                    assert result["data"]["suspected_reason"] == "control_changed"
            desktop.window.update(hwnd=10, process_id=51, rect=rect(-40, 0, 40, 24))
            desktop.cursor = (-39, 2)
            desktop.obstruction = None

    run(desktop, scenario)


@pytest.mark.parametrize("mode", ["relaxed", "off"])
def test_pre_click_animation_is_not_a_verified_effect(mode):
    class Label(Desktop):
        def move_to(self, x, y, duration):
            super().move_to(x, y, duration)
            self.pixels[6:15, 10:19] = 200

    desktop = Label()
    desktop.response = "none"

    async def scenario(observe, call):
        result, _ = await call("act_checked", frame_id=(await observe())["frame_id"], x=14, y=10,
                               guard_mode=mode, effect=rect(10, 6, 9, 9), timeout_ms=0)
        assert result["error"] == "verification_failed" and not result["data"]["effect_verified"]
        assert desktop.events == [("click", (-26, 10))]
        if mode == "relaxed":
            assert result["data"]["warnings"][0]["changed_pixels"] == 81

    run(desktop, scenario)


@pytest.mark.parametrize("mode", ["relaxed", "off"])
def test_hover_scan_checks_each_point_and_never_clicks(mode):
    desktop = Desktop()

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        desktop.pixels[10, 6:24] = 221
        points = [dict(id="a", x=6, y=10), dict(id="b", x=23, y=10)]
        result, _ = await call("hover_scan", frame_id=key, points=points, guard_mode=mode,
                               timeout_ms=0, delay_ms=0)
        assert result["data"]["processed"] == 2 and desktop.cursor == (-17, 10)
        assert not desktop.events
        warnings = result["data"].get("warnings", [])
        assert [w["point_id"] for w in warnings] == (["a", "b"] if mode == "relaxed" else [])

    run(desktop, scenario)


@pytest.mark.parametrize("obstruction", [False, True])
def test_hover_off_parking_ignores_guard_pixels_but_requires_window_point(obstruction):
    desktop = Desktop()
    desktop.response = "normal"
    moves = []

    def move(x, y, duration):
        moves.append((x, y))
        desktop.cursor = (x, y)
        desktop.pixels[5:16, 14:26] = 0
        if x == -34:
            desktop.pixels[5:16, 14:26] = 255
            desktop.pixels[6:15, 15:25] = 100
            desktop.pixels[0, 0] = 99
            if obstruction:
                desktop.obstruction = (-38, 2)

    desktop.move_to = move

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result, _ = await call("hover_scan", frame_id=key, guard_mode="off", delay_ms=0, timeout_ms=100,
                               points=[{"id": "a", "x": 6, "y": 10}, {"id": "b", "x": 9, "y": 10}])
        data = result["data"]
        assert data["results"][0]["image_status"] == "ok"
        assert not desktop.events
        if obstruction:
            assert result["error"] == "target_mismatch"
            assert data["target_transition"]["point_occluded"] is True
            assert data["target_transition"]["focus_lost"] is False
            assert data["processed"] == 1 and moves == [(-34, 10)]
        else:
            assert result["status"] == "ok", result
            assert data["processed"] == 2 and moves == [(-34, 10), (-38, 2), (-31, 10)]

    run(desktop, scenario)


def test_timeout_preserves_last_crop_and_stops_batch_even_if_continue_requested():
    desktop = Desktop()
    desktop.response = "none"

    async def scenario(observe, call):
        args = dict(frame_id=(await observe())["frame_id"], x=6, y=10, effect=EFFECT, timeout_ms=50)
        result, content = await call("act_checked", **args)
        assert result["error"] == "verification_failed" and content[0].type == "image"
        assert result["data"]["input_sent"] and not result["data"]["effect_verified"]
        args.update(frame_id=(await observe())["frame_id"], guard=GUARD, control_lease_token=desktop.token)
        batch, _ = await call("batch", stop_on_error=False, steps=[
            {"tool": "act_checked", "args": args}, {"tool": "hotkey", "args": {"keys": ["enter"]}},
        ])
        assert batch["data"]["count"] == 1
        assert desktop.events == [("click", (-34, 10))] * 2
    run(desktop, scenario)


def test_identical_copies_are_fresh_but_empty_foreign_or_invalid_never_leak():
    desktop = Desktop()

    async def scenario(observe, call):
        for copy, mode, failure in [(ITEM, "normal", None), (ITEM, "normal", None),
                                    (None, "normal", "clipboard_not_updated"),
                                    ("private sentinel", "normal", None),
                                    (ITEM, "foreign", "clipboard_owner_mismatch"),
                                    (ITEM, "focus_loss", "target_mismatch")]:
            desktop.copy, desktop.response = copy, mode
            result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"], x=6, y=10, timeout_ms=0)
            assert result.get("error") == failure, result
            assert result["data"]["fresh"] == (failure is None)
            if failure:
                assert "item" not in result["data"] and "private sentinel" not in str(result)
            elif copy == "private sentinel":
                data = result["data"]
                assert data["status"] == "unparsed" and data["raw_text"] == copy and data["clipboard_changed"]
                assert not data["usable"] and not data["format_valid"] and "text_ref" not in data
            else:
                assert result["data"]["item"]["required_level"] == 32
                assert result["data"]["item"]["item_level"] == 68
        assert desktop.events == [("ctrl", "c")] * 5
    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("owner_verified", [True, False])
def test_compact_scan_keeps_trust_and_pages_full_items_without_replay(owner_verified):
    desktop = Desktop()
    desktop.tool_profile = "poe2"
    desktop.response = "normal" if owner_verified else "ownerless"
    desktop.copy = ITEM + "\nArmour: 80"

    async def scenario(observe, call):
        args = dict(frame_id=(await observe())["frame_id"], control_lease_token=desktop.token)
        result, blocks = await call("inspect_many", points=[dict(id="boots", x=6, y=10)], **args)
        data = result["data"]
        row, = data["results"]
        assert data["input_sent"] and data["effect_verified"]
        assert row["status"] == "ok" and row["usable"] and row["fresh"]
        assert row["confirmation"] == ("pid_matched" if owner_verified else "repeat_copy_confirmed")
        assert row["owner_verified"] is owner_verified
        assert row["item"]["name"] == "Quiet Pace" and row["item"]["required_level"] == 32
        assert row["text"] == desktop.copy and "properties" not in row["item"]
        assert not any(b.type == "image" for b in blocks)
        page, _ = await call("operation_results", **args)
        detail, = page["data"]["results"]
        assert detail["item"]["properties"] == ["Armour: 80"]
        assert detail["owner_verified"] is owner_verified
        assert page["data"]["action_receipt"]["status"] == "COMPLETED"
        text, _ = await call("operation_results", ref="text:boots", **args)
        assert row["text_ref"] == "text:boots" and text["data"]["text"] == desktop.copy
        token = desktop.lease.acquire(owner="other", ttl_ms=30000, force=True)["lease"]["token"]
        denied, _ = await call("operation_results", frame_id=args["frame_id"], control_lease_token=token)
        assert denied["error"] == "scan_not_available"
        assert desktop.events == [("ctrl", "c")] * (1 if owner_verified else 2)

    run(desktop, scenario, "poe2")


def test_compact_single_retains_confirmed_text_and_receipt_until_expiry(monkeypatch):
    from types import SimpleNamespace
    from winact_mcp.state import scan_results

    desktop = Desktop()
    desktop.tool_profile = "poe2"
    desktop.response = "ownerless"
    desktop.copy = ITEM + "\nArmour: 80"
    now = 0
    monkeypatch.setattr(scan_results, "time", SimpleNamespace(monotonic=lambda: now))

    async def scenario(observe, call):
        nonlocal now
        args = dict(frame_id=(await observe())["frame_id"], control_lease_token=desktop.token)
        result, _ = await call("inspect_item", x=6, y=10, **args)
        data = result["data"]
        assert data["item"]["properties"] == ["Armour: 80"]
        assert data["fresh"] and data["effect_verified"] and not data["owner_verified"]
        assert data["text_status"] == "ok" and data["text_ref"] == "text:item"
        details, _ = await call("operation_results", **args)
        assert details["data"]["operation_id"] == data["operation_id"]
        assert details["data"]["item"] == data["item"]
        assert "cadence" in details["data"]["action_receipt"]
        assert not details["data"]["owner_verified"]
        raw, _ = await call("operation_results", ref="text:item", **args)
        assert raw["data"]["text"] == desktop.copy
        now = 61
        expired, _ = await call("operation_results", **args)
        assert expired["error"] == "scan_not_available" and "Armour" not in str(expired)
        assert desktop.events == [("ctrl", "c")] * 2

    run(desktop, scenario, "poe2")


def test_twenty_fresh_observations_with_duplicates_empty_and_invalid_text():
    desktop = Desktop()
    desktop.response = "normal"
    copies = iter([ITEM, ITEM, None, "private sentinel"] + [ITEM] * 16)

    def copy(*keys):
        desktop.events.append(keys)
        desktop.copy = next(copies)
        if desktop.copy is not None:
            desktop.seq += 1

    desktop.hotkey = copy

    async def scenario(observe, call):
        frame = await observe()
        points = [{"id": f"p{i}", "x": 5 + i, "y": 10} for i in range(20)]
        args = {"frame_id": frame["frame_id"], "control_lease_token": desktop.token}
        result, _ = await call("inspect_many", points=points, timeout_ms=0, **args)
        data = result["data"]
        assert data["processed"] == 20 and data["next_index"] is None, result
        rows = data["results"]
        assert [(r["id"], r["x"], r["y"]) for r in rows] == [(p["id"], p["x"], p["y"]) for p in points]
        assert [r["status"] for r in rows[:4]] == ["ok", "ok", "no_update", "unparsed"]
        assert rows[0]["fingerprint"] == rows[1]["fingerprint"]
        assert rows[3]["raw_text"] == "private sentinel" and not rows[3]["usable"]
        page, _ = await call("operation_results", offset=5, **args)
        assert page["data"]["results"] == rows[5:10] and page["data"]["next_offset"] == 10
        text, _ = await call("operation_results", ref=rows[0]["text_ref"], **args)
        assert text["data"]["text"] == ITEM
        blocked, _ = await call("operation_results", ref="text:p3", **args)
        assert blocked["error"] == "unknown_reference" and "private sentinel" not in str(blocked)
        replay, _ = await call("inspect_many", points=points, **args)
        assert replay["error"] == "stale_frame"
        assert desktop.events == [("ctrl", "c")] * 20

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("change", ["focus", "guard", "owner"])
def test_scan_stops_at_untrusted_copy_and_preserves_confirmed_rows(change):
    desktop = Desktop()
    desktop.response = "normal"
    original = desktop.hotkey

    def copy(*keys):
        original(*keys)
        if len(desktop.events) == 2:
            if change == "focus":
                desktop.window["hwnd"] += 1
            elif change == "guard":
                desktop.pixels[0, 0] = 42
            else:
                desktop.response = "foreign"

    desktop.hotkey = copy

    async def scenario(observe, call):
        points = [{"id": str(x), "x": x, "y": 10} for x in (5, 12, 20)]
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], points=points)
        assert result["error"] == {"focus": "target_mismatch", "guard": "guard_changed",
                                   "owner": "clipboard_owner_mismatch"}[change]
        assert result["data"]["next_index"] == 1
        assert [r["id"] for r in result["data"]["results"]] == ["5"]
        assert desktop.events == [("ctrl", "c")] * 2

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("tool", ["hover_scan", "inspect_many"])
def test_full_frame_revalidation_is_local_and_guard_failure_is_not_a_backend_fault(tool):
    desktop = Desktop()
    desktop.window["rect"] = rect(-40, 0, 2560, 1440)
    desktop.pixels = np.zeros((1440, 2560, 3), dtype=np.uint8)
    desktop.response = "normal"
    captures = []
    capture = desktop.capture

    def record(*, region, **kwargs):
        captures.append((region.width, region.height))
        return capture(region=region, **kwargs)

    desktop.capture = record

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        desktop.pixels[900, 2100] = 200
        result, _ = await call(tool, frame_id=key, guard=rect(2100, 900),
                               points=[dict(id="ring", x=2150, y=960)])
        assert result["error"] == "guard_changed"
        assert result["data"]["action_receipt"]["status"] == "TARGET_MISMATCH"
        assert captures == [(2560, 1440), (55, 65)]
        assert not desktop.events and desktop.cursor == (-39, 2)

    run(desktop, scenario, "poe2")


def test_direct_ownerless_preview_without_a_second_revision_has_no_raw_text():
    desktop = Desktop()
    desktop.response = "ownerless"

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        args = dict(frame_id=key, x=6, y=10, guard=GUARD, control_lease_token=desktop.token,
                    timeout_ms=0)
        copies = iter([ITEM, None, ITEM, None, "private sentinel", None])
        original = desktop.hotkey

        def copy(*keys):
            desktop.copy = next(copies)
            original(*keys)

        desktop.hotkey = copy
        single, _ = await call("inspect_item", **args)
        data = single["data"]
        assert data["item"]["name"] == "Quiet Pace"
        assert data["text_status"] == "unconfirmed" and not data["owner_verified"]
        assert data["fresh"] and not data["effect_verified"] and not data["usable"]
        assert "text_ref" not in data and "text" not in data
        key = (await observe())["frame_id"]
        result, _ = await call("inspect_many", frame_id=key,
                               points=[dict(id=str(x), x=x, y=10) for x in (6, 12, 20)],
                               timeout_ms=0, delay_ms=0)
        rows = result["data"]["results"]
        assert [r["status"] for r in rows] == ["unconfirmed", "unparsed", "no_update"]
        assert result["data"]["unconfirmed"] == 1 and result["data"]["failed"] == 2
        assert rows[0]["item"]["item_level"] == 68 and not rows[0]["owner_verified"]
        assert all("text_ref" not in row for row in rows)
        assert all("item" not in row for row in rows[1:])
        assert rows[1]["raw_text"] == "private sentinel" and not rows[1]["format_valid"]
        blocked, _ = await call("operation_results", frame_id=key, control_lease_token=desktop.token,
                                ref="text:6")
        assert blocked["error"] == "unknown_reference"
        assert desktop.events == [("ctrl", "c")] * 6

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("single", [False, True])
@pytest.mark.parametrize("change", ["none", "copy", "revision", "ocr", "position", "focus", "foreign"])
def test_ownerless_confirmation_uses_stable_card_or_two_fresh_copies(monkeypatch, single, change):
    from winact_mcp.core import item_evidence

    desktop = Desktop()
    desktop.response = "ownerless"
    desktop.copy = ITEM + "\nArmour: 80"
    hotkey = desktop.hotkey

    def show(x, y, duration):
        desktop.cursor = x, y
        desktop.pixels[5:16, 14:26] = 255

    def send(*keys):
        if desktop.events:
            if change == "revision":
                desktop.copy = None
            elif change == "copy":
                desktop.copy = ITEM + "\nArmour: 81"
            elif change == "position":
                desktop.pixels[10, 6] = 7
            elif change == "focus":
                desktop.window["hwnd"] += 1
            elif change == "foreign":
                desktop.response = "foreign"
        hotkey(*keys)

    def recognize(pixels, russian):
        assert pixels.shape[:2] == (11, 12) and not russian
        if change not in {"none", "ocr"}:
            return ""  # No OCR evidence: validate a second revision instead.
        armour = 81 if change == "ocr" else 80
        return f"Quiet Pace\nLaced Boots\nRequires: Level 32\nArmour: {armour}"

    monkeypatch.setattr(item_evidence, "_read_crop", recognize)
    desktop.move_to = show
    desktop.hotkey = send

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        if single:
            result, _ = await call("inspect_item", frame_id=key, x=6, y=10, timeout_ms=100)
        else:
            result, _ = await call("inspect_many", frame_id=key, points=[dict(id="a", x=6, y=10)],
                                   delay_ms=0, timeout_ms=100)
        data = result["data"]
        assert desktop.events == [("ctrl", "c")] * (1 if change in {"none", "ocr"} else 2)
        assert data["effect_verified"] is (change == "none")
        if not single and change == "none":
            assert desktop.cursor == (-38, 2)
        if change in {"foreign", "focus", "position"}:
            assert result["error"] == {"focus": "target_mismatch", "foreign": "clipboard_owner_mismatch",
                                       "position": "guard_changed"}[change]
            assert "Quiet Pace" not in str(result)
            return
        row = data if single else data["results"][0]
        assert not row["owner_verified"] and row["owner_status"] == "null_owner"
        assert row["usable"] is (change == "none")
        assert ("text_ref" in row) == ("text" in row) == row["usable"]
        if change in {"copy", "ocr"}:
            assert "item" not in row
        assert row["confirmation"] == {
            "none": "tooltip_confirmed", "ocr": "tooltip_mismatch", "copy": "copy_mismatch",
            "revision": "clipboard_not_updated",
        }[change]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("persistent", [True, False])
def test_scan_clears_overlay_but_never_copies_from_a_changed_patch(persistent):
    desktop = Desktop()
    desktop.response = "normal"
    positions = []

    def show(x, y, duration):
        desktop.cursor = x, y
        positions.append(desktop.cursor)
        if x == -34:
            desktop.pixels[5:16, 14:26] = 255
        if x == -38 and not persistent:
            desktop.pixels[5:16, 14:26] = 0

    desktop.move_to = show

    async def scenario(observe, call):
        points = [dict(id=str(x), x=x, y=10) for x in (6, 20)]
        result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], points=points)
        assert positions[:2] == [(-34, 10), (-38, 2)]
        assert desktop.events == [("ctrl", "c")] * (1 if persistent else 2)
        if persistent:
            assert result["error"] == "guard_changed" and result["data"]["next_index"] == 1
        else:
            assert result["data"]["effect_verified"] and positions[-2:] == [(-20, 10), (-38, 2)]

    run(desktop, scenario, "poe2")


def test_full_tab_pages_resume_after_local_and_hard_errors():
    desktop = Desktop()
    desktop.tool_profile = "poe2"
    desktop.response = "normal"
    read = desktop.read_updated_text

    def intermittent(*args, **kwargs):
        if len(desktop.events) == 2:
            raise RuntimeError("clipboard_busy")
        if len(desktop.events) == 22:
            raise RuntimeError("clipboard_owner_mismatch")
        return read(*args, **kwargs)

    desktop.read_updated_text = intermittent

    async def scenario(observe, call):
        points = [dict(id=str(i), x=i % 24, y=i // 24) for i in range(576)]

        async def page(start):
            result, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                                   points=points, start_index=start)
            return result

        for invalid in (-1, 576):
            assert (await page(invalid))["error"] == "invalid_scan_points"
        first = (await page(0))["data"]
        assert first["next_index"] == first["processed"] == 20
        assert first["results"][1]["status"] == "clipboard_busy"
        second = await page(first["next_index"])
        assert second["error"] == "clipboard_owner_mismatch"
        assert second["data"]["next_index"] == 21
        resumed = (await page(second["data"]["next_index"]))["data"]
        assert resumed["results"][0]["id"] == "21" and resumed["next_index"] == 41
        last = (await page(575))["data"]
        assert last["results"][0]["id"] == "575" and last["next_index"] is None
        assert len(desktop.events) == 43

    run(desktop, scenario, "poe2")


def test_resume_rechecks_grid_and_retries_only_failed_indices_after_lease_replacement():
    desktop = Desktop()
    desktop.response = "ownerless"
    original = desktop.hotkey

    def hotkey(*keys):
        desktop.copy = None if len(desktop.events) == 2 else ITEM
        original(*keys)

    desktop.hotkey = hotkey

    async def scenario(observe, call):
        points = [dict(id=str(x), x=x, y=10) for x in (6, 14, 23)]
        args = dict(points=points, timeout_ms=0, delay_ms=0)
        key = (await observe())["frame_id"]
        first, _ = await call("inspect_many", frame_id=key, **args)
        page = first["data"]
        assert page["confirmed"] == 2 and page["failed"] == 1 and page["retry_indices"] == [1]
        assert [row["status"] for row in page["results"]] == ["ok", "no_update", "ok"]
        desktop.token = desktop.lease.acquire(owner="renewed", ttl_ms=30000, force=True)["lease"]["token"]
        old, _ = await call("operation_results", frame_id=key, control_lease_token=desktop.token)
        assert old["error"] == "scan_not_available"
        args.update(resume_id=page["resume_id"], retry_only=True)
        for y, x in [(0, 0), (10, 23)]:
            desktop.pixels[y, x] = 150
            changed, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **args)
            assert changed["error"] == "scan_context_changed" and len(desktop.events) == 5
            desktop.pixels[y, x] = 0
        done, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **args)
        assert done["data"]["retry_indices"] == [] and done["data"]["confirmed"] == 1
        assert [row["index"] for row in done["data"]["results"]] == [1]
        assert len(desktop.events) == 7
        again, _ = await call("inspect_many", frame_id=(await observe())["frame_id"], **args)
        assert again["error"] == "no_pending_points" and len(desktop.events) == 7

    run(desktop, scenario, "poe2")


def test_batch_item_still_requires_matching_pid():
    desktop = Desktop()
    desktop.response = "ownerless"

    async def scenario(observe, call):
        args = dict(frame_id=(await observe())["frame_id"], x=6, y=10, guard=GUARD,
                    control_lease_token=desktop.token, timeout_ms=0)
        batch, _ = await call("batch", steps=[{"tool": "inspect_item", "args": dict(args, allow_ownerless=True)}])
        assert batch["data"]["steps"][0]["status"] == "error" and not desktop.events
        batch, _ = await call("batch", steps=[{"tool": "inspect_item", "args": args}])
        assert "clipboard_owner_unavailable" in str(batch) and "Quiet Pace" not in str(batch)
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("server_strict", [True, False])
def test_strict_item_reads_require_pid_even_if_client_requests_otherwise(tmp_path, server_strict):
    desktop = Desktop()
    desktop.response = "ownerless"
    path = tmp_path / "config.toml"
    path.write_text(f"[poe2]\nrequire_clipboard_owner = {str(server_strict).lower()}\n")
    desktop.config = RuntimeConfig.from_sources(config_path=path, environ={}).as_context_config()

    async def scenario(observe, call):
        options = dict(allow_ownerless=server_strict, timeout_ms=0)
        result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"], x=6, y=10, **options)
        assert result["error"] == "clipboard_owner_unavailable" and "item" not in result["data"]
        scan, _ = await call("inspect_many", frame_id=(await observe())["frame_id"],
                             points=[dict(id="a", x=6, y=10)], delay_ms=0, **options)
        row = scan["data"]["results"][0]
        assert row["status"] == "clipboard_owner_unavailable" and "item" not in row
        desktop.response = "normal"
        result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"], x=6, y=10, **options)
        assert result["data"]["owner_verified"] and result["data"]["item"]["name"] == "Quiet Pace"

    run(desktop, scenario, "poe2")


def test_ownerless_item_expiring_during_read_is_not_exposed(monkeypatch):
    from types import SimpleNamespace

    from winact_mcp.core import clipboard_reader

    desktop = Desktop()
    desktop.response = "ownerless"
    clock = SimpleNamespace(now=0.0)
    monkeypatch.setattr(clipboard_reader, "time", SimpleNamespace(monotonic=lambda: clock.now))
    read = desktop.read_updated_text

    def slow_read(*args, **kwargs):
        clock.now += 1.01
        return read(*args, **kwargs)

    desktop.read_updated_text = slow_read

    async def scenario(observe, call):
        result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"],
                               x=6, y=10, timeout_ms=0)
        assert result["error"] == "clipboard_owner_unavailable"
        assert result["data"]["owner_status"] == "freshness_expired"
        assert "Quiet Pace" not in str(result) and "item" not in result["data"]
        assert desktop.events == [("ctrl", "c")]

    run(desktop, scenario, "poe2")


def test_missing_clipboard_owner_returns_visual_evidence_without_replaying_copy():
    desktop = Desktop()
    desktop.response = "normal"

    def missing_owner(previous, expected_pid, *, allow_ownerless=False):
        raise RuntimeError("clipboard_owner_unavailable")

    def move(x, y, duration):
        desktop.cursor = (x, y)
        desktop.pixels[5:16, 14:26] = 255 if x == -34 else 0

    desktop.move_to = move
    desktop.read_updated_text = missing_owner

    async def scenario(observe, call):
        result, blocks = await call("inspect_item", frame_id=(await observe())["frame_id"], x=6, y=10)
        data = result["data"]
        assert blocks[0].type == "image" and data["image_status"] == "ok"
        assert data["text_status"] == "clipboard_owner_unavailable"
        assert not data["fresh"] and not data["effect_verified"] and "item" not in data
        points = [{"id": str(x), "x": x, "y": 10} for x in (9, 6)]
        result, blocks = await call("inspect_many", frame_id=(await observe())["frame_id"],
                                    points=points, delay_ms=0)
        rows = result["data"]["results"]
        assert [r["image_status"] for r in rows] == ["unverified", "ok"]
        assert all(r["status"] == "clipboard_owner_unavailable" and "text_ref" not in r for r in rows)
        assert "image_ref" not in rows[0] and rows[1]["image_ref"] == "image:6"
        assert blocks[0].type == "image" and not result["data"]["effect_verified"]
        assert desktop.events == [("ctrl", "c")] * 3

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("left_card", [True, False])
def test_hover_sheet_preserves_empty_point_and_right_edge_without_input_keys(left_card):
    from winact_mcp.core.tooltip import contact_sheet

    desktop = Desktop()
    desktop.response = "normal"
    desktop.sequence_number = desktop.read_updated_text = lambda *_a, **_kw: pytest.fail("hover touched clipboard")

    def move(x, y, duration):
        desktop.cursor = (x, y)
        desktop.pixels[5:16, 14:26] = 0
        if x == -1 or left_card and x == -34:
            desktop.pixels[5:16, 14:26] = 255
            desktop.pixels[6:15, 15:25] = 100 if x == -34 else 180

    desktop.move_to = move

    async def scenario(observe, call):
        points = [{"id": label, "x": x, "y": 10}
                  for label, x in (("left", 6), ("empty", 9), ("right-edge", 39))]
        key = (await observe())["frame_id"]
        result, content = await call("hover_scan", frame_id=key, points=points, delay_ms=0, timeout_ms=100)
        assert result["status"] == "ok", result
        rows = result["data"]["results"]
        assert [r["image_status"] for r in rows] == ["ok" if left_card else "unverified", "unverified", "ok"]
        assert [r["id"] for r in rows] == ["left", "empty", "right-edge"]
        sheet, = [block for block in content if block.type == "image"]
        entries = []
        colors = []
        for row in rows:
            pixels = None
            if "image_ref" in row:
                _, blocks = await call("operation_results", frame_id=key, control_lease_token=desktop.token,
                                       ref=row["image_ref"])
                with Image.open(io.BytesIO(base64.b64decode(blocks[0].data))) as image:
                    assert image.width < 40 and image.height < 24
                    colors.append(image.getpixel((image.width // 2, image.height // 2)))
                    pixels = np.array(image)
            entries.append((row["id"], pixels))
        assert colors == ([(100, 100, 100)] if left_card else []) + [(180, 180, 180)]
        with Image.open(io.BytesIO(base64.b64decode(sheet.data))) as image:
            assert np.array_equal(np.asarray(image), contact_sheet(entries, columns=3))
        assert desktop.cursor == (-1, 10) and not desktop.events

    run(desktop, scenario)


@pytest.mark.parametrize(("process", "case", "found"), [
    ("Gw2-64.exe", "above", True),
    ("Gw2-64.exe", "below", True),
    ("Gw2-64.exe", "antialiased", True),
    ("Gw2-64.exe", "replacement", False),
    ("Gw2-64.exe", "unrelated", False),
    ("PathOfExile.exe", "above", False),
])
def test_hover_scan_recovers_only_a_gw2_dark_card_linked_to_the_hovered_item(process, case, found):
    desktop = Desktop()
    height = 440 if case == "below" else 300
    desktop.window.update(process=process, rect=rect(-40, 0, 400, height))
    desktop.response = "normal"
    desktop.sequence_number = desktop.read_updated_text = lambda *_a, **_kw: pytest.fail("hover touched clipboard")
    before = np.full((height, 400, 3), 42, dtype=np.uint8)
    texture = np.random.default_rng(4).integers(0, 256, (6, 6, 3), dtype=np.uint8)
    before[194:266, 57:129] = texture.repeat(12, axis=0).repeat(12, axis=1)
    shown = before.copy()
    if case == "replacement":
        before[194:266, 57:129] = 42
    top = 274 if case == "below" else 46
    card = shown[top:top + 144, 92:318]
    card[:] = 32  # Most of the new panel differs by less than the legacy mask threshold.
    card[0] = card[-1] = card[:, 0] = card[:, -1] = 8
    if case == "antialiased":
        # Neither individual column has a >6 step over most of the side.
        card[1:-1, -1] = 37
        card[1:-1:2, -1] = 32
    card[7:57, 7:58] = 138  # A scaled icon can be one pixel wider than tall.
    icon = texture[::-1, ::-1] if case == "unrelated" else texture
    card[8:56, 8:56] = icon.repeat(8, axis=0).repeat(8, axis=1)
    card[20:31, 65:190:3] = (195, 85, 165)
    for y in (65, 85, 105, 125):
        card[y:y + 9, 10:215:3] = 180
    before[112:190, 28:229] = 25  # Disappearing slot-help popup overlaps the new item card.
    before[112:190:15, 35:220:2] = 185
    desktop.pixels = before

    def move(x, y, duration):
        desktop.cursor = x, y
        if (x, y) == (53, 230):
            desktop.pixels = shown

    desktop.move_to = move

    async def scenario(observe, call):
        frame = (await observe())["frame_id"]
        points = [dict(id="gap", x=29, y=230), dict(id="item", x=93, y=230)]
        result, _ = await call("hover_scan", frame_id=frame, points=points, timeout_ms=350, delay_ms=0)
        assert result["status"] == "ok", result
        gap, item = result["data"]["results"]
        assert gap["image_status"] == "unverified"
        if found:
            assert item["image_status"] == "ok" and item["bounds"] == rect(92, top, 226, 144)
            _, blocks = await call("operation_results", frame_id=frame, control_lease_token=desktop.token,
                                   ref=item["image_ref"])
            with Image.open(io.BytesIO(base64.b64decode(blocks[0].data))) as image:
                np.testing.assert_array_equal(np.asarray(image), card)
        else:
            assert item["image_status"] == "unverified" and "bounds" not in item
        assert desktop.events == []

    run(desktop, scenario)


@pytest.mark.parametrize("tool", ["hover_scan", "inspect_many"])
@pytest.mark.parametrize(("points", "error"), [
    ([], "invalid_scan_points"),
    ([{"id": "valid", "x": 39, "y": 10}, {"id": "outside", "x": 40, "y": 10}], "outside_frame"),
])
def test_scan_rejects_empty_or_outside_points_before_any_input(tool, points, error):
    desktop = Desktop()
    desktop.response = "normal"
    desktop.move_to = lambda *_: pytest.fail("invalid points moved the cursor")
    desktop.hotkey = lambda *_: pytest.fail("invalid points sent input")

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result, blocks = await call(tool, frame_id=key, points=points, delay_ms=0, timeout_ms=0)
        assert result["error"] == error
        assert result["data"]["input_sent"] is False
        assert not any(block.type == "image" for block in blocks)

    run(desktop, scenario, "poe2")


def test_hover_ocr_retries_only_uncertain_card_and_archives_after_auto_release(tmp_path):
    desktop = Desktop()
    desktop.response = "normal"
    desktop.config.update(scan_results_dir=str(tmp_path.resolve() / "archive"),
                          scan_results_regions={"PathOfExile.exe": [rect(0, 0, 40, 24)]})
    visited = []
    retry = False

    def move(x, y, duration):
        desktop.cursor = (x, y)
        desktop.pixels[5:16, 14:26] = 0
        if x in {-34, -31}:
            visited.append(x)
            desktop.pixels[5:16, 14:26] = 255
            desktop.pixels[6:15, 15:25] = 100 if x == -34 else 180

    def ocr(crop, **kwargs):
        first = crop[crop.shape[0] // 2, crop.shape[1] // 2, 0] == 100
        return {"available": True, "text": "Critical Damage\n+15%" if first else "Mana Regeneration\n+10",
                "confidence": .95 if first or retry else .35}

    desktop.move_to = move
    desktop.extra_backends = {"region_ocr": ocr}

    async def scenario(observe, call):
        nonlocal retry
        points = [{"id": "a", "x": 6, "y": 10}, {"id": "b", "x": 9, "y": 10}]
        key = (await observe())["frame_id"]
        opts = dict(points=points, delay_ms=0, timeout_ms=180)
        result, blocks = await call("hover_scan", frame_id=key, **opts)
        assert result["status"] == "ok", result
        first, second = result["data"]["results"]
        assert first["name"] == "Critical Damage" and first["value"] == 15
        assert "image_ref" not in first and second["status"] == "unconfirmed"
        image, = [block for block in blocks if block.type == "image"]
        with Image.open(io.BytesIO(base64.b64decode(image.data))) as fallback:
            assert fallback.width < 40
        details, _ = await call("operation_results", operation_id=result["data"]["operation_id"],
                                control_lease_token=desktop.token, ref=first["result_ref"])
        assert details["data"]["value"] == 15 and not details["data"]["historical"]
        invalid, _ = await call("operation_results", operation_id=result["data"]["operation_id"],
                                control_lease_token=desktop.token, ref=first["result_ref"], offset=1)
        assert invalid["error"] == "invalid_references" and not invalid.get("data")
        move(-38, 2, 0)
        retry = True
        desktop.lease.release(token=desktop.token)
        desktop.token = desktop.lease.acquire(owner="test", ttl_ms=800)["lease"]["token"]
        key = (await observe())["frame_id"]
        second_scan, blocks = await call("hover_scan", frame_id=key, **opts, auto_lease=True,
                                         resume_id=result["data"]["resume_id"], retry_only=True)
        assert second_scan["status"] == "ok", second_scan
        row, = second_scan["data"]["results"]
        assert row["name"] == "Mana Regeneration" and row["value"] == 10
        assert not any(block.type == "image" for block in blocks)
        assert visited == [-34, -31, -31] and not desktop.events
        assert second_scan["data"]["lease_warning"] and second_scan["data"]["lease_released"]
        historic, _ = await call("operation_results", operation_id=second_scan["data"]["operation_id"],
                                 ref=row["history_ref"])
        stored, = historic["data"]["results"]
        assert historic["data"]["historical"] and stored["name"] == "Mana Regeneration"
        for options in ({"ref": row["history_ref"], "offset": 1},
                        {"refs": [row["history_ref"]] * 2}, {"export_json": True, "offset": 1}):
            invalid, _ = await call("operation_results", operation_id=second_scan["data"]["operation_id"], **options)
            assert invalid["error"] == "invalid_references" and not invalid.get("data")

    run(desktop, scenario)


def test_cancel_scan_between_points_and_refuse_other_owner():
    desktop = Desktop()
    desktop.response = "normal"

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        points = [{"id": str(x), "x": x, "y": 10} for x in range(5, 25)]
        task = asyncio.create_task(call("inspect_many", frame_id=key, points=points))
        while not desktop.events and not task.done():
            await asyncio.sleep(0)
        regions = [{"id": "tab", **rect(2, 2)}]
        view, blocks = await call("observe_regions", hwnd=10, regions=regions)
        assert view["status"] == "ok" and view["data"]["actionable"] is False
        assert any(b.type == "image" for b in blocks) and "frame_id" not in view["data"]
        busy, _ = await call("observe_regions", hwnd=10, regions=regions, landmarks=["tab"])
        assert busy["error"] == "scan_in_progress"
        cancel, _ = await call("operation_cancel", frame_id=key, control_lease_token=desktop.token)
        assert cancel["data"]["cancel_requested"]
        result, _ = await task
        assert result["error"] == "cancelled"
        assert 0 < result["data"]["processed"] == len(desktop.events) < 20
        token = desktop.lease.acquire(owner="other", ttl_ms=30000, force=True)["lease"]["token"]
        denied, _ = await call("operation_results", frame_id=key, control_lease_token=token)
        assert denied["error"] == "scan_not_available"

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("mode", ["drag", "replacement", "occupied", "blocked_endpoint", "overlap", "stale_source"])
def test_drag_checks_entire_footprints_and_final_identity(mode):
    desktop = Desktop()
    desktop.response = mode
    if mode == "occupied":
        desktop.pixels[8, 12] = 254
    if mode == "blocked_endpoint":
        desktop.obstruction = (-26, 10)

    async def scenario(observe, call):
        frame = await observe()
        if mode == "stale_source":
            desktop.pixels[9, 5] = 42
        args = dict(MOVE)
        if mode == "overlap":
            args["destination"] = rect(6, 8)
        result, _ = await call("move_verified", frame_id=frame["frame_id"], mode="drag", timeout_ms=0, **args)
        if mode in {"drag", "replacement"}:
            assert desktop.events == [("down", (-34, 10)), ("up", (-26, 10))]
            assert result["data"]["observed"]["destination"] == ("item" if mode == "drag" else "unknown")
            assert result["data"]["effect_verified"] == (mode == "drag")
            assert result["data"]["cursor_state"] == "unknown"
            assert not result["data"]["cursor_verified"]
        else:
            assert result["error"] and desktop.events == []
    run(desktop, scenario, "inventory")


@pytest.mark.parametrize("interruption", [
    "none", "occupied", "lost_reply", "moved_cursor", "changed_lease", "swapped_slots", "refilled_source", "no_placement",
])
def test_pick_requires_explicit_single_use_place(interruption):
    desktop = Desktop()
    desktop.response = "pickup"

    async def scenario(observe, call):
        original = (await observe())["frame_id"]
        picked, _ = await call("move_verified", frame_id=original, mode="pick", **MOVE)
        assert picked["data"]["last_confirmed_step"] == "picked", picked
        assert picked["data"]["cursor_state"] == "unknown"
        assert not picked["data"]["cursor_verified"]
        assert desktop.events == [("click", (-34, 10))]
        continuation = picked["data"]["continuation_id"]
        if interruption == "occupied":
            desktop.pixels[8, 12] = 42
        elif interruption == "moved_cursor":
            desktop.cursor = (-26, 10)
        elif interruption == "lost_reply":
            replay, _ = await call("move_verified", frame_id=original, mode="pick", **MOVE)
            assert replay["error"] == "stale_frame"
            await observe()
        elif interruption == "changed_lease":
            assert desktop.lease.acquire(owner="other", ttl_ms=30000, force=True)["reason"] == "manual_recovery_required"
            released, _ = await call("control_lease_release", token=desktop.token)
            assert released["data"]["status"] == "released"
        elif interruption == "refilled_source":
            desktop.pixels[9, 5] = 144
        elif interruption == "no_placement":
            desktop.response = "normal"  # Click delivered, destination stays empty.
        args = dict(MOVE)
        if interruption == "swapped_slots":
            args["destination"], args["empty_reference"] = args["empty_reference"], args["destination"]
        placed, _ = await call("move_verified", frame_id=continuation, mode="place", **args)
        completed = interruption in {"none", "lost_reply"}
        if completed:
            assert placed["data"]["last_confirmed_step"] == "placed", placed
            assert placed["data"]["operation_id"] == picked["data"]["operation_id"]
            assert placed["data"]["cursor_verified"] is False
            assert desktop.events == [("click", (-34, 10)), ("click", (-26, 10))]
        elif interruption == "no_placement":
            assert placed["error"] and placed["data"]["input_sent"] is True
            assert desktop.events == [("click", (-34, 10)), ("click", (-26, 10))]
        else:
            assert placed["error"] and desktop.events == [("click", (-34, 10))]
        replay, _ = await call("move_verified", frame_id=continuation, mode="place", **MOVE)
        assert replay["error"] == ("control_lease_required" if interruption == "changed_lease" else "stale_frame")
        status, _ = await call("input_status")
        assert status["data"]["recovery_pending"] is not completed
        if completed:
            released, _ = await call("control_lease_release", token=desktop.token)
            assert released["data"]["status"] == "released"
            acquired, _ = await call("control_lease_acquire", owner="next")
            assert acquired["data"]["status"] == "acquired"
    run(desktop, scenario, "inventory")

_PROBE = rect(28, 8)


class _TransferDesktop(Desktop):
    """The carried sprite hides the underlying slot until the pointer moves."""

    def __init__(self):
        super().__init__()
        self.response = "pickup"
        self.held = 0

    def capture(self, **kwargs):
        if not self.held:
            return super().capture(**kwargs)
        x, y = self.cursor
        crop = self.pixels[y - 2:y + 2, x + 38:x + 42]
        underneath = crop.copy()
        crop[:] = self.held
        try:
            return super().capture(**kwargs)
        finally:
            crop[:] = underneath

    def click(self, x, y, **kwargs):
        super().click(x, y, **kwargs)
        self.held = 144 if self.cursor == (-34, 10) else 0


@pytest.mark.parametrize("failure", [
    None, "occupied", "overlap", "blocked", "refilled", "held", "moved", "guard", "reference",
])
def test_drag_checks_cursor_and_both_slots_after_release(failure):
    desktop = _TransferDesktop()
    probe = _PROBE
    if failure == "occupied":
        desktop.pixels[8, 28] = 144
    elif failure == "overlap":
        probe = rect(21, 8)
    elif failure == "blocked":
        desktop.obstruction = (-10, 10)
    release = desktop.mouse_up
    move = desktop.move_to

    def mouse_up(*, button):
        release(button=button)
        if failure == "refilled":
            desktop.pixels[8, 4] = 1
        elif failure == "held":
            desktop.held = 144
        elif failure == "guard":
            desktop.pixels[0, 0] = 1
        elif failure == "reference":
            desktop.pixels[8, 20] = 1

    def move_to(x, y, duration):
        move(x, y, duration)
        if failure == "moved" and x == -10:
            desktop.cursor = (-11, y)

    desktop.mouse_up = mouse_up
    desktop.move_to = move_to

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        result, _ = await call("move_verified", frame_id=key, mode="drag", cursor_probe=probe, timeout_ms=0,
                               response_mode="full", **MOVE)
        data = result["data"]
        if failure in {"occupied", "overlap", "blocked"}:
            assert result["error"] and not data["input_sent"] and not desktop.events
            return
        assert desktop.events == [("down", (-34, 10)), ("up", (-26, 10))]
        assert data["input_sent"] and data["action_receipt"]["status"] == "COMPLETED"
        if failure:
            assert result["error"] and not data["effect_verified"] and not data["cursor_verified"]
            assert data["last_confirmed_step"] == "input_sent"
            if failure == "held":
                assert data["observed"] == {"source": "empty", "destination": "item", "cursor": "item"}
            elif failure == "refilled":
                assert data["observed"]["source"] == "unknown"
            elif failure == "moved":
                assert result["error"] == "cursor_moved"
            receipt, _ = await call("operation_status", frame_id=key, control_lease_token=desktop.token)
            assert receipt["data"]["state"] == "sent_unverified"
        else:
            assert result["status"] == "ok" and data["effect_verified"] and data["cursor_verified"]
            assert data["observed"] == {"source": "empty", "destination": "item", "cursor": "empty"}
            assert data["cursor_state"] == "empty" and data["cursor_position"] == [30, 10]

    run(desktop, scenario, "inventory")


@pytest.mark.parametrize("failure", [
    None, "lost_pick", "wrong_pick", "changed_probe", "omitted_probe", "lost_before_place", "lost_on_hover",
    "unreleased", "refilled", "replacement",
])
def test_pick_and_place_require_cursor_sprite_to_follow_pointer(failure):
    desktop = _TransferDesktop()
    click = desktop.click
    move = desktop.move_to

    def click_item(x, y, **kwargs):
        click(x, y, **kwargs)
        if desktop.cursor == (-34, 10):
            if failure == "lost_pick":
                desktop.held = 0
            elif failure == "wrong_pick":
                desktop.held = 145
        elif failure == "unreleased":
            desktop.held = 144
            desktop.pixels[8:12, 12:16] = 0
        elif failure == "refilled":
            desktop.pixels[8, 4] = 1
        elif failure == "replacement":
            desktop.pixels[8, 12] = 145

    def move_to(x, y, duration):
        move(x, y, duration)
        if failure == "lost_on_hover" and x == -26:
            desktop.held = 0

    desktop.click = click_item
    desktop.move_to = move_to

    async def scenario(observe, call):
        key = (await observe())["frame_id"]
        args = dict(MOVE, cursor_probe=_PROBE, timeout_ms=0)
        result, content = await call("move_verified", frame_id=key, mode="pick", **args)
        picked = result["data"]
        assert desktop.events == [("click", (-34, 10))]
        if failure in {"lost_pick", "wrong_pick"}:
            assert result["error"] and "continuation_id" not in picked
            assert not picked["effect_verified"] and not picked["cursor_verified"]
            assert picked["observed"]["cursor"] == ("empty" if failure == "lost_pick" else "unknown")
            return
        assert picked["cursor_verified"] and picked["cursor_state"] == "item", result
        assert picked["observed"] == {"source": "empty", "destination": "empty", "cursor": "item"}
        assert desktop.cursor == (-10, 10)
        with Image.open(io.BytesIO(base64.b64decode(content[0].data))) as image:
            assert image.size == (12, 4)
            assert [image.getpixel((x, 2))[0] for x in (2, 6, 10)] == [0, 0, 144]
        if failure == "changed_probe":
            args["cursor_probe"] = rect(32, 8)
        elif failure == "omitted_probe":
            del args["cursor_probe"]
        elif failure == "lost_before_place":
            desktop.held = 0
        continuation = picked["continuation_id"]
        result, _ = await call("move_verified", frame_id=continuation, mode="place", **args)
        placed = result["data"]
        if failure in {"changed_probe", "omitted_probe", "lost_before_place", "lost_on_hover"}:
            assert result["error"] and not placed["input_sent"] and not placed["effect_verified"]
            assert desktop.events == [("click", (-34, 10))]
        else:
            assert desktop.events == [("click", (-34, 10)), ("click", (-26, 10))]
            assert placed["operation_id"] == picked["operation_id"] and placed["input_sent"]
            if failure:
                assert result["error"] and not placed["effect_verified"] and not placed["cursor_verified"]
                if failure == "unreleased":
                    assert placed["observed"] == {"source": "empty", "destination": "empty", "cursor": "item"}
            else:
                assert result["status"] == "ok" and placed["effect_verified"] and placed["cursor_verified"]
                assert placed["last_confirmed_step"] == "placed" and placed["cursor_state"] == "empty"
                assert placed["observed"] == {"source": "empty", "destination": "item", "cursor": "empty"}
        replay, _ = await call("move_verified", frame_id=continuation, mode="place", **args)
        assert replay["error"] == "stale_frame"

    run(desktop, scenario, "inventory")
