from __future__ import annotations

import dataclasses

import pytest

from winact_mcp.core.display_topology import (
    CoordinateRequest,
    CoordinateResolver,
    DisplayTopologyService,
    DisplayTopologySnapshot,
    MonitorInfo,
    ResolvedCoordinate,
)

# Mixed-DPI two-monitor fixture (per 02-01-PLAN.md):
#   primary:   bounds (0, 0, 1920, 1080), dpi 96, is_primary
#   secondary: bounds (-1920, 0, 0, 1080), dpi 144 (150%), non-primary
#   virtual:   left=-1920 top=0 width=3840 height=1080 -> signed bounds (-1920, 0, 1920, 1080)
PRIMARY_RAW = {
    "bounds": (0, 0, 1920, 1080),
    "work": (0, 0, 1920, 1040),
    "dpi_x": 96,
    "dpi_y": 96,
    "primary": True,
    "device": "\\\\.\\DISPLAY1",
}
SECONDARY_RAW = {
    "bounds": (-1920, 0, 0, 1080),
    "work": (-1920, 0, 0, 1080),
    "dpi_x": 144,
    "dpi_y": 144,
    "primary": False,
    "device": "\\\\.\\DISPLAY2",
}
VIRTUAL_RAW = {"left": -1920, "top": 0, "width": 3840, "height": 1080}


def fake_enumerator(*, monitors=(PRIMARY_RAW, SECONDARY_RAW), virtual=VIRTUAL_RAW):
    """Return an enumerate_fn returning a stable raw-topology dict."""

    def _enumerate() -> dict:
        return {
            "virtual": dict(virtual),
            "monitors": [dict(monitor) for monitor in monitors],
        }

    return _enumerate


def mutating_enumerator():
    """Return an enumerate_fn whose second call mutates one bound and one dpi."""
    calls = {"n": 0}

    def _enumerate() -> dict:
        calls["n"] += 1
        primary = dict(PRIMARY_RAW)
        secondary = dict(SECONDARY_RAW)
        if calls["n"] > 1:
            primary["bounds"] = (0, 0, 1920, 1100)  # layout changed
            secondary["dpi_x"] = 120  # dpi changed
        return {"virtual": dict(VIRTUAL_RAW), "monitors": [primary, secondary]}

    return _enumerate


def make_snapshot(*, generation: int = 1, fingerprint: str = "fp1", collected_at: float = 1.0):
    primary = MonitorInfo(
        bounds=(0, 0, 1920, 1080),
        dpi_x=96,
        dpi_y=96,
        is_primary=True,
        device="\\\\.\\DISPLAY1",
    )
    secondary = MonitorInfo(
        bounds=(-1920, 0, 0, 1080),
        dpi_x=144,
        dpi_y=144,
        is_primary=False,
        device="\\\\.\\DISPLAY2",
    )
    return DisplayTopologySnapshot(
        virtual_bounds=(-1920, 0, 1920, 1080),
        monitors=(primary, secondary),
        generation=generation,
        fingerprint=fingerprint,
        collected_at=collected_at,
    )


def test_core_dataclasses_are_constructible_and_frozen() -> None:
    monitor = MonitorInfo(
        bounds=(0, 0, 1920, 1080),
        dpi_x=96,
        dpi_y=96,
        is_primary=True,
        device="\\\\.\\DISPLAY1",
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        monitor.dpi_x = 120  # type: ignore[misc]

    snapshot = make_snapshot()
    with pytest.raises(dataclasses.FrozenInstanceError):
        snapshot.generation = 99  # type: ignore[misc]

    request = CoordinateRequest(space="virtual_physical_px", x=1, y=2)
    with pytest.raises(dataclasses.FrozenInstanceError):
        request.x = 5  # type: ignore[misc]

    resolved = ResolvedCoordinate(
        x=1, y=2, space="virtual_physical_px", monitor=monitor, dpi=(96, 96), generation=1
    )
    with pytest.raises(dataclasses.FrozenInstanceError):
        resolved.x = 9  # type: ignore[misc]


def test_resolve_identity_inside_virtual_rect_stamps_monitor_dpi_and_generation() -> None:
    snapshot = make_snapshot(generation=3, fingerprint="fp3")
    resolver = CoordinateResolver()
    request = CoordinateRequest(space="virtual_physical_px", x=500, y=500)
    resolution = resolver.resolve(request, snapshot)
    assert resolution.ok is True
    assert resolution.reason is None
    resolved = resolution.resolved
    assert resolved is not None
    assert (resolved.x, resolved.y) == (500, 500)
    assert resolved.monitor is not None
    assert resolved.monitor.is_primary is True
    assert resolved.dpi == (96, 96)
    assert resolved.generation == 3


def test_resolve_negative_origin_non_primary_monitor_not_clamped() -> None:
    snapshot = make_snapshot()
    resolver = CoordinateResolver()
    request = CoordinateRequest(space="virtual_physical_px", x=-1000, y=500)
    resolution = resolver.resolve(request, snapshot)
    assert resolution.ok is True
    resolved = resolution.resolved
    assert resolved is not None
    assert resolved.x == -1000  # never clamped to 0 (Pitfall 3)
    assert resolved.y == 500
    assert resolved.monitor is not None
    assert resolved.monitor.is_primary is False


def test_resolve_window_logical_dip_converts_using_monitor_dpi() -> None:
    snapshot = make_snapshot()
    resolver = CoordinateResolver()
    # secondary monitor (index 1) is 150% scaled (dpi 144); origin is (-1920, 0).
    request = CoordinateRequest(space="window_logical_dip", x=100, y=50, monitor=1)
    resolution = resolver.resolve(request, snapshot)
    assert resolution.ok is True
    resolved = resolution.resolved
    assert resolved is not None
    assert resolved.x == -1920 + round(100 * (144 / 96))
    assert resolved.y == 0 + round(50 * (144 / 96))
    assert resolved.dpi == (144, 144)
    assert resolved.monitor is not None
    assert resolved.monitor.is_primary is False


def test_resolve_out_of_virtual_bounds_is_rejected_without_guessing() -> None:
    snapshot = make_snapshot()
    resolver = CoordinateResolver()
    request = CoordinateRequest(space="virtual_physical_px", x=5000, y=5000)
    resolution = resolver.resolve(request, snapshot)
    assert resolution.ok is False
    assert resolution.resolved is None
    assert resolution.reason == "OUT_OF_VIRTUAL_BOUNDS"


def test_resolve_unknown_space_and_missing_monitor_return_structured_reasons() -> None:
    snapshot = make_snapshot()
    resolver = CoordinateResolver()

    unknown_space = resolver.resolve(
        CoordinateRequest(space="teleport", x=1, y=1), snapshot
    )
    assert unknown_space.ok is False
    assert unknown_space.reason == "UNKNOWN_SPACE"

    missing_monitor = resolver.resolve(
        CoordinateRequest(space="window_logical_dip", x=1, y=1, monitor=99), snapshot
    )
    assert missing_monitor.ok is False
    assert missing_monitor.reason == "MONITOR_NOT_FOUND"


def test_snapshot_generation_and_fingerprint_stable_when_unchanged() -> None:
    service = DisplayTopologyService(enumerate_fn=fake_enumerator(), clock=lambda: 1.0)
    first = service.snapshot()
    second = service.snapshot()
    assert first.generation == second.generation
    assert first.fingerprint == second.fingerprint


def test_snapshot_generation_bumps_by_one_on_layout_or_dpi_change() -> None:
    service = DisplayTopologyService(enumerate_fn=mutating_enumerator(), clock=lambda: 1.0)
    first = service.snapshot()
    second = service.snapshot()
    assert second.generation == first.generation + 1
    assert second.fingerprint != first.fingerprint


def test_snapshot_collected_at_uses_injected_clock() -> None:
    ticks = iter([10.0, 20.0])
    service = DisplayTopologyService(
        enumerate_fn=fake_enumerator(), clock=lambda: next(ticks)
    )
    first = service.snapshot()
    second = service.snapshot()
    assert first.collected_at == 10.0
    assert second.collected_at == 20.0
