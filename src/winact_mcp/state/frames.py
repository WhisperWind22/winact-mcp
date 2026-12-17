"""Single-use visual observations, scoped to one app and serialized by its lease."""

from __future__ import annotations

from dataclasses import dataclass, field
import secrets
from threading import Timer
import time
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.state.control_state import ControlLeaseManager

FRAME_TTL = 30
_MAX_FRAMES = 4
_MAX_FRAME_BYTES = 128 * 1024 * 1024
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


@dataclass(frozen=True, slots=True)
class Continuation:
    owner: str = field(repr=False)
    operation_id: str
    regions: tuple[Rectangle, ...]
    fingerprint: str | None = None


@dataclass(frozen=True, slots=True, eq=False)
class Frame:
    window: FrameWindow
    region: CaptureRegion
    pixels: Any = field(repr=False)
    cursor: Point
    expires: float
    pending: Continuation | None = None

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


class FrameStore:
    """Caller holds lease.operation() across frame consumption and delivery."""

    def __init__(self, lease: ControlLeaseManager) -> None:
        self._lease = lease
        self._frames: dict[str, _StoredFrame] = {}

    def discard(self, key: str | None = None) -> None:
        if key is None:
            for entry in self._frames.values():
                entry.timer.cancel()
            self._frames.clear()
        elif removed := self._frames.pop(key, None):
            removed.timer.cancel()

    def _expire(self, key: str) -> None:
        with self._lease.operation():
            self.discard(key)

    def issue(self, frame: Frame) -> str:
        frame.check_age()
        # An RGB view can keep an entire RGBA or row-padded capture alive.
        backing = getattr(frame.pixels, "base", None)
        size = getattr(backing, "nbytes", frame.region.width * frame.region.height * 3)
        if size > _MAX_FRAME_BYTES:
            raise FrameRefusal("frame_too_large")

        now = time.monotonic()
        total = size
        for old_key, entry in tuple(self._frames.items()):
            old = entry.frame
            if old.pending or frame.pending or old.window != frame.window or old.expires <= now:
                self.discard(old_key)
            else:
                total += entry.size
        while len(self._frames) >= _MAX_FRAMES or total > _MAX_FRAME_BYTES:
            oldest = next(iter(self._frames))
            total -= self._frames[oldest].size
            self.discard(oldest)

        key = secrets.token_hex(16)
        timer = Timer(frame.expires - now, self._expire, args=(key,))
        timer.daemon = True
        timer.start()
        self._frames[key] = _StoredFrame(frame, size, timer)
        return key

    def _get(self, key: str) -> Frame:
        entry = self._frames.get(key)
        if entry is None:
            raise FrameRefusal("stale_frame")
        entry.frame.check_age()
        return entry.frame

    def observation(self, key: str) -> Frame:
        frame = self._get(key)
        if frame.pending:
            raise FrameRefusal("stale_frame")
        return frame

    def inspect(self, key: str, token: str) -> Frame:
        """Peek at evidence without spending a pickup continuation."""
        frame = self._get(key)
        if frame.pending and frame.pending.owner != token:
            raise FrameRefusal("invalid_continuation")
        return frame

    def consume(self, key: str, *, continuation: bool) -> Frame:
        frame = self._get(key)
        self.discard(key)
        if continuation != (frame.pending is not None):
            raise FrameRefusal("invalid_continuation")
        return frame
