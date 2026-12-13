from __future__ import annotations

from typing import Any

import pytest

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
from winact_mcp.core.display_topology import CoordinateResolver, DisplayTopologyService
from winact_mcp.runtime import _action_engine_verify_fn
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import click


class Desktop:
    name = "fake"

    def __init__(self, *, change_at: float | None = None, capture_failure: bool = False) -> None:
        self.now = 0.0
        self.change_at = change_at
        self.capture_failure = capture_failure
        self.clicks = 0
        self.samples = 0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def click(self, *args: Any, **kwargs: Any) -> None:
        self.clicks += 1

    def mouse_up(self, *args: Any, **kwargs: Any) -> None:
        pass

    def capture(self, *, region: Any) -> CaptureFrame:
        if self.capture_failure and self.clicks:
            raise RuntimeError("capture failed")
        self.samples += 1
        value = 255 if self.change_at is not None and self.now >= self.change_at else 0
        return CaptureFrame(
            backend="fake", width=region.width, height=region.height,
            stride=region.width * 3, pixel_format="RGB8",
            data=bytes([value]) * (region.width * region.height * 3),
        )


def context_for(desktop: Desktop, *, with_capture: bool = True) -> ToolContext:
    topology = DisplayTopologyService(enumerate_fn=lambda: {
        "virtual": {"left": 0, "top": 0, "width": 800, "height": 600},
        "monitors": [{
            "bounds": (0, 0, 800, 600), "dpi_x": 96, "dpi_y": 96,
            "primary": True, "device": "FAKE0",
        }],
    })
    guard = TargetGuard(active_window_fn=dict, hit_test_fn=lambda *_: {})
    registry = HeldInputRegistry()
    engine = VerifiedActionEngine(
        topology=topology, resolver=CoordinateResolver(), target_guard=guard,
        registry=registry, verify_fn=_action_engine_verify_fn,
        clock=lambda: desktop.now, sleep_fn=desktop.sleep,
    )
    backends = {
        "input": desktop, "input_registry": registry, "action_engine": engine,
        "display_topology": topology, "target_guard": guard, "sleep": desktop.sleep,
    }
    if with_capture:
        backends["capture"] = desktop
    return ToolContext(backends=backends)


def test_delayed_click_change_is_verified_using_actual_captured_pixels() -> None:
    desktop = Desktop(change_at=0.25)
    result = click(context_for(desktop), x=100, y=100)
    assert result.status == "ok"
    assert result.data["status"] == "clicked"
    assert desktop.clicks == 1
    assert result.data["evidence"]["verdict"]["matched"] is True
    assert desktop.samples > 2
    assert desktop.now <= 0.5


def test_unchanged_automatic_crop_does_not_claim_failed_delivery() -> None:
    desktop = Desktop()
    result = click(context_for(desktop), x=100, y=100)
    assert result.status == "unavailable"
    assert result.error == "verification_inconclusive"
    assert result.data["status"] == "UNVERIFIED"
    assert result.data["next_step"] == "observe_before_retry"
    assert result.data["evidence"]["delivery_completed"] is True
    assert result.data["evidence"]["verdict"]["matched"] is False
    assert result.data["action_receipt"]["status"] == "UNVERIFIED"
    assert desktop.clicks == 1


@pytest.mark.parametrize("expectation", [
    {"verify": True},
    {"verify_condition": {"kind": "changed"}},
    {"verify_region": {"left": 0, "top": 0, "width": 100, "height": 100}},
    {"diff_threshold": 0.01},
])
def test_explicit_unmet_click_postcondition_still_fails(expectation: dict[str, Any]) -> None:
    desktop = Desktop()
    result = click(context_for(desktop), x=100, y=100, **expectation)
    assert result.status == "error"
    assert result.error == "verification_failed"
    assert result.data["status"] == "VERIFICATION_FAILED"
    assert result.data["next_step"] == "observe_before_retry"
    assert desktop.clicks == 1


def test_missing_capture_reports_unverified_after_single_delivery() -> None:
    desktop = Desktop()
    result = click(context_for(desktop, with_capture=False), x=100, y=100)
    assert result.status == "unavailable"
    assert result.data["status"] == "UNVERIFIED"
    assert result.data["evidence"]["verdict"]["matched"] is None
    assert result.data["evidence"]["verdict"]["error"] == "verification_input_unavailable"
    assert desktop.clicks == 1


def test_capture_exception_after_click_is_not_downgraded_to_implicit_no_change() -> None:
    desktop = Desktop(capture_failure=True)
    result = click(context_for(desktop), x=100, y=100)
    assert result.status == "error"
    assert result.error == "verification_failed"
    assert result.data["evidence"]["verification_stage"] == "after_capture"
    assert result.data["evidence"]["delivery_completed"] is True
    assert desktop.clicks == 1
