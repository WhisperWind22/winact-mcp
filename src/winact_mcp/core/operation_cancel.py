"""Cooperative cancellation shared by one desktop request and its children."""

from contextvars import ContextVar
from threading import Event

operation_cancelled: ContextVar[Event | None] = ContextVar('operation_cancelled', default=None)
