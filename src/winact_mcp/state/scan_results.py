"""Private, lease-scoped evidence for the last bounded scan in this app."""

from __future__ import annotations

from dataclasses import dataclass, field
from hashlib import sha256
from threading import Timer
import time
from typing import Any

from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.frames import FrameRefusal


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

    def progress(self) -> dict[str, Any]:
        index = self.start_index + len(self.rows)
        return {"frame_id": self.frame_id, "tool": self.tool, "requested": self.total,
                "start_index": self.start_index, "processed": len(self.rows),
                "next_index": index if index < self.total else None}

    def keep_image(self, key: str, crop: Any) -> bool:
        if self.image_bytes + crop.nbytes > 16 * 1024 * 1024:
            return False
        # A view would retain the entire desktop capture behind this crop.
        self.images[key] = crop.copy()
        self.image_bytes += crop.nbytes
        return True


class ScanResults:
    """Access only within lease.operation(); no lock is held between scan points."""

    def __init__(self, lease: ControlLeaseManager) -> None:
        self.lease = lease
        self.current: Scan | None = None
        self._timer: Timer | None = None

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
        if not scan or scan.frame_id != frame_id or scan.owner != sha256(token.encode()).digest():
            return None
        return scan if scan.running or time.monotonic() < scan.expires else None

    def finish(self, scan: Scan) -> None:
        scan.running = False
        scan.expires = time.monotonic() + 60
        key = scan.frame_id

        def expire() -> None:
            with self.lease.operation():
                if self.current and self.current.frame_id == key:
                    self.current = None

        self._timer = Timer(60, expire)
        self._timer.daemon = True
        self._timer.start()
