from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.core.action_engine import ActionDeliveryError, TargetGuard, VerifiedActionEngine
from winact_mcp.core.display_topology import CoordinateResolver, DisplayTopologyService
from winact_mcp.registry import exposed_specs, get_tool_spec
from winact_mcp.schemas import (
    TOOL_RESULT_OUTPUT_SCHEMA,
    validate_binary_payload,
    validate_image_payload,
    validate_structured_payload,
)
from winact_mcp.server import AppConfig, create_app
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.input import tool_handlers


@dataclass
class Frame:
    backend: str = "fake"
    width: int = 2
    height: int = 2
    stride: int = 6
    pixel_format: str = "RGB8"
    data: bytes = b"\x00\x00\x00\xff\xff\xff\x00\x00\x00\xff\xff\xff"


class FakeCapture:
    name = "fake-capture"

    def capture(self, **_: Any) -> Frame:
        return Frame()

    def monitors(self) -> list[dict[str, Any]]:
        return [{"left": 0, "top": 0, "width": 2, "height": 2}]

    def diagnostics(self, **_: Any) -> dict[str, Any]:
        return {"status": "ok", "recommended": "fake-capture", "backends": []}


class FakeWindows:
    def list_windows(self, **_: Any) -> list[dict[str, Any]]:
        return [{"hwnd": 1, "title": "Fake", "process": "fake.exe"}]

    def active_window(self) -> dict[str, Any]:
        return {"hwnd": 1, "title": "Fake"}

    def hit_test(self, x: int, y: int) -> dict[str, Any]:
        return {"x": x, "y": y, "window": {"title": "Fake"}}

    def uia_snapshot(self, **_: Any) -> list[dict[str, Any]]:
        return [{"name": "Fake", "children": []}]

    def launch_app(self, **_: Any) -> dict[str, Any]:
        return {"pid": 123}

    def window_op(self, hwnd: int, op: str, **_: Any) -> dict[str, Any]:
        return {"hwnd": hwnd, "op": op, "applied": True}


class FakeInput:
    def click(self, *_: Any, **__: Any) -> None: ...
    def move_to(self, *_: Any, **__: Any) -> None: ...
    def move_rel(self, *_: Any, **__: Any) -> None: ...
    def mouse_down(self, *_: Any, **__: Any) -> None: ...
    def mouse_up(self, *_: Any, **__: Any) -> None: ...
    def scroll(self, *_: Any, **__: Any) -> None: ...
    def key_down(self, *_: Any, **__: Any) -> None: ...
    def key_up(self, *_: Any, **__: Any) -> None: ...
    def hotkey(self, *_: Any, **__: Any) -> None: ...
    def type_text(self, *_: Any, **__: Any) -> None: ...


class FakeClipboard:
    text = "clipboard"

    def get_text(self) -> str:
        return self.text

    def set_text(self, text: str) -> None:
        self.text = text


class DenyDangerousPolicy:
    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        del arguments
        return name not in {"launch_app", "window_close", "set_clipboard"}


def _context(tmp_path: Path) -> ToolContext:
    root = tmp_path / "files"
    root.mkdir()
    (root / "a.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "templates").mkdir()
    (tmp_path / "diagnostics").mkdir()
    (tmp_path / "screenshots").mkdir()
    return ToolContext(
        backends={
            "capture": FakeCapture(),
            "windows": FakeWindows(),
            "input": FakeInput(),
            "input_registry": HeldInputRegistry(),
            "clipboard": FakeClipboard(),
            "sleep": lambda _seconds: None,
        },
        policy=DenyDangerousPolicy(),
        config={
            "allowed_file_roots": [str(root)],
            "template_dir": str(tmp_path / "templates"),
            "template_roots": str(tmp_path / "templates"),
            "diagnostics_log": str(tmp_path / "diagnostics.jsonl"),
            "diagnostics_output_dir": str(tmp_path / "diagnostics"),
            "screenshot_output_roots": [str(tmp_path / "screenshots")],
            "max_clipboard_text_chars": 100,
        },
    )


def _args(name: str, tmp_path: Path) -> dict[str, Any]:
    root = tmp_path / "files"
    file_path = root / "a.txt"
    png_b64 = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYAAAAAMAASsJTYQAAAAASUVORK5CYII="
    common: dict[str, dict[str, Any]] = {
        "click": {"x": 1, "y": 1},
        "drag": {
            "start_x": 0,
            "start_y": 0,
            "end_x": 1,
            "end_y": 1,
            "hold_before": 0,
            "hold_after": 0,
        },
        "type_text": {"text": "abc"},
        "hotkey": {"keys": ["ctrl", "c"]},
        "scroll": {"x": 1, "y": 1},
        "key_down": {"key": "a"},
        "key_up": {"key": "a"},
        "tap": {"key": "space", "duration_ms": 0},
        "mouse_move_relative": {"dx": 1, "dy": 1},
        "hit_test": {"x": 1, "y": 1},
        "launch_app": {"target": "fake.exe"},
        "window_activate": {"hwnd": 1},
        "window_minimize": {"hwnd": 1},
        "window_restore": {"hwnd": 1},
        "window_maximize": {"hwnd": 1},
        "window_foreground": {"hwnd": 1},
        "window_close": {"hwnd": 1},
        "diagnostics_export_html": {"action_id": "recent"},
        "record_region": {"duration_ms": 0, "interval_ms": 1, "max_frames": 1},
        "save_screenshot": {
            "path": str(tmp_path / "screenshots" / "shot.bin"),
            "return_bytes": False,
        },
        "get_file": {"path": str(file_path)},
        "list_dir": {"glob_or_dir": str(root), "limit": 5},
        "get_files_zip": {"glob": str(root / "*.txt")},
        "sleep": {"seconds": 0},
        "set_clipboard": {"text": "blocked"},
        "uac_respond": {"prompt_id": "expired-test-prompt", "decision": "deny"},
        "wait_for_region_change": {
            "region": {"left": 0, "top": 0, "width": 1, "height": 1},
            "timeout": 0,
            "poll_interval": 0.01,
        },
        "color_probe": {"point": [0, 0]},
        "save_template": {"template_id": "one", "overwrite": True},
        "template_match": {"template_png_b64": png_b64},
        "wait_for_template": {
            "template_png_b64": png_b64,
            "timeout_ms": 0,
            "poll_interval_ms": 1,
        },
        "batch": {"steps": [{"tool": "sleep", "args": {"seconds": 0}}]},
    }
    return common.get(name, {})


def _validate_by_spec(name: str, payload: dict[str, Any]) -> None:
    spec = get_tool_spec(name)
    if spec.output_schema_status == "binary_payload_explicit":
        validate_binary_payload(payload)
    elif spec.output_schema_status == "mcp_image_explicit":
        validate_image_payload(payload)
    else:
        validate_structured_payload(payload)


async def _list_and_call(tmp_path: Path) -> tuple[list[Any], dict[str, dict[str, Any]]]:
    app = create_app(AppConfig(), context=_context(tmp_path))
    async with create_connected_server_and_client_session(
        app, raise_exceptions=True
    ) as session:
        await session.initialize()
        listed = await session.list_tools()
        outputs: dict[str, dict[str, Any]] = {}
        for spec in exposed_specs():
            result = await session.call_tool(spec.name, _args(spec.name, tmp_path))
            assert result.structuredContent is not None, spec.name
            assert result.isError is not True, spec.name
            outputs[spec.name] = result.structuredContent
    return list(listed.tools), outputs


def test_declared_output_schemas_and_structured_content_conform(tmp_path: Path) -> None:
    tools, outputs = asyncio.run(_list_and_call(tmp_path))
    assert len(tools) == 51
    by_name = {tool.name: tool for tool in tools}
    for spec in exposed_specs():
        tool = by_name[spec.name]
        assert tool.outputSchema is not None, spec.name
        properties = tool.outputSchema.get("properties", {})
        if spec.output_schema_status == "binary_payload_explicit":
            assert "payload" in properties, spec.name
        elif spec.output_schema_status == "mcp_image_explicit":
            assert "image" in properties, spec.name
        else:
            assert "text" in properties, spec.name
        _validate_by_spec(spec.name, outputs[spec.name])


def test_file_tool_output_schema_uses_sanitized_envelope_and_binary_payload(
    tmp_path: Path,
) -> None:
    async def run() -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        root = tmp_path / "files"
        root.mkdir()
        file_path = root / "token=SECRET.txt"
        file_bytes = b"binary\x00payload"
        file_path.write_bytes(file_bytes)
        app = create_app(
            AppConfig(),
            context=ToolContext(config={"allowed_file_roots": [str(root)]}),
        )
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            got = await session.call_tool("get_file", {"path": str(file_path)})
            listed = await session.call_tool("list_dir", {"glob_or_dir": str(root)})
            zipped = await session.call_tool("get_files_zip", {"glob": str(root / "*.txt")})
        assert got.structuredContent is not None
        assert listed.structuredContent is not None
        assert zipped.structuredContent is not None
        return got.structuredContent, listed.structuredContent, zipped.structuredContent

    got, listed, zipped = asyncio.run(run())
    for payload in (got, listed, zipped):
        _validate_by_spec(payload["tool"], payload)
        rendered = json.dumps(payload, default=str)
        assert "token=SECRET" not in rendered
    assert got["data"]["data_base64"] == base64.b64encode(b"binary\x00payload").decode("ascii")
    assert got["payload"]["data"] == got["data"]["data_base64"]
    assert zipped["payload"]["data"] == zipped["data"]["zip_base64"]


def test_list_dir_default_deny_conforms_to_structured_output_schema(
    tmp_path: Path,
) -> None:
    async def run() -> Any:
        app = create_app(AppConfig(), context=ToolContext())
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            return await session.call_tool(
                "list_dir", {"glob_or_dir": str(tmp_path)}
            )

    result = asyncio.run(run())
    assert result.isError is not True
    assert result.structuredContent is not None
    payload = validate_structured_payload(result.structuredContent)
    assert payload.status == "error"
    assert payload.error == "allowed_roots_required"


def test_screenshot_returns_image_content_and_structured_metadata(
    tmp_path: Path,
) -> None:
    async def run() -> tuple[str, dict[str, Any]]:
        app = create_app(AppConfig(), context=_context(tmp_path))
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            result = await session.call_tool("screenshot", {})
        assert result.structuredContent is not None
        assert result.content[0].type == "image"
        return result.content[0].type, result.structuredContent

    content_type, payload = asyncio.run(run())
    assert content_type == "image"
    assert validate_image_payload(payload).tool == "screenshot"
    metadata = payload["data"]
    assert {
        "requested_backend",
        "selected_backend",
        "fallback_used",
        "topology_generation",
        "topology_fingerprint",
    } <= metadata.keys()
    assert set(metadata).issuperset({"backend", "width", "height", "stride", "pixel_format", "bytes", "media_type"})
    assert not {"path", "device", "exception", "ocr_text", "clipboard_text"} & metadata.keys()


def test_backend_unavailable_paths_are_typed_without_traceback() -> None:
    async def run() -> dict[str, dict[str, Any]]:
        app = create_app()
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            outputs = {}
            calls: dict[str, dict[str, Any]] = {
                "capture_diagnostics": {},
                "record_region": {"duration_ms": 0},
                "save_screenshot": {},
                "wait_for_region_change": {
                    "region": {"left": 0, "top": 0, "width": 1, "height": 1},
                    "timeout": 0,
                },
            }
            for name, args in calls.items():
                result = await session.call_tool(name, args)
                assert result.structuredContent is not None, name
                assert result.isError is not True, name
                outputs[name] = result.structuredContent
        return outputs

    outputs = asyncio.run(run())
    for name, payload in outputs.items():
        assert payload["status"] in {"error", "unavailable"}, name
        assert payload["tool"] == name
        assert "Traceback" not in payload["text"]


def test_unavailable_capture_metadata_never_carries_desktop_or_sidecar_details() -> None:
    app = create_app()

    async def run() -> dict[str, Any]:
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            result = await session.call_tool("screenshot", {"backend": "native"})
        assert result.structuredContent is not None
        return result.structuredContent

    payload = asyncio.run(run())
    assert payload["status"] == "unavailable"
    rendered = json.dumps(payload).casefold()
    assert "traceback" not in rendered
    assert "sidecar diagnostics" not in rendered
    assert "/users/" not in rendered


def test_file_backed_outputs_require_configured_roots(tmp_path: Path) -> None:
    async def run() -> dict[str, dict[str, Any]]:
        app = create_app(
            AppConfig(), context=ToolContext(backends={"capture": FakeCapture()})
        )
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            calls = {
                "save_screenshot": {"path": str(tmp_path / "shot.bin")},
                "save_template": {"template_id": "x"},
                "diagnostics_export_html": {"action_id": "x"},
                "diagnostics_bundle": {},
            }
            outputs = {}
            for name, args in calls.items():
                result = await session.call_tool(name, args)
                assert result.structuredContent is not None, name
                outputs[name] = result.structuredContent
        return outputs

    outputs = asyncio.run(run())
    assert outputs["save_screenshot"]["error"] == "output_roots_required"
    assert outputs["save_template"]["error"] == "PermissionError"
    assert outputs["diagnostics_export_html"]["error"] == "PermissionError"
    assert outputs["diagnostics_bundle"]["error"] == "PermissionError"


class _RecordingInput:
    """Count-aware input fake recording each engine-delivered operation."""

    name = "fake-input"

    unicode_available = True

    def __init__(self, *, delivery_error: ActionDeliveryError | None = None, fail_key_up: bool = False) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.delivery_error = delivery_error
        self.fail_key_up = fail_key_up

    def click(self, x: int | None = None, y: int | None = None, *, clicks: int = 1, interval: float = 0.0, button: str = "left") -> None:
        self.calls.append((x, y, clicks, interval, button))

    def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
        self.calls.append(("move_to", x, y, duration))

    def move_rel(self, dx: int, dy: int, duration: float = 0.0) -> None:
        self.calls.append(("move_rel", dx, dy, duration))

    def mouse_down(self, x: int | None = None, y: int | None = None, *, button: str = "left") -> None:
        self.calls.append(("mouse_down", x, y, button))

    def mouse_up(self, x: int | None = None, y: int | None = None, *, button: str = "left") -> None:
        self.calls.append(("mouse_up", x, y, button))

    def scroll(self, amount: int, x: int | None = None, y: int | None = None) -> None:
        self.calls.append(("scroll", amount, x, y))

    def key_down(self, key: str) -> None:
        self.calls.append(("key_down", key))

    def key_up(self, key: str) -> None:
        self.calls.append(("key_up", key))
        if self.fail_key_up:
            raise RuntimeError("release failed")

    def hotkey(self, *keys: str) -> None:
        self.calls.append(("hotkey", *keys))

    def type_text(self, text: str) -> None:
        self.calls.append(("type_text", text))
        if self.delivery_error is not None:
            raise self.delivery_error


class _UnicodeUnavailableInput(_RecordingInput):
    """Count-aware fake that proves unavailable Unicode is not silently typed."""

    unicode_available = False


def _fake_single_monitor_topology() -> dict[str, Any]:
    return {
        "virtual": {"left": 0, "top": 0, "width": 800, "height": 600},
        "monitors": [
            {
                "bounds": (0, 0, 800, 600),
                "dpi_x": 96,
                "dpi_y": 96,
                "primary": True,
                "device": "FAKE0",
            }
        ],
    }


def _click_engine_context(*, registry: HeldInputRegistry, input_backend: _RecordingInput, verification_matches: bool = True) -> ToolContext:
    topology = DisplayTopologyService(enumerate_fn=_fake_single_monitor_topology)
    resolver = CoordinateResolver()
    target_guard = TargetGuard(
        active_window_fn=lambda: {"title": "Fake"},
        hit_test_fn=lambda x, y: {"window": {"title": "Fake"}, "root_window": {"title": "Fake"}},
    )
    engine = VerifiedActionEngine(
        topology=topology,
        resolver=resolver,
        target_guard=target_guard,
        registry=registry,
        verify_fn=lambda before, after, condition: {"matched": verification_matches},
    )
    return ToolContext(
        backends={
            "input": input_backend,
            "action_engine": engine,
            "display_topology": topology,
            "target_guard": target_guard,
        }
    )


def test_click_delegates_to_verified_action_engine_end_to_end() -> None:
    registry = HeldInputRegistry()
    input_backend = _RecordingInput()
    ctx = _click_engine_context(registry=registry, input_backend=input_backend)

    result = tool_handlers(ctx)["click"](x=100, y=100)

    assert result.data["status"] == "clicked"
    assert len(input_backend.calls) == 1
    assert input_backend.calls[0][:2] == (100, 100)
    held = registry.snapshot()
    assert held["counts"] == {"keys": 0, "buttons": 0}
    assert "timing" in result.data
    assert result.data["timing"]["total_ms"] >= 0
    assert "evidence" in result.data
    validate_structured_payload(result.model_dump())


def test_click_fallback_path_omits_optional_engine_fields_when_no_engine_injected() -> None:
    input_backend = _RecordingInput()
    ctx = ToolContext(backends={"input": input_backend})

    result = tool_handlers(ctx)["click"](x=1, y=1)

    assert result.data["status"] == "clicked"
    assert "evidence" not in result.data
    assert "topology" not in result.data
    assert "timing" not in result.data
    validate_structured_payload(result.model_dump())


def test_click_output_schema_unchanged_by_engine_evidence_fields() -> None:
    spec = get_tool_spec("click")
    assert spec.output_schema_status not in {"binary_payload_explicit", "mcp_image_explicit"}
    assert set(TOOL_RESULT_OUTPUT_SCHEMA["properties"]) == {
        "status",
        "tool",
        "text",
        "data",
        "error",
        "compatibility",
    }


def test_all_migrated_input_handlers_use_real_engine_and_keep_typed_text_private() -> None:
    registry = HeldInputRegistry()
    input_backend = _RecordingInput()
    ctx = _click_engine_context(registry=registry, input_backend=input_backend)
    handlers = tool_handlers(ctx)
    private_text = "synthetic-private-value"

    results = [
        handlers["click"](),
        handlers["drag"](10, 10, 20, 20, hold_before=0, hold_after=0, move_steps=2),
        handlers["type_text"](private_text, clear_first=True),
        handlers["hotkey"](["ctrl", "c"]),
        handlers["scroll"](10, 10),
        handlers["key_down"]("a"),
        handlers["key_up"]("a"),
        handlers["tap"]("space"),
        handlers["mouse_move_relative"](1, -1),
    ]

    assert len(results) == 9
    assert any(call[0] == "move_rel" for call in input_backend.calls)
    for result in results:
        assert result.compatibility["legacy_json_text"] is True
        assert "timing" in result.data
        assert "evidence" in result.data
        assert private_text not in json.dumps(result.data)
        validate_structured_payload(result.model_dump())


def test_engine_input_failures_preserve_the_legacy_envelope_with_bounded_receipts() -> None:
    partial = ActionDeliveryError("INPUT_PARTIAL", requested=4, inserted=2, stage="unicode")
    partial_context = _click_engine_context(registry=HeldInputRegistry(), input_backend=_RecordingInput(delivery_error=partial))
    partial_result = tool_handlers(partial_context)["type_text"]("synthetic-private-value")
    assert partial_result.data["status"] == "INPUT_PARTIAL"
    assert partial_result.error == "input_partial"
    assert partial_result.data["evidence"]["delivery"] == {"requested": 4, "inserted": 2, "stage": "unicode"}

    blocked = ActionDeliveryError("INPUT_BLOCKED_OR_UIPI", requested=2, inserted=0, stage="unicode")
    blocked_context = _click_engine_context(registry=HeldInputRegistry(), input_backend=_RecordingInput(delivery_error=blocked))
    blocked_result = tool_handlers(blocked_context)["type_text"]("synthetic-private-value")
    assert blocked_result.data["status"] == "INPUT_BLOCKED_OR_UIPI"
    assert blocked_result.error == "input_blocked_or_uipi"

    cleanup_context = _click_engine_context(registry=HeldInputRegistry(), input_backend=_RecordingInput(fail_key_up=True))
    cleanup_result = tool_handlers(cleanup_context)["key_down"]("a")
    assert cleanup_result.data["status"] == "key_down"
    assert cleanup_result.error is None

    target_context = _click_engine_context(registry=HeldInputRegistry(), input_backend=_RecordingInput())
    target_result = tool_handlers(target_context)["click"](x=100, y=100, expected_window="Other", fail_on_mismatch=True)
    assert target_result.status == "policy_denied"
    assert target_result.data["status"] == "TARGET_MISMATCH"

    verification_context = _click_engine_context(registry=HeldInputRegistry(), input_backend=_RecordingInput(), verification_matches=False)
    verification_result = tool_handlers(verification_context)["click"](
        x=100,
        y=100,
        verify_region={"left": 76, "top": 76, "width": 48, "height": 48},
    )
    assert verification_result.data["status"] == "VERIFICATION_FAILED"
    assert verification_result.error == "verification_failed"
    for result in (partial_result, blocked_result, cleanup_result, target_result, verification_result):
        assert "synthetic-private-value" not in json.dumps(result.data)
        validate_structured_payload(result.model_dump())


def test_generic_drag_failure_preserves_completed_counts_and_failed_cleanup() -> None:
    class GenericDragFailure(_RecordingInput):
        def move_to(self, x: int, y: int, duration: float = 0.0) -> None:
            super().move_to(x, y, duration)
            if sum(call[0] == "move_to" for call in self.calls) == 2:
                raise RuntimeError("drag delivery failed")

        def mouse_up(
            self,
            x: int | None = None,
            y: int | None = None,
            *,
            button: str = "left",
        ) -> None:
            super().mouse_up(x, y, button=button)
            raise RuntimeError("drag cleanup failed")

    registry = HeldInputRegistry()
    backend = GenericDragFailure()
    ctx = _click_engine_context(registry=registry, input_backend=backend)

    result = tool_handlers(ctx)["drag"](
        10,
        10,
        20,
        20,
        hold_before=0,
        hold_after=0,
        move_steps=1,
    )

    assert result.error == "input_backend_error"
    assert result.data["action_receipt"] == {
        "status": "INPUT_BACKEND_ERROR",
        "cadence": {},
        "cleanup": {
            "owner_scope": "action",
            "status": "partial",
            "attempted_count": 1,
            "released_count": 0,
            "remaining_count": 1,
        },
        "delivery": {"requested": 2, "inserted": 2, "stage": "drag"},
    }
    assert result.data["held_inputs"]["counts"] == {"keys": 0, "buttons": 1}
    assert result.data["cleanup"] == result.data["action_receipt"]["cleanup"]
    assert result.data["release_errors"] == [
        {"kind": "button", "name": "left", "error": "RuntimeError"}
    ]


def test_generic_text_failure_preserves_completed_counts_and_failed_cleanup() -> None:
    class GenericTextFailure(_RecordingInput):
        def key_down(self, key: str) -> None:
            super().key_down(key)
            if key == "delete":
                raise RuntimeError("text delivery failed")

        def key_up(self, key: str) -> None:
            super().key_up(key)
            if key == "delete":
                raise RuntimeError("text cleanup failed")

    registry = HeldInputRegistry()
    backend = GenericTextFailure()
    ctx = _click_engine_context(registry=registry, input_backend=backend)

    result = tool_handlers(ctx)["type_text"]("private-value", clear_first=True)

    assert result.error == "input_backend_error"
    assert result.data["action_receipt"] == {
        "status": "INPUT_BACKEND_ERROR",
        "cadence": {},
        "cleanup": {
            "owner_scope": "action",
            "status": "partial",
            "attempted_count": 1,
            "released_count": 0,
            "remaining_count": 1,
        },
        "delivery": {"requested": 4, "inserted": 4, "stage": "unicode"},
    }
    assert result.data["held_inputs"]["counts"] == {"keys": 1, "buttons": 0}
    assert result.data["cleanup"] == result.data["action_receipt"]["cleanup"]
    assert result.data["release_errors"] == [
        {"kind": "key", "name": "delete", "error": "RuntimeError"}
    ]
    assert "private-value" not in json.dumps(result.data)


def test_type_text_engine_reports_unicode_unavailable_without_receipt_disclosure() -> None:
    registry = HeldInputRegistry()
    input_backend = _UnicodeUnavailableInput()
    ctx = _click_engine_context(registry=registry, input_backend=input_backend)

    result = tool_handlers(ctx)["type_text"]("synthetic-private-value", clear_first=True)

    assert result.status == "error"
    assert result.error == "backend_unavailable"
    assert result.data["status"] == "BACKEND_UNAVAILABLE"
    assert "synthetic-private-value" not in json.dumps(result.data)
    validate_structured_payload(result.model_dump())
