"""Fresh, read-only panel comparisons on the shipped PoE2 MCP surface."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event, Timer
import time
from types import SimpleNamespace

import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, ITEM, rect, run
from tests.integration.test_frame_delivery import _pixels
from winact_mcp.core import frame_target, region_capture
from winact_mcp.deployment import _close_context
from winact_mcp.state.frames import FrameRefusal
from winact_mcp.tools.checked import CheckedTools
from winact_mcp.tools.checked_observation import ObservationTools


REGIONS = [{"id": "tab", **rect(8, 4, 8, 4)}, {"id": "left", **rect(4, 8)},
           {"id": "right", **rect(24, 8, 8, 6)}]


class ComparisonDesktop(Desktop):
    tool_profile = "poe2"

    def __init__(self):
        super().__init__()
        self.response = "normal"
        self.grabs = []
        self.ownership = True
        self.after_capture = None

    def regions_unoccluded(self, hwnd, regions):
        return self.ownership

    def capture(self, *, region, **kwargs):
        self.grabs.append(region)
        result = super().capture(region=region, **kwargs)
        if self.after_capture:
            self.after_capture()
        return result


async def baseline(call):
    result, content = await call("observe_regions", hwnd=10, regions=REGIONS, landmarks=["tab"])
    assert result["status"] == "ok" and content[0].type == "image"
    assert result["data"]["comparison"] == "baseline" and result["data"]["process_id"] == 51
    return result["data"]["capture_id"]


def test_capture_is_fresh_and_only_changed_crops_leave_the_server():
    desktop = ComparisonDesktop()
    desktop.lease.release(token=desktop.token)

    async def scenario(_, call):
        help_data, _ = await call("tool_help", name="observe_regions")
        props = help_data["data"]["inputSchema"]["properties"]
        assert "Never authorizes input" in props["compare_to"]["description"]
        assert "stable named crops" in props["landmarks"]["description"]
        key = await baseline(call)
        desktop.pixels[5, 5] = 255  # Between crops, inside the bounding rectangle.
        stable, blocks = await call("observe_regions", hwnd=10, compare_to=key)
        assert not blocks and stable["data"]["comparison"] == "unchanged"
        assert stable["data"]["changed"] == stable["data"]["unknown"] == []
        desktop.pixels[8:14, 24:32] = (10, 20, 30)
        changed, blocks = await call("observe_regions", hwnd=10, compare_to=key)
        data = changed["data"]
        assert data["comparison"] == "changed" and data["changed"] == ["right"] and data["unknown"] == []
        assert data["regions"] == [{"id": "right", "origin": [-16, 8], "window_origin": [24, 8], "sheet": rect(0, 0, 8, 6)}]
        assert _pixels(blocks).shape == (6, 8, 3)
        assert np.all(_pixels(blocks) == [10, 20, 30])
        for observation in (stable, changed):
            assert "frame_id" not in observation["data"] and not observation["data"]["actionable"]
        assert len(desktop.grabs) == 3 and desktop.grabs[0] == desktop.grabs[1] == desktop.grabs[2]
        assert desktop.cursor == (-39, 2) and not desktop.events
        desktop.token = desktop.lease.acquire(owner="test", ttl_ms=30000)["lease"]["token"]
        refused, _ = await call("act_checked", frame_id=key, x=6, y=10, effect=rect(24, 8))
        assert refused["error"] == "stale_frame" and not refused["data"]["input_sent"]

    run(desktop, scenario, "poe2")


@pytest.mark.parametrize("fault,error,grabs", [
    ("wrong_hwnd", "baseline_target_mismatch", 1),
    ("wrong_foreground", "target_mismatch", 1),
    ("outside_window", "outside_window", 1),
    ("geometry_during_capture", "window_or_display_changed", 2),
    ("pid", "baseline_target_mismatch", 2),
    ("position", "baseline_target_mismatch", 2),
    ("dpi", "baseline_target_mismatch", 2),
    ("regions", "baseline_regions_mismatch", 1),
    ("expired", "baseline_expired", 2),
    ("occluded", "occluded", 1),
    ("occluded_during_capture", "occluded", 2),
    ("ownership_unavailable", "ownership_unavailable", 1),
    ("cursor_moved", "cursor_moved", 2),
])
def test_uncertain_capture_never_claims_unchanged(fault, error, grabs, monkeypatch):
    desktop = ComparisonDesktop()
    clock = SimpleNamespace(now=0.0)
    for module in (frame_target, region_capture):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now, time_ns=lambda: 0))

    async def scenario(_, call):
        key = await baseline(call)
        args = dict(hwnd=10, compare_to=key)
        original = desktop.window | {"rect": desktop.window["rect"].copy()}
        if fault == "wrong_hwnd":
            args["hwnd"] = 11
        elif fault == "wrong_foreground":
            desktop.window["hwnd"] = 11
        elif fault == "outside_window":
            desktop.window["rect"]["width"] = 22
        elif fault == "geometry_during_capture":
            desktop.after_capture = lambda: desktop.window["rect"].update(top=1)
        elif fault == "pid":
            desktop.window["process_id"] += 1
        elif fault == "position":
            desktop.window["rect"]["left"] += 1
        elif fault == "dpi":
            desktop.dpi = 120
        elif fault == "regions":
            args["regions"] = [{**REGIONS[0], "top": 5}, *REGIONS[1:]]
        elif fault == "expired":
            clock.now = 29
            stable, _ = await call("observe_regions", **args)
            assert stable["data"]["comparison"] == "unchanged"
            clock.now = 30
        elif fault == "occluded":
            desktop.ownership = False
        elif fault == "occluded_during_capture":
            desktop.after_capture = lambda: setattr(desktop, "ownership", False)
        elif fault == "ownership_unavailable":
            desktop.ownership = None
        elif fault == "cursor_moved":
            desktop.after_capture = lambda: setattr(desktop, "cursor", (-38, 2))
        result, blocks = await call("observe_regions", **args)
        assert result["error"] == error and result["data"]["comparison"] == "unknown"
        assert result["data"]["visual_required"] and not result["data"]["actionable"]
        assert not blocks and len(desktop.grabs) == grabs and not desktop.events
        if fault != "wrong_hwnd" and fault != "regions":
            desktop.window = original
            desktop.after_capture = None
            desktop.cursor = (-39, 2)
            desktop.ownership = True
            desktop.dpi = 96
            again, blocks = await call("observe_regions", hwnd=10, compare_to=key)
            assert again["error"] == "baseline_unavailable" and again["data"]["visual_required"]
            assert not blocks and len(desktop.grabs) == grabs

    run(desktop, scenario, "poe2")


def test_waiting_comparison_cannot_revive_reference_after_window_recovers():
    desktop = ComparisonDesktop()
    context = desktop.context()
    first = CheckedTools(context, compact=True)
    second = CheckedTools(context, compact=True)
    regions = [region_capture.NamedRegion(**r) for r in REGIONS]
    baseline_data, _, evidence = first.region_comparisons.prepare(first.target, 10, regions, ["tab"])
    key = baseline_data["capture_id"]
    first.region_comparisons.remember(key, evidence)
    in_capture, waiting = Event(), Event()

    def geometry_change():
        desktop.window["rect"]["top"] = 1
        in_capture.set()
        assert waiting.wait(2)

    def failed():
        with desktop.lease.operation():
            result = ObservationTools(first).observe_regions(hwnd=10, compare_to=key)
            desktop.after_capture = None
            desktop.window["rect"]["top"] = 0
            return result

    def subsequent():
        waiting.set()
        return ObservationTools(second).observe_regions(hwnd=10, compare_to=key)

    desktop.after_capture = geometry_change
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            outcome = pool.submit(failed)
            assert in_capture.wait(2)
            follow = pool.submit(subsequent)
            assert outcome.result(timeout=2).error == "window_or_display_changed"
            assert follow.result(timeout=2).error == "baseline_unavailable"
        assert len(desktop.grabs) == 2
    finally:
        _close_context(context)


def test_idle_expiry_and_shutdown_clear_metadata_and_cancel_timers(monkeypatch):
    desktop = ComparisonDesktop()
    context = desktop.context()
    checked = CheckedTools(context, compact=True)
    store = checked.region_comparisons
    expired = Event()
    timers = []

    class NotifyingTimer(Timer):
        def run(self):
            super().run()
            if not expired.is_set():
                expired.set()

    def timer(*args, **kwargs):
        result = NotifyingTimer(*args, **kwargs)
        timers.append(result)
        return result

    monkeypatch.setattr(region_capture, "Timer", timer)
    regions = [region_capture.NamedRegion(**r) for r in REGIONS]
    data, _, baseline = store.prepare(checked.target, 10, regions, ["tab"])
    key = data["capture_id"]
    try:
        store.remember(key, replace(baseline, expires=time.monotonic() + .2))
        assert expired.wait(3)
        timers[0].join(2)
        # No request should be required to clear the title or fingerprints.
        assert not store._baselines and not timers[0].is_alive()
        store.remember("shutdown", baseline)
        _close_context(context)
        timers[1].join(2)
        assert not store._baselines and not timers[1].is_alive()
        with pytest.raises(FrameRefusal, match="^baseline_unavailable$"):
            store.remember("late", baseline)
    finally:
        _close_context(context)


@pytest.mark.parametrize("error", ["baseline_expired", "observation_unavailable"])
def test_changed_crops_are_not_delivered_if_sheet_building_loses_evidence(error, monkeypatch):
    desktop = ComparisonDesktop()
    clock = SimpleNamespace(now=0.0)
    for module in (frame_target, region_capture):
        monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock.now, time_ns=lambda: 0))
    original_sheet = region_capture._sheet

    def build_sheet(frame, pairs):
        if error == "observation_unavailable":
            raise RuntimeError("Cannot build the crop sheet")
        result = original_sheet(frame, pairs)
        clock.now = frame_target.FRAME_TTL
        return result

    async def scenario(_, call):
        key = await baseline(call)
        desktop.pixels[8, 24] = 1
        monkeypatch.setattr(region_capture, "_sheet", build_sheet)

        result, blocks = await call("observe_regions", hwnd=10, compare_to=key)
        assert result["error"] == error and result["data"]["comparison"] == "unknown"
        assert result["data"]["visual_required"] and not blocks
        retry, blocks = await call("observe_regions", hwnd=10, compare_to=key)
        assert retry["error"] == "baseline_unavailable" and not blocks
        assert len(desktop.grabs) == 2

    run(desktop, scenario, "poe2")


def test_landmark_change_requires_new_visual_baseline():
    desktop = ComparisonDesktop()

    async def scenario(_, call):
        key = await baseline(call)
        desktop.pixels[5, 8] = 11
        desktop.pixels[8, 4] = 53
        unknown, blocks = await call("observe_regions", hwnd=10, compare_to=key)
        data = unknown["data"]
        assert data["comparison"] == "unknown" and data["visual_required"] and not blocks
        assert data["reason"] == "landmark_changed" and data["changed"] == ["tab"]
        assert data["unknown"] == ["left", "right"]
        stale, _ = await call("observe_regions", hwnd=10, compare_to=key)
        assert stale["error"] == "baseline_unavailable"
        new_key = await baseline(call)
        stable, blocks = await call("observe_regions", hwnd=10, compare_to=new_key)
        assert stable["data"]["comparison"] == "unchanged" and not blocks and not desktop.events

    run(desktop, scenario, "poe2")


def test_minimal_compact_scan_keeps_copy_evidence_and_failure_retrieval():
    desktop = ComparisonDesktop()
    original = desktop.hotkey

    def copy(*keys):
        desktop.copy = ITEM if desktop.cursor[0] == -34 else None
        original(*keys)

    desktop.hotkey = copy

    async def scenario(observe, call):
        frame_id = (await observe())["frame_id"]
        result, blocks = await call("inspect_many", frame_id=frame_id,
                                    points=[dict(id="item", x=6, y=10), dict(id="empty", x=24, y=10)],
                                    response_mode="minimal", options={"compact": True, "timeout_ms": 0})
        first, failed = result["data"]["results"]
        assert not blocks and first["status"] == "ok" and failed["status"] == "no_update"
        assert all(first[k] for k in ("fresh", "clipboard_changed", "owner_verified", "format_valid", "fingerprint"))
        assert first["confirmation"] == "pid_matched" and first["text_ref"] == "text:item"
        assert not {"item", "x", "y", "text"}.intersection(first)
        assert failed["failure_reason"] == "clipboard_not_updated" and result["data"]["retry_indices"] == [1]
        details, _ = await call("operation_results", frame_id=frame_id, control_lease_token=desktop.token)
        full_first, full_failed = details["data"]["results"]
        assert full_first["text"] == ITEM and full_first["item"]["name"] == "Quiet Pace"
        assert first["fingerprint"] == full_first["fingerprint"] and failed == full_failed
        assert desktop.events == [("ctrl", "c")] * 2

    run(desktop, scenario, "poe2")
