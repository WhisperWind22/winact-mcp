"""Import-safe UFO extension handlers.

The UFO runtime is intentionally not imported, discovered, spawned, or probed in
this module. Operators must inject an adapter/factory through ``ToolContext`` at
runtime; otherwise the tool returns a typed unavailable result.
"""

from __future__ import annotations

import inspect
import json
import math
import re
from collections.abc import Mapping
from functools import partial
from typing import TYPE_CHECKING, Any, Protocol, cast

if TYPE_CHECKING:
    from winact_mcp.schemas import ToolResultEnvelope
    from winact_mcp.tools.context import ToolContext
    from winact_mcp.tools.contracts import ToolHandler
else:
    ToolContext = Any
    ToolHandler = Any

UFO_TOOL = "ufo_run"
_ALLOWED_BACKENDS = frozenset({"uia", "omniparser", "hybrid"})
_MAX_REQUEST_CHARS = 8_000
_MAX_TASK_CHARS = 128
_MAX_TIMEOUT_SECONDS = 3_600
_MAX_STDOUT_CHARS = 3_000
_MAX_STDERR_CHARS = 1_000
_MAX_RESULT_FIELD_CHARS = 1_000

_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)(password|passwd|pwd|secret|token|api[_-]?key|key)\s*[:=]\s*[^\s,;]+"),
    re.compile(r"(?i)(bearer\s+)[a-z0-9._~+/=-]+"),
)
_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\(?:[^\s\\/:*?\"<>|]+\\)*[^\s\\/:*?\"<>|]*"),
    re.compile(r"/(?:Users|home)/[^\s:'\"]+"),
    re.compile(r"\\\\[^\s\\]+\\[^\s]+"),
)


class UfoAdapter(Protocol):
    """Minimal public adapter protocol for injected UFO runtimes."""

    def run(self, request: str, *, task: str, backend: str, timeout: int) -> Any: ...


class UfoValidationError(ValueError):
    """Raised internally for stable input validation failures."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _json_text(payload: Mapping[str, Any]) -> str:
    return json.dumps(dict(payload), ensure_ascii=False, sort_keys=True)


def _envelope(
    payload: dict[str, Any],
    *,
    status: str = "ok",
    error: str | None = None,
) -> ToolResultEnvelope:
    from winact_mcp.schemas import ToolResultEnvelope

    return ToolResultEnvelope(
        status=cast(Any, status),
        tool=UFO_TOOL,
        text=_json_text(payload),
        data=payload,
        error=error,
        compatibility={"legacy_json_text": True},
    )


def _validation_error(exc: UfoValidationError) -> ToolResultEnvelope:
    return _envelope(
        {"status": "error", "ok": False, "error": exc.code, "message": str(exc)},
        status="error",
        error=exc.code,
    )


def _policy_denied() -> ToolResultEnvelope:
    return _envelope(
        {
            "status": "POLICY_DENIED",
            "ok": False,
            "error": "policy_denied",
            "message": "ufo_run requires explicit policy approval.",
        },
        status="policy_denied",
        error="policy_denied",
    )


def _unavailable() -> ToolResultEnvelope:
    return _envelope(
        {
            "status": "unavailable",
            "ok": False,
            "error": "ufo_adapter_unavailable",
            "message": (
                "UFO runtime is not configured. Enable the ufo extension and "
                "inject a public UFO adapter or factory in ToolContext."
            ),
        },
        status="unavailable",
        error="ufo_adapter_unavailable",
    )


def _runtime_error() -> ToolResultEnvelope:
    return _envelope(
        {
            "status": "error",
            "ok": False,
            "error": "ufo_adapter_error",
            "message": "UFO adapter failed without exposing runtime details.",
        },
        status="error",
        error="ufo_adapter_error",
    )


def _validate_request(request: str) -> str:
    value = str(request)
    if not value.strip():
        raise UfoValidationError("request_required", "request must be nonblank")
    if len(value) > _MAX_REQUEST_CHARS:
        raise UfoValidationError(
            "request_too_large", f"request must be at most {_MAX_REQUEST_CHARS} characters"
        )
    return value


def _validate_task(task: str | None) -> str:
    if task is None:
        from secrets import token_hex

        return f"mcp-{token_hex(4)}"
    value = str(task).strip()
    if not value:
        raise UfoValidationError("task_required", "task must be nonblank when provided")
    if len(value) > _MAX_TASK_CHARS:
        raise UfoValidationError(
            "task_too_large", f"task must be at most {_MAX_TASK_CHARS} characters"
        )
    return value


def _validate_backend(backend: str) -> str:
    value = str(backend).strip().casefold()
    if value not in _ALLOWED_BACKENDS:
        allowed = ", ".join(sorted(_ALLOWED_BACKENDS))
        raise UfoValidationError("backend_not_allowed", f"backend must be one of: {allowed}")
    return value


def _validate_timeout(timeout: int) -> int:
    try:
        value_float = float(timeout)
    except (TypeError, ValueError) as exc:
        raise UfoValidationError("timeout_invalid", "timeout must be finite seconds") from exc
    if not math.isfinite(value_float) or value_float <= 0 or value_float > _MAX_TIMEOUT_SECONDS:
        raise UfoValidationError(
            "timeout_out_of_range",
            f"timeout must be finite, greater than 0, and at most {_MAX_TIMEOUT_SECONDS}",
        )
    if not value_float.is_integer():
        raise UfoValidationError("timeout_invalid", "timeout must be a whole number of seconds")
    return int(value_float)


def _redact_text(value: Any, *, limit: int) -> str:
    text = "" if value is None else str(value)
    for pattern in _SECRET_PATTERNS:
        text = pattern.sub(lambda match: f"{match.group(1)}[REDACTED]", text)
    for pattern in _PATH_PATTERNS:
        text = pattern.sub("[REDACTED_PATH]", text)
    if len(text) > limit:
        text = text[-limit:]
    return text


def _simple_result_value(value: Any) -> Any:
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return _redact_text(value, limit=_MAX_RESULT_FIELD_CHARS)


def _result_mapping(result: Any) -> Mapping[str, Any]:
    if isinstance(result, Mapping):
        return result
    data = getattr(result, "data", None)
    if isinstance(data, Mapping):
        return data
    public: dict[str, Any] = {}
    for name in ("task", "returncode", "stdout", "stderr", "timed_out"):
        if hasattr(result, name):
            public[name] = getattr(result, name)
    return public


def _adapter_from_config(config: Mapping[str, Any]) -> Any:
    ufo_config = config.get("ufo")
    if isinstance(ufo_config, Mapping):
        for key in ("adapter", "adapter_factory", "factory"):
            value = ufo_config.get(key)
            if value is not None:
                return value
    for key in ("ufo_adapter", "ufo_adapter_factory", "ufo_factory"):
        value = config.get(key)
        if value is not None:
            return value
    return None


def _resolve_adapter(context: ToolContext) -> Any | None:
    candidate = (
        context.backends.get("ufo")
        or context.backends.get("ufo_adapter")
        or context.backends.get("ufo_factory")
        or _adapter_from_config(context.config)
    )
    if candidate is None:
        return None
    if callable(candidate) and not any(
        callable(getattr(candidate, name, None)) for name in ("run", "ufo_run", "execute")
    ):
        try:
            signature = inspect.signature(candidate)
            adapter = candidate(context) if len(signature.parameters) == 1 else candidate()
        except Exception:
            return None
        return adapter
    return candidate


def _call_adapter(adapter: Any, request: str, task: str, backend: str, timeout: int) -> Any:
    for method_name in ("run", "ufo_run", "execute"):
        method = getattr(adapter, method_name, None)
        if callable(method):
            return method(request, task=task, backend=backend, timeout=timeout)
    if callable(adapter):
        return adapter(request, task=task, backend=backend, timeout=timeout)
    raise TypeError("adapter is not callable")


def _sanitize_success(
    result: Any,
    *,
    task: str,
    backend: str,
    timeout: int,
) -> ToolResultEnvelope:
    source = _result_mapping(result)
    returncode = _simple_result_value(source.get("returncode"))
    timed_out = bool(source.get("timed_out", False))
    payload: dict[str, Any] = {
        "status": "ok",
        "ok": True,
        "task": _redact_text(source.get("task", task), limit=_MAX_TASK_CHARS),
        "backend": backend,
        "timeout": timeout,
        "returncode": returncode,
        "stdout": _redact_text(source.get("stdout", ""), limit=_MAX_STDOUT_CHARS),
        "stderr": _redact_text(source.get("stderr", ""), limit=_MAX_STDERR_CHARS),
    }
    if timed_out:
        payload["timed_out"] = True
    for key in ("exit_status", "duration_ms"):
        if key in source:
            payload[key] = _simple_result_value(source[key])
    return _envelope(payload)


def ufo_run(
    context: ToolContext,
    request: str,
    task: str | None = None,
    backend: str = "uia",
    timeout: int = 300,
) -> ToolResultEnvelope:
    """Run a UFO task through an explicitly injected runtime adapter."""
    try:
        checked_request = _validate_request(request)
        checked_task = _validate_task(task)
        checked_backend = _validate_backend(backend)
        checked_timeout = _validate_timeout(timeout)
    except UfoValidationError as exc:
        return _validation_error(exc)

    policy_arguments = {
        "request_length": len(checked_request),
        "task_provided": task is not None,
        "backend": checked_backend,
        "timeout": checked_timeout,
    }
    if context.policy is None or not context.check_policy(UFO_TOOL, policy_arguments):
        return _policy_denied()

    adapter = _resolve_adapter(context)
    if adapter is None:
        return _unavailable()

    try:
        result = _call_adapter(
            adapter,
            checked_request,
            checked_task,
            checked_backend,
            checked_timeout,
        )
    except Exception:
        return _runtime_error()
    return _sanitize_success(
        result,
        task=checked_task,
        backend=checked_backend,
        timeout=checked_timeout,
    )


def _bind_context(context: ToolContext, func: Any) -> ToolHandler:
    """Bind injected context while preserving inspect.signature public params."""
    context_type = type(context)
    if (
        context_type.__name__ == "ToolContext"
        and context_type.__module__ == "winact_mcp.tools.context"
    ):
        from winact_mcp.schemas import ToolResultEnvelope

        globals()["ToolResultEnvelope"] = ToolResultEnvelope
    bound = partial(func, context)
    setattr(bound, "__name__", func.__name__)
    setattr(bound, "__qualname__", func.__qualname__)
    setattr(bound, "__doc__", func.__doc__)
    setattr(bound, "__module__", func.__module__)
    return cast(ToolHandler, bound)


def tool_handlers(context: ToolContext) -> Mapping[str, ToolHandler]:
    """Return UFO handlers bound to an injected context."""
    return {UFO_TOOL: _bind_context(context, ufo_run)}


__all__ = ["UfoAdapter", "UfoValidationError", "tool_handlers", "ufo_run"]
