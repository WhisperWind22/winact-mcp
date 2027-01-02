"""Desktop-loop dispatch, target-lease guards, and disconnect recovery."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from inspect import isawaitable, iscoroutinefunction
import logging
from typing import Any, TYPE_CHECKING, cast
import uuid

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled

from .core.operation_cancel import OperationCancellation, operation_cancelled
from .extensions import SEMANTIC_MUTATIONS
from .policy import policy_refusal
from .state.input_state import HeldInputRegistry, InputBackend

if TYPE_CHECKING:
    from .registry import ToolSpec
    from .schemas import ToolResultEnvelope
    from .state.control_state import ControlLeaseManager
    from .tools.context import ToolContext
    from .tools.contracts import ToolHandler


_active_action_owner: ContextVar[str | None] = ContextVar(
    "winact_mcp_active_action_owner", default=None
)


def active_action_owner() -> str | None:
    """Return the opaque owner assigned to the active protected SSE session."""
    return _active_action_owner.get()


class ActionDisconnectCoordinator:
    """Release only a disconnected action's held inputs with bounded evidence."""

    def __init__(
        self,
        *,
        registry: HeldInputRegistry | None = None,
        backend_resolver: Callable[[str], InputBackend] | None = None,
    ) -> None:
        self._registry = registry
        self._backend_resolver = backend_resolver

    @classmethod
    def from_context(cls, tool_context: ToolContext) -> ActionDisconnectCoordinator:
        input_registry_candidate = tool_context.backends.get(
            "input_registry"
        ) or tool_context.backends.get("held_inputs")
        input_registry = (
            input_registry_candidate
            if isinstance(input_registry_candidate, HeldInputRegistry)
            else None
        )

        def resolve_input_backend(name: str) -> InputBackend:
            requested = str(name).strip().lower()
            input_backends = tool_context.backends.get("input_backends")
            if isinstance(input_backends, Mapping):
                backend = input_backends.get(requested) or input_backends.get(name)
                if backend is not None:
                    return cast(InputBackend, backend)
            for key in ("input", "input_backend"):
                backend = tool_context.backends.get(key)
                backend_name = str(getattr(backend, "name", "")).strip().lower()
                if backend is not None and (not requested or backend_name == requested):
                    return cast(InputBackend, backend)
            factory = tool_context.backends.get("input_backend_factory") or tool_context.backends.get(
                "input_factory"
            )
            if factory is not None and hasattr(factory, "create"):
                return cast(
                    InputBackend,
                    factory.create(
                        name, platform_name=tool_context.config.get("platform_name")
                    ),
                )
            raise RuntimeError("input_backend_unavailable")

        return cls(
            registry=input_registry,
            backend_resolver=resolve_input_backend if input_registry is not None else None,
        )

    @asynccontextmanager
    async def track_action_owner(
        self, desktop: DesktopDispatch | None = None,
    ) -> AsyncIterator[Callable[[], None]]:
        """Bind a session owner; recover its input only if disconnect is reported."""
        owner = self.new_owner()
        disconnected = False

        def mark_disconnected() -> None:
            nonlocal disconnected
            disconnected = True

        token = _active_action_owner.set(owner)
        try:
            yield mark_disconnected
        finally:
            _active_action_owner.reset(token)
            if disconnected:
                if desktop is None:
                    self.release_owner(owner)
                else:
                    await desktop.release_owner(self, owner)

    @staticmethod
    def new_owner() -> str:
        """Create an opaque owner before the SSE session can deliver a tool call."""
        return uuid.uuid4().hex

    def has_held_input(self, owner: str) -> bool:
        return self._registry is not None and any(self._registry.snapshot(owner=owner)["counts"].values())

    def release_owner(self, owner: str) -> dict[str, object]:
        """Best-effort owner-only release with diagnostics safe for transport logs."""
        if self._registry is None or self._backend_resolver is None:
            return {
                "status": "unavailable",
                "released_count": 0,
                "error_types": [],
                "error_count": 0,
                "remaining_count": 0,
            }

        from .state.input_state import release_owner_unblocked

        try:
            result = release_owner_unblocked(
                self._registry, str(owner), self._backend_resolver
            )
        except Exception as exc:  # defensive: cancellation must still propagate
            return {
                "status": "partial",
                "released_count": 0,
                "error_types": [type(exc).__name__],
                "error_count": 1,
                "remaining_count": 0,
            }

        remaining = result.get("remaining", {})
        counts = remaining.get("counts", {}) if isinstance(remaining, Mapping) else {}
        errors = result.get("errors", [])
        error_types = sorted(
            {
                str(error.get("error"))
                for error in errors
                if isinstance(error, Mapping) and error.get("error")
            }
        )
        return {
            "status": str(result.get("status", "partial")),
            "released_count": len(result.get("released", [])),
            "error_types": error_types,
            "error_count": len(errors),
            "remaining_count": sum(
                int(counts.get(kind, 0)) for kind in ("keys", "buttons")
            ),
        }


@dataclass
class _DesktopCall:
    name: str
    done: asyncio.Event = field(default_factory=asyncio.Event)
    cancelled: OperationCancellation = field(default_factory=OperationCancellation)
    generation: str | None = None
    task: asyncio.Task[Any] | None = None
    live_results_read: bool = False


_LOG = logging.getLogger("winact_mcp.server")


class DesktopDispatch:
    """Bridge network requests to the loop that owns Windows resources."""

    _CONTROL = frozenset({
        "control_lease_status", "input_status",
        "operation_cancel", "operation_status", "operation_results", "operation_history",
    })
    _MAX_RESULTS_WAITERS = 8
    _RESULTS_WAIT_SECONDS = 0.25

    def __init__(self, context: ToolContext | None = None) -> None:
        from .core.input_service import lease

        self._desktop = asyncio.get_running_loop()
        self._context = context
        self._lease = lease(context) if context is not None else None
        self._active: dict[bool, _DesktopCall] = {}
        self._results_waiters = 0
        self._results_admission_changed = asyncio.Event()
        self._recovery: asyncio.Task[Any] | None = None
        self._closing = False
        self._running: set[asyncio.Task[Any]] = set()  # desktop loop only

    def _interrupt(self, call: _DesktopCall, *, cancel_task: bool) -> None:
        call.cancelled.set()
        if cancel_task:
            def stop() -> None:
                if call.task is not None and not call.task.cancelling():
                    call.task.cancel()

            self._desktop.call_soon_threadsafe(stop)

    def stop_admission(self) -> None:
        """Network loop: stop accepting work before stopping either listener."""
        self._closing = True
        self._wake_results_waiters()
        for call in self._active.values():
            self._interrupt(call, cancel_task=True)

    def _wake_results_waiters(self) -> None:
        # Network-loop edge notification, separate from the desktop drain signal.
        self._results_admission_changed.set()
        self._results_admission_changed.clear()

    def _live_results_blocking(self) -> bool:
        blocker = self._active.get(True)
        # A tap and an active control call are already mutually exclusive.
        return self._recovery is None and blocker is not None and blocker.live_results_read

    async def _wait_for_results_slot(self) -> bool:
        if self._results_waiters >= self._MAX_RESULTS_WAITERS:
            return False
        self._results_waiters += 1
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self._RESULTS_WAIT_SECONDS
        try:
            async with asyncio.timeout_at(deadline):
                while not self._closing and self._live_results_blocking():
                    await self._results_admission_changed.wait()
                return loop.time() < deadline
        except TimeoutError:
            return False
        finally:
            self._results_waiters -= 1

    async def drain(self) -> None:
        """Desktop loop, after network stopped submitting work."""
        await asyncio.sleep(0)
        if self._running:
            await asyncio.wait(tuple(self._running))

    async def _on_desktop(self, handler: ToolHandler, call: _DesktopCall, **kwargs: Any) -> Any:
        await checkpoint_if_cancelled()

        async def invoke() -> Any:
            task = asyncio.current_task()
            assert task is not None
            call.task = task
            self._running.add(task)
            token = operation_cancelled.set(call.cancelled)
            try:
                if call.cancelled.is_set():
                    return None
                if self._lease is not None:
                    call.generation = self._lease.operation_generation()
                result = handler(**kwargs)
                return await result if isawaitable(result) else result
            finally:
                operation_cancelled.reset(token)
                self._running.remove(task)

        future = asyncio.run_coroutine_threadsafe(invoke(), self._desktop)
        result = asyncio.wrap_future(future)
        try:
            return await asyncio.shield(result)
        except asyncio.CancelledError:
            self._interrupt(call, cancel_task=True)
            # During listener teardown the desktop loop owns the drain. Normal
            # request cancellation must keep admission until native work returns.
            with CancelScope(shield=True):
                while not result.done() and not self._closing:
                    try:
                        await asyncio.shield(result)
                    except asyncio.CancelledError:
                        continue
                    except Exception:
                        break
            if result.done() and not result.cancelled():
                result.exception()
            raise

    async def _request_recovery(self, name: str, handler: ToolHandler, kwargs: dict[str, Any]) -> Any:
        from .core.input_service import input_error, input_result

        if self._recovery is not None:
            return input_error(name, "desktop_cleanup_pending")
        release = name == "control_lease_release"
        generation = None
        acknowledgement = release and kwargs.get("acknowledge_manual_recovery", False)
        if release and self._active:
            owner, force = kwargs.get("owner"), kwargs.get("force", False)
            if self._context is not None and not self._context.check_policy(name, {"owner": owner, "force": force}):
                return policy_refusal(name, "policy_denied")
            if self._lease is not None and not acknowledgement:
                generation = self._lease.release_generation(token=kwargs.get("token"), force=force)
                if generation is None:
                    reason = "not_owner" if self._lease.operation_generation() is not None else "no_active_lease"
                    return input_result(name, {"status": "not_released", "reason": reason})

        active = tuple(self._active.values())
        primary = self._active.get(False)
        if primary is not None and (not release or generation is not None and generation == primary.generation):
            # These tools report via cooperative checkpoints; an async scan
            # can instead be interrupted at its next await.
            self._interrupt(primary, cancel_task=primary.name not in {"tap", "batch", "window_activate"})

        def finalize() -> Any:
            if (generation is not None and self._lease is not None
                    and generation != self._lease.operation_generation()):
                return input_result(name, {"status": "not_released", "reason": "lease_changed"})
            return handler(**kwargs)

        async def recover() -> Any:
            try:
                for call in active:
                    await call.done.wait()
                if self._closing:
                    return input_error(name, "desktop_stopping")
                return await self._on_desktop(finalize, _DesktopCall(name))
            except Exception as exc:
                _LOG.error("Deferred desktop cleanup failed (%s)", type(exc).__name__)
                return input_error(name, "desktop_cleanup_failed")

        def clear_recovery(task: asyncio.Task[Any]) -> None:
            if self._recovery is task:
                self._recovery = None

        recovery = self._recovery = asyncio.create_task(recover())
        recovery.add_done_callback(clear_recovery)
        self._wake_results_waiters()
        try:
            async with asyncio.timeout(0.5):
                return await asyncio.shield(recovery)
        except asyncio.CancelledError:
            recovery.cancel()
            # Keep the recovery slot until an already-started release drains.
            with CancelScope(shield=True):
                await asyncio.gather(recovery, return_exceptions=True)
            raise
        except TimeoutError:
            # The request was accepted. Do not claim a blocked desktop has
            # released anything, or allow new ordinary input to overtake it.
            return input_error(name, "desktop_cleanup_pending")

    def wrap(self, name: str, handler: ToolHandler, *, queue_control: bool = False) -> ToolHandler:
        @wraps(handler)
        async def dispatch(**kwargs: Any) -> Any:
            from .core.input_service import input_error, input_result

            if self._closing:
                return input_error(name, "desktop_stopping")
            if name in {"control_lease_release", "stop_all_input"} and (self._active or self._recovery is not None):
                return await self._request_recovery(name, handler, kwargs)
            claim = queue_control and any(kwargs.get(key) is not None for key in ("claim_token", "recovery_token"))
            if queue_control and not claim and (kwargs.get("enqueue") or kwargs.get("cancel_token") is not None):
                # These validated branches only touch the independent FIFO lock;
                # a claim may release expired held input and belongs on desktop.
                return handler(**kwargs)
            control = name in self._CONTROL or (queue_control and kwargs.get("renew_token") is not None)
            # Only live frame reads can wait. The archive fallback can purge files.
            live_results_read = (name == "operation_results" and kwargs.get("frame_id") is not None
                                 and kwargs.get("operation_id") is None and not kwargs.get("export_json"))
            if live_results_read and self._live_results_blocking():
                ready = await self._wait_for_results_slot()
                if self._closing:
                    return input_error(name, "desktop_stopping")
                if not ready:
                    return input_error(name, "desktop_busy")
            primary = self._active.get(False)
            if (self._recovery is not None or control in self._active or (not control and self._active)
                    or primary is not None and primary.name == "tap"):
                if name == "control_lease_acquire":
                    busy = {"status": "busy", "reason": "busy"}
                    if (queue_control and not claim and not kwargs.get("force")
                            and kwargs.get("renew_token") is None and not kwargs.get("enqueue")
                            and kwargs.get("cancel_token") is None and kwargs.get("target_hwnd") is None
                            and kwargs.get("target_pid") is None and kwargs.get("queue_ttl_ms", 30_000) == 30_000):
                        from .tools.input import control_lease_busy_guidance

                        busy["guidance"] = control_lease_busy_guidance()
                    return input_result(name, busy)
                return input_error(name, "desktop_busy")
            generation = self._lease.operation_generation() if self._lease is not None else None
            call = self._active[control] = _DesktopCall(name, generation=generation, live_results_read=live_results_read)
            try:
                result = await self._on_desktop(handler, call, **kwargs)
                if result is None and call.cancelled.is_set():
                    return input_error(name, "desktop_cancelled_before_start")
                return result
            finally:
                del self._active[control]
                call.done.set()
                if call.live_results_read:
                    self._wake_results_waiters()

        return dispatch

    async def release_owner(self, coordinator: ActionDisconnectCoordinator, owner: str) -> None:
        if coordinator.has_held_input(owner):
            with CancelScope(shield=True):
                if not self._closing:
                    await self._on_desktop(coordinator.release_owner, _DesktopCall("disconnect"), owner=owner)


# Explicit exceptions to the input policy gate: checked handlers consume a
# fresh bound frame; activation verifies the exact HWND/PID without input.
_TARGET_CHECKED_TOOLS = SEMANTIC_MUTATIONS | frozenset({
    "act_checked", "scroll_checked", "keypress_checked", "type_text_checked",
    "drag_checked", "action_sequence", "hover_scan", "pan_checked", "move_verified",
    "inspect_item", "inspect_many", "execute_inventory_plan", "poe2_try_equipment",
    "window_activate",
})
_RELEASE_OR_READ = frozenset({"key_up", "stop_all_input", "input_status"})
_OTHER_DESKTOP_MUTATORS = frozenset({
    "window_foreground", "window_minimize", "window_restore", "window_maximize",
    "window_close", "launch_app", "set_clipboard", "uac_respond",
})


def guard_desktop_handler(
    spec: ToolSpec, handler: ToolHandler, manager: ControlLeaseManager,
) -> ToolHandler:
    if spec.name in _TARGET_CHECKED_TOOLS or spec.name in _RELEASE_OR_READ:
        return handler
    # Several legacy window mutations have a historical read/diagnostic
    # registry row. Classify those explicitly; ignore advisory hints.
    if not (spec.category in {"input", "wow", "ufo"}
            or "foreground/app guard" in spec.security_gate
            or spec.name in _OTHER_DESKTOP_MUTATORS):
        return handler

    def refusal() -> ToolResultEnvelope:
        return policy_refusal(spec.name, "target_lease_requires_checked_input",
                              code="target_lease_requires_checked_input")

    if iscoroutinefunction(handler):
        @wraps(handler)
        async def guarded_async(*args: Any, **kwargs: Any) -> Any:
            with manager.legacy_operation() as allowed:
                return await handler(*args, **kwargs) if allowed else refusal()

        return guarded_async

    @wraps(handler)
    def guarded(*args: Any, **kwargs: Any) -> Any:
        with manager.operation():
            return refusal() if manager.target() is not None else handler(*args, **kwargs)

    return guarded
