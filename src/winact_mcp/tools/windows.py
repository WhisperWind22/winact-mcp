"""Window-management handlers using injected, import-safe backends."""

from __future__ import annotations

import math
import shlex
from collections.abc import Callable, Mapping, Sequence
from contextlib import ExitStack
from pathlib import Path
from typing import Annotated, Any, cast

from pydantic import Field, StrictInt

from winact_mcp.backends.win32 import ForegroundRequestRefused, WindowUnavailable
from winact_mcp.config.settings import is_path_allowed, normalize_policy_mode
from winact_mcp.core import input_service as inputs
from winact_mcp.core.action_engine import ActionPlan, InputSecurityError
from winact_mcp.core.operation_cancel import check_cancelled
from winact_mcp.policy import (
    policy_refusal,
    public_envelope,
    public_json,
    public_redacted,
    sanitized_error,
)
from winact_mcp.schemas import ResultStatus, ToolResultEnvelope
from winact_mcp.state.control_state import ControlLeaseExpiredError
from winact_mcp.state.frames import FrameRefusal
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler, bind_tool_handler
from winact_mcp.tools.focus import FocusRequest, focus_diagnostic, recovery_state


def _json(data: dict[str, Any] | list[Any]) -> str:
    return public_json(data)


def _backend(context: ToolContext) -> Any:
    backend = context.backends.get("windows")
    if backend is None:
        raise RuntimeError("windows backend is unavailable")
    return backend


def _action_engine(context: ToolContext) -> Any:
    """Return the runtime-composed verified-action engine when available."""
    return context.backends.get("action_engine")


def _ok(tool: str, data: dict[str, Any], status: str = "ok") -> ToolResultEnvelope:
    return ToolResultEnvelope(
        status="ok", tool=tool, text=_json(data), data={"status": status, **data}
    )


def _error(tool: str, exc: Exception) -> ToolResultEnvelope:
    code = getattr(exc, "public_code", None)
    return sanitized_error(tool, code if isinstance(code, str) else exc, status="unavailable")


def _public_uia_node(value: Any) -> dict[str, Any]:
    """Defensively preserve only the frozen structural UIA response schema."""
    source = value if isinstance(value, Mapping) else {}
    rect = source.get("bounding_rect")
    rectangle = rect if isinstance(rect, Mapping) else {}
    children = source.get("children")
    reasons = source.get("truncation_reasons")
    return {
        "control_type": str(source.get("control_type", "unknown")),
        "class_name": str(source.get("class_name", ""))[:128],
        "native_window_handle": int(source.get("native_window_handle", 0) or 0),
        "process_id": int(source.get("process_id", 0) or 0),
        "bounding_rect": {
            key: max(0, int(rectangle.get(key, 0) or 0)) if key in {"width", "height"} else int(rectangle.get(key, 0) or 0)
            for key in ("left", "top", "width", "height")
        },
        "is_enabled": bool(source.get("is_enabled", False)),
        "is_offscreen": bool(source.get("is_offscreen", False)),
        "has_keyboard_focus": bool(source.get("has_keyboard_focus", False)),
        "children": [_public_uia_node(child) for child in children] if isinstance(children, list) else [],
        "truncated": bool(source.get("truncated", False)),
        "truncation_reasons": [
            reason for reason in reasons
            if reason in {"depth_limit", "node_limit", "deadline"}
        ] if isinstance(reasons, list) else [],
    }


def _bounded_window_observation(value: Any, hwnd: int) -> dict[str, Any] | None:
    """Keep window-state evidence small and safe for a public receipt."""
    if not isinstance(value, Mapping):
        return None
    nested_window = value.get("window")
    window: Mapping[Any, Any] = (
        nested_window if isinstance(nested_window, Mapping) else value
    )
    if "hwnd" in window and (
        type(window["hwnd"]) is not int or window["hwnd"] != hwnd
    ):
        return None
    observed: dict[str, Any] = {"hwnd": int(hwnd)}
    for key in ("exists", "visible", "minimized", "maximized", "foreground", "active"):
        if isinstance(window.get(key), bool):
            observed[key] = window[key]
    return observed if len(observed) > 1 else None


def _window_observation(
    context: ToolContext, hwnd: int, *, delivery: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """Only use a delivery sample when the backend has no newer state provider."""
    backend = _backend(context)
    for name in ("window_state", "get_window_state", "get_window"):
        provider = getattr(backend, name, None)
        if callable(provider):
            delivery = None
            try:
                observed = _bounded_window_observation(provider(int(hwnd)), hwnd)
            except Exception:
                return None
            if observed is not None:
                return observed
    if delivery is not None:
        return _bounded_window_observation(delivery.get("after"), hwnd) or (
            _bounded_window_observation(delivery.get("window"), hwnd)
        )
    return None


def _engine_receipt(result: Any, *, observation_available: bool) -> tuple[str, dict[str, Any]]:
    """Map an engine result to bounded public action evidence.

    The generic engine cannot make a window-state success claim without a
    dedicated observation provider.  Preserve delivery evidence, but make that
    uncertainty explicit instead of upgrading it to a completed mutation.
    """
    status = str(result.status)
    evidence = dict(getattr(result, "evidence", {}) or {})
    if status == "COMPLETED" and not observation_available:
        status = "UNVERIFIED"
    if status == "UNVERIFIED":
        evidence["verification"] = "unavailable"
    return status, {
        "evidence": public_redacted(evidence),
        "timing": dict(getattr(result, "timing", {}) or {}),
        "cleanup": {
            "remaining": dict(getattr(result, "held_after", {}) or {}),
            "errors": len(getattr(result, "release_errors", []) or []),
        },
    }


_SUCCESSFUL_ENGINE_STATUSES = frozenset({"COMPLETED", "UNVERIFIED"})


def _engine_failure(tool: str, status: str, receipt: dict[str, Any]) -> ToolResultEnvelope:
    """Keep failed postconditions distinct from failed action delivery."""
    envelope_status: ResultStatus = "unavailable"
    error = "action_delivery_failed"
    if status == "VERIFICATION_FAILED":
        envelope_status, error = "error", "verification_failed"
    elif status in {"TARGET_MISMATCH", "INPUT_INTEGRITY_MISMATCH", "CONTROL_LEASE_EXPIRED"}:
        envelope_status, error = "policy_denied", status.lower()
    elif status in {"SECURE_DESKTOP_UNAVAILABLE", "INPUT_SECURITY_STATE_UNKNOWN", "TOPOLOGY_UNAVAILABLE"}:
        error = status.lower()
    data = {
        "status": "error",
        "error": error,
        "action_status": status,
        **receipt,
    }
    return ToolResultEnvelope(
        status=envelope_status,
        tool=tool,
        text=_json(data),
        data=data,
        error=error,
    )


def _policy_mode(context: ToolContext) -> str:
    return normalize_policy_mode(context.config.get("destructive_policy", "require_force"))


def _refusal(context: ToolContext, tool: str, reason: str) -> ToolResultEnvelope:
    return policy_refusal(tool, reason, policy_mode=_policy_mode(context))


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    if isinstance(value, Sequence):
        return list(value)
    return [value]


def _launch_config(context: ToolContext) -> Mapping[str, Any]:
    cfg = context.config.get("launch_app")
    if isinstance(cfg, Mapping):
        return cfg
    windows = context.config.get("windows")
    if isinstance(windows, Mapping) and isinstance(windows.get("launch_app"), Mapping):
        return cast(Mapping[str, Any], windows["launch_app"])
    return {}


def launch_targets(context: ToolContext) -> list[Any]:
    """Explicit application targets, excluding legacy and directory permissions."""
    return _as_list(_launch_config(context).get("allowed_targets"))


def _configured_roots(context: ToolContext) -> list[Path]:
    cfg = _launch_config(context)
    values = [*_as_list(cfg.get("allowed_roots")), *_as_list(context.config.get("launch_allowed_roots"))]
    roots: list[Path] = []
    for item in values:
        raw = str(item)
        if raw.startswith(("\\\\", "//")):
            continue
        try:
            path = Path(raw).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if path.is_dir() and path not in roots:
            roots.append(path)
    return roots


def _canonical_path_key(path: Path) -> str:
    return str(path).replace("\\", "/").rstrip("/").casefold()


def _configured_targets(context: ToolContext) -> set[str]:
    values = [*launch_targets(context), *_as_list(context.config.get("launch_allowed_targets"))]
    targets: set[str] = set()
    for item in values:
        raw = str(item).strip()
        if not raw or raw.startswith(("\\", "//")):
            continue
        try:
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                continue
            resolved = candidate.resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if resolved.is_file():
            targets.add(_canonical_path_key(resolved))
    return targets


def _safe_args(args: str | list[Any] | None, *, max_args: int, max_arg_length: int) -> list[str] | None:
    if isinstance(args, str):
        if len(args) > max_arg_length * max(1, max_args):
            return None
        parsed = shlex.split(args, posix=False)
    elif isinstance(args, list):
        parsed = [str(a) for a in args]
    elif args is None:
        parsed = []
    else:
        return None
    if len(parsed) > max_args:
        return None
    unsafe = {"&&", "||", "|", ";", "`", "$()", ">", "<"}
    for arg in parsed:
        if len(arg) > max_arg_length or any(token in arg for token in unsafe):
            return None
    return parsed


def _validate_launch(
    context: ToolContext, target: str, args: str | list[Any] | None, cwd: str | None
) -> tuple[Path | None, list[str] | None, Path | None, str | None]:
    cfg = _launch_config(context)
    max_target_length = int(cfg.get("max_target_length") or context.config.get("launch_max_target_length") or 512)
    max_arg_length = int(cfg.get("max_arg_length") or context.config.get("launch_max_arg_length") or 512)
    max_args = int(cfg.get("max_args") or context.config.get("launch_max_args") or 16)
    raw_target = str(target or "")
    if not raw_target or len(raw_target) > max_target_length:
        return None, None, None, "invalid_target"
    lowered = raw_target.lower()
    if raw_target.startswith(("\\", "//")) or "://" in lowered or any(token in raw_target for token in ("&&", "||", "|", ";", "`", ">", "<")):
        return None, None, None, "unsafe_target"
    shell_basenames = {"cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe", "sh", "sh.exe", "bash", "bash.exe"}
    raw_basename = Path(raw_target).name.lower()
    if lowered in shell_basenames or raw_basename in shell_basenames:
        return None, None, None, "shell_targets_denied"
    allowed_targets = _configured_targets(context)
    roots = _configured_roots(context)
    if not allowed_targets and not roots:
        return None, None, None, "launch_allowlist_required"
    try:
        candidate = Path(raw_target).expanduser()
        if not candidate.is_absolute():
            return None, None, None, "absolute_target_required"
        target_path = candidate.resolve(strict=True)
    except (OSError, RuntimeError, ValueError):
        return None, None, None, "target_not_found"
    if not target_path.is_file():
        return None, None, None, "target_not_found"
    if target_path.name.lower() in shell_basenames:
        return None, None, None, "shell_targets_denied"
    target_allowed = _canonical_path_key(target_path) in allowed_targets or (
        bool(roots) and is_path_allowed(target_path, roots)
    )
    if not target_allowed:
        return None, None, None, "launch_allowlist_required"
    cwd_path = None
    if cwd:
        if str(cwd).startswith(("\\", "//")):
            return None, None, None, "unsafe_cwd"
        try:
            cwd_path = Path(cwd).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            return None, None, None, "cwd_not_found"
        if not cwd_path.is_dir() or not roots or not is_path_allowed(cwd_path, roots):
            return None, None, None, "cwd_outside_allowed_root"
    parsed_args = _safe_args(args, max_args=max_args, max_arg_length=max_arg_length)
    if parsed_args is None:
        return None, None, None, "unsafe_args"
    return target_path, parsed_args, cwd_path, None


def window_list(
    context: ToolContext,
    app_name: str | None = None,
    window_title: str | None = None,
    visible_only: bool = True,
    limit: int = 80,
) -> ToolResultEnvelope:
    try:
        rows = _backend(context).list_windows(
            app_name=app_name,
            window_title=window_title,
            visible_only=visible_only,
            limit=max(1, min(int(limit), 1000)),
        )
        data = {
            "status": "ok",
            "count": len(rows),
            "app_name": app_name,
            "window_title": window_title,
            "visible_only": visible_only,
            "limit": limit,
            "windows": rows,
        }
        return _ok("window_list", data)
    except Exception as exc:
        return _error("window_list", exc)


def active_window(context: ToolContext) -> ToolResultEnvelope:
    try:
        window = _backend(context).active_window()
    except Exception as exc:
        reason = getattr(exc, "public_code", None)
        if reason not in ("no_foreground", "foreground_changed", "process_unavailable", "window_minimized"):
            reason = "foreground_unavailable"
    else:
        hwnd = window.get("hwnd") if isinstance(window, Mapping) else None
        if not hwnd:
            reason = "no_foreground"
        elif type(hwnd) is not int or hwnd < 0:
            reason = "foreground_unavailable"
        elif not isinstance(window.get("process"), str) or not window["process"].strip():
            reason = "process_unavailable"
        elif window.get("minimized") is True:
            reason = "window_minimized"
        else:
            return _ok("active_window", {"status": "ok", "window": window})
    return public_envelope(
        "active_window",
        {"status": "unavailable", "reason": reason, "error": reason, "window": None},
        envelope_status="unavailable",
        error=reason,
    )


def hit_test(context: ToolContext, x: int, y: int) -> ToolResultEnvelope:
    try:
        data = {
            "status": "ok",
            "x": int(x),
            "y": int(y),
            "hit": _backend(context).hit_test(int(x), int(y)),
        }
        return _ok("hit_test", data)
    except Exception as exc:
        return _error("hit_test", exc)


_Pixel = Annotated[StrictInt, Field(ge=-(2**31), lt=2**31)]


def window_routing(
    context: ToolContext,
    hwnd: Annotated[StrictInt, Field(gt=0, lt=2**64, description="Exact top-level window handle to inspect.")],
    x: Annotated[_Pixel | None, Field(description="Physical screen X; omit both coordinates to use the cursor.")] = None,
    y: Annotated[_Pixel | None, Field(description="Physical screen Y; omit both coordinates to use the cursor.")] = None,
) -> ToolResultEnvelope:
    """Read visual obstruction, keyboard focus and mouse routing without sending input."""
    tool = "window_routing"
    if hwnd == 0xFFFF:
        return sanitized_error(tool, "invalid_hwnd")
    if (x is None) != (y is None):
        return sanitized_error(tool, "point_requires_both_coordinates")
    try:
        sample = getattr(_backend(context), "window_routing", None)
        if not callable(sample):
            return sanitized_error(tool, "routing_unavailable", status="unavailable")
        return public_envelope(tool, {"status": "ok", **sample(hwnd, x, y)})
    except Exception as exc:
        return _error(tool, exc)


def uia_snapshot(
    context: ToolContext,
    app_name: str | None = None,
    window_title: str | None = None,
    depth: int = 3,
) -> ToolResultEnvelope:
    try:
        trees = _backend(context).uia_snapshot(
            app_name=app_name,
            window_title=window_title,
            depth=max(0, min(int(depth), 10)),
        )
        safe_trees = [_public_uia_node(tree) for tree in trees if isinstance(tree, Mapping)]
        data = {"status": "ok", "count": len(safe_trees), "windows": safe_trees}
        return _ok("uia_snapshot", data)
    except Exception as exc:
        return _error("uia_snapshot", exc)


def launch_app(
    context: ToolContext,
    target: str,
    args: str | list[Any] | None = None,
    cwd: str | None = None,
    force: bool = False,
) -> ToolResultEnvelope:
    arguments = {"target_length": len(str(target or "")), "arg_count": len(args) if isinstance(args, list) else (1 if args else 0), "cwd_configured": bool(cwd), "force": force}
    if not context.check_policy("launch_app", arguments):
        return _refusal(context, "launch_app", "destructive_tool_policy_denied")
    resolved_target, extra_args, resolved_cwd, refusal = _validate_launch(context, target, args, cwd)
    if refusal is not None or resolved_target is None:
        return _refusal(context, "launch_app", refusal or "launch_allowlist_required")
    engine = _action_engine(context)
    if engine is None:
        # Lightweight import-safe unit contexts predate runtime composition.
        # The live runtime always injects the action engine, while this branch
        # retains the established standalone-tool compatibility contract.
        try:
            launched = _backend(context).launch_app(
                target=str(resolved_target),
                args=extra_args or [],
                cwd=str(resolved_cwd) if resolved_cwd else None,
                force=force,
            )
            data = cast(
                dict[str, Any],
                public_redacted({"status": "launched", "launched": True, **dict(launched)}),
            )
            return _ok("launch_app", data, status="launched")
        except Exception as exc:
            return _error("launch_app", exc)
    backend_name = str(getattr(_backend(context), "name", "windows"))
    delivered = False

    def _launch_metadata() -> dict[str, Any]:
        return {"backend": backend_name, "verification": "unavailable"}

    def _deliver(_resolved: Any, _registry: Any) -> None:
        nonlocal delivered
        _backend(context).launch_app(
            target=str(resolved_target),
            args=extra_args or [],
            cwd=str(resolved_cwd) if resolved_cwd else None,
            force=force,
        )
        delivered = True

    plan = ActionPlan(
        tool="launch_app",
        verification={"kind": "launch"},
        max_retries=0,
        idempotent=False,
    )
    try:
        result = engine.execute(
            plan,
            deliver_fn=_deliver,
            before_fn=_launch_metadata,
            after_fn=_launch_metadata,
            backend_resolver=lambda _name: _backend(context),
        )
    except Exception as exc:
        return _error("launch_app", exc)
    status, receipt = _engine_receipt(result, observation_available=False)
    if status not in _SUCCESSFUL_ENGINE_STATUSES:
        return _engine_failure("launch_app", status, receipt)
    data = cast(
        dict[str, Any],
        public_redacted(
            {
                "status": status,
                "launched": delivered if status == "COMPLETED" else None,
                "delivery_attempted": delivered,
                "backend": backend_name,
                **receipt,
            }
        ),
    )
    return _ok("launch_app", data, status=status)


_WINDOW_WAIT_MS = 500


def _window_action(
    context: ToolContext, tool: str, hwnd: int, op: str, *, force: bool = False,
    close_resources: ExitStack | None = None,
    authorize_delivery: Callable[[Any], None] | None = None,
) -> ToolResultEnvelope:
    if tool == "window_close":
        if not context.check_policy(tool, {"hwnd": int(hwnd), "force": force}):
            return _refusal(context, tool, "destructive_tool_policy_denied")
        if type(hwnd) is not int or hwnd <= 0 or hwnd == 0xFFFF:  # HWND_BROADCAST
            return sanitized_error(tool, "invalid_hwnd")
    engine = _action_engine(context)
    delivery: dict[str, Any] = {}
    first_after = True
    request_status = "not_attempted"
    foreground_refused = False
    activation_prevented: str | None = None
    wait_for_process: Callable[[int], str] | None = None

    def _before() -> dict[str, Any]:
        return _window_observation(context, hwnd) or {"verification": "unavailable"}

    def _deliver(_resolved: Any, _registry: Any) -> None:
        nonlocal request_status, foreground_refused, activation_prevented, wait_for_process
        backend = _backend(context)
        if close_resources is not None:
            watch = getattr(backend, "watch_window_process", None)
            if callable(watch):
                wait_for_process = close_resources.enter_context(watch(hwnd))
            request_status = "failed"
        try:
            if authorize_delivery is not None:
                authorize_delivery(backend)
            if op == "foreground":
                check_cancelled()
        except FrameRefusal as exc:
            if op == "foreground":
                activation_prevented = str(exc)
            raise
        try:
            result = backend.window_op(int(hwnd), op=op, force=force)
        except ForegroundRequestRefused:
            foreground_refused = True
            raise
        except WindowUnavailable as exc:
            if op == "foreground":
                activation_prevented = exc.public_code
            raise
        if close_resources is not None:
            request_status = "delivered"
        if isinstance(result, Mapping):
            delivery.update(result)

    def _close_details(evidence: Mapping[str, Any]) -> dict[str, str]:
        after = _bounded_window_observation(evidence.get("after"), hwnd)
        process_state = "unknown"
        if wait_for_process is not None:
            elapsed = evidence.get("observation", {}).get("elapsed_ms", 0)
            remaining_ms = max(0, _WINDOW_WAIT_MS - math.ceil(elapsed))
            process_state = wait_for_process(remaining_ms)
        # A failed dispatch can race with actual destruction. Report what we
        # can still observe, without changing the engine's delivery verdict.
        if request_status != "not_attempted" and "after" not in evidence:
            after = _window_observation(context, hwnd, delivery=delivery)
        exists = after.get("exists") if after else None
        return {
            "request_status": request_status,
            "window_state": "present" if exists else "absent" if exists is False else "unknown",
            "process_state": process_state,
        }

    def _after() -> dict[str, Any]:
        nonlocal first_after
        observed = _window_observation(context, hwnd, delivery=delivery if first_after else None)
        first_after = False
        return observed or {"verification": "unavailable"}

    def _foreground_refusal(code: str, receipt: dict[str, Any]) -> ToolResultEnvelope:
        return public_envelope(tool, {
            "status": "error", "error": code,
            "action_status": code.upper(),
            "target_state": _window_observation(context, hwnd),
            **focus_diagnostic(_backend(context), hwnd, code),
            **receipt,
        }, envelope_status="unavailable", error=code)

    if engine is None:
        try:
            _deliver(None, None)
            data = {"status": "ok", "hwnd": int(hwnd), "op": op, "force": force, **delivery}
            if close_resources is not None:
                data.update(_close_details({}))
            return _ok(tool, data)
        except (FrameRefusal, ControlLeaseExpiredError) as exc:
            if activation_prevented == "window_minimized":
                return _foreground_refusal(activation_prevented, {})
            return sanitized_error(tool, str(exc))
        except InputSecurityError as exc:
            return sanitized_error(tool, exc.status)
        except ForegroundRequestRefused:
            return _foreground_refusal("foreground_request_refused", {})
        except WindowUnavailable as exc:
            if op == "foreground":
                return _foreground_refusal(exc.public_code, {})
            return _error(tool, exc)
        except Exception as exc:
            error = _error(tool, exc)
            if close_resources is None:
                return error
            return public_envelope(
                tool, {**error.data, **_close_details({})},
                envelope_status=error.status, error=error.error,
            )

    plan = ActionPlan(
        tool=tool,
        verification={"kind": "window_state", "operation": op, "hwnd": int(hwnd)},
        verification_timeout_ms=_WINDOW_WAIT_MS,
        verification_poll_interval_ms=50,
        max_retries=0,
        idempotent=False,
    )
    try:
        result = engine.execute(
            plan,
            deliver_fn=_deliver,
            before_fn=_before,
            after_fn=_after,
            backend_resolver=lambda _name: _backend(context),
        )
        after = result.evidence.get("after")
        status, receipt = _engine_receipt(
            result,
            observation_available=isinstance(after, Mapping) and "verification" not in after,
        )
        if close_resources is not None:
            receipt.update(_close_details(result.evidence))
        if foreground_refused:
            return _foreground_refusal("foreground_request_refused", receipt)
        if activation_prevented == "window_minimized":
            return _foreground_refusal(activation_prevented, receipt)
        if activation_prevented is not None:
            return sanitized_error(tool, activation_prevented)
        if status not in _SUCCESSFUL_ENGINE_STATUSES:
            if op == "foreground" and status == "VERIFICATION_FAILED":
                receipt.update(focus_diagnostic(_backend(context), hwnd, "focus_not_confirmed"))
            return _engine_failure(tool, status, receipt)
        data = {
            "status": status,
            "hwnd": int(hwnd),
            "op": op,
            "force": force,
            **receipt,
        }
        return _ok(tool, data)
    except Exception as exc:
        return _error(tool, exc)


def window_activate(
    context: ToolContext, hwnd: int,
    control_lease_token: Annotated[str | None, Field(
        description="Required for an assigned window. Only activates that HWND/PID; observe again before input.",
    )] = None,
    recovery: Annotated[FocusRequest | None, Field(
        description="Explicit window-bound focus recovery. Start with identity and prior_input; on native refusal request preview, inspect the HWND-bound thumbnail with observe overview, then select once.",
    )] = None,
) -> ToolResultEnvelope:
    manager = inputs.lease(context)
    with manager.operation():
        if recovery is not None:
            backend = _backend(context)
            return recovery_state(context).run(
                hwnd, control_lease_token, recovery,
                lambda gate: _activate(context, hwnd, control_lease_token, focus_gate=gate),
                active=backend.active_window, windows=backend.list_windows,
            )
        return _activate(context, hwnd, control_lease_token)


def _activate(context: ToolContext, hwnd: int, control_lease_token: str | None,
              *, focus_gate: Callable[[], None] | None = None) -> ToolResultEnvelope:
    tool = "window_activate"
    manager = inputs.lease(context)
    with manager.operation():
        target = manager.target()
        if (target is not None or control_lease_token is not None) and not manager.validate(
            token=control_lease_token,
        )["ok"]:
            return sanitized_error(tool, "control_lease_required")
        if target is None:
            return _window_action(context, tool, hwnd, "foreground")
        if hwnd != target[0]:
            return public_envelope(tool, {
                "status": "error", "error": "target_mismatch",
                "lease_target": {"hwnd": target[0], "process_id": target[1]},
                "requested_hwnd": hwnd,
                "next_step": "The lease is bound to its exact HWND/PID. For a replacement window, verify "
                             "the new HWND/PID, release the old lease, acquire a new lease, and take a fresh observe.",
            }, envelope_status="error", error="target_mismatch")
        if not context.check_policy(tool, {"hwnd": hwnd}):
            return policy_refusal(tool, "policy_denied")
        if any(inputs.registry(context).snapshot()["counts"].values()):
            return sanitized_error(tool, "held_input")

        def authorize(backend: Any) -> None:
            # Window state has no PID; enumerate current HWND/PID pairs, not
            # cached discovery data, immediately before requesting activation.
            try:
                owned = next((row for row in backend.list_windows(visible_only=False, limit=512)
                              if (row.get("hwnd"), row.get("process_id")) == target), None)
            except Exception as exc:
                raise FrameRefusal("target_mismatch") from exc
            if owned is None or owned.get("visible") is False:
                raise FrameRefusal("target_mismatch")
            if owned.get("minimized") is True:
                raise FrameRefusal("window_minimized")
            inputs.check_input_security(context)
            manager.check_expiry()
            if focus_gate is not None:
                focus_gate()
            manager.invalidate_frames()

        return _window_action(context, tool, hwnd, "foreground", authorize_delivery=authorize)


def window_minimize(context: ToolContext, hwnd: int) -> ToolResultEnvelope:
    return _window_action(context, "window_minimize", hwnd, "minimize")


def window_restore(context: ToolContext, hwnd: int) -> ToolResultEnvelope:
    return _window_action(context, "window_restore", hwnd, "restore")


def window_maximize(context: ToolContext, hwnd: int) -> ToolResultEnvelope:
    return _window_action(context, "window_maximize", hwnd, "maximize")


def window_foreground(context: ToolContext, hwnd: int) -> ToolResultEnvelope:
    return _window_action(context, "window_foreground", hwnd, "foreground")


def window_close(
    context: ToolContext, hwnd: int, force: bool = False
) -> ToolResultEnvelope:
    with ExitStack() as resources:
        return _window_action(
            context, "window_close", hwnd, "close", force=force, close_resources=resources
        )


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    """Return annotated handlers bound to an injected context."""
    return {
        "window_list": bind_tool_handler(window_list, context),
        "active_window": bind_tool_handler(active_window, context),
        "hit_test": bind_tool_handler(hit_test, context),
        "window_routing": bind_tool_handler(window_routing, context),
        "uia_snapshot": bind_tool_handler(uia_snapshot, context),
        "launch_app": bind_tool_handler(launch_app, context),
        "window_activate": bind_tool_handler(window_activate, context),
        "window_minimize": bind_tool_handler(window_minimize, context),
        "window_restore": bind_tool_handler(window_restore, context),
        "window_maximize": bind_tool_handler(window_maximize, context),
        "window_foreground": bind_tool_handler(window_foreground, context),
        "window_close": bind_tool_handler(window_close, context),
    }


__all__ = [
    "tool_handlers",
    "window_list",
    "active_window",
    "hit_test",
    "window_routing",
    "uia_snapshot",
    "launch_app",
    "window_activate",
    "window_minimize",
    "window_restore",
    "window_maximize",
    "window_foreground",
    "window_close",
]
