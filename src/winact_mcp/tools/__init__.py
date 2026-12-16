"""Import-safe tool handler collection and shared registration contracts."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from importlib import import_module
import inspect
from winact_mcp.registry import ToolSpec, exposed_specs

from .context import PolicyHook, ToolContext
from .contracts import ToolHandler, ToolModule


@dataclass(frozen=True, slots=True)
class HandlerCollectionReport:
    """Deterministic handler collection validation details."""

    expected: tuple[str, ...]
    collected: tuple[str, ...]
    duplicate_exports: Mapping[str, tuple[str, ...]]


def _load_tool_handlers(
    module_name: str, context: ToolContext, *, compact: bool = False, poe2: bool = False
) -> Mapping[str, ToolHandler]:
    module = import_module(module_name)
    factory = getattr(module, "tool_handlers", None)
    if factory is None or not callable(factory):
        raise RuntimeError(f"tool module {module_name!r} has no callable tool_handlers")
    if module_name == "winact_mcp.tools.checked":
        handlers = factory(context, compact=compact, poe2=poe2)
    else:
        handlers = factory(context)
    if not isinstance(handlers, Mapping):
        raise RuntimeError(f"tool module {module_name!r} returned non-mapping handlers")
    return handlers


def _validate_handler(name: str, handler: ToolHandler, module_name: str) -> None:
    if not callable(handler):
        raise RuntimeError(f"handler {name!r} from {module_name!r} is not callable")
    signature = inspect.signature(handler)
    if "context" in signature.parameters:
        raise RuntimeError(
            f"handler {name!r} exposes injected context in its signature"
        )
    if signature.return_annotation is inspect.Signature.empty:
        raise RuntimeError(f"handler {name!r} is missing a typed return annotation")


def _load_handler_modules(
    specs: tuple[ToolSpec, ...], context: ToolContext, *, compact: bool = False
) -> dict[str, Mapping[str, ToolHandler]]:
    """Instantiate each required module's handlers exactly once per collection."""
    poe2 = any(spec.name == "inspect_item" for spec in specs)
    return {
        module_name: _load_tool_handlers(module_name, context, compact=compact, poe2=poe2)
        for module_name in sorted({spec.handler_module for spec in specs})
    }


def _collect_canonical_handlers(
    specs: tuple[ToolSpec, ...],
    module_handlers: Mapping[str, Mapping[str, ToolHandler]],
) -> dict[str, ToolHandler]:
    collected: dict[str, ToolHandler] = {}
    missing: list[str] = []
    for spec in specs:
        handlers = module_handlers[spec.handler_module]
        handler = handlers.get(spec.name)
        if handler is None:
            missing.append(f"{spec.name} from {spec.handler_module}")
            continue
        _validate_handler(spec.name, handler, spec.handler_module)
        if spec.name in collected:
            raise RuntimeError(f"duplicate canonical handler for {spec.name!r}")
        collected[spec.name] = handler

    if missing:
        raise RuntimeError("missing canonical handlers: " + ", ".join(sorted(missing)))
    return collected


def collect_tool_handlers(
    *,
    context: ToolContext | None = None,
    specs: Iterable[ToolSpec] | None = None,
    compact: bool = False,
) -> dict[str, ToolHandler]:
    """Collect typed handlers in registry order from their canonical modules.

    If modules export the same name, ``ToolSpec.handler_module`` selects the
    owner explicitly instead of relying on dictionary overwrite order.
    """
    tool_context = context or ToolContext()
    expected_specs = tuple(specs if specs is not None else exposed_specs())
    module_handlers = _load_handler_modules(expected_specs, tool_context, compact=compact)
    return _collect_canonical_handlers(expected_specs, module_handlers)


def validate_handler_collection(
    *,
    context: ToolContext | None = None,
    specs: Iterable[ToolSpec] | None = None,
) -> HandlerCollectionReport:
    """Collect handlers and return duplicate-export diagnostics for tests/evidence."""
    tool_context = context or ToolContext()
    expected_specs = tuple(specs if specs is not None else exposed_specs())
    module_handlers = _load_handler_modules(expected_specs, tool_context)
    collected = _collect_canonical_handlers(expected_specs, module_handlers)
    expected_names = tuple(spec.name for spec in expected_specs)
    exports_by_name: dict[str, list[str]] = defaultdict(list)
    expected_name_set = set(expected_names)
    for module_name, handlers in module_handlers.items():
        for name in handlers:
            if name in expected_name_set:
                exports_by_name[name].append(module_name)
    duplicate_exports = {
        name: tuple(sorted(modules))
        for name, modules in exports_by_name.items()
        if len(modules) > 1
    }
    return HandlerCollectionReport(
        expected=expected_names,
        collected=tuple(collected),
        duplicate_exports=duplicate_exports,
    )


__all__ = [
    "HandlerCollectionReport",
    "PolicyHook",
    "ToolContext",
    "ToolHandler",
    "ToolModule",
    "collect_tool_handlers",
    "validate_handler_collection",
]
