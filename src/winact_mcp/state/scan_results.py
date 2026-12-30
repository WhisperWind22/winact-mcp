"""Private, lease-scoped evidence for the last bounded scan in this app."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
import secrets
from threading import Timer
import time
from typing import TYPE_CHECKING, Any

from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.frames import FrameRefusal, Rectangle

if TYPE_CHECKING:
    from winact_mcp.core.scan import ScanPoint
    from winact_mcp.backends.capture import CaptureRegion
    from winact_mcp.state.frames import Frame, FrameWindow


@dataclass(slots=True, repr=False)
class Checkpoint:
    """One expiring series. Only confirmed descriptions may cross a lease boundary."""

    layout: bytes
    next_index: int
    retry: dict[int, None] = field(default_factory=dict)
    confirmed: dict[int, str] = field(default_factory=dict)
    failures: dict[int, tuple[str, str]] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    observations: dict[str, dict[str, Any]] = field(default_factory=dict)
    key: str = field(default_factory=lambda: secrets.token_hex(16))

    def page(self, total: int, retry_only: bool, limit: int = 20) -> list[int]:
        if not 1 <= limit <= 50:
            raise FrameRefusal("invalid_scan_options")
        if retry_only:
            # Failed retries go to the back so a stubborn first page cannot
            # starve later misses.
            from itertools import islice

            return list(islice(self.retry, limit))
        return list(range(self.next_index, min(total, self.next_index + limit)))

    def advance(self, index: int, row: dict[str, Any]) -> None:
        self.retry.pop(index, None)
        if row["usable"]:
            self.confirmed[index] = row.get("result_ref") or row["text_ref"]
            self.failures.pop(index, None)
        else:
            if "failure_stage" in row:
                self.failures[index] = row["failure_stage"], row["failure_reason"]
            # Hover OCR has its own evidence and retry policy.
            if row.get("retryable", True):
                self.retry[index] = None
        self.next_index = max(self.next_index, index + 1)

    def interrupt_copy(self, index: int, stage: str, reason: str) -> None:
        # The point was reached, but no trustworthy row was completed.
        # Do not advance the continuation or enqueue an automatic retry.
        self.retry.pop(index, None)
        self.failures[index] = stage, reason

    def read_summary(self, total: int) -> dict[str, Any]:
        # Only stable reason codes cross pages, never failed clipboard contents.
        reasons: dict[str, dict[str, int]] = {}
        unparsed = 0
        for stage, reason in self.failures.values():
            counts = reasons.setdefault(stage, {})
            counts[reason] = counts.get(reason, 0) + 1
            unparsed += stage == "parse"
        usable = len(self.confirmed)
        visited = usable + len(self.failures)
        return {"requested": total, "visited": visited, "usable": usable, "unparsed": unparsed,
                "not_visited": total - visited, "reasons": reasons}


@dataclass(slots=True, repr=False)
class Scan:
    frame_id: str
    owner: bytes
    tool: str
    total: int
    start_index: int = 0
    rows: list[dict[str, Any]] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)
    images: dict[str, Any] = field(default_factory=dict)
    cancelled: bool = False
    running: bool = True
    expires: float = 0
    image_bytes: int = 0
    details: dict[str, Any] | None = None
    checkpoint: Checkpoint | None = None
    observations: dict[str, dict[str, Any]] = field(default_factory=dict)
    last_hover: tuple[Rectangle, Any, Any] | None = None
    operation_id: str = field(default_factory=lambda: secrets.token_hex(16))
    strict: bool = False
    controls: tuple[Rectangle, ...] = ()
    initial_occlusions: tuple[Rectangle, ...] = ()
    inventory_evidence: dict[str, set[str]] = field(default_factory=dict)
    points: list[ScanPoint] | None = None

    def progress(self) -> dict[str, Any]:
        index = self.start_index + len(self.rows)
        result: dict[str, Any] = {"frame_id": self.frame_id, "operation_id": self.operation_id,
                                  "tool": self.tool, "requested": self.total,
                                  "start_index": self.start_index, "processed": len(self.rows),
                                  "next_index": index if index < self.total else None}
        if self.checkpoint:
            state = self.checkpoint
            confirmed = sum(row["usable"] for row in self.rows)
            preview = sum(row["status"] == "unconfirmed" for row in self.rows)
            result.update(confirmed=confirmed, unconfirmed=preview, failed=len(self.rows) - confirmed - preview,
                          retry_indices=list(state.retry),
                          next_index=state.next_index if state.next_index < self.total else None)
            if self.tool == "inspect_many":
                result["read_summary"] = state.read_summary(self.total)
        return result

    def series(self) -> dict[str, Any]:
        """Never put the continuation capability in status, cancel or history."""
        state = self.checkpoint
        if state is None:
            return {}
        indices = sorted(state.confirmed)
        return {"resume_id": state.key, "confirmed_indices": indices,
                "confirmed_refs": [state.confirmed[index] for index in indices]}

    def keep_image(self, key: str, crop: Any) -> bool:
        if self.image_bytes + crop.nbytes > 16 * 1024 * 1024:
            return False
        # A view would retain the entire desktop capture behind this crop.
        self.images[key] = crop.copy()
        self.image_bytes += crop.nbytes
        return True


@dataclass(frozen=True, slots=True, repr=False)
class _InspectionSample:
    frame_id: str
    text: str
    fingerprint: str
    point: tuple[int, int]
    window: FrameWindow
    region: CaptureRegion
    foreground: int | None
    order: int
    captured_at: float
    bounds: Rectangle
    pixels: Any


class ScanResults:
    """Access only within lease.operation(); no lock is held between scan points."""

    def __init__(self, lease: ControlLeaseManager) -> None:
        self.lease = lease
        self.current: Scan | None = None
        self._timer: Timer | None = None
        self._inspection_generation: str | None = None
        self._inspections: dict[str, _InspectionSample] = {}

    def _active_inspection_generation(self) -> str | None:
        active = self.lease.active_generation()
        if self._inspection_generation != active:
            self._inspections.clear()
            self._inspection_generation = active
        return active

    def keep_inspection(self, frame_id: str, generation: str, frame: Frame, row: dict[str, Any]) -> None:
        """Keep a compact strict sample, not an actionable frame or scan result."""
        x, y = row.get("x"), row.get("y")
        text, fingerprint = row.get("text"), row.get("fingerprint")
        if (self._active_inspection_generation() != generation
                or frame.foreground_generation is None
                or row.get("guard_mode") != "strict" or row.get("effect_verified") is not True
                or row.get("fresh") is not True or not isinstance(text, str) or not isinstance(fingerprint, str)
                or (row.get("owner_verified") is not True and row.get("confirmation")
                    not in {"tooltip_confirmed", "repeat_copy_confirmed"})
                or not isinstance(x, int) or not isinstance(y, int)):
            return
        # A 70–71 px native source must be centred on the inspected point.
        left, top = max(0, x-35), max(0, y-35)
        bounds = Rectangle(left=left, top=top, width=min(frame.region.width, x+36)-left,
                           height=min(frame.region.height, y+36)-top)
        operation_id = row["operation_id"]
        if len(self._inspections) >= 4:
            del self._inspections[next(iter(self._inspections))]
        self._inspections[operation_id] = _InspectionSample(
            frame_id, text, fingerprint, (x, y), frame.window, frame.region,
            frame.foreground_generation, frame.observation_order, frame.captured_at,
            bounds, bounds.crop(frame.pixels).copy(),
        )

    def inspection_pixels(self, frame_id: str, operation_id: str, generation: str, first: Frame,
                          source: Rectangle, text: str, fingerprint: str) -> Any:
        active = self._active_inspection_generation()
        record = self._inspections.get(operation_id)
        if (record is None or generation != active or record.frame_id != frame_id
                or record.text != text or record.fingerprint != fingerprint
                or record.window != first.window or record.region != first.region
                or record.foreground != first.foreground_generation or record.order >= first.observation_order
                or self.lease.frame_error(first.window.hwnd, first.window.pid, record.captured_at)
                or record.point != source.center
                or not (70 <= source.width <= 71 and 70 <= source.height <= 71)
                or source.left < record.bounds.left or source.top < record.bounds.top
                or source.left+source.width > record.bounds.left+record.bounds.width
                or source.top+source.height > record.bounds.top+record.bounds.height):
            raise FrameRefusal("gem_motion_original_unverified")
        return record.pixels[source.top-record.bounds.top:source.top-record.bounds.top+source.height,
                             source.left-record.bounds.left:source.left-record.bounds.left+source.width]

    def require_idle(self) -> None:
        if self.current and self.current.running:
            raise FrameRefusal("scan_in_progress")

    def begin(self, frame_id: str, token: str, tool: str, total: int) -> Scan:
        self.require_idle()
        if self._timer:
            self._timer.cancel()
        self.current = Scan(frame_id, sha256(token.encode()).digest(), tool, total)
        return self.current

    def find(self, frame_id: str, token: str) -> Scan | None:
        scan = self.current
        if not scan or frame_id not in (scan.frame_id, scan.operation_id) or scan.owner != sha256(token.encode()).digest():
            return None
        return scan if scan.running or time.monotonic() < scan.expires else None

    def saved_points(self, key: str, token: str) -> list[ScanPoint]:
        """Only the same active lease may omit coordinates. Resume still rechecks layout."""
        scan = self.current
        if (scan is None or scan.running or scan.points is None or scan.checkpoint is None
                or self.find(scan.frame_id, token) is None or len(key) != 32 or not key.isascii()
                or not secrets.compare_digest(scan.checkpoint.key, key)):
            raise FrameRefusal("scan_context_changed")
        return scan.points

    def resume(self, key: str, layout: bytes) -> Checkpoint:
        """No access to old receipts, images, previews or credentials."""
        scan = self.current
        if (scan is None or scan.running or scan.checkpoint is None or time.monotonic() >= scan.expires
                or len(key) != 32 or not key.isascii() or not secrets.compare_digest(scan.checkpoint.key, key)
                or scan.checkpoint.layout != layout):
            raise FrameRefusal("scan_context_changed")
        return scan.checkpoint

    def finish(self, scan: Scan) -> None:
        scan.running = False
        scan.last_hover = None
        scan.expires = time.monotonic() + 60
        key = scan.frame_id

        def expire() -> None:
            with self.lease.operation():
                if self.current and self.current.frame_id == key:
                    self.current = None

        self._timer = Timer(60, expire)
        self._timer.daemon = True
        self._timer.start()
