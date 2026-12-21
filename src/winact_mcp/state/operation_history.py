"""Bounded checked-action receipts. Serialized by the app's control lease."""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
import time
from typing import Any


@dataclass(frozen=True, slots=True)
class _Receipt:
    expires: float
    owner: bytes
    fields: dict[str, Any]


def _state(data: dict[str, Any], error: str | None) -> str:
    if error == "cancelled":
        return "cancelled"
    if data["effect_verified"] and not error:
        return "verified"
    if data["input_sent"] is True:
        return "sent_unverified"
    if data["input_sent"] is None or data.get("pointer_moved") or error == "operation_unavailable":
        return "unknown"
    return "not_sent"


class OperationHistory:
    """A consumed frame ID identifies one attempt, including each half of a transfer."""

    def __init__(self) -> None:
        self._entries: OrderedDict[str, _Receipt] = OrderedDict()

    def _expire(self, now: float) -> None:
        while self._entries and next(iter(self._entries.values())).expires <= now:
            self._entries.popitem(last=False)

    def record(self, frame_id: str, token: str, tool: str, data: dict[str, Any], error: str | None) -> None:
        # Never store the original envelope, clipboard, coordinates, images or continuation token.
        now = time.monotonic()
        self._expire(now)
        if len(self._entries) >= 64:
            self._entries.popitem(last=False)
        fields = {
            "frame_id": frame_id, "tool": tool, "state": _state(data, error),
            "operation_id": data["operation_id"], "input_sent": data["input_sent"],
            "effect_verified": data["effect_verified"], "last_confirmed_step": data["last_confirmed_step"],
        }
        task_result = data.get("task_result")
        if task_result in ("verified", "mismatch", "unknown", "not_checked"):
            fields["task_result"] = task_result
        if "processed" in data:
            fields.update(start_index=data["start_index"], processed=data["processed"],
                          next_index=data["next_index"], requested=data["requested"])
        self._entries[frame_id] = _Receipt(now + 300, sha256(token.encode()).digest(), fields)

    def lookup(self, token: str, frame_id: str) -> dict[str, Any]:
        self._expire(time.monotonic())
        entry = self._entries.get(frame_id)
        if not entry or entry.owner != sha256(token.encode()).digest():
            return {"state": "unknown"}
        return entry.fields.copy()

    def recent(self, token: str) -> list[dict[str, Any]]:
        self._expire(time.monotonic())
        owner = sha256(token.encode()).digest()
        return [entry.fields.copy() for entry in reversed(self._entries.values()) if entry.owner == owner]
