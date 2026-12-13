from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import subprocess
from typing import cast

from mcp.types import CallToolResult
import pytest

from winact_mcp.config.settings import redact_text
from winact_mcp.core.safe_output import SafeOutputError
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools import observe
from winact_mcp.backends.capture import CaptureBackendUnavailableError, CaptureFrame
from winact_mcp.core.display_topology import DisplayTopologySnapshot, MonitorInfo


@dataclass
class Frame:
    backend: str = "fake"
    width: int = 2
    height: int = 1
    stride: int = 6
    pixel_format: str = "RGB8"
    data: bytes = b"\x00\x00\x00\xff\xff\xff"


class Capture:
    name = "fake"

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def capture(self, **kwargs):
        self.calls.append(kwargs)
        return Frame()

    def diagnostics(self, **kwargs):
        return {
            "status": "ok",
            "recommended": "fake",
            "backends": [{"name": "fake"}],
            "kwargs": kwargs,
        }


def context(output_root=None) -> ToolContext:
    config = {"screenshot_output_roots": [str(output_root)]} if output_root else {}
    return ToolContext(backends={"capture": Capture()}, config=config)


def test_observe_handlers_cover_capture_contracts(tmp_path) -> None:
    ctx = context(tmp_path)
    assert observe.server_info(ctx).data["server_version"] == "0.1.1"
    assert observe.screen_info(ctx).data["monitors"] == []
    shot = cast(
        CallToolResult,
        observe.screenshot(ctx, region={"left": 0, "top": 0, "width": 2, "height": 1}),
    )
    assert shot.structuredContent is not None
    assert shot.structuredContent["status"] == "ok"
    assert shot.structuredContent["image"]["width"] == 2
    diag = observe.capture_diagnostics(ctx, target="desktop")
    assert diag.data["recommended"] == "fake"
    rec = observe.record_region(ctx, duration_ms=0, interval_ms=1, max_frames=5)
    assert rec.data["count"] == 1
    saved = observe.save_screenshot(
        ctx, path=str(tmp_path / "shot.bin"), return_bytes=True
    )
    assert saved.status == "ok"
    assert saved.payload is not None and saved.payload.bytes > 0
    assert (tmp_path / "shot.bin").is_file()


def test_screenshot_uses_explicit_selection_and_one_safe_topology_stamp() -> None:
    class Selector:
        calls: list[dict] = []
        device_path = "C:/private/path"
        ocr_text = "OCR SECRET"
        clipboard_text = "clipboard secret"

        def capture(self, *, requested_backend=None, **kwargs):
            self.calls.append({"requested_backend": requested_backend, **kwargs})
            return CaptureFrame(
                backend="native",
                width=2,
                height=1,
                stride=6,
                pixel_format="RGB8",
                data=b"\x00\x00\x00\xff\xff\xff",
                requested_backend="wgc",
                selected_backend="native",
                fallback_used=False,
            )

    class Topology:
        calls = 0

        def snapshot(self):
            self.calls += 1
            return DisplayTopologySnapshot(
                virtual_bounds=(0, 0, 2, 1),
                monitors=(
                    MonitorInfo(
                        bounds=(0, 0, 2, 1),
                        dpi_x=96,
                        dpi_y=96,
                        is_primary=True,
                        device="C:/private/path",
                    ),
                ),
                generation=7,
                fingerprint="a" * 64,
                collected_at=0.0,
            )

    selector = Selector()
    topology = Topology()
    ctx = ToolContext(
        backends={"capture_selector": selector, "display_topology": topology},
        config={},
    )

    result = cast(CallToolResult, observe.screenshot(ctx, backend="wgc"))
    assert result.structuredContent is not None
    data = result.structuredContent["data"]
    assert data["requested_backend"] == "wgc"
    assert data["selected_backend"] == "native"
    assert data["fallback_used"] is False
    assert data["topology_generation"] == 7
    assert data["topology_fingerprint"] == "a" * 64
    assert selector.calls == [{"requested_backend": "wgc", "region": None, "target": None, "monitor": None}]
    assert topology.calls == 1
    rendered = json.dumps(data)
    for private_value in ("C:/private/path", "OCR SECRET", "clipboard secret", "boom"):
        assert private_value not in rendered


def test_screenshot_returns_stable_sanitized_code_for_explicit_unavailable_backend() -> None:
    class Selector:
        def capture(self, **kwargs):
            raise CaptureBackendUnavailableError()

    result = observe.screenshot(
        ToolContext(backends={"capture_selector": Selector()}), backend="wgc"
    )

    assert result.status == "unavailable"
    assert result.error == "capture_backend_unavailable"
    assert "wgc" not in result.text


def test_capture_diagnostics_uses_selector_for_an_allowed_configured_fallback() -> None:
    class Selector:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def capture(self, **kwargs: object) -> CaptureFrame:
            self.calls.append(kwargs)
            return CaptureFrame(
                backend="mss",
                width=2,
                height=1,
                stride=6,
                pixel_format="RGB8",
                data=b"\0\0\0\xff\xff\xff",
                requested_backend="wgc",
                selected_backend="mss",
                fallback_used=True,
            )

    selector = Selector()
    result = observe.capture_diagnostics(
        ToolContext(backends={"capture_selector": selector}), target="desktop"
    )

    assert result.status == "ok"
    assert result.data["recommended"] == "mss"
    assert selector.calls == [
        {"requested_backend": None, "region": None, "target": "desktop", "monitor": None}
    ]


def test_tool_handlers_are_bound_to_context() -> None:
    handlers = observe.tool_handlers(context())
    assert set(handlers) == {
        "screenshot",
        "capture_diagnostics",
        "record_region",
        "save_screenshot",
        "wait_for_region_change",
        "color_probe",
        "save_template",
        "template_match",
        "wait_for_template",
        "ocr_region",
    }
    shot = cast(CallToolResult, handlers["screenshot"]())
    assert shot.structuredContent is not None
    assert shot.structuredContent["tool"] == "screenshot"


def _make_file_symlink(target: Path, link: Path) -> None:
    try:
        link.symlink_to(target)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"file symlink unavailable: {exc}")


def _make_directory_link(target: Path, link: Path) -> None:
    if os.name != "nt":
        try:
            link.symlink_to(target, target_is_directory=True)
            return
        except (NotImplementedError, OSError) as exc:
            pytest.skip(f"directory symlink unavailable: {exc}")
    result = subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(link), str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        pytest.skip(f"directory junction unavailable: {result.stderr.strip()}")


def test_save_screenshot_denies_existing_target_symlink_before_capture_and_encoding(
    tmp_path, monkeypatch
) -> None:
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside-original")
    target = allowed / "shot.bin"
    _make_file_symlink(outside, target)
    capture = Capture()
    ctx = ToolContext(
        backends={"capture": capture},
        config={"screenshot_output_roots": [str(allowed)]},
    )
    encodes = 0
    original_encode = observe._png_or_raw_payload

    def encode_spy(frame):
        nonlocal encodes
        encodes += 1
        return original_encode(frame)

    monkeypatch.setattr(observe, "_png_or_raw_payload", encode_spy)
    result = observe.save_screenshot(ctx, path=str(target))
    assert result.status == "error"
    assert capture.calls == []
    assert encodes == 0
    assert outside.read_bytes() == b"outside-original"


def test_save_screenshot_preserves_regular_overwrite_compatibility(tmp_path) -> None:
    target = tmp_path / "shot.bin"
    target.write_bytes(b"old-regular-content")
    result = observe.save_screenshot(context(tmp_path), path=str(target))
    assert result.status == "ok"
    assert target.is_file() and not target.is_symlink()
    assert target.read_bytes() != b"old-regular-content"


def test_save_screenshot_denies_linked_parent_before_capture(tmp_path) -> None:
    allowed = tmp_path / "allowed"
    real_parent = allowed / "real"
    real_parent.mkdir(parents=True)
    linked_parent = allowed / "linked"
    _make_directory_link(real_parent, linked_parent)
    capture = Capture()
    ctx = ToolContext(
        backends={"capture": capture},
        config={"screenshot_output_roots": [str(allowed)]},
    )
    result = observe.save_screenshot(ctx, path=str(linked_parent / "shot.bin"))
    assert result.status == "error"
    assert capture.calls == []
    assert not (real_parent / "shot.bin").exists()


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor race regression")
def test_save_screenshot_parent_swap_cannot_redirect_commit(tmp_path) -> None:
    allowed = tmp_path / "allowed"
    requested_parent = allowed / "requested"
    requested_parent.mkdir(parents=True)
    detached_parent = allowed / "detached"
    outside_parent = tmp_path / "outside"
    outside_parent.mkdir()
    sentinel = outside_parent / "shot.bin"
    sentinel.write_bytes(b"outside-original")

    class SwappingCapture(Capture):
        def capture(self, **kwargs):
            requested_parent.rename(detached_parent)
            requested_parent.symlink_to(outside_parent, target_is_directory=True)
            return super().capture(**kwargs)

    ctx = ToolContext(
        backends={"capture": SwappingCapture()},
        config={"screenshot_output_roots": [str(allowed)]},
    )
    observe.save_screenshot(ctx, path=str(requested_parent / "shot.bin"))
    assert sentinel.read_bytes() == b"outside-original"


@pytest.mark.parametrize("published", [True, False])
def test_save_screenshot_reports_partial_publication_only_after_commit(
    tmp_path, monkeypatch, published: bool
) -> None:
    target = tmp_path / "shot.bin"
    committed_bytes = 0

    class FailingReservation:
        target_path = target

        def commit_bytes(self, payload: bytes) -> None:
            nonlocal committed_bytes
            committed_bytes = len(payload)
            if published:
                target.write_bytes(payload)
            raise SafeOutputError("output_cleanup_failed", published=published)

        def abort(self) -> None:
            pass

    monkeypatch.setattr(
        observe, "prepare_absolute_output", lambda *_args, **_kwargs: FailingReservation()
    )
    result = observe.save_screenshot(context(tmp_path), path=str(target))

    assert result.status == "error"
    if published:
        assert target.is_file()
        assert result.error == "output_cleanup_failed"
        assert result.data == {
            "status": "error",
            "error": "output_cleanup_failed",
            "published": True,
            "cleanup_complete": False,
            "path": redact_text(str(target)),
            "bytes": committed_bytes,
        }
    else:
        assert not target.exists()
        assert "path" not in result.data
        assert "bytes" not in result.data
        assert "published" not in result.data
