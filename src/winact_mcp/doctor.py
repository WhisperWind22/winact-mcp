"""Offline configuration and dependency diagnostics for the Windows runtime."""

from __future__ import annotations

from collections.abc import Mapping
import json
from pathlib import Path
import tomllib
from typing import Any

from .backends.base import is_windows, module_available, platform_name as current_platform_name
from .backends.capabilities import CapabilityReport
from .backends.capture import select_capture_backend
from .backends.input import InputBackendFactory
from .config.settings import default_config_path
from .extensions.native.sidecar import NativeSidecarConfig, resolve_sidecar_executable
from .runtime import RuntimeConfig


_WINDOWS_EXTRA_MODULES = ("mss", "win32gui", "win32process", "win32clipboard", "comtypes", "PIL", "numpy")
_READY_CODE = "CAPABILITY_NOT_EXECUTED"
_INSTALL_ACTION = "Install the Windows dependencies with pip install winact-mcp[windows]."


def _capability(
    feature: str,
    *,
    windows: bool,
    known: bool = True,
    enabled: bool = True,
    present: bool,
) -> CapabilityReport:
    if not known:
        return CapabilityReport(feature, registered="no")
    if not enabled:
        return CapabilityReport(feature, registered="yes", enabled="no")
    if not windows:
        return CapabilityReport(feature, registered="yes", enabled="yes")
    return CapabilityReport(
        feature,
        registered="yes",
        enabled="yes",
        installed="yes" if present else "no",
    )


def collect_diagnostics(
    config: RuntimeConfig,
    *,
    platform: str,
    dependencies: Mapping[str, bool],
    native_executable_present: bool = False,
) -> dict[str, Any]:
    """Summarize explicit configuration and metadata evidence without I/O."""
    windows = platform.strip().casefold() == "windows"
    runtime_windows = windows and (config.platform_name or platform).strip().casefold() == "windows"
    capture = select_capture_backend(explicit=config.capture_backend)
    window = config.window_backend.strip().casefold()
    input_backend = InputBackendFactory.normalize_name(config.input_backend)
    native_enabled = NativeSidecarConfig.from_mapping(config.native).enabled
    capabilities = {
        "capture": _capability(
            "capture",
            windows=runtime_windows,
            known=capture in {"mss", "native"},
            enabled=capture != "native" or native_enabled,
            present=(
                native_executable_present if capture == "native" else dependencies.get("mss", False)
            ),
        ),
        "windows": _capability(
            "windows",
            windows=runtime_windows,
            known=window == "pywin32",
            present=all(dependencies.get(name, False) for name in ("win32gui", "win32process")),
        ),
        "clipboard": _capability(
            "clipboard",
            windows=runtime_windows,
            present=dependencies.get("win32clipboard", False),
        ),
        "input": _capability(
            "input",
            windows=runtime_windows,
            known=not config.input_enabled or input_backend in {"sendinput", "pyautogui"},
            enabled=config.input_enabled,
            present=input_backend == "sendinput" or dependencies.get("pyautogui", False),
        ),
    }
    names: tuple[str, ...] = _WINDOWS_EXTRA_MODULES
    if config.input_enabled and input_backend == "pyautogui":
        names += ("pyautogui",)
    module_statuses = {
        name: ("present" if dependencies.get(name, False) else "missing")
        if windows else "not_checked"
        for name in names
    }

    next_actions = []
    if not windows:
        status = "unsupported_platform"
        next_actions.append("Run the server and repeat doctor on Windows.")
    elif not runtime_windows:
        status = "prerequisites_missing"
        next_actions.append("Remove the non-Windows runtime platform override from the config.")
    else:
        required = ("capture", "windows", "input") if config.input_enabled else ("capture", "windows")
        status = (
            "prerequisites_available"
            if all(capabilities[name].code == _READY_CODE for name in required)
            else "prerequisites_missing"
        )
        if any(
            module_statuses[name] == "missing"
            for name in _WINDOWS_EXTRA_MODULES
            if name != "mss" or capture == "mss"
        ):
            next_actions.append(_INSTALL_ACTION)
        if capture not in {"mss", "native"}:
            next_actions.append("Select mss or native as the capture backend.")
        elif capture == "native" and (not native_enabled or not native_executable_present):
            next_actions.append("Enable the native sidecar and configure its absolute executable path, or select mss.")
        if window != "pywin32":
            next_actions.append("Select pywin32 for the window automation runtime.")
        if config.input_enabled and input_backend != "sendinput":
            if input_backend == "pyautogui" and module_statuses["pyautogui"] == "missing":
                next_actions.append("Install pyautogui or select sendinput as the input backend.")
            elif input_backend != "pyautogui":
                next_actions.append("Select sendinput or pyautogui as the input backend.")
        if config.input_enabled and config.require_control_lease:
            next_actions.append("Use control_lease_acquire before sending guarded input.")
    if not config.input_enabled:
        next_actions.append("Input is disabled. Enable it in the runtime config if desktop control is required.")

    return {
        "status": status,
        "platform": "windows" if windows else "unsupported",
        "execution": "not_verified",
        "dependencies": module_statuses,
        "capabilities": {name: detail.public_projection() for name, detail in capabilities.items()},
        "control_lease": "required" if config.require_control_lease else "not_required",
        "next_actions": next_actions,
    }


def _config_error(source: str, code: str, action: str) -> dict[str, Any]:
    return {
        "status": "invalid_config",
        "config": {"source": source, "code": code},
        "execution": "not_verified",
        "next_actions": [action],
    }


def _read_diagnostics(config_path: str | None) -> dict[str, Any]:
    source = "explicit" if config_path is not None else "default_file"
    try:
        path = Path(config_path) if config_path is not None else default_config_path(Path.cwd())
        values = tomllib.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        if config_path is not None:
            return _config_error(source, "config_missing", "Pass the path to an existing TOML file.")
        source = "defaults"
        values = {}
    except OSError:
        return _config_error(source, "config_unreadable", "Check that the runtime TOML file is readable.")
    except ValueError:
        return _config_error(source, "config_invalid", "Correct the runtime TOML syntax and retry.")

    try:
        config = RuntimeConfig.from_sources(config_values=values)
        native = NativeSidecarConfig.from_mapping(config.native)
        if config.validation()["status"] != "ok":
            raise ValueError("configuration validation failed")
    except (ValueError, TypeError, OverflowError):
        return _config_error(source, "config_invalid", "Check the runtime settings, including localhost binding and port values.")

    platform = current_platform_name()
    dependencies = {}
    native_executable_present = False
    if is_windows(platform):
        dependencies = {name: module_available(name) for name in _WINDOWS_EXTRA_MODULES}
        if config.input_enabled and InputBackendFactory.normalize_name(config.input_backend) == "pyautogui":
            dependencies["pyautogui"] = module_available("pyautogui")
        if native.enabled and select_capture_backend(explicit=config.capture_backend) == "native":
            native_executable_present = resolve_sidecar_executable(native) is not None
    report = collect_diagnostics(
        config,
        platform=platform,
        dependencies=dependencies,
        native_executable_present=native_executable_present,
    )
    report["config"] = {"source": source, "code": "config_valid"}
    return report


def run_doctor(config_path: str | None = None, json_output: bool = False) -> int:
    """Print bounded prerequisite diagnostics and return their CLI exit code."""
    report = _read_diagnostics(config_path)
    if json_output:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"WinAct doctor: {report['status']}")
        print("Desktop, input and backend execution: not verified")
        print(f"Configuration: {report['config']['code']} ({report['config']['source']})")
        for name, status in report.get("dependencies", {}).items():
            print(f"  {name}: {status}")
        for name, capability in report.get("capabilities", {}).items():
            print(f"  {name}: {capability['code']}")
        if "control_lease" in report:
            print(f"Control lease: {report['control_lease']}")
        for action in report["next_actions"]:
            print(f"- {action}")
    return {"prerequisites_available": 0, "invalid_config": 2}.get(report["status"], 1)
