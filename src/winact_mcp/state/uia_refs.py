"""Bounded opaque references for one serial UIA owner in one runtime."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import blake2s
import math
import secrets
from threading import current_thread
import time


@dataclass(frozen=True, slots=True)
class WindowIdentity:
    hwnd: int
    pid: int
    process_start: int  # Process creation FILETIME ticks, without float conversion.

    def __post_init__(self) -> None:
        for part in (self.hwnd, self.pid, self.process_start):
            if type(part) is not int or not 0 < part < 2**64:
                raise ValueError("invalid_window_identity")


class StaleReference(LookupError):
    def __init__(self) -> None:
        super().__init__("stale_uia_ref")


@dataclass(frozen=True, slots=True)
class RefEntry:
    window: WindowIdentity
    element: (
        object  # Owner-private original; never serialize or send across apartments.
    )
    expires: float


class UiaRefs:
    def __init__(
        self,
        *,
        capacity: int = 2000,
        ttl: float = 60.0,
        clock: Callable[[], float] = time.monotonic,
        token: Callable[[], str] = secrets.token_urlsafe,
    ):
        if type(capacity) is not int or not 1 <= capacity <= 2000:
            raise ValueError("invalid_ref_capacity")
        if type(ttl) not in (int, float) or not 0 < ttl <= 60 or not math.isfinite(ttl):
            raise ValueError("invalid_ref_ttl")
        self._owner = current_thread()
        self._capacity = capacity
        self._ttl = ttl
        self._clock = clock
        self._token = token
        self._namespace = secrets.token_bytes(32)
        self._serial = 0
        self._entries: OrderedDict[str, RefEntry] = OrderedDict()

    def check_owner(self) -> None:
        if current_thread() is not self._owner:
            raise RuntimeError("uia_owner_thread")

    def _expire(self) -> float:
        self.check_owner()
        now = self._clock()
        if not math.isfinite(now):
            raise ValueError("invalid_ref_clock")
        while self._entries and next(iter(self._entries.values())).expires <= now:
            self._entries.popitem(last=False)
        return now

    def issue(self, window: WindowIdentity, element: object) -> str:
        now = self._expire()
        self._serial += 1
        # An evicted token cannot be reassigned even if an injected generator repeats.
        material = f"{self._serial}.{self._token()}".encode()
        ref = blake2s(material, key=self._namespace, digest_size=24).hexdigest()
        if len(self._entries) >= self._capacity:
            self._entries.popitem(last=False)
        self._entries[ref] = RefEntry(window, element, now + self._ttl)
        return ref

    def lookup(self, ref: str) -> RefEntry:
        self._expire()
        if type(ref) is not str or len(ref) != 48 or ref not in self._entries:
            raise StaleReference()
        return self._entries[ref]

    def discard(self, ref: str) -> None:
        self.check_owner()
        self._entries.pop(ref, None)

    def restart(self) -> None:
        """Drop all owner-local elements before releasing the old apartment."""
        self.check_owner()
        self._entries.clear()
        self._namespace = secrets.token_bytes(32)
        self._serial = 0
