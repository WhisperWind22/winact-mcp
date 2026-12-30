"""Bounded, metadata-only delivery of foreground events to ActionEventLog."""
from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from importlib import import_module
from queue import Empty, Full, Queue
from threading import Event, Thread
from time import time_ns
from typing import Any

_IMAGE = re.compile(r"[a-zA-Z0-9_. -]{1,128}\.exe\Z", re.IGNORECASE | re.ASCII)
_FOCUS_ROUTES = frozenset(("native", "confirmed_preview"))


@dataclass(frozen=True)
class ForegroundOwner:
    pid: int
    image: str | None
    visible: bool | None

    @property
    def game(self) -> bool:
        from winact_mcp.extensions.poe2 import matches_process

        return bool(self.image and matches_process(self.image))

    def payload(self) -> dict[str, Any]:
        return {"pid": self.pid, "image": self.image, "visible": self.visible}


def resolve_owner(hwnd: int, event_thread: int) -> ForegroundOwner | None:
    # No text, commands, privilege escalation or desktop pixels.
    from winact_mcp.backends.win32 import _process_basename

    try:
        win32gui = import_module("win32gui")
        win32process = import_module("win32process")
        thread, pid = win32process.GetWindowThreadProcessId(hwnd)
        if thread != event_thread or not pid:
            return None
        image = _process_basename(pid)
        visible = bool(win32gui.IsWindowVisible(hwnd))
        if win32process.GetWindowThreadProcessId(hwnd) != (thread, pid):
            return None
    except Exception:
        return None  # Window may have vanished waiting for the worker.
    return ForegroundOwner(pid, image if image and _IMAGE.fullmatch(image) else None, visible)


@dataclass
class FocusAttempt:
    target: tuple[int, int]
    route: str
    matched: int = 0   # Written only in the Windows producer thread.
    verified: bool = False
    done: Event = field(default_factory=Event)


@dataclass(frozen=True)
class _Sample:
    hwnd: int
    thread: int
    tick: int
    time: int
    sequence: int
    attempt: FocusAttempt | None
    seed: bool


class ForegroundDrain:
    def __init__(self, record: Callable[..., None], resolve: Callable[[int, int], ForegroundOwner | None]) -> None:
        self._record = record
        self._resolve = resolve
        self._previous: ForegroundOwner | None = None
        self._sequence = 0

    def consume(self, sample: _Sample) -> None:
        owner = self._resolve(sample.hwnd, sample.thread) if sample.hwnd else None
        lost = min(1_000_000, max(0, sample.sequence - self._sequence - 1))
        previous = None if lost else self._previous
        self._sequence = sample.sequence
        last_game = self._previous is not None and self._previous.game
        self._previous = owner
        if sample.seed or not (last_game or (owner is not None and owner.game)):
            return
        if not lost and previous == owner and owner is not None and owner.image is not None:
            return
        route = None
        attempt = sample.attempt
        if attempt and not lost and owner is not None and owner.game and owner.pid == attempt.target[1]:
            # Attach only if this is the sole observed matching callback and
            # WinAct itself verified that attempt's final foreground identity.
            if attempt.done.wait(0.7) and attempt.verified and attempt.matched == 1:
                route = attempt.route
        self._record(sample.time, sample.tick, previous.payload() if previous else None,
                     owner.payload() if owner else None, lost=lost, route=route)


class ForegroundJournal:
    """One in-process consumer; the Windows hook never performs lookup or I/O."""
    def __init__(self, record: Callable[..., None]) -> None:
        self._queue: Queue[_Sample] = Queue(maxsize=64)
        self._closed = Event()
        self._sequence = 0
        self._attempt: FocusAttempt | None = None
        self._worker = Thread(target=self._run, args=(ForegroundDrain(record, resolve_owner),),
                              name="winact-foreground-log", daemon=True)
        self._worker.start()

    @contextmanager
    def attempt(self, target: tuple[int, int], route: str) -> Iterator[FocusAttempt]:
        operation = FocusAttempt(target, route)
        self._attempt = operation
        try:
            yield operation
        finally:
            self._attempt = None
            operation.done.set()

    def enqueue(self, hwnd: int, thread: int, tick: int, *, seed: bool = False) -> None:
        attempt = self._attempt
        if attempt is not None and not seed and attempt.target[0] == hwnd:
            attempt.matched += 1
        else:
            attempt = None
        self._sequence += 1
        try:
            self._queue.put_nowait(_Sample(hwnd, thread, tick, time_ns(), self._sequence, attempt, seed))
        except Full:
            pass  # The next delivered sample reports the sequence gap.

    def close(self) -> None:
        self._closed.set()
        self._worker.join(timeout=0.5)

    def _run(self, drain: ForegroundDrain) -> None:
        while not self._closed.is_set() or not self._queue.empty():
            try:
                sample = self._queue.get(timeout=0.1)
            except Empty:
                continue
            drain.consume(sample)


def project_foreground(record: dict[str, Any]) -> dict[str, Any] | None:
    from winact_mcp.extensions.poe2 import matches_process

    tick, lost = record.get("system_tick"), record.get("lost_events")
    if (type(tick) is not int or not 0 <= tick <= 0xFFFFFFFF
            or type(lost) is not int or not 0 <= lost <= 1_000_000):
        return None

    def side(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict) or type(pid := value.get("pid")) is not int or not 0 < pid <= 0xFFFFFFFF:
            return None
        image = value.get("image")
        visible = value.get("visible")
        return {"pid": pid, "image": image if isinstance(image, str) and _IMAGE.fullmatch(image) else None,
                "visible": visible if type(visible) is bool else None}

    previous, current = side(record.get("previous")), side(record.get("foreground"))
    if not (any(s and matches_process(s["image"]) for s in (previous, current)) or lost):
        return None
    route = record.get("winact_verified_focus")
    return {"system_tick": tick, "lost_events": lost, "previous": previous, "foreground": current,
            "winact_verified_focus": route if isinstance(route, str) and route in _FOCUS_ROUTES
            and current and matches_process(current["image"]) and not lost else None}
