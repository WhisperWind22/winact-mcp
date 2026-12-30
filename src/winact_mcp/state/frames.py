"""Single-use visual observations, scoped to one app and serialized by its lease."""

from __future__ import annotations

from dataclasses import dataclass, field
from itertools import count
import secrets
from threading import Timer
import time
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.state.control_state import ControlLeaseManager

if TYPE_CHECKING:
    from winact_mcp.extensions.equipment_motion import MotionProof

FRAME_TTL = 30
_MAX_FRAMES = 4
_MAX_FRAME_REASONS = 32
_MAX_FRAME_BYTES = 128 * 1024 * 1024
_OBSERVATION_ORDER = count()
Point = tuple[int, int]


class FrameRefusal(Exception):
    """Only constant public codes cross the tool boundary."""


class Rectangle(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    left: int = Field(ge=0)
    top: int = Field(ge=0)
    width: int = Field(gt=0)
    height: int = Field(gt=0)

    @property
    def center(self) -> Point:
        return self.left + self.width // 2, self.top + self.height // 2

    def crop(self, pixels: Any) -> Any:
        bottom, right = self.top + self.height, self.left + self.width
        if bottom > pixels.shape[0] or right > pixels.shape[1]:
            raise FrameRefusal("outside_frame")
        return pixels[self.top:bottom, self.left:right]

    def overlaps(self, other: Rectangle) -> bool:
        return (self.left < other.left + other.width and other.left < self.left + self.width
                and self.top < other.top + other.height and other.top < self.top + self.height)


@dataclass(frozen=True, slots=True)
class FrameWindow:
    hwnd: int
    pid: int
    process: str
    title: str
    bounds: CaptureRegion
    generation: int


@dataclass(frozen=True, slots=True, eq=False)
class PositionedBackground:
    source: Any = field(repr=False)
    destination: Any = field(repr=False)
    probe_pixels: Any = field(repr=False)
    clearance: Rectangle
    edges: tuple[Rectangle, ...]

    @property
    def nbytes(self) -> int:
        return int(self.source.nbytes + self.destination.nbytes + self.probe_pixels.nbytes)


@dataclass(frozen=True, slots=True)
class Continuation:
    owner: str = field(repr=False)
    operation_id: str
    regions: tuple[Rectangle, ...]
    fingerprint: str | None = None
    positioned: PositionedBackground | None = field(default=None, repr=False)
    equipment_motion: MotionProof | None = field(default=None, repr=False)


@dataclass(frozen=True, slots=True, eq=False)
class Frame:
    window: FrameWindow
    region: CaptureRegion
    pixels: Any = field(repr=False)
    cursor: Point
    expires: float
    pending: Continuation | None = None
    guards: tuple[Rectangle, ...] = ()
    captured_at: float = field(default_factory=time.monotonic, repr=False)
    foreground_generation: int | None = None
    # Separate order from the lease clock: distinct captures can share a tick.
    observation_order: int = field(default_factory=_OBSERVATION_ORDER.__next__, repr=False)
    # Explicit observe landmarks precede any automatic or action-local guards.
    required_guard_count: int = 0
    vacated_source: Rectangle | None = field(default=None, repr=False)

    def screen(self, point: Point) -> Point:
        x, y = point
        if not (0 <= x < self.region.width and 0 <= y < self.region.height):
            raise FrameRefusal("outside_frame")
        return self.region.left + x, self.region.top + y

    def patch(self, x: int, y: int) -> Rectangle:
        self.screen((x, y))
        left, top = max(0, x - 4), max(0, y - 4)
        return Rectangle(left=left, top=top, width=min(x + 5, self.region.width) - left,
                         height=min(y + 5, self.region.height) - top)

    def check_age(self) -> None:
        if time.monotonic() >= self.expires:
            raise FrameRefusal("stale_frame")


@dataclass(slots=True)
class _StoredFrame:
    frame: Frame
    size: int
    timer: Timer
    image_ref: str | None
    spent: bool = False
    view: tuple[str, str, int] | None = None
    capture_lease_generation: str | None = field(default=None, repr=False)


class FrameStore:
    """Caller holds lease.operation() across frame consumption and delivery."""

    def __init__(self, lease: ControlLeaseManager) -> None:
        self._lease = lease
        self._frames: dict[str, _StoredFrame] = {}
        self._reasons: dict[str, str] = {}

    def discard(self, key: str | None = None, *, reason: str = "invalidated") -> None:
        if key is None:
            for old_key, entry in tuple(self._frames.items()):
                if entry.frame.pending is None:
                    self.discard(old_key, reason=reason)
        elif removed := self._frames.pop(key, None):
            removed.timer.cancel()
            self._remember(key, "consumed" if removed.spent else reason)

    def _remember(self, key: str, reason: str) -> None:
        self._reasons[key] = reason
        if len(self._reasons) > _MAX_FRAME_REASONS:
            del self._reasons[next(iter(self._reasons))]

    def invalid_reason(self, key: str) -> str:
        entry = self._frames.get(key)
        if entry is not None:
            return "consumed" if entry.spent else "expired"
        return self._reasons.get(key, "unknown_frame")

    def _expire(self, key: str) -> None:
        with self._lease.operation():
            self.discard(key, reason="expired")

    def issue(self, frame: Frame, *, retain_image: bool = False, actionable: bool = True,
              capture_lease_generation: str | None = None) -> str:
        frame.check_age()
        # An RGB view can keep an entire RGBA or row-padded capture alive.
        backing = getattr(frame.pixels, "base", None)
        size = getattr(backing, "nbytes", frame.region.width * frame.region.height * 3)
        if frame.pending and frame.pending.positioned is not None:
            size += frame.pending.positioned.nbytes
        if frame.pending and frame.pending.equipment_motion is not None:
            size += getattr(frame.pending.equipment_motion.parked_source, "nbytes", 0)
        if size > _MAX_FRAME_BYTES:
            raise FrameRefusal("frame_too_large")

        now = time.monotonic()
        total = size
        for old_key, entry in tuple(self._frames.items()):
            old = entry.frame
            if old.expires <= now:
                self.discard(old_key, reason="expired")
            elif old.pending and not frame.pending:
                total += entry.size
            elif frame.pending:
                self.discard(old_key, reason="continuation_replaced")
            elif old.window != frame.window:
                self.discard(old_key, reason="window_or_display_changed")
            else:
                total += entry.size
        while len(self._frames) >= _MAX_FRAMES or total > _MAX_FRAME_BYTES:
            oldest = next((key for key, entry in self._frames.items() if entry.spent), None)
            if oldest is None:
                oldest = next((key for key, entry in self._frames.items() if entry.frame.pending is None), None)
            if oldest is None:
                raise FrameRefusal("frame_too_large")
            total -= self._frames[oldest].size
            self.discard(oldest, reason="frame_evicted")

        key = secrets.token_hex(16)
        timer = Timer(frame.expires - now, self._expire, args=(key,))
        timer.daemon = True
        timer.start()
        image_ref = f"image:{secrets.token_hex(16)}" if retain_image and frame.pending is None else None
        self._frames[key] = _StoredFrame(frame, size, timer, image_ref, spent=not actionable,
                                         capture_lease_generation=capture_lease_generation)
        return key

    def _get(self, key: str) -> Frame:
        entry = self._frames.get(key)
        if entry is None or entry.spent:
            raise FrameRefusal("stale_frame")
        entry.frame.check_age()
        return entry.frame

    def image_ref(self, key: str) -> str:
        entry = self._frames.get(key)
        if entry is None or entry.image_ref is None:
            raise FrameRefusal("image_reference_unavailable")
        return entry.image_ref

    def reference(self, key: str) -> Frame:
        """Look up retained pixels by internal frame ID, even after input spent it."""
        entry = self._frames.get(key)
        if entry is None or entry.image_ref is None:
            raise FrameRefusal("image_reference_unavailable")
        entry.frame.check_age()
        return entry.frame

    def vacancy(self, key: str, box: Rectangle, generation: str | None) -> Frame:
        """Read a verified vacancy under its original lease, never as an input frame."""
        entry = self._frames.get(key)
        if (generation is None or entry is None or entry.capture_lease_generation != generation
                or not entry.spent or entry.frame.vacated_source != box):
            raise FrameRefusal("equipment_vacancy_unavailable")
        entry.frame.check_age()
        if reason := self._lease.frame_error(entry.frame.window.hwnd, entry.frame.window.pid, entry.frame.captured_at):
            raise FrameRefusal(reason)
        return entry.frame

    def image_reference(self, key: str) -> Frame:
        """Look up retained pixels without changing the input capability or TTL."""
        for entry in self._frames.values():
            if entry.image_ref == key:
                entry.frame.check_age()
                return entry.frame
        raise FrameRefusal("image_reference_unavailable")

    def latest(self, frame: Frame, *, view: tuple[str, str, int] | None = None) -> tuple[str, Frame] | None:
        now = time.monotonic()
        for entry in reversed(self._frames.values()):
            candidate = entry.frame
            if (entry.image_ref is not None and (view is None or entry.view == view)
                    and candidate.expires > now and candidate.window == frame.window
                    and candidate.region == frame.region):
                return entry.image_ref, candidate
        return None

    def mark_view(self, key: str, view: tuple[str, str, int]) -> None:
        self._frames[key].view = view

    def observation(self, key: str, *, lease_generation: str | None = None) -> Frame:
        frame = self._get(key)
        if frame.pending:
            raise FrameRefusal("stale_frame")
        if lease_generation is not None and self._frames[key].capture_lease_generation != lease_generation:
            raise FrameRefusal("cursor_calibration_frame_lease_mismatch")
        return frame

    def inspect(self, key: str, token: str) -> Frame:
        """Peek at evidence without spending a pickup continuation."""
        frame = self._get(key)
        if frame.pending and not self._lease.recovery_matches(token, frame.pending.operation_id):
            raise FrameRefusal("invalid_continuation")
        return frame

    def consume(self, key: str, *, continuation: bool, token: str | None = None) -> Frame:
        frame = self._get(key)
        if continuation != (frame.pending is not None):
            raise FrameRefusal("invalid_continuation")
        if frame.pending is not None and not self._lease.recovery_matches(token, frame.pending.operation_id):
            raise FrameRefusal("invalid_continuation")
        if reason := self._lease.frame_error(frame.window.hwnd, frame.window.pid, frame.captured_at):
            raise FrameRefusal(reason)
        entry = self._frames[key]
        if entry.image_ref is not None:
            entry.spent = True
        else:
            self.discard(key, reason="consumed")
        return frame
