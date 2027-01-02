"""Observe/capture tool handlers using injected, import-safe backends."""

from __future__ import annotations

import base64
from importlib.metadata import PackageNotFoundError, version
import os
import re
import time
from pathlib import Path
from typing import Any, cast

from winact_mcp import __repository__, __version__
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
from mcp.types import CallToolResult, ImageContent

from winact_mcp.backends.capabilities import public_capability_projection
from winact_mcp.backends.capture import (
    CaptureBackendUnavailableError,
    CaptureRegion,
    adapt_capture_frame,
    select_capture_backend,
)
from winact_mcp.backends.input import InputValidationError, validate_input_sequence
from winact_mcp.core.timing import timed_stage
from winact_mcp.core.safe_output import (
    OutputMode,
    SafeOutputError,
    prepare_absolute_output,
)
from winact_mcp.policy import public_json, public_redacted
from winact_mcp.schemas import (
    BinaryPayload,
    BinaryToolResultEnvelope,
    ImagePayload,
    ImageToolResultEnvelope,
    ToolResultEnvelope,
)
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler, bind_tool_handler

_MAX_BINARY_BYTES = 8 * 1024 * 1024
_MAX_RECORD_FRAMES = 120
_MAX_FRAME_PIXELS = 16_000_000
_MAX_RAW_FRAME_BYTES = _MAX_FRAME_PIXELS * 4
_CAPTURE_ERROR_CODES = frozenset(
    {"capture_backend_unavailable", "capture_backend_mismatch"}
)
_PROVIDER_ID_RE = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
# At most 16 configured providers may exist, and an individual isolated
# provider operation is bounded to one second.  The status operation admits
# at most 16 attempts and stops scheduling after this two-second budget; a
# provider already in progress may consume its own one-second operation bound.
_MAX_PROVIDER_STATUS_EXECUTIONS = 16
_PROVIDER_STATUS_BUDGET_SECONDS = 2.0


def _output_roots(context: ToolContext, *keys: str) -> list[Path]:
    roots: list[Path] = []
    values: list[Any] = []
    for key in (*keys, "output_roots"):
        raw = context.config.get(key)
        if raw is None:
            continue
        if isinstance(raw, str):
            values.append(raw)
        else:
            try:
                values.extend(list(raw))
            except TypeError:
                values.append(raw)
    for value in values:
        try:
            root = Path(str(value)).expanduser().resolve(strict=True)
        except (OSError, RuntimeError, ValueError):
            continue
        if root.is_dir() and root not in roots:
            roots.append(root)
    return roots


def _json(data: dict[str, Any]) -> str:
    return public_json(data)


def _capture_error_code(exc: Exception) -> str:
    """Return a stable public capture error code without exception details."""
    code = getattr(exc, "code", None)
    return str(code) if code in _CAPTURE_ERROR_CODES else "capture_unavailable"


def _region(value: dict[str, Any] | None) -> CaptureRegion | None:
    return CaptureRegion.from_mapping(value) if value is not None else None


def _region_in_window(region: CaptureRegion, window: CaptureRegion) -> dict[str, int]:
    return {
        "left": region.left - window.left, "top": region.top - window.top,
        "width": region.width, "height": region.height,
    }


def _capture_backend(context: ToolContext) -> Any:
    backend = context.backends.get("capture")
    if backend is None:
        raise RuntimeError("capture backend is unavailable")
    return backend


@timed_stage("capture")
def _capture_frame(
    context: ToolContext,
    *,
    region: dict[str, Any] | None = None,
    target: dict[str, Any] | int | str | None = None,
    monitor: int | None = None,
    backend: str | None = None,
) -> Any:
    selector = context.backends.get("capture_selector")
    if selector is not None:
        return selector.capture(
            requested_backend=backend,
            region=_region(region),
            target=target,
            monitor=monitor,
        )
    capture_backend = _capture_backend(context)
    frame = capture_backend.capture(region=_region(region), target=target, monitor=monitor)
    selected = select_capture_backend(explicit=getattr(frame, "backend", "unknown"))
    if backend is not None and select_capture_backend(explicit=backend) != selected:
        raise CaptureBackendUnavailableError()
    return adapt_capture_frame(
        frame,
        requested_backend=backend or selected,
        selected_backend=selected,
        fallback_used=False,
    )


def _png_or_raw_payload(frame: Any) -> tuple[str, bytes, str]:
    raw = getattr(frame, "data", b"")
    raw_len = len(raw) if hasattr(raw, "__len__") else 0
    pixel_format = str(getattr(frame, "pixel_format", "RGB8"))
    width = int(getattr(frame, "width", 0))
    height = int(getattr(frame, "height", 0))
    if width < 0 or height < 0 or width * height > _MAX_FRAME_PIXELS:
        raise ValueError("frame_dimensions_too_large")
    if raw_len > _MAX_RAW_FRAME_BYTES:
        raise ValueError("frame_payload_too_large")
    channels = {"RGB8": 3, "RGBA8": 4, "BGRA8": 4}.get(pixel_format)
    if channels is not None and width > 0 and height > 0:
        stride = int(getattr(frame, "stride", width * channels))
        if stride < width * channels or raw_len != stride * height:
            raise ValueError("invalid_frame_payload")
        data = bytes(raw)
        try:
            import io

            from PIL import Image
        except ImportError:
            pass
        else:
            buffer = io.BytesIO()
            mode = "RGB" if channels == 3 else "RGBA"
            raw_mode = {"RGB8": "RGB", "RGBA8": "RGBA", "BGRA8": "BGRA"}[pixel_format]
            image = Image.frombytes(mode, (width, height), data, "raw", raw_mode, stride)
            if mode != "RGB":
                image = image.convert("RGB")
            image.save(buffer, format="PNG")
            payload = buffer.getvalue()
            if len(payload) > _MAX_BINARY_BYTES:
                raise ValueError("payload_too_large")
            return "image/png", payload, "base64"
    if raw_len > _MAX_BINARY_BYTES:
        raise ValueError("frame_payload_too_large")
    return "application/octet-stream", bytes(raw), "base64"


def _topology_stamp(context: ToolContext) -> dict[str, Any]:
    """Return one bounded topology revision without exposing raw monitor data."""
    topology = context.backends.get("display_topology")
    snapshot = getattr(topology, "snapshot", None)
    if not callable(snapshot):
        return {"topology_generation": 0, "topology_fingerprint": "unavailable"}
    current = snapshot()
    fingerprint = str(getattr(current, "fingerprint", ""))
    if len(fingerprint) != 64 or any(char not in "0123456789abcdef" for char in fingerprint.casefold()):
        fingerprint = "unavailable"
    return {
        "topology_generation": max(0, int(getattr(current, "generation", 0))),
        "topology_fingerprint": fingerprint,
    }


def _frame_metadata(context: ToolContext, frame: Any) -> dict[str, Any]:
    return {
        "backend": str(getattr(frame, "backend", "unknown")),
        "requested_backend": str(getattr(frame, "requested_backend", "unknown")),
        "selected_backend": str(getattr(frame, "selected_backend", "unknown")),
        "fallback_used": bool(getattr(frame, "fallback_used", False)),
        "width": int(getattr(frame, "width", 0)),
        "height": int(getattr(frame, "height", 0)),
        "stride": int(getattr(frame, "stride", 0)),
        "pixel_format": str(getattr(frame, "pixel_format", "unknown")),
        "bytes": len(bytes(getattr(frame, "data", b""))),
    } | _topology_stamp(context)


def _public_backend_statuses(context: ToolContext) -> dict[str, dict[str, Any]]:
    """Retain compatibility status keys and validate only core capability data."""
    raw_statuses = context.config.get("backend_statuses", {})
    if not isinstance(raw_statuses, dict):
        return {}
    statuses: dict[str, dict[str, Any]] = {}
    for feature, raw_status in raw_statuses.items():
        if not isinstance(feature, str) or not isinstance(raw_status, dict):
            continue
        status = dict(raw_status)
        capability = public_capability_projection(feature, status.get("capability"))
        if capability is None:
            status.pop("capability", None)
        else:
            status["capability"] = capability
        if feature == "external_provider":
            raw_providers = status.pop("providers", ())
            providers: list[dict[str, Any]] = []
            if isinstance(raw_providers, list):
                for raw_provider in raw_providers:
                    if not isinstance(raw_provider, dict):
                        continue
                    provider_id = raw_provider.get("provider_id")
                    provider_capability = public_capability_projection(
                        "external_provider", raw_provider.get("capability")
                    )
                    if (
                        isinstance(provider_id, str)
                        and _PROVIDER_ID_RE.fullmatch(provider_id)
                        and provider_capability is not None
                    ):
                        providers.append(
                            {
                                "provider_id": provider_id,
                                "capability": provider_capability,
                            }
                        )
            status["providers"] = providers
        statuses[feature] = status
    return statuses


def _execute_pending_external_providers(context: ToolContext) -> None:
    """Run a bounded provider fan-out only when the status tool is invoked.

    All configured provider records remain visible even after the scheduling
    budget is exhausted; pending entries are never silently omitted.
    """
    execute = context.backends.get("external_provider_execute")
    raw_statuses = context.config.get("backend_statuses", {})
    if not callable(execute) or not isinstance(raw_statuses, dict):
        return
    raw_provider_status = raw_statuses.get("external_provider")
    if not isinstance(raw_provider_status, dict):
        return
    raw_providers = raw_provider_status.get("providers", ())
    if not isinstance(raw_providers, list):
        return
    deadline = time.monotonic() + _PROVIDER_STATUS_BUDGET_SECONDS
    executions = 0
    for raw_provider in tuple(raw_providers):
        if (
            executions >= _MAX_PROVIDER_STATUS_EXECUTIONS
            or time.monotonic() >= deadline
        ):
            break
        if not isinstance(raw_provider, dict):
            continue
        provider_id = raw_provider.get("provider_id")
        capability = raw_provider.get("capability")
        if (
            isinstance(provider_id, str)
            and _PROVIDER_ID_RE.fullmatch(provider_id)
            and isinstance(capability, dict)
            and capability.get("enabled") == "yes"
            and capability.get("installed") == "not_checked"
            and raw_provider.get("attempted") is False
        ):
            execute(provider_id)
            executions += 1


def _input_capabilities(
    context: ToolContext, tools: tuple[str, ...], enabled: bool,
) -> dict[str, bool]:
    """Report supported operations, not a guarantee of lease or target readiness."""
    backend = context.backends.get("input")
    if backend is None:
        backend = context.backends.get("input_backend")

    def available(tool: str, *methods: str, primitive: str | None = None) -> bool:
        return (
            enabled and tool in tools
            and all(callable(getattr(backend, method, None)) for method in methods)
            and context.check_policy(tool, {})
            and (primitive is None or context.check_policy(primitive, {}))
        )

    def button_supported(button: str) -> bool:
        try:
            validate_input_sequence(backend, button=button)
        except InputValidationError:
            return False
        return True

    clicks = available("click", "click") or available("act_checked", "click", "move_to", primitive="click")
    drag_methods = ("move_to", "mouse_down", "mouse_up")
    drag = (
        available("drag", *drag_methods)
        or available("wow_drag_drop", *drag_methods)
        or available("drag_checked", *drag_methods, primitive="drag")
    )
    left = (clicks or drag) and button_supported("left")
    return {
        "left_click": clicks and left,
        "right_click": clicks and button_supported("right"),
        "middle_click": clicks and button_supported("middle"),
        "scroll": (
            available("scroll", "scroll")
            or available("scroll_checked", "move_to", "wheel_step", primitive="scroll")
        ),
        "keyboard": (
            available("tap", "key_down", "key_up")
            or available("hotkey", "hotkey")
            or (available("keypress_checked", "key_down", "key_up", primitive="tap")
                and context.check_policy("key_down", {}))
        ),
        "unicode": (
            available("type_text", "type_text")
            or available("type_text_checked", "type_text", primitive="type_text")
        ) and getattr(backend, "unicode_available", False) is True,
        "drag": drag and left,
    }


def server_info(context: ToolContext, *, available_tools: tuple[str, ...] = ()) -> ToolResultEnvelope:
    """Return public package/runtime details without machine-local paths."""
    _execute_pending_external_providers(context)
    from winact_mcp.provenance import build_identity, source_identity

    try:
        sdk_version = version("mcp")
    except PackageNotFoundError:
        sdk_version = "unavailable"
    policy_enabled = getattr(context.policy, "input_enabled", None)
    input_config = context.config.get("input")
    configured = input_config.get("enabled") if isinstance(input_config, dict) else None
    input_enabled = (configured is True or policy_enabled is True) and (
        configured is not False and policy_enabled is not False
    )
    data = {
        "server_version": __version__,
        "mcp_sdk_version": sdk_version,
        "initialize_implementation_version_source": "initialize.result.serverInfo.version",
        "advertised_tools_source": "tools/list",
        "available_tools": list(available_tools),
        "input_capabilities": _input_capabilities(context, available_tools, input_enabled),
        "mcp_protocol": {
            "supported_versions": list(SUPPORTED_PROTOCOL_VERSIONS),
            # ToolContext is shared; only initialize has the per-session answer.
            "negotiated_version_source": "initialize.result.protocolVersion",
        },
        "coordinate_contract": {
            "units": "physical_screen_pixels",
            "screen_origin": "primary_monitor_top_left",
            "axes": {"x": "right", "y": "down"},
            "negative_coordinates": True,
            "checked": {
                "observe_region_origin": "window_top_left",
                "frame_points": "zero_based_original_observe_image_pixels",
                "add_screen_origin": False,
            },
            "screenshot": {
                "origin": "captured_area_top_left",
                "pixels_per_screen_pixel": 1,
                "displayed_point": "zero_based_pixel_in_displayed_image_excluding_padding",
                "screen_x": "left + floor((x + 0.5) * width / displayed_width)",
                "screen_y": "top + floor((y + 0.5) * height / displayed_height)",
                "bounds": (
                    "Use physical left/top of the captured area (e.g. region or selected "
                    "monitor) and original screenshot width/height. Do not apply DPI "
                    "scaling or assume an unknown origin."
                ),
            },
        },
        "repository": __repository__,
        "implementation": "winact_mcp.package",
        "source_identity": source_identity(),
        "build_identity": build_identity(),
        "pid": os.getpid(),
        "capabilities": {
            "structured_results": True,
            "annotations_are_advisory_only": True,
            "capture_backend_injected": "capture" in context.backends,
            "clipboard_backend_injected": "clipboard" in context.backends,
            "window_backend_injected": "windows" in context.backends,
            "input_backend_injected": "input" in context.backends,
            "input_backend_factory_injected": "input_backend_factory" in context.backends,
            "input_enabled": input_enabled,
        },
        "backend_statuses": _public_backend_statuses(context),
        "desktop_security": (
            context.backends["desktop_security"]()
            if callable(context.backends.get("desktop_security")) else {"supported": False}
        ),
        "uac_broker": {
            "enabled": context.config.get("enable_uac_broker") is True,
            "system_commands": False,
            "credential_entry": False,
        },
    }
    return ToolResultEnvelope(
        status="ok", tool="server_info", text=_json(data), data=data
    )


def screen_info(context: ToolContext) -> ToolResultEnvelope:
    """Return injected monitor/screen metadata without initializing OS backends."""
    backend = context.backends.get("capture")
    monitors = getattr(backend, "monitors", None)
    if callable(monitors):
        monitors = monitors()
    data = {
        "status": "ok",
        "monitors": monitors or [],
        "capture_backend": getattr(backend, "name", None),
    }
    return ToolResultEnvelope(
        status="ok", tool="screen_info", text=_json(data), data=data
    )


def screenshot(
    context: ToolContext,
    region: dict[str, Any] | None = None,
    backend: str | None = None,
    target: dict[str, Any] | int | str | None = None,
    monitor: int | None = None,
) -> ImageToolResultEnvelope:
    """Capture one frame and return explicit image metadata."""
    try:
        frame = _capture_frame(
            context, region=region, target=target, monitor=monitor, backend=backend
        )
        media_type, payload, _ = _png_or_raw_payload(frame)
        if len(payload) > _MAX_BINARY_BYTES:
            raise ValueError("payload_too_large")
        meta = _frame_metadata(context, frame)
        meta["media_type"] = media_type
        envelope = ImageToolResultEnvelope(
            status="ok",
            tool="screenshot",
            text=_json(meta),
            data=meta,
            image=ImagePayload(
                media_type=media_type,
                width=meta["width"],
                height=meta["height"],
                bytes=len(payload),
            ),
        )
        return cast(
            ImageToolResultEnvelope,
            CallToolResult(
                content=[
                    ImageContent(
                        type="image",
                        data=base64.b64encode(payload).decode("ascii"),
                        mimeType=media_type,
                    )
                ],
                structuredContent=envelope.model_dump(mode="json"),
            ),
        )
    except Exception as exc:
        error = _capture_error_code(exc)
        return ImageToolResultEnvelope(
            status="unavailable",
            tool="screenshot",
            text=f"capture unavailable: {error}",
            error=error,
        )


def capture_diagnostics(
    context: ToolContext,
    target: dict[str, Any] | int | str | None = None,
    monitor: int | None = None,
) -> ToolResultEnvelope:
    """Run injected capture diagnostics or a single bounded probe capture."""
    try:
        # A selector is the source of truth for configured fallback.  Do not
        # require the configured backend to be attached before asking it to
        # resolve an allowed fallback for this same implicit capture policy.
        backend = context.backends.get("capture")
        selector = context.backends.get("capture_selector")
        if selector is None and backend is not None and hasattr(backend, "diagnostics"):
            data = backend.diagnostics(target=target, monitor=monitor)
        else:
            started = time.monotonic()
            frame = _capture_frame(context, target=target, monitor=monitor)
            data = {
                "status": "ok",
                "recommended": getattr(frame, "backend", "unknown"),
                "backends": [
                    _frame_metadata(context, frame)
                    | {"ms": round((time.monotonic() - started) * 1000.0, 3)}
                ],
            }
        return ToolResultEnvelope(
            status="ok", tool="capture_diagnostics", text=_json(data), data=data
        )
    except Exception as exc:
        error = _capture_error_code(exc)
        data = {"status": "unavailable", "error": error}
        return ToolResultEnvelope(
            status="unavailable",
            tool="capture_diagnostics",
            text=_json(data),
            data=data,
            error=error,
        )


def record_region(
    context: ToolContext,
    region: dict[str, Any] | None = None,
    monitor: int | None = None,
    backend: str | None = None,
    duration_ms: int = 1000,
    interval_ms: int = 100,
    max_frames: int = 60,
) -> ToolResultEnvelope:
    """Capture a bounded sequence of frames and return frame metadata."""
    try:
        frames: list[dict[str, Any]] = []
        limit = max(1, min(int(max_frames), _MAX_RECORD_FRAMES))
        interval = max(0.01, int(interval_ms) / 1000.0)
        deadline = time.monotonic() + max(0, int(duration_ms)) / 1000.0
        while len(frames) < limit:
            frame = _capture_frame(
                context, region=region, monitor=monitor, backend=backend
            )
            frames.append(_frame_metadata(context, frame))
            if time.monotonic() >= deadline:
                break
            time.sleep(interval)
        data = {"status": "ok", "frames": frames, "count": len(frames)}
        return ToolResultEnvelope(
            status="ok", tool="record_region", text=_json(data), data=data
        )
    except Exception as exc:
        error = _capture_error_code(exc)
        data = {"status": "unavailable", "error": error}
        return ToolResultEnvelope(
            status="unavailable",
            tool="record_region",
            text=_json(data),
            data=data,
            error=error,
        )


def save_screenshot(
    context: ToolContext,
    path: str | None = None,
    region: dict[str, Any] | None = None,
    tag: str | None = None,
    return_bytes: bool = False,
) -> BinaryToolResultEnvelope:
    """Capture a screenshot, optionally write to an explicit path, and bound bytes."""
    reservation = None
    if path:
        roots = _output_roots(
            context, "screenshot_output_roots", "capture_output_roots"
        )
        if not roots:
            reason = "output_roots_required"
            data = cast(
                dict[str, Any],
                public_redacted({"status": "error", "error": reason, "path": path}),
            )
            return BinaryToolResultEnvelope(
                status="error",
                tool="save_screenshot",
                text=_json(data),
                data=data,
                error=reason,
            )
        try:
            candidate = Path(path).expanduser()
            if not candidate.is_absolute():
                raise SafeOutputError("absolute_output_path_required")
            reservation = prepare_absolute_output(
                tuple(roots), candidate, OutputMode.UPSERT_REGULAR
            )
        except SafeOutputError as exc:
            reason = exc.reason
            data = cast(
                dict[str, Any],
                public_redacted({"status": "error", "error": reason, "path": path}),
            )
            return BinaryToolResultEnvelope(
                status="error",
                tool="save_screenshot",
                text=_json(data),
                data=data,
                error=reason,
            )
    try:
        frame = _capture_frame(context, region=region)
        media_type, payload, encoding = _png_or_raw_payload(frame)
    except Exception as exc:
        if reservation is not None:
            reservation.abort()
        error = _capture_error_code(exc)
        data = {"status": "unavailable", "error": error}
        return BinaryToolResultEnvelope(
            status="unavailable",
            tool="save_screenshot",
            text=_json(data),
            data=data,
            error=error,
        )
    if len(payload) > _MAX_BINARY_BYTES:
        if reservation is not None:
            reservation.abort()
        data = {"status": "error", "error": "payload_too_large", "bytes": len(payload), "max_bytes": _MAX_BINARY_BYTES}
        return BinaryToolResultEnvelope(
            status="error",
            tool="save_screenshot",
            text=_json(data),
            error="payload_too_large",
            data=data,
        )
    output_path = reservation.target_path if reservation is not None else None
    if reservation is not None:
        try:
            reservation.commit_bytes(payload)
        except SafeOutputError as exc:
            if exc.published:
                data = cast(
                    dict[str, Any],
                    public_redacted(
                        {
                            "status": "error",
                            "error": exc.reason,
                            "published": True,
                            "cleanup_complete": False,
                            "path": str(reservation.target_path),
                            "bytes": len(payload),
                        }
                    ),
                )
                return BinaryToolResultEnvelope(
                    status="error",
                    tool="save_screenshot",
                    text=_json(data),
                    data=data,
                    error=exc.reason,
                )
            data = {"status": "error", "error": type(exc).__name__}
            return BinaryToolResultEnvelope(
                status="error",
                tool="save_screenshot",
                text=_json(data),
                data=data,
                error=type(exc).__name__,
            )
        except Exception as exc:
            data = {"status": "error", "error": type(exc).__name__}
            return BinaryToolResultEnvelope(
                status="error",
                tool="save_screenshot",
                text=_json(data),
                data=data,
                error=type(exc).__name__,
            )
    data = cast(dict[str, Any], public_redacted(_frame_metadata(context, frame) | {
        "path": str(output_path) if output_path else None,
        "tag": tag,
        "media_type": media_type,
    }))
    binary = None
    if return_bytes:
        binary = BinaryPayload(
            media_type=media_type,
            encoding=encoding,  # type: ignore[arg-type]
            data=base64.b64encode(payload).decode("ascii"),
            bytes=len(payload),
        )
    return BinaryToolResultEnvelope(
        status="ok",
        tool="save_screenshot",
        text=_json(data),
        data=data,
        payload=binary,
    )


def tool_handlers(context: ToolContext) -> dict[str, ToolHandler]:
    """Return annotated handlers bound to an injected context.

    Vision/OCR semantic-observation tools live in the automation helper module
    for implementation reuse, but the public registry maps them to this observe
    category. Export them here as the canonical registration surface.
    """
    from . import automation as _automation

    return {
        "screenshot": bind_tool_handler(screenshot, context),
        "capture_diagnostics": bind_tool_handler(capture_diagnostics, context),
        "record_region": bind_tool_handler(record_region, context),
        "save_screenshot": bind_tool_handler(save_screenshot, context),
        "wait_for_region_change": bind_tool_handler(
            _automation.wait_for_region_change, context
        ),
        "color_probe": bind_tool_handler(_automation.color_probe, context),
        "save_template": bind_tool_handler(_automation.save_template, context),
        "template_match": bind_tool_handler(_automation.template_match, context),
        "wait_for_template": bind_tool_handler(_automation.wait_for_template, context),
        "ocr_region": bind_tool_handler(_automation.ocr_region, context),
    }


__all__ = [
    "tool_handlers",
    "server_info",
    "screen_info",
    "screenshot",
    "capture_diagnostics",
    "record_region",
    "save_screenshot",
]
