"""Import-safe FastMCP app factory and registry-driven tool wiring."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import wraps
from inspect import isawaitable, iscoroutinefunction
import logging
from typing import Any, cast, TYPE_CHECKING
import uuid

from anyio import CancelScope
from anyio.lowlevel import checkpoint_if_cancelled

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__
from .config.settings import host_is_allowed, is_loopback_host, origin_is_allowed
from .core.operation_cancel import OperationCancellation, operation_cancelled
from .diagnostics.events import ActionEventLog
from .extensions import COMPACT_PROFILES, EXTENSION_COMPATIBILITY_METADATA, NATIVE_BEHAVIOR_NAMES, validate_extension_mode
from .registry import ToolSpec, normalize_extension_names, select_tool_specs
from .policy import policy_refusal
from .schemas import ToolResultEnvelope
from .state.control_state import ControlLeaseManager
from .state.input_state import HeldInputRegistry, InputBackend
from .tool_documentation import TOOL_DESCRIPTIONS, document_handler
from .tools import collect_tool_handlers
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


_LOG = logging.getLogger(__name__)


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


class DisconnectRecoveryMiddleware:
    """Run owner-scoped recovery after the proven SSE disconnect listener returns."""

    def __init__(self, app: ASGIApp, *, coordinator: ActionDisconnectCoordinator,
                 desktop: DesktopDispatch | None = None) -> None:
        self.app = app
        self.coordinator = coordinator
        self.desktop = desktop

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or str(scope.get("path") or "") != "/sse":
            await self.app(scope, receive, send)
            return

        owner = self.coordinator.new_owner()
        disconnected = False

        async def receive_with_disconnect_recovery() -> Any:
            nonlocal disconnected
            message = await receive()
            if message.get("type") == "http.disconnect":
                disconnected = True
            return message

        token = _active_action_owner.set(owner)
        try:
            await self.app(scope, receive_with_disconnect_recovery, send)
        finally:
            _active_action_owner.reset(token)
            if disconnected:
                # EventSourceResponse._listen_for_disconnect consumes the wrapped
                # receive callable. Its task cancellation is allowed to propagate;
                # this cleanup never writes a replacement transport response.
                if self.desktop is None:
                    self.coordinator.release_owner(owner)
                else:
                    await self.desktop.release_owner(self.coordinator, owner)


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Pure app-factory configuration."""

    enabled_extensions: frozenset[str] = field(default_factory=frozenset)
    include_guarded: bool = True
    transport: str = "streamable-http"
    host: str = "127.0.0.1"
    port: int = 8767
    allowed_hosts: tuple[str, ...] = ()
    allowed_origins: tuple[str, ...] = ()
    tool_profile: str = "full"


def default_allowed_hosts(host: str, port: int) -> tuple[str, ...]:
    """Return localhost-only exact Host values for the configured port."""
    if not is_loopback_host(host):
        return ()
    return ("127.0.0.1", "localhost", "::1")


def default_allowed_origins(host: str, port: int) -> tuple[str, ...]:
    """Return localhost-only exact Origin values for browser clients."""
    if not is_loopback_host(host):
        return ()
    return (
        f"http://127.0.0.1:{int(port)}",
        f"http://localhost:{int(port)}",
        f"http://[::1]:{int(port)}",
    )


class HostOriginMiddleware:
    """Fail-closed Host/Origin guard at the ASGI request boundary."""

    def __init__(
        self,
        app: ASGIApp,
        *,
        allowed_hosts: tuple[str, ...],
        allowed_origins: tuple[str, ...],
        port: int,
        protected_paths: tuple[str, ...] = ("/mcp", "/sse", "/messages"),
    ) -> None:
        self.app = app
        self.allowed_hosts = allowed_hosts
        self.allowed_origins = allowed_origins
        self.port = int(port)
        self.protected_paths = protected_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = str(scope.get("path") or "")
        if not any(path == item or path.startswith(item + "/") for item in self.protected_paths):
            await self.app(scope, receive, send)
            return
        header_pairs = [
            (key.decode("latin1").lower(), value.decode("latin1"))
            for key, value in scope.get("headers", [])
        ]
        hosts = [value for key, value in header_pairs if key == "host"]
        origins = [value for key, value in header_pairs if key == "origin"]
        host = hosts[0] if len(hosts) == 1 else ""
        origin = origins[0] if origins else None
        if len(origins) > 1:
            origin = ""
        if not host_is_allowed(host, self.allowed_hosts, port=self.port):
            await JSONResponse(
                {
                    "status": "POLICY_DENIED",
                    "code": "host_not_allowed",
                    "allowed": False,
                    "reason": "host_not_allowed",
                },
                status_code=403,
            )(scope, receive, send)
            return
        if not origin_is_allowed(origin, self.allowed_origins):
            await JSONResponse(
                {
                    "status": "POLICY_DENIED",
                    "code": "origin_not_allowed",
                    "allowed": False,
                    "reason": "origin_not_allowed",
                },
                status_code=403,
            )(scope, receive, send)
            return
        await self.app(scope, receive, send)


def harden_http_app(app: ASGIApp, config: AppConfig, *, sse: bool = False) -> ASGIApp:
    allowed_hosts = config.allowed_hosts or default_allowed_hosts(config.host, config.port)
    allowed_origins = config.allowed_origins or default_allowed_origins(config.host, config.port)
    paths = ("/sse", "/messages") if sse else ("/mcp",)
    return HostOriginMiddleware(
        app,
        allowed_hosts=tuple(allowed_hosts),
        allowed_origins=tuple(allowed_origins),
        port=int(config.port),
        protected_paths=paths,
    )


def _missing_handler(spec: ToolSpec) -> ToolHandler:
    async def handler() -> ToolResultEnvelope:
        return ToolResultEnvelope(
            status="not_implemented",
            tool=spec.name,
            text=f"{spec.name} handler is not installed in this foundation build",
            data={"handler_module": spec.handler_module},
            compatibility={"legacy_text": True},
        )

    handler.__name__ = spec.name
    handler.__doc__ = f"Foundation contract for {spec.name}; implementation deferred."
    return handler


# Explicit exceptions to the input policy gate: checked handlers consume a
# fresh bound frame; activation verifies the exact HWND/PID without input.
_TARGET_CHECKED_TOOLS = frozenset({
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


def _guard_desktop_handler(spec: ToolSpec, handler: ToolHandler,
                           manager: ControlLeaseManager) -> ToolHandler:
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


def _batch_acquire(handler: ToolHandler) -> ToolHandler:
    @wraps(handler)
    def direct_queue_only(**kwargs: Any) -> Any:
        # Nested results redact credentials; never create an unclaimable ticket
        # or an unrecoverable queued acquisition in that transport.
        if kwargs.get("enqueue") or any(kwargs.get(key) is not None for key in ("claim_token", "cancel_token", "recovery_token")):
            return policy_refusal("control_lease_acquire", "queue_requires_direct_call")
        return handler(**kwargs)

    return direct_queue_only


def register_tool_specs(
    app: FastMCP,
    specs: Iterable[ToolSpec],
    *,
    handlers: Mapping[str, ToolHandler] | None = None,
    register_missing: bool = False,
    event_log: ActionEventLog | None = None,
    desktop: DesktopDispatch | None = None,
    direct_queue: bool = False,
) -> tuple[str, ...]:
    """Register available handlers for known specs.

    Missing handlers are skipped by default so the foundation does not falsely
    claim full implementation. Tests and future modules may opt into explicit
    contract stubs with ``register_missing=True``.
    """
    from .compact import CompactMCP, LeaseMCP

    available_handlers = handlers or {}
    registered: list[str] = []
    for spec in specs:
        handler = available_handlers.get(spec.name)
        if handler is None:
            if not register_missing:
                continue
            handler = _missing_handler(spec)
        if spec.name == "tap":
            from .tools.input import cancellable_tap

            handler = cancellable_tap(handler)
        if event_log is not None:
            handler = event_log.wrap(spec.name, handler)
        handler = document_handler(spec.name, handler)
        if desktop is not None:
            handler = desktop.wrap(spec.name, handler, queue_control=direct_queue and spec.name == "control_lease_acquire")
        if isinstance(app, LeaseMCP):
            handler = app.reply_handler(handler)
        meta = {
            "winact_mcp": {
                "category": spec.category,
                "module": spec.module,
                "handler_module": spec.handler_module,
                "output_schema_status": spec.output_schema_status,
                "policy": spec.policy_metadata,
                "compatibility_status": spec.compatibility_status,
            }
        }
        app.tool(
            name=spec.name,
            description=TOOL_DESCRIPTIONS.get(spec.name, handler.__doc__),
            annotations=spec.mcp_annotations,
            meta=meta,
            structured_output=True,
        )(handler)
        registered.append(spec.name)
    if isinstance(app, CompactMCP):
        app.register_help()
        registered.append("tool_help")
    if isinstance(app, LeaseMCP):
        # FastMCP interpolates validation errors into ToolError before dispatch
        # can sanitize the response. Only change this app's generated models.
        for tool in app._tool_manager.list_tools():
            model = tool.fn_metadata.arg_model
            model.model_config["hide_input_in_errors"] = True
            model.model_rebuild(force=True)
    return tuple(registered)


def create_app(
    config: AppConfig | None = None,
    *,
    context: ToolContext | None = None,
    handlers: Mapping[str, ToolHandler] | None = None,
    register_missing: bool = False,
    desktop: DesktopDispatch | None = None,
) -> FastMCP:
    """Create a FastMCP app without initializing GUI backends."""
    # SDK stdio helpers load Win32 modules on Windows. Pure project imports
    # must not load that platform dependency before an app is requested.
    from .compact import CompactMCP, LeaseMCP
    from .core.input_service import lease

    cfg = config or AppConfig()
    enabled_extensions = normalize_extension_names(cfg.enabled_extensions, tool_profile=cfg.tool_profile)
    compact = cfg.tool_profile in COMPACT_PROFILES
    validate_extension_mode(enabled_extensions, transport=cfg.transport, tool_profile=cfg.tool_profile)
    if not is_loopback_host(cfg.host):
        raise ValueError("remote_http_mode_unsupported_without_auth_tls")
    tool_context = context or ToolContext()
    # Stateless HTTP has no persistent disconnect owner. Such holds require
    # a lease whose idle expiry owns release; SSE retains its session owner.
    tool_context.backends["http_lease_holds"] = True
    selected_specs = select_tool_specs(
        enabled_extensions,
        include_guarded=cfg.include_guarded,
        tool_profile=cfg.tool_profile,
    )
    if handlers is None:
        available_handlers = collect_tool_handlers(context=tool_context, specs=selected_specs, compact=compact)
    else:
        available_handlers = {
            spec.name: handlers[spec.name] for spec in selected_specs if spec.name in handlers
        }
    from .tools.session import SessionMetrics

    if "session_metrics" not in tool_context.backends:
        tool_context.backends["session_metrics"] = SessionMetrics()
    manager = lease(tool_context)
    available_handlers = {
        spec.name: _guard_desktop_handler(spec, available_handlers[spec.name], manager)
        for spec in selected_specs if spec.name in available_handlers
    }
    app_options: dict[str, Any] = dict(
        name="winact-mcp",
        lease=manager,
        metrics=tool_context.backends["session_metrics"],
        instructions=(
            "Public WinAct server. Tool annotations are advisory only; "
            "policy metadata and runtime hooks enforce authorization."
        ),
        host=cfg.host, port=int(cfg.port), streamable_http_path="/mcp",
        json_response=True, stateless_http=True,
    )
    app: FastMCP
    prepare = None
    if compact:
        app = CompactMCP(config=tool_context.config, profile=cfg.tool_profile, **app_options)
        prepare = app.arguments
    else:
        app = LeaseMCP(profile=cfg.tool_profile, **app_options)
    # Scope discovery and batch to this app, not to a potentially shared runtime.
    # Leave custom implementations alone.
    from .tools import automation

    if getattr(available_handlers.get("server_info"), "func", None) is automation.server_info:
        from .tools import observe

        def server_info(known_schemas: dict[str, str] | None = None) -> ToolResultEnvelope:
            response = observe.server_info(tool_context, available_tools=registered_tools)
            if isinstance(app, LeaseMCP):
                response.data["manifest"] = app.capabilities(known_schemas)
            return response

        available_handlers["server_info"] = server_info
    if getattr(available_handlers.get("batch"), "func", None) is automation.batch:
        children = dict(available_handlers)
        if acquire_handler := children.get("control_lease_acquire"):
            children["control_lease_acquire"] = _batch_acquire(acquire_handler)
        available_handlers["batch"] = automation.bind_batch_dispatch(
            tool_context, children, prepare=prepare,
        )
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

    disconnect_coordinator = ActionDisconnectCoordinator(
        registry=input_registry,
        backend_resolver=resolve_input_backend if input_registry is not None else None,
    )
    # Action builders can obtain this coordinator before delivery without any
    # action payload being retained at the server/transport boundary.
    tool_context.backends["disconnect_recovery"] = disconnect_coordinator
    original_streamable_http_app = app.streamable_http_app
    original_sse_app = app.sse_app

    def streamable_http_app() -> ASGIApp:
        validate_extension_mode(enabled_extensions, transport="streamable-http", tool_profile=cfg.tool_profile)
        return harden_http_app(original_streamable_http_app(), cfg)

    def sse_app(mount_path: str | None = None) -> ASGIApp:
        validate_extension_mode(enabled_extensions, transport="sse", tool_profile=cfg.tool_profile)
        return harden_http_app(
            DisconnectRecoveryMiddleware(
                original_sse_app(mount_path), coordinator=disconnect_coordinator, desktop=desktop
            ),
            cfg,
            sse=True,
        )

    app.streamable_http_app = streamable_http_app  # type: ignore[method-assign,assignment]
    app.sse_app = sse_app  # type: ignore[method-assign,assignment]

    registered_tools = register_tool_specs(
        app,
        selected_specs,
        handlers=available_handlers,
        register_missing=register_missing,
        event_log=tool_context.backends.get("event_log"),
        desktop=desktop,
        direct_queue=handlers is None,
    )
    app._winact_mcp = {  # type: ignore[attr-defined]
        "version": __version__,
        "transport": cfg.transport,
        "tool_profile": cfg.tool_profile,
        "primary_transport": "streamable-http",
        "sse_compatibility_only": True,
        "enabled_extensions": tuple(sorted(enabled_extensions)),
        "allowed_hosts": cfg.allowed_hosts or default_allowed_hosts(cfg.host, cfg.port),
        "allowed_origins": cfg.allowed_origins or default_allowed_origins(cfg.host, cfg.port),
        "remote_mode_supported": False,
        "extension_compatibility": EXTENSION_COMPATIBILITY_METADATA,
        "native_alternate_behavior_for": NATIVE_BEHAVIOR_NAMES,
        "registered_tools": registered_tools,
    }
    return app


__all__ = ["ActionDisconnectCoordinator", "AppConfig", "DisconnectRecoveryMiddleware", "HostOriginMiddleware", "active_action_owner", "create_app", "default_allowed_hosts", "default_allowed_origins", "harden_http_app", "register_tool_specs"]
