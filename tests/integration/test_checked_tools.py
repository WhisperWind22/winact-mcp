"""Exercise the public checked tools with a deterministic in-memory desktop."""

import asyncio
import base64
import io

import numpy as np
from PIL import Image
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
from winact_mcp.core.display_topology import CoordinateResolver, DisplayTopologyService
from winact_mcp.runtime import RuntimePolicy, _action_engine_verify_fn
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

    def app(self):
        topology = DisplayTopologyService(enumerate_fn=lambda: {
            "virtual": rect(-40, 0, 40, 24),
            "monitors": [{"bounds": (-40, 0, 0, 24), "dpi_x": self.dpi, "dpi_y": self.dpi}],
        })
        registry = HeldInputRegistry()
        guard = TargetGuard(active_window_fn=self.active_window, hit_test_fn=self.hit_test)
        engine = VerifiedActionEngine(topology=topology, resolver=CoordinateResolver(), target_guard=guard,
                                      registry=registry, lease=self.lease, verify_fn=_action_engine_verify_fn,
                                      clock=lambda: self.now, sleep_fn=self.sleep)
        context = ToolContext(policy=self.policy, backends={
            "capture": self, "windows": self, "active_window": self.active_window, "hit_test": self.hit_test,
            "input": self, "input_registry": registry, "control_lease": self.lease, "clipboard": self,
            "display_topology": topology, "action_engine": engine, "sleep": self.sleep,
        })
        return create_app(AppConfig(enabled_extensions=frozenset({"checked"})), context=context)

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

    def read_updated_text(self, previous, expected_pid):
        assert expected_pid == 51
        if self.response == "foreign":
            raise RuntimeError("clipboard_owner_mismatch")
        return self.copy if self.seq != previous else None


def run(desktop, scenario):
    async def session():
        async with create_connected_server_and_client_session(desktop.app(), raise_exceptions=True) as client:
            await client.initialize()

            async def call(tool, **args):
                if tool in {"act_checked", "move_verified", "inspect_item"}:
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


def test_cropped_signed_frame_delayed_color_and_one_shot_receipt():
    desktop = Desktop()

    async def scenario(observe, call):
        frame = await observe(region=rect(2, 2, 30, 16))
        assert frame["origin"] == [-38, 2] and frame["scale"] == 1
        desktop.pixels[16, 28] = 17  # outside the selected regions
        args = dict(frame_id=frame["frame_id"], x=4, y=8, effect=rect(22, 6), rgb=[20, 40, 60])
        result, content = await call("act_checked", **args)
        assert result["status"] == "ok", result
        assert result["data"]["input_sent"] and result["data"]["effect_verified"]
        assert result["data"]["observation"]["samples"] == 3
        with Image.open(io.BytesIO(base64.b64decode(content[0].data))) as image:
            assert image.size == (4, 4) and image.getpixel((0, 0)) == (20, 40, 60)
        replay, _ = await call("act_checked", **args)
        assert replay["error"] == "stale_frame"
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
                                    ("private sentinel", "normal", "invalid_item_format"),
                                    (ITEM, "foreign", "clipboard_owner_mismatch"),
                                    (ITEM, "focus_loss", "target_mismatch")]:
            desktop.copy, desktop.response = copy, mode
            result, _ = await call("inspect_item", frame_id=(await observe())["frame_id"], x=6, y=10, timeout_ms=0)
            assert result["error"] == failure, result
            assert result["data"]["fresh"] == (failure is None)
            if failure:
                assert "item" not in result["data"] and "private sentinel" not in str(result)
            else:
                assert result["data"]["item"]["required_level"] == 32
                assert result["data"]["item"]["item_level"] == 68
        assert desktop.events == [("ctrl", "c")] * 5
    run(desktop, scenario)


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
        else:
            assert result["error"] and desktop.events == []
    run(desktop, scenario)


@pytest.mark.parametrize("interruption", ["none", "occupied", "lost_reply", "moved_cursor", "changed_lease"])
def test_pick_requires_explicit_single_use_place(interruption):
    desktop = Desktop()
    desktop.response = "pickup"

    async def scenario(observe, call):
        original = (await observe())["frame_id"]
        picked, _ = await call("move_verified", frame_id=original, mode="pick", **MOVE)
        assert picked["data"]["last_confirmed_step"] == "picked", picked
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
            desktop.token = desktop.lease.acquire(owner="other", ttl_ms=30000, force=True)["lease"]["token"]
        placed, _ = await call("move_verified", frame_id=continuation, mode="place", **MOVE)
        if interruption == "none":
            assert placed["data"]["last_confirmed_step"] == "placed", placed
            assert placed["data"]["operation_id"] == picked["data"]["operation_id"]
            assert desktop.events == [("click", (-34, 10)), ("click", (-26, 10))]
        else:
            assert placed["error"] and desktop.events == [("click", (-34, 10))]
    run(desktop, scenario)
