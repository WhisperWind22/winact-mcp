"""Import-safe FastMCP app factory and registry-driven tool wiring."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import wraps
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from mcp.server.fastmcp import FastMCP
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import __version__, desktop_dispatch
from .config.settings import host_is_allowed, is_loopback_host, origin_is_allowed
from .diagnostics.events import ActionEventLog
from .extensions import COMPACT_PROFILES, EXTENSION_COMPATIBILITY_METADATA, NATIVE_BEHAVIOR_NAMES, validate_extension_mode
from .registry import ToolSpec, normalize_extension_names, select_tool_specs
from .policy import policy_refusal
from .schemas import ToolResultEnvelope
from .tool_documentation import TOOL_DESCRIPTIONS, document_handler
from .tools import collect_tool_handlers
from .tools.context import ToolContext
from .tools.contracts import ToolHandler


class DisconnectRecoveryMiddleware:
    """Run owner-scoped recovery after the proven SSE disconnect listener returns."""

    def __init__(
        self, app: ASGIApp, *, coordinator: desktop_dispatch.ActionDisconnectCoordinator,
        desktop: desktop_dispatch.DesktopDispatch | None = None,
    ) -> None:
        self.app = app
        self.coordinator = coordinator
        self.desktop = desktop

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or str(scope.get("path") or "") != "/sse":
            await self.app(scope, receive, send)
            return

        async with self.coordinator.track_action_owner(self.desktop) as mark_disconnected:
            async def receive_with_disconnect_recovery() -> Any:
                message = await receive()
                if message.get("type") == "http.disconnect":
                    mark_disconnected()
                return message

            # EventSourceResponse._listen_for_disconnect consumes the wrapped
            # receive callable; recovery does not send a replacement response.
            await self.app(scope, receive_with_disconnect_recovery, send)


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
    desktop: desktop_dispatch.DesktopDispatch | None = None,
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
    desktop: desktop_dispatch.DesktopDispatch | None = None,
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
        spec.name: desktop_dispatch.guard_desktop_handler(spec, available_handlers[spec.name], manager)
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
    disconnect_coordinator = desktop_dispatch.ActionDisconnectCoordinator.from_context(tool_context)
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


__all__ = ["AppConfig", "DisconnectRecoveryMiddleware", "HostOriginMiddleware", "create_app", "default_allowed_hosts", "default_allowed_origins", "harden_http_app", "register_tool_specs"]
