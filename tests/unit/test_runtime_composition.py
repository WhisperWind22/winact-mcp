from __future__ import annotations

from importlib.machinery import ModuleSpec
from typing import Any

import pytest

from winact_mcp.runtime import RuntimeConfig, RuntimePolicy, build_tool_context
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools import input as input_tools
from winact_mcp.tools.observe import screen_info, server_info


@pytest.mark.parametrize("section", [True, {"require_clipboard_owner": "true"}, {"require_clipboard_owner": 0}])
def test_invalid_poe2_owner_policy_is_not_silently_disabled(section):
    with pytest.raises(ValueError, match="poe2_require_clipboard_owner_invalid"):
        RuntimeConfig.from_sources(config_values={"poe2": section}, environ={})


def available_spec(name: str) -> ModuleSpec:
    return ModuleSpec(name, loader=None)


@pytest.mark.parametrize("supplied_array", [None, [[[0, 0, 0]]]])
def test_runtime_color_verification_uses_observed_after_capture(supplied_array: Any) -> None:
    from winact_mcp.runtime import _action_engine_verify_fn

    settings: dict[str, Any] = {"kind": "color", "rgb": [20, 100, 220], "tolerance": 0}
    if supplied_array is not None:
        settings["array"] = supplied_array
    verdict = _action_engine_verify_fn(
        [[[0, 0, 0]]], [[[20, 100, 220]]], settings,
    )

    assert verdict["matched"] is True
    assert verdict["sampled_rgb"] == [20, 100, 220]


@pytest.mark.parametrize(("kind", "matched"), [("template_present", True), ("template_absent", False)])
def test_runtime_template_verification_uses_observed_after_capture(kind: str, matched: bool) -> None:
    from winact_mcp.runtime import _action_engine_verify_fn

    template = [[[0, 20, 40], [60, 80, 100]], [[120, 140, 160], [180, 200, 220]]]
    verdict = _action_engine_verify_fn(
        None, template, {"kind": kind, "template": template, "threshold": 0.99},
    )

    assert verdict["matched"] is matched
    assert verdict["score"] == 1.0


class FakeMssContext:
    monitors = [
        {"left": 0, "top": 0, "width": 20, "height": 10},
        {"left": 0, "top": 0, "width": 2, "height": 1},
    ]

    def grab(self, target: Any) -> Any:
        class Shot:
            width = 2
            height = 1
            rgb = b"\x00\x01\x02\x03\x04\x05"

        return Shot()

    def close(self) -> None:
        pass


class FakeMssModule:
    @staticmethod
    def mss() -> FakeMssContext:
        return FakeMssContext()


class FakeGui:
    @staticmethod
    def GetForegroundWindow() -> int:
        return 100

    @staticmethod
    def GetWindowText(hwnd: int) -> str:
        return "Desktop" if hwnd == 100 else "Other"

    @staticmethod
    def IsWindowVisible(hwnd: int) -> bool:
        return True

    @staticmethod
    def GetWindowRect(hwnd: int) -> tuple[int, int, int, int]:
        return (0, 0, 640, 480)

    @staticmethod
    def GetClassName(hwnd: int) -> str:
        return "FakeWindow"

    @staticmethod
    def EnumWindows(callback: Any, arg: Any) -> None:
        callback(100, arg)

    @staticmethod
    def WindowFromPoint(point: tuple[int, int]) -> int:
        return 100


class FakeProcess:
    @staticmethod
    def GetWindowThreadProcessId(hwnd: int) -> tuple[int, int]:
        return (1, 4242)


def test_runtime_context_wires_capture_window_and_no_disabled_input_factory(monkeypatch: pytest.MonkeyPatch) -> None:
    import winact_mcp.backends.capture as capture_mod
    import winact_mcp.backends.clipboard as clipboard_mod
    import winact_mcp.backends.win32 as win32_mod
    from winact_mcp.backends.base import AvailabilityState, BackendStatus

    class FakeCapture:
        name = "mss"
        def monitors(self) -> list[dict[str, int]]:
            return [{"left": 0, "top": 0, "width": 2, "height": 1}]
        def capture(self, **_: Any) -> Any:
            class Frame:
                backend = "mss"
                width = 2
                height = 1
                stride = 6
                pixel_format = "RGB8"
                data = b"\x00\x01\x02\x03\x04\x05"
            return Frame()

    class FakeWindowBackend:
        name = "pywin32"
        def list_windows(self, **_: Any) -> list[dict[str, Any]]:
            return [{"hwnd": 100, "title": "Desktop", "visible": True}]
        def active_window(self) -> dict[str, Any]:
            return {"hwnd": 100, "title": "Desktop"}
        def hit_test(self, x: int, y: int) -> dict[str, Any]:
            return {"x": x, "y": y, "window": self.active_window()}
        def uia_snapshot(self, **_: Any) -> list[dict[str, Any]]:
            return []
        def launch_app(self, **_: Any) -> dict[str, Any]:
            return {"process_id": 1}
        def window_op(self, hwnd: int, op: str, **_: Any) -> dict[str, Any]:
            return {"hwnd": hwnd, "op": op}

    monkeypatch.setattr(
        capture_mod.CaptureBackendFactory,
        "probe",
        lambda self, name=None, **kwargs: BackendStatus(
            name="mss",
            state=AvailabilityState.AVAILABLE,
            reason="available",
            capabilities=("desktop",),
        ),
    )
    monkeypatch.setattr(
        capture_mod.CaptureBackendFactory, "create", lambda self, name=None, **kwargs: FakeCapture()
    )
    monkeypatch.setattr(win32_mod, "create_window_backend", lambda *args, **kwargs: FakeWindowBackend())
    monkeypatch.setattr(win32_mod, "configure_dpi_awareness", lambda **_: True)
    monkeypatch.setattr(
        clipboard_mod,
        "PyWin32ClipboardBackend",
        lambda **_: object(),
    )

    ctx = build_tool_context(RuntimeConfig(platform_name="Windows"))
    assert "allowed_file_roots" not in ctx.config

    info = server_info(ctx).data
    assert info["capabilities"]["capture_backend_injected"] is True
    assert info["capabilities"]["clipboard_backend_injected"] is True
    assert info["capabilities"]["window_backend_injected"] is True
    assert info["capabilities"]["input_backend_factory_injected"] is False
    assert info["capabilities"]["input_backend_injected"] is False
    assert info["capabilities"]["input_enabled"] is False
    screen = screen_info(ctx).data
    assert screen["capture_backend"] == "mss"
    assert screen["monitors"]
    assert ctx.backends["windows"].list_windows()[0]["hwnd"] == 100

    # Registry-first composition: the topology service and verified-action
    # engine are constructed once and injected via ToolContext.backends.
    assert "display_topology" in ctx.backends
    assert "action_engine" in ctx.backends
    topology_status = ctx.config["backend_statuses"]["display_topology"]
    assert topology_status["name"] == "win32_display_topology"
    assert set(topology_status) >= {"name", "state", "available", "reason"}

    assert not any(
        key in ctx.backends
        for key in ("input", "input_backend", "input_backend_factory", "input_factory")
    )
    denied = input_tools.click(ctx, x=1, y=1)
    assert denied.status == "policy_denied"
    key_release = input_tools.key_up(ctx, "shift")
    assert key_release.status == "ok"
    assert key_release.error is None
    assert key_release.data["status"] == "release_attempted"
    released = input_tools.stop_all_input(ctx, release_common=False)
    assert released.status == "ok"


def test_runtime_context_off_windows_constructs_but_never_invents_geometry() -> None:
    ctx = build_tool_context(RuntimeConfig(platform_name="Linux"))

    # No real enumerator on a non-Windows platform: the service is still
    # constructed and injected via the import-safe fallback enumerate_fn.
    assert "monitor_enumerator" not in ctx.backends
    assert "display_topology" in ctx.backends
    assert "action_engine" in ctx.backends

    status = ctx.config["backend_statuses"]["display_topology"]
    assert {key: value for key, value in status.items() if key != "capability"} == {
        "name": "win32_display_topology",
        "state": "unavailable",
        "available": False,
        "reason": "display topology enumerator unavailable (BackendUnavailableError)",
    }
    assert status["capability"]["code"] == "CAPABILITY_NOT_INSTALLED"

    from winact_mcp.core.display_topology import DisplayTopologyUnavailable
    with pytest.raises(DisplayTopologyUnavailable):
        ctx.backends["display_topology"].snapshot()

    # Closed default preserved (SECURITY-01): injecting the engine does not
    # enable input. Input stays disabled and un-injected by default.
    assert ctx.config["backend_statuses"]["input"]["available"] is False
    assert "input" not in ctx.backends


def test_runtime_composes_capability_alongside_existing_backend_statuses() -> None:
    ctx = build_tool_context(RuntimeConfig(platform_name="Linux"))

    statuses = server_info(ctx).data["backend_statuses"]
    for feature, status in statuses.items():
        assert {"name", "state", "available", "reason"} <= set(status)
        capability = status["capability"]
        assert tuple(capability) == (
            "registered",
            "enabled",
            "installed",
            "compatible",
            "executable",
            "code",
            "features",
        )
        assert capability["executable"] == "not_checked"
        assert capability["code"] in {
            "CAPABILITY_UNREGISTERED",
            "CAPABILITY_DISABLED",
            "CAPABILITY_NOT_INSTALLED",
            "CAPABILITY_INCOMPATIBLE",
            "CAPABILITY_NOT_EXECUTED",
            "CAPABILITY_READY",
            "CAPABILITY_EXECUTION_FAILED",
        }
        assert feature in {"capture", "windows", "display_topology", "input", "clipboard"}


def test_clipboard_runtime_reports_unsupported_platform_and_safe_initialization_error(monkeypatch) -> None:
    import winact_mcp.backends.clipboard as clipboard_mod

    context = build_tool_context(RuntimeConfig(platform_name="Linux"))
    status = server_info(context).data["backend_statuses"]["clipboard"]
    assert status["state"] == "unsupported_platform"

    def broken_backend(**_kwargs):
        raise RuntimeError("private host/path must not reach diagnostics")

    monkeypatch.setattr(clipboard_mod, "PyWin32ClipboardBackend", broken_backend)
    context = build_tool_context(RuntimeConfig(platform_name="Linux"))
    status = server_info(context).data["backend_statuses"]["clipboard"]
    assert status["state"] == "unavailable"
    assert status["reason"] == "clipboard backend unavailable (RuntimeError)"
    assert status["capability"]["executable"] == "not_checked"


def test_runtime_keeps_disabled_external_provider_as_core_owned_status_only() -> None:
    from winact_mcp.extensions.providers import (
        EXTERNAL_PROVIDER_API_VERSION,
        ExternalProviderConfig,
    )

    ctx = build_tool_context(
        RuntimeConfig(
            platform_name="Linux",
            external_providers=(
                ExternalProviderConfig(
                    module="synthetic_provider",
                    provider_id="synthetic",
                    api_version=EXTERNAL_PROVIDER_API_VERSION,
                    features=("snapshot",),
                    enabled=False,
                ),
            ),
        )
    )

    reports = ctx.backends["external_provider_statuses"]
    assert len(reports) == 1
    assert reports[0].public_projection()["code"] == "CAPABILITY_DISABLED"
    assert ctx.backends["external_provider_contributions"] == ((),)
    assert "external_provider" not in ctx.config
    public_status = server_info(ctx).data["backend_statuses"]["external_provider"]
    assert public_status["providers"] == [
        {
            "provider_id": "synthetic",
            "capability": reports[0].public_projection(),
        }
    ]


def test_runtime_defers_enabled_provider_execution_and_exposes_not_checked_status(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from winact_mcp.extensions.providers import (
        EXTERNAL_PROVIDER_API_VERSION,
        ExternalProviderConfig,
        ProviderAttachment,
        ProviderLoader,
    )
    from winact_mcp.backends.capabilities import CapabilityReport
    from winact_mcp.tools import collect_tool_handlers

    calls: list[str] = []

    monkeypatch.setattr(
        ProviderLoader,
        "execute",
        lambda _self, provider_id: (
            calls.append(provider_id),
            ProviderAttachment(
                provider_id,
                CapabilityReport(
                    feature="external_provider",
                    registered="yes",
                    enabled="yes",
                    installed="yes",
                    compatible="yes",
                    executable="yes",
                ),
                (),
            ),
        )[1],
    )
    ctx = build_tool_context(
        RuntimeConfig(
            platform_name="Linux",
            external_providers=(
                ExternalProviderConfig(
                    module="synthetic_provider",
                    provider_id="synthetic",
                    api_version=EXTERNAL_PROVIDER_API_VERSION,
                    enabled=True,
                ),
            ),
        )
    )
    startup_provider = ctx.config["backend_statuses"]["external_provider"]["providers"][0]
    assert startup_provider["capability"]["installed"] == "not_checked"
    assert calls == []

    # This is the actual canonical MCP handler, not the private callback.
    provider = collect_tool_handlers(context=ctx)["server_info"]().data[
        "backend_statuses"
    ]["external_provider"]["providers"][0]
    assert calls == ["synthetic"]
    assert provider["provider_id"] == "synthetic"
    assert provider["capability"]["code"] == "CAPABILITY_READY"


def test_server_info_handler_reports_a_missing_provider_without_false_prerequisites() -> None:
    from winact_mcp.extensions.providers import (
        EXTERNAL_PROVIDER_API_VERSION,
        ExternalProviderConfig,
    )
    from winact_mcp.tools import collect_tool_handlers

    ctx = build_tool_context(
        RuntimeConfig(
            platform_name="Linux",
            external_providers=(
                ExternalProviderConfig(
                    module="missing_allowlisted_provider_for_test",
                    provider_id="missing-provider",
                    api_version=EXTERNAL_PROVIDER_API_VERSION,
                    enabled=True,
                ),
            ),
        )
    )

    provider = collect_tool_handlers(context=ctx)["server_info"]().data[
        "backend_statuses"
    ]["external_provider"]["providers"][0]
    assert provider["capability"] == {
        "registered": "yes",
        "enabled": "yes",
        "installed": "no",
        "compatible": "not_checked",
        "executable": "not_checked",
        "code": "CAPABILITY_NOT_INSTALLED",
        "features": [],
    }


def test_external_provider_aggregate_uses_enabled_record_not_configuration_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from winact_mcp.backends.capabilities import CapabilityReport
    from winact_mcp.extensions.providers import (
        EXTERNAL_PROVIDER_API_VERSION,
        ExternalProviderConfig,
        ProviderAttachment,
        ProviderLoader,
    )
    from winact_mcp.tools import collect_tool_handlers
    from winact_mcp.tools.diagnostics import diagnostics_log_status

    monkeypatch.setattr(
        ProviderLoader,
        "execute",
        lambda _self, provider_id: ProviderAttachment(
            provider_id,
            CapabilityReport(
                feature="external_provider",
                registered="yes",
                enabled="yes",
                installed="yes",
                compatible="yes",
                executable="yes",
            ),
            (),
            attempted=True,
        ),
    )
    ctx = build_tool_context(
        RuntimeConfig(
            platform_name="Linux",
            external_providers=(
                ExternalProviderConfig(
                    module="disabled_provider",
                    provider_id="disabled",
                    api_version=EXTERNAL_PROVIDER_API_VERSION,
                    enabled=False,
                ),
                ExternalProviderConfig(
                    module="enabled_provider",
                    provider_id="enabled",
                    api_version=EXTERNAL_PROVIDER_API_VERSION,
                    enabled=True,
                ),
            ),
        )
    )

    server_status = collect_tool_handlers(context=ctx)["server_info"]().data[
        "backend_statuses"
    ]["external_provider"]
    diagnostics_status = diagnostics_log_status(ctx).data["backend_statuses"][
        "external_provider"
    ]

    assert server_status["state"] == "available"
    assert server_status["capability"]["code"] == "CAPABILITY_READY"
    assert diagnostics_status["capability"] == server_status["capability"]


def test_external_provider_aggregate_prioritizes_ready_then_pending_then_terminal() -> None:
    from winact_mcp.backends.capabilities import CapabilityReport
    from winact_mcp.runtime import _aggregate_external_provider_capability

    failed = CapabilityReport(
        feature="external_provider",
        registered="yes",
        enabled="yes",
        installed="yes",
        compatible="yes",
        executable="no",
    )
    pending = CapabilityReport(feature="external_provider", registered="yes", enabled="yes")
    ready = CapabilityReport(
        feature="external_provider",
        registered="yes",
        enabled="yes",
        installed="yes",
        compatible="yes",
        executable="yes",
    )
    not_installed = CapabilityReport(
        feature="external_provider", registered="yes", enabled="yes", installed="no"
    )

    # A scheduler can exhaust its bounded budget after one provider fails.
    # The untouched enabled provider leaves the aggregate pending, not failed.
    assert _aggregate_external_provider_capability((failed, pending)).code == (
        "CAPABILITY_NOT_EXECUTED"
    )
    # Usable evidence is decisive, even when another enabled provider is pending.
    assert _aggregate_external_provider_capability((failed, pending, ready)).code == (
        "CAPABILITY_READY"
    )
    # Failure is truthful only after every enabled provider is terminal.
    assert _aggregate_external_provider_capability((failed, not_installed)).code == (
        "CAPABILITY_EXECUTION_FAILED"
    )


def test_provider_status_execution_has_a_bounded_fan_out_and_keeps_all_records_visible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from winact_mcp.tools.observe import _execute_pending_external_providers

    calls: list[str] = []
    raw_providers = [
        {
            "provider_id": f"provider-{index}",
            "attempted": False,
            "capability": {"enabled": "yes", "installed": "not_checked"},
        }
        for index in range(17)
    ]
    context = ToolContext(
        config={"backend_statuses": {"external_provider": {"providers": raw_providers}}},
        backends={"external_provider_execute": calls.append},
    )
    monotonic_values = iter((0.0, 0.0, 2.1))
    monkeypatch.setattr(
        "winact_mcp.tools.observe.time.monotonic", lambda: next(monotonic_values)
    )

    _execute_pending_external_providers(context)

    assert calls == ["provider-0"]
    assert len(raw_providers) == 17


@pytest.mark.parametrize(
    "failure",
    [
        pytest.param("provider_attach_failed", id="timeout-before-prerequisites"),
        pytest.param("provider_execution_failed", id="exception-after-protocol"),
    ],
)
def test_server_info_records_failed_provider_attempt_once(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from winact_mcp.extensions.providers import (
        EXTERNAL_PROVIDER_API_VERSION,
        ExternalProviderConfig,
        ProviderAttachment,
        ProviderLoader,
    )
    from winact_mcp.backends.capabilities import CapabilityReport
    from winact_mcp.tools import collect_tool_handlers

    calls: list[str] = []

    def failed_execution(_self: ProviderLoader, provider_id: str) -> ProviderAttachment:
        calls.append(provider_id)
        if failure == "provider_execution_failed":
            capability = CapabilityReport(
                feature="external_provider",
                registered="yes",
                enabled="yes",
                installed="yes",
                compatible="yes",
                executable="no",
            )
        else:
            capability = CapabilityReport(
                feature="external_provider", registered="yes", enabled="yes"
            )
        return ProviderAttachment(provider_id, capability, (), attempted=True)

    monkeypatch.setattr(ProviderLoader, "execute", failed_execution)
    ctx = build_tool_context(
        RuntimeConfig(
            platform_name="Linux",
            external_providers=(
                ExternalProviderConfig(
                    module="synthetic_provider",
                    provider_id="synthetic",
                    api_version=EXTERNAL_PROVIDER_API_VERSION,
                ),
            ),
        )
    )
    server_info = collect_tool_handlers(context=ctx)["server_info"]

    first = server_info().data["backend_statuses"]["external_provider"]["providers"][0]
    second = server_info().data["backend_statuses"]["external_provider"]["providers"][0]

    assert calls == ["synthetic"]
    assert first == second
    assert first["capability"]["code"] == (
        "CAPABILITY_EXECUTION_FAILED"
        if failure == "provider_execution_failed"
        else "CAPABILITY_NOT_EXECUTED"
    )


def test_runtime_rejects_non_loopback_bind_without_protection() -> None:
    with pytest.raises(ValueError, match="bind_host_not_loopback"):
        build_tool_context(RuntimeConfig(bind_host="0.0.0.0", platform_name="Windows"))


def test_runtime_policy_allows_input_only_after_explicit_enable() -> None:
    assert RuntimePolicy(input_enabled=False).allow_tool("click", {}) is False
    assert RuntimePolicy(input_enabled=False).allow_tool("wow_drag_drop", {}) is False
    assert RuntimePolicy(input_enabled=False).allow_tool("play_script", {}) is False
    assert RuntimePolicy(input_enabled=False).allow_tool("execute_inventory_plan", {"force": True}) is False
    assert RuntimePolicy(input_enabled=True).allow_tool("click", {}) is True
    assert RuntimePolicy(input_enabled=True).allow_tool("play_script", {}) is True
    assert RuntimePolicy(input_enabled=True).allow_tool("execute_inventory_plan", {}) is True
    assert RuntimePolicy(input_enabled=False).allow_tool("key_up", {}) is True
    assert RuntimePolicy(input_enabled=False).allow_tool("stop_all_input", {}) is True


def test_runtime_policy_denies_ufo_run_when_input_is_disabled() -> None:
    assert RuntimePolicy(input_enabled=False).allow_tool("ufo_run", {}) is False


def test_runtime_policy_allows_ufo_run_when_input_is_enabled() -> None:
    assert RuntimePolicy(input_enabled=True).allow_tool("ufo_run", {}) is True


def test_runtime_context_wires_input_only_when_explicitly_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    import winact_mcp.backends.input as input_mod
    import winact_mcp.backends.win32 as win32_mod

    monkeypatch.setattr(win32_mod, "configure_dpi_awareness", lambda **_: True)

    class FakeInput:
        name = "sendinput"
        def move_to(self, *args: Any, **kwargs: Any) -> None: pass
        def move_rel(self, *args: Any, **kwargs: Any) -> None: pass
        def click(self, *args: Any, **kwargs: Any) -> None: pass
        def mouse_down(self, *args: Any, **kwargs: Any) -> None: pass
        def mouse_up(self, *args: Any, **kwargs: Any) -> None: pass
        def scroll(self, *args: Any, **kwargs: Any) -> None: pass
        def key_down(self, *args: Any, **kwargs: Any) -> None: pass
        def key_up(self, *args: Any, **kwargs: Any) -> None: pass
        def hotkey(self, *args: Any, **kwargs: Any) -> None: pass
        def type_text(self, *args: Any, **kwargs: Any) -> None: pass

    monkeypatch.setattr(input_mod.InputBackendFactory, "create", lambda self, name=None, **kwargs: FakeInput())
    ctx = build_tool_context(RuntimeConfig(platform_name="Windows", input_enabled=True))
    assert "input_backend_factory" in ctx.backends
    assert ctx.backends["input"].name == "sendinput"
    # Explicit input opt-in wires the backend, but action execution still needs
    # the configured control lease unless the caller deliberately disables it.
    blocked = input_tools.click(ctx, x=1, y=1)
    assert blocked.status == "error"
    assert blocked.error == "control_lease_required"

    lease_optional = build_tool_context(
        RuntimeConfig(
            platform_name="Windows",
            input_enabled=True,
            require_control_lease=False,
        )
    )
    assert lease_optional.config["input"]["require_control_lease"] is False


def test_runtime_refuses_incomplete_window_backend_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    import winact_mcp.backends.win32 as win32_mod
    from winact_mcp.tools.observe import server_info
    from winact_mcp.tools.windows import window_list

    class IncompleteWindowBackend:
        name = "pywinauto"

        def desktop(self) -> object:
            return object()

    monkeypatch.setattr(win32_mod, "create_window_backend", lambda *args, **kwargs: IncompleteWindowBackend())
    monkeypatch.setattr(win32_mod, "configure_dpi_awareness", lambda **_: True)

    ctx = build_tool_context(RuntimeConfig(platform_name="Windows", window_backend="pywinauto"))
    assert "windows" not in ctx.backends
    windows_status = server_info(ctx).data["backend_statuses"]["windows"]
    assert windows_status["available"] is False
    assert windows_status["reason"] == "window backend contract incomplete"
    assert "list_windows" in windows_status["missing_contract"]

    unavailable = window_list(ctx)
    assert unavailable.status == "unavailable"
