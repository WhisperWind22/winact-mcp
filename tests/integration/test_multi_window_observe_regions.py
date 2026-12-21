"""Public observe_regions calls against a deterministic Win32 desktop model."""

import asyncio
import base64
import io
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from tests.integration.test_checked_tools import Desktop, rect, run
from winact_mcp.backends.win32 import PyWin32WindowBackend
from winact_mcp.backends import window_sidecar
from winact_mcp.core.display_topology import DisplayTopologyService
from winact_mcp.extensions.native.sidecar import (
    NativeSidecarError, NativeSidecarFrame, NativeSidecarTimeout, NativeSidecarWindowUnavailable,
)
from winact_mcp.runtime import RuntimePolicy


class WindowDesktop(Desktop):
    def __init__(self):
        super().__init__()
        self.pixels = np.full((100, 360, 3), 199, dtype=np.uint8)
        self.boxes = {
            10: (-40, 0, 40, 80), 11: (50, 10, 130, 90), 12: (150, 20, 230, 100), 13: (240, 0, 320, 80),
        }
        self.pids = {hwnd: hwnd + 41 for hwnd in self.boxes}
        self.z_order = list(self.boxes)
        self.hidden = set()
        self.minimized = set()
        self.cloaked = set()
        self.shaped = set()
        self.layered = set()
        self.children = set()
        self.visible_bounds = {}
        self.requests = []
        self.on_capture = lambda _: None
        self.dpi_context = -2  # DPI_AWARENESS_CONTEXT_SYSTEM_AWARE
        self.dpi_failure = False
        self.virtualized_reads = []
        self.policy = RuntimePolicy(input_enabled=False)
        gui = SimpleNamespace(
            IsWindow=lambda h: h in self.boxes, IsIconic=lambda h: h in self.minimized,
            IsWindowVisible=lambda h: h not in self.hidden, GetWindowRect=self.window_rect,
            GetWindow=self.get_window, GetWindowLong=self.get_window_long,
        )
        process = SimpleNamespace(GetWindowThreadProcessId=lambda h: (h + 100, self.pids[h]))
        backend = PyWin32WindowBackend(module_loader={"win32gui": gui, "win32process": process}.__getitem__)
        backend._capture_window_queries = (self.dwm, lambda h, _: int(h in self.shaped))
        backend._set_capture_thread_dpi = self.set_dpi_context
        backend.capture_window_pixels = self.window_pixels
        topology = DisplayTopologyService(enumerate_fn=self.topology)
        self.extra_backends = {"windows": backend, "display_topology": topology}
        for hwnd, (left, top, right, bottom) in self.boxes.items():
            self.pixels[top:bottom, left + 40:right + 40] = (hwnd, hwnd + 100, hwnd + 200)

    def set_dpi_context(self, requested):
        if requested == -4 and self.dpi_failure:
            return None
        previous, self.dpi_context = self.dpi_context, requested
        return previous

    def window_rect(self, hwnd):
        if self.dpi_context != -4:
            self.virtualized_reads.append(hwnd)
            return tuple(n * 2 // 3 for n in self.boxes[hwnd])
        return self.boxes[hwnd]

    def topology(self):
        assert self.dpi_context == -4
        return {
            "virtual": rect(-40, 0, 360, 100),
            "monitors": [
                {"bounds": (-40, 0, 40, 100), "dpi_x": 96, "dpi_y": 96},
                {"bounds": (40, 0, 320, 100), "dpi_x": self.dpi, "dpi_y": self.dpi},
            ],
        }

    def get_window_long(self, hwnd, index):
        if index == -16:
            return 0x40000000 if hwnd in self.children else 0
        assert index == -20
        return 0x80000 if hwnd in self.layered else 0

    def get_window(self, hwnd, command):
        if command == 0:
            return self.z_order[0]
        index = self.z_order.index(hwnd) + (1 if command == 2 else -1)
        return self.z_order[index] if 0 <= index < len(self.z_order) else 0

    def dwm(self, hwnd, member, output, _):
        if member == 14:
            output._obj.value = int(hwnd in self.cloaked)
        else:
            assert member == 9
            r = output._obj
            r.left, r.top, r.right, r.bottom = self.visible_bounds.get(hwnd, self.boxes[hwnd])
        return 0

    def active_window(self):
        pytest.fail("must not inspect or change foreground")

    def move_to(self, *_):
        pytest.fail("must not move the pointer")

    def cursor_position(self):
        pytest.fail("must not inspect the pointer")

    def capture(self, **kwargs):
        pytest.fail("multi-window capture must not read the desktop")

    def window_pixels(self, hwnd, native):
        self.requests.append(hwnd)
        x, y, right, bottom = self.visible_bounds.get(hwnd, self.boxes[hwnd])
        width, height = right - x, bottom - y
        bgra = np.full((height, width, 4), (hwnd + 200, hwnd + 100, hwnd, 255), dtype=np.uint8)
        self.on_capture(hwnd)
        return NativeSidecarFrame(width, height, width * 4, "BGRA8", bgra.tobytes(), 1, 0)

    def add_overlay(self):
        # A single pixel overlapping the interior, away from common sample points.
        self.boxes[99] = (71, 31, 72, 32)
        self.z_order.insert(0, 99)


def crop(name="a", x=20, y=20, w=4, h=3):
    return {"id": name, **rect(x, y, w, h)}


def target(hwnd, *regions):
    return {"hwnd": hwnd, "pid": hwnd + 41, "regions": list(regions) or [crop()]}


def get_image(content):
    assert len(content) == 1 and content[0].type == "image"
    return np.asarray(Image.open(io.BytesIO(base64.b64decode(content[0].data))))


@pytest.mark.parametrize("count", [2, 3, 4])
def test_visible_windows_have_independent_coordinates_and_one_bounded_sheet(count):
    desktop = WindowDesktop()
    desktop.dpi = 144
    assert desktop.lease.release(token=desktop.token)["released"]
    handles = [10, 11, 12, 13][:count]
    shapes = [crop("a", w=2), crop("b", x=30, y=26, w=5, h=2)]
    targets = [target(10, *shapes), *(target(hwnd, crop(x=26)) for hwnd in handles[1:])]

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=targets)
        assert result["status"] == "ok", result
        data = result["data"]
        assert data["coordinate_space"] == "virtual_physical_px"
        assert data["actionable"] is False and data["simultaneous"] is False and "frame_id" not in data
        assert [(row["hwnd"], row["pid"], row["status"]) for row in data["targets"]] == [
            (hwnd, hwnd + 41, "captured") for hwnd in handles
        ]
        image = get_image(content)
        assert image.shape == (5 + 3 * (count - 1), 5, 3)
        offset = 0
        for row, request in zip(data["targets"], targets, strict=True):
            hwnd = row["hwnd"]
            left, top, *_ = desktop.boxes[hwnd]
            for entry, region in zip(row["regions"], request["regions"], strict=True):
                x, y, w, h = (region[key] for key in ("left", "top", "width", "height"))
                assert entry["origin"] == [left + x, top + y] and entry["window_origin"] == [x, y]
                assert entry["sheet"] == rect(0, offset, w, h)
                assert data["started_unix_ms"] <= entry["started_unix_ms"] <= entry["finished_unix_ms"] <= data[
                    "finished_unix_ms"
                ]
                assert np.all(image[offset:offset + h, :w] == (hwnd, hwnd + 100, hwnd + 200))
                assert not image[offset:offset + h, w:].any()
                offset += h

    run(desktop, scenario)
    assert desktop.requests == handles
    assert desktop.dpi_context == -2 and not desktop.virtualized_reads
    assert not desktop.events


@pytest.mark.parametrize("change,reason", [
    ("pid", "target_mismatch"), ("thread", "window_or_display_changed"), ("geometry", "window_or_display_changed"),
    ("hidden", "window_hidden"), ("minimized", "window_minimized"), ("cloaked", "window_hidden"),
    ("overlap", "occluded"), ("display", "window_or_display_changed"),
])
def test_post_capture_change_discards_all_pixels_for_that_window(change, reason):
    desktop = WindowDesktop()
    desktop.minimized.add(12)

    def on_capture(hwnd):
        if hwnd != 11:
            return
        if change == "pid":
            desktop.pids[11] = 83
        elif change == "thread":
            desktop.extra_backends["windows"]._process.GetWindowThreadProcessId = lambda h: (h + 200, desktop.pids[h])
        elif change == "geometry":
            desktop.boxes[11] = (51, 10, 131, 90)
        elif change == "overlap":
            desktop.add_overlay()
        elif change == "display":
            desktop.dpi = 120
        else:
            getattr(desktop, change).add(11)

    desktop.on_capture = on_capture

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=[target(10), target(11, crop(), crop("b", x=30)), target(12)])
        data = result["data"]
        first, rejected, minimized = data["targets"]
        assert first["status"] == "captured"
        assert rejected == {"hwnd": 11, "pid": 52, "status": "unavailable", "reason": reason, "regions": []}
        assert minimized == {"hwnd": 12, "pid": 53, "status": "unavailable", "reason": "window_minimized", "regions": []}
        assert np.all(get_image(content) == (10, 110, 210))

    run(desktop, scenario)
    assert desktop.requests == [10, 11]
    assert desktop.dpi_context == -2 and not desktop.virtualized_reads
    assert not desktop.events


@pytest.mark.parametrize("case,reason", [
    ("overlap", "occluded"), ("minimized", "window_minimized"), ("hidden", "window_hidden"),
    ("cloaked", "window_hidden"), ("foreign_pid", "target_mismatch"), ("child", "target_mismatch"),
    ("shaped", "window_surface_unsupported"), ("layered", "window_surface_unsupported"),
    ("frame", "outside_window"), ("monitor", "outside_monitor"), ("corner", "window_corner_unverified"),
    ("large_surface", "window_surface_too_large"),
    ("z_order", "ownership_unavailable"),
])
def test_pre_capture_evidence_refuses_unsafe_pixels(case, reason):
    desktop = WindowDesktop()
    args = target(11)
    if case == "overlap":
        desktop.add_overlay()
    elif case == "foreign_pid":
        args["pid"] = 53
    elif case == "child":
        desktop.children.add(11)
    elif case == "frame":
        desktop.visible_bounds[11] = (71, 10, 130, 90)
    elif case == "monitor":
        desktop.boxes[11] = (301, 10, 381, 90)
    elif case == "large_surface":
        desktop.boxes[11] = (50, 10, 4050, 4010)
    elif case == "corner":
        args["regions"] = [crop(x=0, y=0)]
    elif case == "z_order":
        desktop.z_order.remove(11)
    else:
        getattr(desktop, case).add(11)
    desktop.hidden.add(12)

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=[args, target(12)])
        assert result["status"] == "ok" and "image" not in {block.type for block in content}
        assert [row["reason"] for row in result["data"]["targets"]] == [reason, "window_hidden"]

    run(desktop, scenario)
    assert not desktop.requests and not desktop.events


def test_wgc_crop_uses_visible_origin_not_outer_window_origin():
    desktop = WindowDesktop()
    desktop.visible_bounds[11] = (55, 12, 125, 80)

    def capture(hwnd, native):
        desktop.requests.append(hwnd)
        pixels = np.zeros((68, 70, 4), dtype=np.uint8)
        pixels[:, :, 3] = 255
        pixels[18:21, 15:19, :3] = (30, 20, 10)
        return NativeSidecarFrame(70, 68, 280, "BGRA8", pixels.tobytes(), 1, 0)

    desktop.extra_backends["windows"].capture_window_pixels = capture
    desktop.hidden.add(12)

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=[target(11), target(12)])
        assert result["data"]["targets"][0]["regions"][0]["origin"] == [70, 30]
        assert np.all(get_image(content) == (10, 20, 30))

    run(desktop, scenario)
    assert desktop.requests == [11] and desktop.dpi_context == -2


def test_transient_overlay_never_enters_hwnd_frame():
    desktop = WindowDesktop()

    def overlay(hwnd):
        if hwnd == 11:
            desktop.add_overlay()
            desktop.pixels[31, 111] = (240, 5, 9)  # Foreign pixels are available only on the desktop.
            desktop.z_order.remove(99)

    desktop.on_capture = overlay

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=[target(10), target(11)])
        assert [row["status"] for row in result["data"]["targets"]] == ["captured", "captured"]
        assert np.all(get_image(content)[3:] == (11, 111, 211))

    run(desktop, scenario)
    assert desktop.requests == [10, 11] and not desktop.events


@pytest.mark.parametrize("case,reason", [
    ("timeout", "window_capture_timeout"), ("native_error", "window_capture_failed"),
    ("generic_with_same_code", "window_capture_failed"),
    ("window_item_unavailable", "wgc_window_item_unavailable"),
    ("geometry", "window_capture_geometry_mismatch"), ("alpha", "window_surface_unsupported"),
    ("unavailable", "window_sidecar_unavailable"),
])
def test_sidecar_failure_returns_no_pixels_and_restores_dpi(case, reason, monkeypatch):
    desktop = WindowDesktop()
    desktop.minimized.add(12)
    del desktop.extra_backends["windows"].capture_window_pixels

    def capture(hwnd, config):
        desktop.requests.append(hwnd)
        if case == "timeout":
            raise NativeSidecarTimeout("private timeout detail")
        if case == "native_error":
            raise NativeSidecarError("private capture detail")
        if case == "generic_with_same_code":
            raise NativeSidecarError("wgc_window_item_unavailable")
        if case == "window_item_unavailable":
            raise NativeSidecarWindowUnavailable("private capture detail")
        if case == "unavailable":
            raise RuntimeError("window_sidecar_unavailable")
        width, height = (79, 80) if case == "geometry" else (80, 80)
        return NativeSidecarFrame(width, height, width * 4, "BGRA8", bytes(width * height * 4), 1, 0)

    monkeypatch.setattr(window_sidecar, "capture_wgc", capture)

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=[target(11), target(12)])
        results = result["data"]["targets"]
        assert [(row["status"], row["reason"], row["regions"]) for row in results] == [
            ("unavailable", reason, []), ("unavailable", "window_minimized", []),
        ]
        assert "private capture detail" not in str(result)
        assert not any(block.type == "image" for block in content)

    run(desktop, scenario)
    assert desktop.requests == [11] and desktop.dpi_context == -2 and not desktop.events


def test_dpi_context_failure_never_reads_geometry_or_pixels():
    desktop = WindowDesktop()
    desktop.dpi_failure = True

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=[target(10), target(11)])
        assert {row["reason"] for row in result["data"]["targets"]} == {"window_dpi_unavailable"}
        assert not any(block.type == "image" for block in content)

    run(desktop, scenario)
    assert not desktop.requests and not desktop.virtualized_reads and desktop.dpi_context == -2


@pytest.mark.parametrize("targets,extra,reason", [
    ([target(10), target(11, crop(w=16385))], {}, "regions_too_large"),
    ([target(10), target(11, crop(h=16384))], {}, "regions_too_large"),
    ([target(10, crop(w=1000, h=1)), target(11, crop(w=1, h=2000))], {}, "regions_too_large"),
    ([target(10, *(crop(str(i)) for i in range(16))), target(11)], {}, "invalid_regions"),
    ([target(10, crop(), crop()), target(11)], {}, "invalid_regions"),
    ([target(10), target(10)], {}, "duplicate_capture_target"),
    ([target(10), target(11)], {"hwnd": 10}, "conflicting_capture_targets"),
    ([target(10), target(11)], {"regions": [crop()]}, "conflicting_capture_targets"),
])
def test_invalid_requests_are_rejected_before_sampling(targets, extra, reason):
    desktop = WindowDesktop()

    async def scenario(_, call):
        result, content = await call("observe_regions", targets=targets, **extra)
        assert result["error"] == reason and not any(block.type == "image" for block in content)

    run(desktop, scenario)
    assert not desktop.requests and not desktop.events


def test_public_schema_and_capture_id_cannot_authorize_input():
    desktop = WindowDesktop()
    desktop.policy = RuntimePolicy(input_enabled=True)

    async def session():
        async with create_connected_server_and_client_session(desktop.app("checked"), raise_exceptions=True) as client:
            await client.initialize()
            tools = await client.list_tools()
            schema = next(tool.inputSchema for tool in tools.tools if tool.name == "observe_regions")
            targets = schema["properties"]["targets"]
            assert "not simultaneous" in targets["description"]
            assert targets["anyOf"][0]["minItems"] == 2 and targets["anyOf"][0]["maxItems"] == 4
            for name in ("WindowCaptureTarget", "WindowCrop"):
                assert all(p.get("description") for p in schema["$defs"][name]["properties"].values())
            for invalid in ([target(10)], [target(10)] * 5, [target(10), {"hwnd": 11, "regions": [crop()]}]):
                result = await client.call_tool("observe_regions", {"targets": invalid})
                assert result.isError
            assert not desktop.requests
            result = await client.call_tool("observe_regions", {"targets": [target(10), target(11)]})
            deny = await client.call_tool("act_checked", {
                "frame_id": result.structuredContent["data"]["capture_id"], "x": 1, "y": 1,
                "guard": rect(0, 0), "effect": rect(8, 8), "control_lease_token": desktop.token,
            })
            assert deny.structuredContent["error"] == "stale_frame"
            assert not deny.structuredContent["data"]["input_sent"]

    try:
        asyncio.run(session())
    finally:
        desktop.lease.close()
    assert not desktop.events


@pytest.mark.parametrize("denied", ["screenshot", "observe", "observe_regions"])
def test_existing_capture_policy_remains_in_effect(denied):
    desktop = WindowDesktop()
    desktop.policy = SimpleNamespace(allow_tool=lambda name, _: name != denied)

    async def scenario(_, call):
        result, _ = await call("observe_regions", targets=[target(10), target(11)])
        assert result["error"] == "policy_denied"

    run(desktop, scenario)
    assert not desktop.requests
