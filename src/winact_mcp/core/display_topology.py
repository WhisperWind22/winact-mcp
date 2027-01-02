"""Pure display-topology and coordinate-conversion primitives; no GUI imports."""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

_KNOWN_SPACES = frozenset(
    {"virtual_physical_px", "window_logical_dip", "client_physical_px"}
)


class DisplayTopologyUnavailable(RuntimeError):
    """No trustworthy current desktop geometry is available."""


@dataclass(frozen=True, slots=True)
class MonitorInfo:
    """One physical monitor's signed bounds, per-monitor DPI, and identity."""

    bounds: tuple[int, int, int, int]  # signed L, T, R, B physical px
    dpi_x: int
    dpi_y: int
    is_primary: bool
    device: str
    # Reserved for future use: no production raw-topology producer
    # (win32.enumerate_monitors()) currently emits a "rotation" key, so this
    # is always "unknown" in practice, and _fingerprint() intentionally does
    # NOT hash it -- a rotation-only change is not part of the enforced
    # staleness/generation-bump contract today (WR-02).
    rotation: str = "unknown"
    # Some enumerators retain a legacy 96 DPI fallback for coordinate conversion.
    dpi_known: bool = True


@dataclass(frozen=True, slots=True)
class DisplayTopologySnapshot:
    """One immutable observation of the full virtual-desktop layout."""

    virtual_bounds: tuple[int, int, int, int]  # signed L, T, R, B physical px
    monitors: tuple[MonitorInfo, ...]
    generation: int
    fingerprint: str
    collected_at: float

    def contains(self, x: int, y: int) -> bool:
        """Return whether ``(x, y)`` lies inside the signed virtual rect."""
        left, top, right, bottom = self.virtual_bounds
        return left <= x <= right and top <= y <= bottom

    def monitor_for_point(self, x: int, y: int) -> MonitorInfo | None:
        """Return the monitor whose bounds contain ``(x, y)``, if any."""
        for monitor in self.monitors:
            left, top, right, bottom = monitor.bounds
            if left <= x <= right and top <= y <= bottom:
                return monitor
        return None


@dataclass(frozen=True, slots=True)
class CoordinateRequest:
    """A caller-supplied coordinate in an explicitly named space."""

    space: str
    x: int
    y: int
    monitor: int | None = None
    hwnd: int | None = None


@dataclass(frozen=True, slots=True)
class ResolvedCoordinate:
    """A resolved, stamped virtual-physical-pixel coordinate."""

    x: int
    y: int
    space: str
    monitor: MonitorInfo | None
    dpi: tuple[int, int]
    generation: int


@dataclass(frozen=True, slots=True)
class CoordinateResolution:
    """The outcome of resolving one :class:`CoordinateRequest`."""

    ok: bool
    resolved: ResolvedCoordinate | None
    reason: str | None  # OUT_OF_VIRTUAL_BOUNDS | UNKNOWN_SPACE | MONITOR_NOT_FOUND


def _monitor_by_index(
    snapshot: DisplayTopologySnapshot, index: int | None
) -> MonitorInfo | None:
    """Resolve a request's named monitor, defaulting to the primary monitor."""
    if index is not None:
        if 0 <= index < len(snapshot.monitors):
            return snapshot.monitors[index]
        return None
    for monitor in snapshot.monitors:
        if monitor.is_primary:
            return monitor
    return snapshot.monitors[0] if snapshot.monitors else None


class CoordinateResolver:
    """Pure resolver converting a declared-space request to physical pixels."""

    def resolve(
        self, request: CoordinateRequest, snapshot: DisplayTopologySnapshot
    ) -> CoordinateResolution:
        """Resolve ``request`` against ``snapshot``, never guessing or clamping."""
        if request.space not in _KNOWN_SPACES:
            return CoordinateResolution(ok=False, resolved=None, reason="UNKNOWN_SPACE")

        monitor: MonitorInfo | None = None
        if request.space == "window_logical_dip":
            monitor = _monitor_by_index(snapshot, request.monitor)
            if monitor is None:
                return CoordinateResolution(
                    ok=False, resolved=None, reason="MONITOR_NOT_FOUND"
                )
            physical_x = monitor.bounds[0] + round(request.x * (monitor.dpi_x / 96))
            physical_y = monitor.bounds[1] + round(request.y * (monitor.dpi_y / 96))
        else:
            # virtual_physical_px / client_physical_px are already physical:
            # identity after a signed-bounds range check. Negative origins are
            # ordinary here — never apply abs()/max(0, ...)/clamp (Pitfall 3).
            physical_x, physical_y = request.x, request.y

        if not snapshot.contains(physical_x, physical_y):
            return CoordinateResolution(
                ok=False, resolved=None, reason="OUT_OF_VIRTUAL_BOUNDS"
            )

        if monitor is None:
            monitor = snapshot.monitor_for_point(physical_x, physical_y)
        dpi = (monitor.dpi_x, monitor.dpi_y) if monitor is not None else (96, 96)

        resolved = ResolvedCoordinate(
            x=physical_x,
            y=physical_y,
            space=request.space,
            monitor=monitor,
            dpi=dpi,
            generation=snapshot.generation,
        )
        return CoordinateResolution(ok=True, resolved=resolved, reason=None)


def _dpi_known(raw: dict[str, Any]) -> bool:
    return raw.get("dpi_source") != "fallback_96" and int(raw.get("dpi_x", 0)) > 0 and int(raw.get("dpi_y", 0)) > 0


def _monitor_from_raw(raw: dict[str, Any]) -> MonitorInfo:
    """Build a :class:`MonitorInfo` from one raw enumerator monitor entry.

    ``rotation`` defaults to "unknown" here because the production raw
    enumerator (win32.enumerate_monitors()) never emits a "rotation" key --
    see the reserved-for-future-use note on ``MonitorInfo.rotation`` (WR-02).
    """
    raw_bounds = raw["bounds"]
    bounds = (
        int(raw_bounds[0]),
        int(raw_bounds[1]),
        int(raw_bounds[2]),
        int(raw_bounds[3]),
    )
    return MonitorInfo(
        bounds=bounds,
        dpi_x=int(raw.get("dpi_x", 96)),
        dpi_y=int(raw.get("dpi_y", 96)),
        is_primary=bool(raw.get("primary", False)),
        device=str(raw.get("device", "")),
        rotation=str(raw.get("rotation", "unknown")),
        dpi_known=_dpi_known(raw),
    )


def _fingerprint(raw: dict[str, Any]) -> str:
    """Return a stable sha256 fingerprint over sorted layout + DPI fields.

    Deliberately does not hash a "rotation" field: no production raw
    enumerator emits one today, so it is not part of the enforced
    staleness/generation-bump contract (see ``MonitorInfo.rotation``, WR-02).
    """
    virtual = raw.get("virtual", {})
    monitor_tuples = sorted(
        (
            tuple(monitor.get("bounds", ())),
            int(monitor.get("dpi_x", 0)),
            int(monitor.get("dpi_y", 0)),
            bool(monitor.get("primary", False)),
            str(monitor.get("device", "")),
            _dpi_known(monitor),
        )
        for monitor in raw.get("monitors", [])
    )
    payload = repr(
        (
            int(virtual.get("left", 0)),
            int(virtual.get("top", 0)),
            int(virtual.get("width", 0)),
            int(virtual.get("height", 0)),
            monitor_tuples,
        )
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class DisplayTopologyService:
    """RLock-guarded snapshot service with a monotonic topology generation."""

    def __init__(
        self,
        *,
        enumerate_fn: Callable[[], dict[str, Any]],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._lock = threading.RLock()
        self._enumerate_fn = enumerate_fn
        self._clock = clock
        self._gen = 0
        self._last_fp: str | None = None

    def snapshot(self) -> DisplayTopologySnapshot:
        """Enumerate the current layout and bump generation on any change."""
        try:
            raw = self._enumerate_fn()
            virtual = raw["virtual"]
            if int(virtual["width"]) <= 0 or int(virtual["height"]) <= 0 or not raw.get("monitors"):
                raise ValueError("empty desktop geometry")
        except Exception:
            # Do not reuse a cached snapshot after failed enumeration.
            raise DisplayTopologyUnavailable("display_topology_unavailable") from None
        fingerprint = _fingerprint(raw)
        with self._lock:
            if fingerprint != self._last_fp:
                self._gen += 1
                self._last_fp = fingerprint
            generation = self._gen

        monitors = tuple(
            _monitor_from_raw(monitor) for monitor in raw.get("monitors", [])
        )
        virtual = raw.get("virtual", {})
        left = int(virtual.get("left", 0))
        top = int(virtual.get("top", 0))
        width = int(virtual.get("width", 0))
        height = int(virtual.get("height", 0))
        virtual_bounds = (left, top, left + width, top + height)

        return DisplayTopologySnapshot(
            virtual_bounds=virtual_bounds,
            monitors=monitors,
            generation=generation,
            fingerprint=fingerprint,
            collected_at=self._clock(),
        )


__all__ = [
    "CoordinateRequest",
    "CoordinateResolution",
    "CoordinateResolver",
    "DisplayTopologyService",
    "DisplayTopologySnapshot",
    "DisplayTopologyUnavailable",
    "MonitorInfo",
    "ResolvedCoordinate",
]
