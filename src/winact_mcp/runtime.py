"""Production runtime composition with lazy Windows backend factories."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import os
from pathlib import Path
from typing import Any

from winact_mcp.backends.base import (
    AvailabilityState,
    BackendStatus,
    is_windows,
    platform_name as current_platform_name,
)
from winact_mcp.backends.capabilities import (
    CAPABILITY_FEATURE_ALLOWLIST,
    CapabilityReport,
)
from winact_mcp.config.settings import (
    ExternalProviderSettings,
    default_config_path,
    load_toml,
    normalize_policy_mode,
    parse_external_provider_allowlist,
    validate_runtime_config,
)
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.extensions import SEMANTIC_MUTATIONS
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import DEFAULT_DENY_TOOLS, PolicyHook, ToolContext

WINDOWS_RUNTIME_CAPABILITIES = (
    "capture",
    "input",
    "window_automation",
    "release_all",
)

INPUT_ACTION_TOOLS = SEMANTIC_MUTATIONS | frozenset(
    {
        "click",
        "drag",
        "act_checked",
        "scroll_checked",
        "keypress_checked",
        "type_text_checked",
        "drag_checked",
        "action_sequence",
        "hover_scan",
        "inspect_many",
        "pan_checked",
        "inspect_item",
        "move_verified",
        "execute_inventory_plan",
        "poe2_character_snapshot",
        "poe2_skills_snapshot",
        "poe2_passive_snapshot",
        "poe2_try_equipment",
        "type_text",
        "hotkey",
        "scroll",
        "key_down",
        "tap",
        "mouse_move_relative",
        "control_lease_acquire",
        "wow_drag_drop",
        "play_script",
        "ufo_run",
    }
)
RISKY_RUNTIME_TOOLS = DEFAULT_DENY_TOOLS | INPUT_ACTION_TOOLS
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_WINDOWS_BACKEND_CONTRACT = (
    "list_windows",
    "active_window",
    "hit_test",
    "uia_snapshot",
    "launch_app",
    "window_op",
)


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().casefold() in _TRUE_VALUES


def _compact_defaults(value: Any) -> dict[str, dict[str, Any]]:
    # Only benign inspection settings. Never let a file synthesize a lease,
    # target, force flag or other action argument.
    allowed = {
        "inspect_item": {"timeout_ms", "allow_ownerless"},
        "inspect_many": {"timeout_ms", "delay_ms", "columns", "capture_tooltips", "allow_ownerless", "limit"},
        "hover_scan": {"timeout_ms", "delay_ms", "columns"},
    }
    limits = {"timeout_ms": (0, 5000), "delay_ms": (0, 1500), "columns": (1, 5), "limit": (1, 50)}
    if not isinstance(value, dict) or value.keys() - allowed.keys():
        raise ValueError("compact_tool_invalid")
    for tool, options in value.items():
        if not isinstance(options, dict) or options.keys() - allowed[tool]:
            raise ValueError("compact_option_invalid")
        for name, setting in options.items():
            if name in limits:
                low, high = limits[name]
                if type(setting) is not int or not low <= setting <= high:
                    raise ValueError("compact_range_invalid")
            elif not isinstance(setting, bool):
                raise ValueError("compact_boolean_invalid")
    return value


def _section(values: Mapping[str, Any], name: str) -> Mapping[str, Any]:
    section = values.get(name)
    return section if isinstance(section, Mapping) else {}


def _missing_window_contract(backend: Any) -> list[str]:
    return [name for name in _WINDOWS_BACKEND_CONTRACT if not callable(getattr(backend, name, None))]


def _capability_report(
    feature: str, status: Mapping[str, Any]
) -> CapabilityReport:
    """Build startup evidence without treating availability as execution."""
    state = str(status.get("state", "unavailable"))
    raw_features = status.get("capabilities", ())
    feature_values = (
        raw_features if isinstance(raw_features, (list, tuple)) else ()
    )
    features = tuple(
        value
        for value in feature_values
        if isinstance(value, str) and value in CAPABILITY_FEATURE_ALLOWLIST[feature]
    )
    if state == "disabled" or status.get("enabled") is False:
        return CapabilityReport(feature=feature, registered="yes", enabled="no", features=features)
    if state == "unsupported_platform":
        return CapabilityReport(
            feature=feature,
            registered="yes",
            enabled="yes",
            installed="yes",
            compatible="no",
            features=features,
        )
    if state != "available":
        return CapabilityReport(
            feature=feature,
            registered="yes",
            enabled="yes",
            installed="no",
            features=features,
        )
    return CapabilityReport(
        feature=feature,
        registered="yes",
        enabled="yes",
        installed="yes",
        compatible="yes",
        features=features,
    )


def _with_capability(feature: str, status: Mapping[str, Any]) -> dict[str, Any]:
    """Keep compatibility status fields while attaching the exact public report."""
    return dict(status) | {"capability": _capability_report(feature, status).public_projection()}


def _aggregate_external_provider_capability(
    records: tuple[CapabilityReport, ...],
) -> CapabilityReport:
    """Summarize the best attainable configured provider without row ordering.

    Aggregate precedence is ready, then pending, then the best terminal
    non-ready state.  A ready provider is sufficient, but no terminal failure
    may hide unresolved prerequisite or execution evidence from another
    enabled provider.
    """
    enabled = tuple(record for record in records if record.enabled == "yes")
    if not enabled:
        return CapabilityReport(feature="external_provider", registered="yes", enabled="no")

    if any(record.executable == "yes" for record in enabled):
        return CapabilityReport(
            feature="external_provider",
            registered="yes",
            enabled="yes",
            installed="yes",
            compatible="yes",
            executable="yes",
        )

    if any(record.code == "CAPABILITY_NOT_EXECUTED" for record in enabled):
        return CapabilityReport(feature="external_provider", registered="yes", enabled="yes")

    installed_records = tuple(record for record in enabled if record.installed == "yes")
    if not installed_records:
        return CapabilityReport(
            feature="external_provider", registered="yes", enabled="yes", installed="no"
        )

    compatible_records = tuple(
        record for record in installed_records if record.compatible == "yes"
    )
    if not compatible_records:
        return CapabilityReport(
            feature="external_provider",
            registered="yes",
            enabled="yes",
            installed="yes",
            compatible="no",
        )

    return CapabilityReport(
        feature="external_provider",
        registered="yes",
        enabled="yes",
        installed="yes",
        compatible="yes",
        executable="no",
    )


def _fallback_display_topology_raw() -> dict[str, Any]:
    """Keep construction import-safe without inventing executable geometry."""
    from .core.display_topology import DisplayTopologyUnavailable

    raise DisplayTopologyUnavailable("display_topology_unavailable")


def _action_engine_verify_fn(
    before: Any, after: Any, verification: dict[str, Any] | None
) -> dict[str, Any]:
    """Delegate postcondition evaluation to ``evaluate_condition``."""
    from winact_mcp.core.verification import evaluate_condition

    settings = dict(verification or {})
    kind = settings.pop("kind", "changed")
    if kind == "semantic_state":
        return {"kind": kind, "matched": after if type(after) is bool else None}
    if kind in {"color", "template_present", "template_absent"}:
        # Predicates must inspect the captured outcome, never a caller-supplied
        # replacement image that could manufacture a matching postcondition.
        settings["array"] = after
    supported = {
        "array",
        "point",
        "rgb",
        "tolerance",
        "color_metric",
        "template",
        "threshold",
        "change_threshold",
        "scene_threshold",
        "epsilon",
        "use_opencv",
        "operation",
        "hwnd",
    }
    return evaluate_condition(
        kind,
        before=before,
        after=after,
        **{key: value for key, value in settings.items() if key in supported},
    )


def windows_runtime_status(value: str | None = None) -> BackendStatus:
    """Return a concise startup status without importing any GUI package."""
    current = current_platform_name(value)
    if not is_windows(current):
        return BackendStatus(
            name="windows-runtime",
            state=AvailabilityState.UNSUPPORTED_PLATFORM,
            reason=(
                "Windows GUI runtime is unsupported on "
                f"{current}; pure package features remain available"
            ),
            capabilities=WINDOWS_RUNTIME_CAPABILITIES,
        )
    return BackendStatus(
        name="windows-runtime",
        state=AvailabilityState.AVAILABLE,
        reason="Windows GUI runtime platform is supported",
        capabilities=WINDOWS_RUNTIME_CAPABILITIES,
    )


@dataclass(frozen=True, slots=True)
class RuntimeConfig:
    """Explicit production runtime settings with fail-closed defaults."""

    bind_host: str = "127.0.0.1"
    streamable_http_port: int = 8767
    sse_port: int = 8767
    capture_backend: str = "mss"
    capture_fallback_backend: str | None = None
    window_backend: str = "pywin32"
    input_enabled: bool = False
    uac_broker_enabled: bool = False
    require_control_lease: bool = True
    input_backend: str = "sendinput"
    destructive_policy: str = "require_force"
    allowed_file_roots: tuple[str, ...] = ()
    launch_allowed_targets: tuple[str, ...] = ()
    output_roots: tuple[str, ...] = ()
    diagnostics_dir: str | None = None
    diagnostics_output_dir: str | None = None
    native: Mapping[str, Any] = field(default_factory=dict)
    external_providers: tuple[ExternalProviderSettings, ...] = ()
    platform_name: str | None = None
    poe2_require_clipboard_owner: bool = False
    scan_results_dir: str | None = None
    scan_results_retention_seconds: int = 86400
    scan_results_regions: dict[str, list[dict[str, int]]] = field(default_factory=dict)
    compact: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_sources(
        cls,
        *,
        config_path: str | os.PathLike[str] | None = None,
        environ: Mapping[str, str] | None = None,
        host: str | None = None,
        port: int | None = None,
        sse_port: int | None = None,
        default_sse_port: int | None = None,
        config_values: Mapping[str, Any] | None = None,
    ) -> RuntimeConfig:
        """Build config from optional TOML plus documented environment keys."""
        env = os.environ if environ is None else environ
        file_values = (load_toml(config_path or default_config_path(Path.cwd()))
                       if config_values is None else config_values)
        runtime = _section(file_values, "runtime")
        capture = _section(file_values, "capture")
        windows = _section(file_values, "windows")
        input_section = _section(file_values, "input")
        security = _section(file_values, "security")
        diagnostics = _section(file_values, "diagnostics")
        files = _section(file_values, "files")
        observe = _section(file_values, "observe")
        providers = _section(file_values, "providers")
        history = _section(file_values, "scan_results")
        retention = history.get("retention_seconds", 86400)
        if type(retention) is not int or not 1 <= retention <= 2_592_000:
            raise ValueError("invalid_scan_results_retention")
        if not isinstance(history.get("regions", {}), dict):
            raise ValueError("invalid_scan_results_regions")
        poe2 = file_values.get("poe2", {})
        if not isinstance(poe2, Mapping) or not isinstance(poe2.get("require_clipboard_owner", False), bool):
            raise ValueError("poe2_require_clipboard_owner_invalid")
        launch = file_values.get("launch_app", {})
        if not isinstance(launch, Mapping):
            raise ValueError("launch_allowed_targets_invalid")
        raw_targets = launch.get("allowed_targets", [])
        if not isinstance(raw_targets, list) or any(
            not isinstance(item, str) or not item.strip() for item in raw_targets
        ):
            raise ValueError("launch_allowed_targets_invalid")

        bind_host = str(
            host
            or env.get("WINACT_MCP_HOST")
            or runtime.get("host")
            or runtime.get("bind_host")
            or "127.0.0.1"
        )
        runtime_port = int(
            port
            or env.get("WINACT_MCP_PORT")
            or runtime.get("streamable_http_port")
            or runtime.get("port")
            or 8767
        )
        raw_roots = files.get("allowed_roots") or runtime.get("allowed_file_roots") or ()
        allowed_roots = tuple(str(item) for item in raw_roots) if isinstance(raw_roots, (list, tuple)) else ((str(raw_roots),) if raw_roots else ())
        raw_output_roots = observe.get("output_roots") or runtime.get("output_roots") or ()
        output_roots = tuple(str(item) for item in raw_output_roots) if isinstance(raw_output_roots, (list, tuple)) else ((str(raw_output_roots),) if raw_output_roots else ())
        return cls(
            bind_host=bind_host,
            streamable_http_port=runtime_port,
            sse_port=int(
                sse_port if sse_port is not None else
                runtime.get("sse_port") or
                (runtime_port if default_sse_port is None else default_sse_port)
            ),
            capture_backend=str(
                env.get("WINACT_MCP_CAPTURE_BACKEND")
                or capture.get("backend")
                or "mss"
            ),
            capture_fallback_backend=(
                str(capture.get("fallback_backend") or capture.get("fallback"))
                if capture.get("fallback_backend") or capture.get("fallback")
                else None
            ),
            window_backend=str(
                env.get("WINACT_MCP_WINDOW_BACKEND")
                or windows.get("backend")
                or "pywin32"
            ),
            input_enabled=_truthy(
                env.get("WINACT_MCP_INPUT_ENABLED"),
                default=_truthy(input_section.get("enabled"), False),
            ),
            uac_broker_enabled=_truthy(
                env.get("WINACT_MCP_ENABLE_UAC_BROKER"),
                default=_truthy(security.get("enable_uac_broker"), False),
            ),
            require_control_lease=_truthy(
                env.get("WINACT_MCP_REQUIRE_CONTROL_LEASE"),
                default=_truthy(input_section.get("require_control_lease"), True),
            ),
            input_backend=str(
                env.get("WINACT_MCP_INPUT_BACKEND")
                or input_section.get("backend")
                or "sendinput"
            ),
            destructive_policy=normalize_policy_mode(
                env.get("WINACT_MCP_DESTRUCTIVE_POLICY")
                or security.get("destructive_policy")
                or "require_force"
            ),
            allowed_file_roots=allowed_roots,
            launch_allowed_targets=tuple(raw_targets),
            output_roots=output_roots,
            diagnostics_dir=(
                str(diagnostics.get("dir")) if diagnostics.get("dir") else None
            ),
            diagnostics_output_dir=(
                str(diagnostics.get("output_dir"))
                if diagnostics.get("output_dir")
                else None
            ),
            native=dict(_section(file_values, "native")),
            poe2_require_clipboard_owner=poe2.get("require_clipboard_owner", False),
            compact=_compact_defaults(file_values.get("compact", {})),
            scan_results_dir=history.get("directory"),
            scan_results_retention_seconds=retention,
            scan_results_regions=history.get("regions", {}),
            external_providers=parse_external_provider_allowlist(
                providers.get("allowlist")
            ),
            platform_name=str(runtime.get("platform_name"))
            if runtime.get("platform_name")
            else None,
        )

    def validation(self) -> dict[str, Any]:
        roots = self.allowed_file_roots or ((self.diagnostics_dir,) if self.diagnostics_dir else ())
        report = validate_runtime_config(
            bind_host=self.bind_host,
            sse_port=self.sse_port,
            streamable_http_port=self.streamable_http_port,
            allowed_file_roots=tuple(root for root in roots if root),
            destructive_policy=self.destructive_policy,
        )
        # Empty file roots are a fail-closed file-tool configuration, not a
        # reason to prevent read-only capture/window runtime startup. File tools
        # still require explicit allowed roots before reading or writing paths.
        errors = [
            error for error in report["errors"] if error != "allowed_file_roots_empty"
        ]
        return report | {"status": "ok" if not errors else "error", "errors": errors}

    def as_context_config(self) -> dict[str, Any]:
        config: dict[str, Any] = {
            "platform_name": self.platform_name,
            "capture_backend": self.capture_backend,
            "capture_fallback_backend": self.capture_fallback_backend,
            "window_backend": self.window_backend,
            "input": {
                "enabled": self.input_enabled,
                "backend": self.input_backend,
                "require_control_lease": self.require_control_lease,
            },
            "destructive_policy": self.destructive_policy,
            "enable_uac_broker": self.uac_broker_enabled,
        }
        if self.scan_results_dir:
            config.update(scan_results_dir=self.scan_results_dir,
                          scan_results_retention_seconds=self.scan_results_retention_seconds,
                          scan_results_regions=self.scan_results_regions)
        if self.compact:
            config["compact"] = self.compact
        if self.poe2_require_clipboard_owner:
            config["poe2_require_clipboard_owner"] = True
        if self.allowed_file_roots:
            config["allowed_file_roots"] = list(self.allowed_file_roots)
        if self.launch_allowed_targets:
            config["launch_app"] = {"allowed_targets": list(self.launch_allowed_targets)}
        if self.output_roots:
            config["output_roots"] = list(self.output_roots)
            config["screenshot_roots"] = list(self.output_roots)
        if self.diagnostics_dir:
            config["diagnostics_dir"] = self.diagnostics_dir
        if self.diagnostics_output_dir:
            config["diagnostics_output_dir"] = self.diagnostics_output_dir
        return config


@dataclass(frozen=True, slots=True)
class RuntimePolicy(PolicyHook):
    """Fail-closed production policy; annotations never authorize actions."""

    input_enabled: bool = False
    destructive_policy: str = "require_force"

    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        if name in INPUT_ACTION_TOOLS and not self.input_enabled:
            return False
        if name in DEFAULT_DENY_TOOLS:
            if normalize_policy_mode(self.destructive_policy) == "allow":
                return True
            return bool(arguments.get("force")) and normalize_policy_mode(
                self.destructive_policy
            ) == "require_force"
        return True


def build_tool_context(
    config: RuntimeConfig | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    config_path: str | os.PathLike[str] | None = None,
    host: str | None = None,
    port: int | None = None,
) -> ToolContext:
    """Compose production ToolContext via explicit lazy factory calls.

    Importing this module remains GUI-safe. Optional Windows modules are probed and
    imported only during this function, which the CLI calls after platform and bind
    validation. Capture/window backends are attached when available. Input factories
    and backends are attached only after an explicit input opt-in. This factory
    alone does not acquire process-wide desktop ownership. The serving CLI
    holds that resource for the full/desktop profiles until transport cleanup.
    """
    cfg = config or RuntimeConfig.from_sources(
        config_path=config_path, environ=environ, host=host, port=port
    )
    validation = cfg.validation()
    if validation["status"] != "ok":
        raise ValueError(",".join(validation["errors"]))

    from winact_mcp.backends.capture import CaptureBackendFactory, CaptureBackendSelector
    from winact_mcp.backends.clipboard import PyWin32ClipboardBackend
    from winact_mcp.backends.base import UnsupportedPlatformError
    from winact_mcp.backends.win32 import (
        Win32MonitorEnumerator,
        configure_dpi_awareness,
        create_window_backend,
    )
    from winact_mcp.core import input_service
    from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
    from winact_mcp.backends.desktop_security import assert_input_allowed, snapshot
    from winact_mcp.core.display_topology import (
        CoordinateResolver,
        DisplayTopologyService,
    )
    from winact_mcp.extensions.native import NativeExtensionConfig
    from winact_mcp.extensions.providers import ProviderAttachment, ProviderLoader
    from winact_mcp.registry import public_tool_names

    platform_name = cfg.platform_name
    recovery_journal = None
    if os.name == "nt":
        from winact_mcp.state.recovery_journal import WindowsRecoveryJournal

        recovery_journal = WindowsRecoveryJournal()
    try:
        manager = ControlLeaseManager(journal=recovery_journal)
    except Exception:
        if recovery_journal is not None:
            recovery_journal.close()
        raise
    backends: dict[str, Any] = {
        "input_registry": HeldInputRegistry(),
        "control_lease": manager,
        "input_preflight": assert_input_allowed,
        "desktop_security": snapshot,
    }
    if recovery_journal is not None:
        from winact_mcp.backends.semantic_uia import _WindowsIdentity

        backends["recovery_window_identity"] = _WindowsIdentity()
    backend_statuses: dict[str, Any] = {}

    configure_dpi_awareness(platform_name=platform_name)

    from .diagnostics.events import ActionEventLog

    event_log = ActionEventLog(cfg.diagnostics_dir)
    backends["event_log"] = event_log
    if is_windows(platform_name):
        from winact_mcp.backends.foreground_events import ForegroundEvents
        from winact_mcp.diagnostics.foreground import ForegroundJournal

        journal = ForegroundJournal(event_log.record_foreground) if cfg.diagnostics_dir else None
        foreground_events = ForegroundEvents(journal)
        backends["foreground_events"] = foreground_events
        if journal is not None:
            foreground_events.generation()

    native_config = NativeExtensionConfig.from_mapping(cfg.native).sidecar
    capture_factory = CaptureBackendFactory()
    capture_status = capture_factory.probe(
        cfg.capture_backend,
        platform_name=platform_name,
        native_config=native_config,
    )
    backend_statuses["capture"] = _with_capability("capture", capture_status.as_dict())
    capture_backends: dict[str, Any] = {}
    if capture_status.available:
        capture_backend = capture_factory.create(
            cfg.capture_backend,
            platform_name=platform_name,
            native_config=native_config,
        )
        backends["capture"] = capture_backend
        capture_backends[capture_status.name] = capture_backend
    backends["capture_selector"] = CaptureBackendSelector(
        configured_backend=cfg.capture_backend,
        fallback_backend=cfg.capture_fallback_backend,
        backends=capture_backends,
        create_backend=lambda name: capture_factory.create(
            name,
            platform_name=platform_name,
            native_config=native_config,
        ),
    )

    try:
        window_backend = create_window_backend(
            cfg.window_backend, platform_name=platform_name
        )
    except Exception as exc:
        backend_statuses["windows"] = _with_capability("windows", {
            "name": cfg.window_backend,
            "state": "unavailable",
            "available": False,
            "reason": f"window backend unavailable ({type(exc).__name__})",
        })
    else:
        missing = _missing_window_contract(window_backend)
        if missing:
            backend_statuses["windows"] = _with_capability("windows", {
                "name": getattr(window_backend, "name", cfg.window_backend),
                "state": "unavailable",
                "available": False,
                "reason": "window backend contract incomplete",
                "missing_contract": missing,
            })
        else:
            backends["windows"] = window_backend
            backends["window_capture_native"] = cfg.native
            active_window = getattr(window_backend, "active_window", None)
            hit_test = getattr(window_backend, "hit_test", None)
            if callable(active_window):
                backends["active_window"] = active_window
            if callable(hit_test):
                backends["hit_test"] = hit_test
            backend_statuses["windows"] = _with_capability("windows", {
                "name": getattr(window_backend, "name", cfg.window_backend),
                "state": "available",
                "available": True,
                "reason": "backend attached",
            })

    try:
        monitor_enumerator = Win32MonitorEnumerator(platform_name=platform_name)
    except Exception as exc:
        enumerate_fn = _fallback_display_topology_raw
        backend_statuses["display_topology"] = _with_capability("display_topology", {
            "name": "win32_display_topology",
            "state": "unavailable",
            "available": False,
            "reason": f"display topology enumerator unavailable ({type(exc).__name__})",
        })
    else:
        backends["monitor_enumerator"] = monitor_enumerator
        enumerate_fn = monitor_enumerator.enumerate
        backend_statuses["display_topology"] = _with_capability("display_topology", {
            "name": "win32_display_topology",
            "state": "available",
            "available": True,
            "reason": "backend attached",
        })

    backends["display_topology"] = DisplayTopologyService(enumerate_fn=enumerate_fn)

    try:
        backends["clipboard"] = PyWin32ClipboardBackend(platform_name=platform_name)
    except UnsupportedPlatformError:
        backend_statuses["clipboard"] = _with_capability("clipboard", {
            "name": "pywin32", "state": "unsupported_platform", "available": False,
            "reason": "clipboard requires Windows",
        })
    except Exception as exc:
        backend_statuses["clipboard"] = _with_capability("clipboard", {
            "name": "pywin32", "state": "unavailable", "available": False,
            "reason": f"clipboard backend unavailable ({type(exc).__name__})",
        })
    else:
        backend_statuses["clipboard"] = _with_capability("clipboard", {
            "name": "pywin32", "state": "available", "available": True,
            "reason": "backend attached",
            "capabilities": ["unicode_read", "unicode_write"],
        })

    # Provider configuration is validated at startup, but provider modules are
    # neither imported nor attached here.  The loader's explicit operation is
    # isolated in a short-lived child process and updates only its own record.
    if cfg.external_providers:
        provider_loader = ProviderLoader(
            cfg.external_providers, reserved_tool_names=public_tool_names()
        )
        provider_records: dict[str, ProviderAttachment] = {
            attachment.provider_id: attachment
            for attachment in provider_loader.startup_statuses()
        }

        def provider_status() -> dict[str, Any]:
            records = tuple(provider_records.values())
            enabled = any(
                record.capability.enabled == "yes" for record in records
            )
            return {
                "name": "external_provider",
                "state": "available" if enabled else "disabled",
                "available": enabled,
                "reason": (
                    "provider execution not checked"
                    if enabled
                    else "external providers are disabled"
                ),
                "capability": _aggregate_external_provider_capability(
                    tuple(record.capability for record in records)
                ).public_projection(),
                "providers": [
                    {
                        "provider_id": record.provider_id,
                        "capability": record.capability.public_projection(),
                        "attempted": record.attempted,
                    }
                    for record in records
                ],
            }

        backend_statuses["external_provider"] = provider_status()
        backends["external_provider_statuses"] = tuple(
            record.capability for record in provider_records.values()
        )
        backends["external_provider_contributions"] = tuple(
            record.contributions for record in provider_records.values()
        )

        def execute_external_provider(provider_id: str) -> ProviderAttachment:
            attachment = provider_loader.execute(provider_id)
            provider_records[provider_id] = attachment
            backend_statuses["external_provider"] = provider_status()
            backends["external_provider_statuses"] = tuple(
                record.capability for record in provider_records.values()
            )
            backends["external_provider_contributions"] = tuple(
                record.contributions for record in provider_records.values()
            )
            return attachment

        backends["external_provider_execute"] = execute_external_provider

    active_window_fn: Callable[[], dict[str, Any]] = backends.get("active_window") or (
        lambda: {}
    )
    hit_test_fn: Callable[[int, int], dict[str, Any]] = backends.get("hit_test") or (
        lambda x, y: {}
    )

    if cfg.input_enabled:
        from winact_mcp.backends.input import InputBackendFactory

        input_factory = InputBackendFactory()
        input_status = input_factory.probe(cfg.input_backend, platform_name=platform_name)
        backend_statuses["input"] = _with_capability(
            "input", input_status.as_dict() | {"enabled": True}
        )
        backends["input_backend_factory"] = input_factory
        if input_status.available:
            backends["input"] = input_factory.create(
                cfg.input_backend, platform_name=platform_name
            )
    else:
        backend_statuses["input"] = _with_capability("input", {
            "name": cfg.input_backend,
            "state": "disabled",
            "available": False,
            "enabled": False,
            "reason": "input is disabled until explicitly configured",
            "capabilities": [],
        })

    context = ToolContext(
        backends=backends,
        policy=RuntimePolicy(
            input_enabled=cfg.input_enabled,
            destructive_policy=cfg.destructive_policy,
        ),
        config=cfg.as_context_config() | {"backend_statuses": backend_statuses},
    )

    def input_sleep(seconds: float) -> None:
        input_service.sleep(context, seconds)

    backends["action_engine"] = VerifiedActionEngine(
        input_preflight=assert_input_allowed,
        topology=backends["display_topology"],
        resolver=CoordinateResolver(),
        target_guard=TargetGuard(
            active_window_fn=active_window_fn, hit_test_fn=hit_test_fn, sleep_fn=input_sleep,
        ),
        registry=input_service.registry(context),
        lease=input_service.lease(context),
        verify_fn=_action_engine_verify_fn,
        sleep_fn=input_sleep,
    )
    return context


__all__ = [
    "INPUT_ACTION_TOOLS",
    "RISKY_RUNTIME_TOOLS",
    "RuntimeConfig",
    "RuntimePolicy",
    "WINDOWS_RUNTIME_CAPABILITIES",
    "build_tool_context",
    "windows_runtime_status",
]
