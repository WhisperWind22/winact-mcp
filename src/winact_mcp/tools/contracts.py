"""Registration contracts and context binding shared by tool modules."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from functools import partial
from typing import Any, Protocol

from .context import ToolContext

ToolHandler = Callable[..., Any]


class ToolModule(Protocol):
    """Protocol implemented by registry-owned tool modules."""

    def tool_handlers(self, context: ToolContext) -> Mapping[str, ToolHandler]: ...


def bind_tool_handler(function: ToolHandler, context: ToolContext) -> ToolHandler:
    """Bind context without exposing it in the public callable signature.

    Copy descriptive attributes only: ``functools.update_wrapper`` would add
    ``__wrapped__``, causing ``inspect.signature`` to reveal the original
    context parameter instead of inspecting the bound partial.
    """
    bound = partial(function, context)
    for attribute in ("__name__", "__qualname__", "__doc__", "__module__"):
        setattr(bound, attribute, getattr(function, attribute))
    return bound


__all__ = ["ToolHandler", "ToolModule", "bind_tool_handler"]
