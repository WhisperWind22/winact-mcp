"""Per-MCP-call stage timings. Never retain arguments or backend results."""
from __future__ import annotations

from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
from time import perf_counter_ns
from typing import ParamSpec, TypeVar

P = ParamSpec('P')
T = TypeVar('T')
stage_times: ContextVar[dict[str, int] | None] = ContextVar('stage_times', default=None)


def timed_stage(name: str) -> Callable[[Callable[P, T]], Callable[P, T]]:
    def decorate(fn: Callable[P, T]) -> Callable[P, T]:
        @wraps(fn)
        def timed(*args: P.args, **kwargs: P.kwargs) -> T:
            times = stage_times.get()
            if times is None:
                return fn(*args, **kwargs)
            start = perf_counter_ns()
            try:
                return fn(*args, **kwargs)
            finally:
                times[name] = times.get(name, 0) + perf_counter_ns() - start
        return timed
    return decorate
