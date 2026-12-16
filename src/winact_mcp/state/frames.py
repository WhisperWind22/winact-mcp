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


class FrameStore:
    """Caller holds lease.operation() across frame consumption and delivery."""

    def __init__(self, lease: ControlLeaseManager) -> None:
        self._lease = lease
        self._frame: Frame | None = None
        self._key = ""
        self._timer: Timer | None = None

    def discard(self) -> None:
        if self._timer:
            self._timer.cancel()
            self._timer = None
        self._frame = None
        self._key = ""

    def issue(self, frame: Frame) -> str:
        self.discard()
        key = secrets.token_hex(16)
        self._key, self._frame = key, frame

        def expire() -> None:
            with self._lease.operation():
                if self._key == key:
                    self.discard()

        self._timer = Timer(max(0, frame.expires - time.monotonic()), expire)
        self._timer.daemon = True
        self._timer.start()
        return key

    def observation(self, key: str) -> Frame:
        frame = self._frame
        if frame is None or key != self._key or frame.pending:
            raise FrameRefusal("stale_frame")
        frame.check_age()
        return frame

    def inspect(self, key: str, token: str) -> Frame:
        """Peek at evidence without spending a pickup continuation."""
        frame = self._frame
        if frame is None or key != self._key:
            raise FrameRefusal("stale_frame")
        if frame.pending and frame.pending.owner != token:
            raise FrameRefusal("invalid_continuation")
        frame.check_age()
        return frame

    def consume(self, key: str, *, continuation: bool) -> Frame:
        frame = self._frame
        if frame is None or key != self._key:
            raise FrameRefusal("stale_frame")
        self.discard()
        frame.check_age()
        if continuation != (frame.pending is not None):
            raise FrameRefusal("invalid_continuation")
        return frame
