"""Bounded, lease-private log of completed PoE transfers, not delivery attempts."""

from collections import deque
from hashlib import sha256
import time
from typing import Any

from winact_mcp.state.frames import FrameRefusal


class MoveJournal:
    """Access under lease.operation(). Never keep pixels, text, tokens or continuations."""

    def __init__(self) -> None:
        # A 24x24 sort can park and then place every item.
        self._entries: deque[tuple[float, bytes, dict[str, Any]]] = deque(maxlen=2 * 24 * 24)

    def _expire(self, now: float) -> None:
        while self._entries and self._entries[0][0] <= now:
            self._entries.popleft()

    def record(self, token: str, frame_id: str, data: dict[str, Any]) -> None:
        if not (data.get("effect_verified") and data.get("source_confirmed")
                and data.get("destination_confirmed") and data.get("cursor_verified")
                and data.get("cursor_state") == "empty"):
            return
        now = time.monotonic()
        self._expire(now)
        keys = ("operation_id", "mode", "source", "destination", "fingerprint", "index", "id", "temporary")
        fields: dict[str, Any] = {key: data[key] for key in keys if key in data}
        fields["frame_id"] = frame_id
        self._entries.append((now + 300, sha256(token.encode()).digest(), fields))

    def page(self, token: str, offset: int) -> dict[str, Any]:
        self._expire(time.monotonic())
        owner = sha256(token.encode()).digest()
        total = 0
        moves = []
        for _, key, row in self._entries:
            if key == owner:
                if offset <= total < offset + 20:
                    moves.append(row)
                total += 1
        if not 0 <= offset <= total:
            raise FrameRefusal("invalid_offset")
        end = offset + len(moves)
        return {"moves": moves, "total": total, "next_offset": end if end < total else None}
