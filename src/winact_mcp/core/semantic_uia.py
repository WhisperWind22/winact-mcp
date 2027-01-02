"""Internal semantic observations and actions on the adapter's owner."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import asdict, dataclass
import json
import time
from typing import Literal, Never, Protocol, TypedDict

from winact_mcp.backends.uia_worker import (
    MAX_DEPTH,
    MAX_NODES,
    MAX_TRAVERSAL_SECONDS,
)
from winact_mcp.state.uia_refs import StaleReference, UiaRefs, WindowIdentity

MAX_NAME = 256
MAX_VALUE = 4000
MAX_RESULT_BYTES = 256 * 1024
ValueStatus = Literal[
    "not_requested", "protected", "unsupported", "included", "truncated", "unavailable"
]
ActionPattern = Literal["invoke", "fill", "select", "toggle"]
ActionError = Literal[
    "invalid_uia_request", "stale_uia_ref", "uia_unavailable", "focus_changed",
    "protected_element", "element_disabled", "pattern_unsupported", "element_read_only",
    "toggle_indeterminate", "dispatch_unknown",
]


class _ActionState(TypedDict):
    ok: Literal[True]
    satisfied: bool
    dispatched: bool


class _ActionFailure(TypedDict):
    ok: Literal[False]
    error: ActionError


ActionResult = _ActionState | _ActionFailure


class UiaActionRejected(RuntimeError):
    """A known pre-dispatch failure. Never carry provider strings."""

    def __init__(self, code: ActionError) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True, slots=True, kw_only=True)
class ElementProperties:
    """Copied metadata only. Adapter sets partial on property acquisition failure."""

    role: str | None
    name: str | None
    automation_id: str | None
    password: bool | None
    bounds: tuple[int, int, int, int] | None = None
    enabled: bool | None = None
    focused: bool | None = None
    offscreen: bool | None = None
    patterns: tuple[str, ...] = ()
    partial: bool = False


@dataclass(frozen=True, slots=True)
class TextChunk:
    text: str
    complete: bool


class SemanticAdapter(Protocol):
    """All calls, original elements and lazy sibling iterators stay on one owner."""

    def window_identity(self, hwnd: int) -> WindowIdentity: ...
    def root(self, window: WindowIdentity) -> object: ...
    def matches(self, window: WindowIdentity, element: object) -> bool:
        """Verify the exact original element still belongs to the current window."""
        ...

    def children(self, element: object) -> Iterator[object]: ...
    def describe(self, element: object) -> ElementProperties:
        """Read metadata only, including current password state. Never fetch values."""
        ...

    def read_value(
        self, window: WindowIdentity, element: object, max_chars: int
    ) -> TextChunk | None:
        """Recheck original, window and password before the getter. None means unsupported."""
        ...

    def action(
        self,
        window: WindowIdentity,
        element: object,
        pattern: ActionPattern,
        value: str | bool | None,
        *,
        mutate: bool,
    ) -> ActionResult:
        """Inspect private state or make at most one guarded provider call."""
        ...


@dataclass(frozen=True, slots=True, kw_only=True)
class SemanticNode(ElementProperties):
    ref: str
    depth: int
    value: str | None
    value_status: ValueStatus


@dataclass(frozen=True, slots=True)
class SemanticResult:
    nodes: tuple[SemanticNode, ...]
    visited: int
    complete: bool
    reasons: tuple[str, ...]


class UiaUnavailable(RuntimeError):
    def __init__(self) -> None:
        super().__init__("uia_unavailable")


def _integer(value: int, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid_uia_limit_or_handle")
    return value


def _copy_metadata(raw: ElementProperties, reasons: set[str]) -> ElementProperties:
    def string(value: str | None, limit: int) -> str | None:
        if value is None:
            return None
        if type(value) is not str:
            reasons.add("properties")
            return None
        if len(value) > limit:
            reasons.add("text_limit")
        return value[:limit]

    def flag(value: bool | None) -> bool | None:
        if value is None or type(value) is bool:
            return value
        reasons.add("properties")
        return None

    bounds = raw.bounds
    if bounds is not None and not (
        type(bounds) is tuple
        and len(bounds) == 4
        and all(type(n) is int and -(2**31) <= n < 2**31 for n in bounds)
    ):
        bounds = None
        reasons.add("properties")
    patterns = []
    if type(raw.patterns) is tuple:
        if len(raw.patterns) > 32:
            reasons.add("pattern_limit")
        for pattern in raw.patterns[:32]:
            copied = string(pattern, 64)
            if copied is not None:
                patterns.append(copied)
    else:
        reasons.add("properties")
    if raw.partial is not False:
        reasons.add("properties")
    return ElementProperties(
        role=string(raw.role, 64),
        name=string(raw.name, MAX_NAME),
        automation_id=string(raw.automation_id, MAX_NAME),
        password=flag(raw.password),
        bounds=bounds,
        enabled=flag(raw.enabled),
        focused=flag(raw.focused),
        offscreen=flag(raw.offscreen),
        patterns=tuple(patterns),
        partial=bool(reasons),
    )


class SemanticUia:
    def __init__(
        self,
        adapter: SemanticAdapter,
        refs: UiaRefs,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        refs.check_owner()
        self._adapter = adapter
        self._refs = refs
        self._clock = clock

    def snapshot(
        self,
        hwnd: int,
        parent_ref: str | None = None,
        depth: int = 3,
        max_nodes: int = 200,
        include_values: bool = False,
    ) -> SemanticResult:
        _integer(depth, 0, MAX_DEPTH)
        _integer(max_nodes, 1, MAX_NODES)
        if type(include_values) is not bool:
            raise ValueError("invalid_include_values")
        return self._observe(
            hwnd,
            parent_ref,
            depth,
            max_nodes,
            {},
            max_nodes,
            MAX_VALUE if include_values else 0,
        )

    def find(
        self,
        hwnd: int,
        name: str | None = None,
        automation_id: str | None = None,
        control_type: str | None = None,
        parent_ref: str | None = None,
        limit: int = 20,
    ) -> SemanticResult:
        _integer(limit, 1, MAX_NODES)
        filters = {
            key: value
            for key, value in (
                ("name", name),
                ("automation_id", automation_id),
                ("role", control_type),
            )
            if value is not None
        }
        for key, value in filters.items():
            if type(value) is not str or len(value) > (
                64 if key == "role" else MAX_NAME
            ):
                raise ValueError("invalid_uia_filter")
        return self._observe(hwnd, parent_ref, MAX_DEPTH, MAX_NODES, filters, limit, 0)

    def read(self, ref: str, max_chars: int = MAX_VALUE) -> SemanticResult:
        _integer(max_chars, 1, MAX_VALUE)
        hwnd = self._refs.lookup(ref).window.hwnd
        return self._observe(hwnd, ref, 0, 1, {}, 1, max_chars, single=True)

    def inspect(
        self, hwnd: int, pid: int, ref: str, pattern: ActionPattern, value: str | bool | None
    ) -> ActionResult:
        return self._action(hwnd, pid, ref, pattern, value, mutate=False)

    def mutate(
        self, hwnd: int, pid: int, ref: str, pattern: ActionPattern, value: str | bool | None
    ) -> ActionResult:
        return self._action(hwnd, pid, ref, pattern, value, mutate=True)

    def _action(
        self, hwnd: int, pid: int, ref: str, pattern: ActionPattern, value: str | bool | None,
        *, mutate: bool,
    ) -> ActionResult:
        self._refs.check_owner()
        if (
            type(hwnd) is not int or not 0 < hwnd < 2**64
            or type(pid) is not int or not 0 < pid < 2**32
            or type(ref) is not str or type(pattern) is not str
            or not (
                (pattern == "invoke" and value is None)
                or (pattern == "fill" and type(value) is str and len(value) <= MAX_VALUE)
                or (pattern == "select" and (value is None or value is True))
                or (pattern == "toggle" and type(value) is bool)
            )
        ):
            return {"ok": False, "error": "invalid_uia_request"}
        try:
            entry = self._refs.lookup(ref)
        except StaleReference:
            return {"ok": False, "error": "stale_uia_ref"}
        if entry.window.hwnd != hwnd or entry.window.pid != pid:
            return {"ok": False, "error": "stale_uia_ref"}
        try:
            return self._adapter.action(entry.window, entry.element, pattern, value, mutate=mutate)
        except StaleReference:
            self._refs.discard(ref)
            return {"ok": False, "error": "stale_uia_ref"}
        except UiaActionRejected as exc:
            return {"ok": False, "error": exc.code}

    def _window(self, hwnd: int) -> WindowIdentity:
        try:
            window = self._adapter.window_identity(hwnd)
            if type(window) is WindowIdentity and window.hwnd == hwnd:
                return window
        except Exception:
            pass
        raise UiaUnavailable()

    def _matches(self, window: WindowIdentity, element: object) -> bool:
        try:
            return self._adapter.matches(window, element) is True
        except Exception:
            return False

    def _value(
        self,
        window: WindowIdentity,
        element: object,
        password: bool | None,
        limit: int,
        reasons: set[str],
    ) -> tuple[str | None, ValueStatus]:
        if not limit:
            return None, "not_requested"
        if password is True:
            return None, "protected"
        if password is not False:
            reasons.add("password_unknown")
            return None, "unavailable"
        try:
            chunk = self._adapter.read_value(window, element, limit)
            if chunk is None:
                return None, "unsupported"
            if type(chunk) is TextChunk and type(chunk.text) is str:
                if chunk.complete is not True or len(chunk.text) > limit:
                    reasons.add("text_limit")
                    return chunk.text[:limit], "truncated"
                return chunk.text, "included"
        except Exception:
            pass
        reasons.add("value_unavailable")
        return None, "unavailable"

    def _observe(
        self,
        hwnd: int,
        parent_ref: str | None,
        depth: int,
        max_nodes: int,
        filters: dict[str, str],
        limit: int,
        chars: int,
        *,
        single: bool = False,
    ) -> SemanticResult:
        self._refs.check_owner()
        _integer(hwnd, 1, 2**64 - 1)
        deadline = self._clock() + MAX_TRAVERSAL_SECONDS
        entry = self._refs.lookup(parent_ref) if parent_ref is not None else None
        if entry is not None and entry.window.hwnd != hwnd:
            raise StaleReference()

        def stale() -> Never:
            if parent_ref is not None:
                self._refs.discard(parent_ref)
                raise StaleReference()
            raise UiaUnavailable()

        try:
            window = self._window(hwnd)
        except UiaUnavailable:
            stale()
        if entry is not None:
            if entry.window != window:
                stale()
            root = entry.element
        else:
            try:
                root = self._adapter.root(window)
            except Exception:
                raise UiaUnavailable() from None
        reasons: set[str] = set()
        nodes: list[SemanticNode] = []
        # Reserve header/reasons/envelope space; account each copied node as JSON.
        remaining_bytes = MAX_RESULT_BYTES - 1024
        visited = 0
        stack: list[Iterator[object]] = [iter((root,))]
        while stack:
            if self._clock() >= deadline:
                reasons.add("deadline")
                break
            try:
                element = next(stack[-1])
            except StopIteration:
                stack.pop()
                continue
            except Exception:
                reasons.add("children")
                stack.pop()
                continue
            level = len(stack) - 1
            if level > depth:
                reasons.add("depth_limit")
                stack.pop()  # One-child lookahead, never drain a truncated sibling list.
                continue
            if visited >= max_nodes or len(nodes) >= limit:
                reasons.add("node_limit" if visited >= max_nodes else "match_limit")
                break
            visited += 1
            if not self._matches(window, element):
                if level == 0:
                    stale()
                reasons.add("element_unavailable")
                continue
            local: set[str] = set()
            try:
                raw = self._adapter.describe(element)
                if type(raw) is not ElementProperties:
                    raise TypeError()
                props = _copy_metadata(raw, local)
            except Exception:
                local.add("properties")
                props = raw = ElementProperties(
                    role=None,
                    name=None,
                    automation_id=None,
                    password=None,
                    partial=True,
                )
            reasons.update(local)
            if all(
                type(getattr(raw, k)) is str and getattr(raw, k) == v
                for k, v in filters.items()
            ):
                value, status = self._value(
                    window, element, props.password, chars, reasons
                )
                ref = (
                    parent_ref
                    if level == 0 and parent_ref is not None
                    else self._refs.issue(window, element)
                )
                node = SemanticNode(
                    **asdict(props),
                    ref=ref,
                    depth=level,
                    value=value,
                    value_status=status,
                )
                size = len(json.dumps(asdict(node), ensure_ascii=True)) + 2
                if size > remaining_bytes:
                    if ref != parent_ref:
                        self._refs.discard(ref)
                    reasons.add("byte_limit")
                    break
                nodes.append(node)
                remaining_bytes -= size
            if not single:
                try:
                    stack.append(iter(self._adapter.children(element)))
                except Exception:
                    reasons.add("children")
        try:
            current_window = self._window(hwnd)
        except UiaUnavailable:
            stale()
        if current_window != window or not self._matches(window, root):
            stale()
        if self._clock() >= deadline:
            reasons.add("deadline")
        return SemanticResult(
            tuple(nodes), visited, not reasons, tuple(sorted(reasons))
        )
