"""Cooperative cancellation shared by one desktop request and its children."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from threading import Event, Lock


class OperationCancellation(Event):
    """Signal a native child, without waiting for a blocked desktop thread."""

    def __init__(self) -> None:
        super().__init__()
        self._callbacks: set[Callable[[], None]] = set()
        self._callbacks_lock = Lock()

    def set(self) -> None:
        with self._callbacks_lock:
            super().set()
            for callback in self._callbacks:
                callback()

    @contextmanager
    def subscribe(self, callback: Callable[[], None]) -> Iterator[None]:
        with self._callbacks_lock:
            if self.is_set():
                callback()
            self._callbacks.add(callback)
        try:
            yield
        finally:
            with self._callbacks_lock:
                self._callbacks.discard(callback)


operation_cancelled: ContextVar[Event | None] = ContextVar('operation_cancelled', default=None)


def check_cancelled() -> None:
    from winact_mcp.state.frames import FrameRefusal

    if (current := operation_cancelled.get()) is not None and current.is_set():
        raise FrameRefusal("cancelled")
