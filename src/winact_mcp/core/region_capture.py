"""One synchronized foreground capture; only named crops leave this module."""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256
import secrets
from threading import Lock, Timer
import time
from typing import Any

from pydantic import Field

from winact_mcp.backends.capture import MAX_CAPTURE_HEIGHT, MAX_CAPTURE_PIXELS, MAX_CAPTURE_WIDTH
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.state.frames import FRAME_TTL, Frame, FrameRefusal, FrameWindow, Rectangle

_MAX_BASELINES = 4


class NamedRegion(Rectangle):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")


def _capture(target: FrameTarget, hwnd: int, regions: tuple[NamedRegion, ...], *,
             verified: bool = False) -> tuple[int, Frame, tuple[Rectangle, ...]]:
    if not 1 <= len(regions) <= 16 or len({r.id for r in regions}) != len(regions):
        raise FrameRefusal("invalid_regions")
    left = min(r.left for r in regions)
    top = min(r.top for r in regions)
    bounds = Rectangle(left=left, top=top, width=max(r.left + r.width for r in regions) - left,
                       height=max(r.top + r.height for r in regions) - top)
    for w, h in ((bounds.width, bounds.height), (max(r.width for r in regions), sum(r.height for r in regions))):
        if w > MAX_CAPTURE_WIDTH or h > MAX_CAPTURE_HEIGHT or w * h > MAX_CAPTURE_PIXELS:
            raise FrameRefusal("regions_too_large")

    relative = tuple(Rectangle(left=r.left - left, top=r.top - top, width=r.width, height=r.height) for r in regions)
    started = time.time_ns() // 1_000_000
    frame = target.observe(hwnd, bounds, actionable=False, visible_regions=relative if verified else ())
    return started, frame, relative


def _sheet(frame: Frame, pairs: list[tuple[NamedRegion, Rectangle]]) -> tuple[list[dict[str, Any]], Any]:
    import numpy as np

    # Zero padding is deliberate: never paste the intervening desktop pixels.
    single = len(pairs) == 1
    sheet = (pairs[0][1].crop(frame.pixels) if single else
             np.zeros((sum(r.height for r, _ in pairs), max(r.width for r, _ in pairs), 3), dtype=np.uint8))
    entries = []
    offset = 0
    for region, crop in pairs:
        if not single:
            sheet[offset:offset + region.height, :region.width] = crop.crop(frame.pixels)
        entries.append({
            "id": region.id, "origin": list(frame.screen((crop.left, crop.top))),
            "window_origin": [region.left, region.top],
            "sheet": {"left": 0, "top": offset, "width": region.width, "height": region.height},
        })
        offset += region.height
    return entries, sheet


def _overview(started: int, frame: Frame, entries: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "capture_id": secrets.token_hex(16), "started_unix_ms": started, "hwnd": frame.window.hwnd,
        "topology_generation": frame.window.generation, "coordinate_space": "virtual_physical_px",
        "scale": 1, "regions": entries, "actionable": False,
    }


def capture_regions(target: FrameTarget, hwnd: int, regions: list[NamedRegion]) -> tuple[dict[str, Any], Any]:
    started, frame, relative = _capture(target, hwnd, tuple(regions))
    entries, sheet = _sheet(frame, list(zip(regions, relative, strict=True)))
    return _overview(started, frame, entries), sheet


def _fingerprints(frame: Frame, relative: tuple[Rectangle, ...]) -> tuple[bytes, ...]:
    import numpy as np

    return tuple(sha256(np.ascontiguousarray(r.crop(frame.pixels)).data).digest() for r in relative)


@dataclass(frozen=True, slots=True, repr=False)
class RegionBaseline:
    window: FrameWindow
    regions: tuple[NamedRegion, ...]
    landmarks: frozenset[str]
    fingerprints: tuple[bytes, ...]
    expires: float


class RegionComparisons:
    """Serialize captures under the checked operation lock; expiry never waits for capture."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._baselines: dict[str, tuple[RegionBaseline, Timer]] = {}
        self._closed = False

    def _forget(self, key: str) -> None:
        if entry := self._baselines.pop(key, None):
            entry[1].cancel()

    def discard(self, key: str) -> None:
        with self._lock:
            self._forget(key)

    def close(self) -> None:
        with self._lock:
            self._closed = True
            for key in tuple(self._baselines):
                self._forget(key)

    def prepare(self, target: FrameTarget, hwnd: int, regions: list[NamedRegion],
                landmarks: list[str]) -> tuple[dict[str, Any], Any, RegionBaseline]:
        ids = frozenset(landmarks)
        if len(ids) != len(landmarks) or not ids or ids - {region.id for region in regions}:
            raise FrameRefusal("invalid_landmarks")
        selected = tuple(regions)
        started, frame, relative = _capture(target, hwnd, selected, verified=True)
        entries, sheet = _sheet(frame, list(zip(selected, relative, strict=True)))
        baseline = RegionBaseline(frame.window, selected, ids, _fingerprints(frame, relative), frame.expires)
        data = {**_overview(started, frame, entries), "comparison": "baseline",
                "process_id": frame.window.pid, "window_rect": frame.window.bounds.as_monitor(),
                "ttl_seconds": FRAME_TTL}
        return data, sheet, baseline

    def remember(self, capture_id: str, baseline: RegionBaseline) -> None:
        with self._lock:
            if self._closed:
                raise FrameRefusal("baseline_unavailable")
            delay = baseline.expires - time.monotonic()
            if delay <= 0:
                raise FrameRefusal("baseline_expired")
            if len(self._baselines) == _MAX_BASELINES:
                self._forget(next(iter(self._baselines)))
            timer = Timer(delay, self.discard, args=(capture_id,))
            timer.daemon = True
            self._baselines[capture_id] = baseline, timer
            timer.start()

    def _require_active(self, key: str, expected: RegionBaseline | None = None, *,
                        invalidate: bool = False) -> RegionBaseline:
        with self._lock:
            entry = self._baselines.get(key)
            baseline = expected if expected is not None else (entry[0] if entry is not None else None)
            if baseline is None:
                raise FrameRefusal("baseline_unavailable")
            if time.monotonic() >= baseline.expires:
                self._forget(key)
                raise FrameRefusal("baseline_expired")
            if entry is None:
                raise FrameRefusal("baseline_unavailable")
            if invalidate:
                self._forget(key)
            return baseline

    def compare(self, target: FrameTarget, hwnd: int, compare_to: str,
                regions: list[NamedRegion] | None) -> tuple[dict[str, Any], Any]:
        baseline = self._require_active(compare_to)
        if hwnd != baseline.window.hwnd:
            raise FrameRefusal("baseline_target_mismatch")
        if regions is not None and tuple(regions) != baseline.regions:
            raise FrameRefusal("baseline_regions_mismatch")

        try:
            started, frame, relative = _capture(target, hwnd, baseline.regions, verified=True)
            if frame.window != baseline.window:
                raise FrameRefusal("baseline_target_mismatch")
            current = _fingerprints(frame, relative)
            changed = [(r, crop) for r, crop, before, after in
                       zip(baseline.regions, relative, baseline.fingerprints, current, strict=True) if before != after]
            landmarks = [r.id for r, _ in changed if r.id in baseline.landmarks]
            data: dict[str, Any] = {"started_unix_ms": started, "actionable": False, "changed": [], "unknown": []}
            sheet = None
            if landmarks:
                data.update(comparison="unknown", reason="landmark_changed", visual_required=True,
                            changed=landmarks, unknown=[r.id for r in baseline.regions if r.id not in baseline.landmarks])
            elif changed:
                self._require_active(compare_to, baseline)
                entries, sheet = _sheet(frame, changed)
                data.update(comparison="changed", changed=[r.id for r, _ in changed], regions=entries)
            else:
                data["comparison"] = "unchanged"
        except Exception:
            # A failed observation or crop sheet cannot leave a reusable reference.
            self.discard(compare_to)
            raise

        # Expiry or shutdown may run while assembling changed crops.
        self._require_active(compare_to, baseline, invalidate=bool(landmarks))
        return data, sheet
