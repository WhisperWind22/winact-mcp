from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image
import pytest

from winact_mcp.config.settings import redact_text
from winact_mcp.core.safe_output import OutputMode, SafeOutputError
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools import automation


@dataclass
class Frame:
    data: bytes
    width: int = 4
    height: int = 4
    stride: int = 12
    pixel_format: str = "RGB8"
    backend: str = "fake"


class Capture:
    name = "fake"
    monitors = [{"left": 0, "top": 0, "width": 4, "height": 4}]

    def __init__(self) -> None:
        self.frames = [self._frame(0), self._frame(255)]
        self.index = 0
        self.calls: list[dict[str, Any]] = []

    def _frame(self, value: int) -> Frame:
        arr = np.full((4, 4, 3), value, dtype=np.uint8)
        arr[1:3, 1:3] = np.array([10, 20, 30], dtype=np.uint8)
        return Frame(arr.tobytes())

    def capture(self, **kwargs: Any) -> Frame:
        self.calls.append(kwargs)
        frame = self.frames[min(self.index, len(self.frames) - 1)]
        self.index += 1
        return frame


def png_b64(array: np.ndarray) -> str:
    buf = io.BytesIO()
    Image.fromarray(array.astype("uint8"), mode="RGB").save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode("ascii")


def ctx(tmp_path: Path | None = None) -> ToolContext:
    config = {"template_dir": str(tmp_path)} if tmp_path else {}
    return ToolContext(backends={"capture": Capture()}, config=config)


def test_screen_sleep_change_color_and_template_tools(tmp_path) -> None:
    c = ctx(tmp_path)
    assert automation.server_info(c).tool == "server_info"
    assert automation.screen_info(c).data["monitors"]
    assert automation.sleep(c, 0).data["slept_seconds"] >= 0
    changed = automation.wait_for_region_change(
        c, {"left": 0, "top": 0, "width": 4, "height": 4}, timeout=0, poll_interval=0.01
    )
    assert changed.data["polls"] >= 1

    c2 = ctx(tmp_path)
    color = automation.color_probe(
        c2, point={"x": 1, "y": 1}, rgb=[10, 20, 30], tolerance=0
    )
    assert color.data["matched"] is True

    template = np.full((2, 2, 3), [10, 20, 30], dtype=np.uint8)
    c3 = ctx(tmp_path)
    saved = automation.save_template(
        c3,
        "button",
        region={"left": 0, "top": 0, "width": 4, "height": 4},
        overwrite=True,
    )
    assert saved.status == "ok"
    c4 = ctx(tmp_path)
    matched = automation.template_match(
        c4, template_png_b64=png_b64(template), threshold=0.9
    )
    assert matched.data["matched"] is True
    c5 = ctx(tmp_path)
    waited = automation.wait_for_template(
        c5, template_png_b64=png_b64(template), timeout_ms=0
    )
    assert waited.data["polls"] == 1


def test_ocr_unavailable_and_batch_contracts(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(
        automation,
        "run_ocr",
        lambda image, backend=None: {
            "available": False,
            "text": None,
            "confidence": None,
            "backend": backend,
            "reason": "none",
        },
    )
    result = automation.ocr_region(ctx(tmp_path))
    assert result.status == "unavailable"

    calls: list[dict[str, Any]] = []

    def fake_tool(**kwargs: Any):
        calls.append(kwargs)
        return automation.sleep(ToolContext(), 0)

    c = ToolContext(backends={"tool_handlers": {"fake": fake_tool}})
    batch = automation.batch(
        c, [{"tool": "fake", "args": {}}], profile="safe", compact=True
    )
    assert batch.status == "ok"
    assert calls == [{"profile": "safe"}]


def test_automation_tool_handlers_cover_all_owned_automation_tools(tmp_path) -> None:
    handlers = automation.tool_handlers(ctx(tmp_path))
    assert set(handlers) == {
        "server_info",
        "screen_info",
        "sleep",
        "batch",
    }


def test_batch_sleep_uses_positive_per_step_cap_with_fake_sleeper(monkeypatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(automation.time, "sleep", lambda seconds: slept.append(seconds))
    result = automation.batch(ToolContext(), [{"tool": "sleep", "args": {"seconds": 50}}], compact=True)
    assert result.data["max_step_seconds"] == 5.0
    assert slept == [5.0]
    step = result.data["steps"][0]["data"]
    assert step["requested_seconds"] == 5.0


def test_batch_exposes_ordered_redacted_child_receipts_and_stops_after_error() -> None:
    calls: list[str] = []

    def completed(**_kwargs: Any):
        calls.append("completed")
        return automation._ok(
            "completed",
            {
                "status": "ok",
                "timing": {"total_ms": 1.0},
                "text": "must-not-leak",
                "clipboard": "must-not-leak",
            },
        )

    def failed(**_kwargs: Any):
        calls.append("failed")
        return automation._error(
            "failed", "input_partial", text="must-not-leak", clipboard="must-not-leak"
        )

    result = automation.batch(
        ToolContext(backends={"tool_handlers": {"completed": completed, "failed": failed}}),
        [
            {"tool": "completed", "args": {}},
            {"tool": "failed", "args": {}},
            {"tool": "completed", "args": {}},
        ],
    )

    assert result.status == "ok"
    assert calls == ["completed", "failed"]
    assert result.data["aggregate_status"] == "error"
    assert [receipt["action_kind"] for receipt in result.data["child_receipts"]] == [
        "completed",
        "failed",
    ]
    assert [receipt["status"] for receipt in result.data["child_receipts"]] == [
        "ok",
        "error",
    ]
    assert "text" not in repr(result.data["child_receipts"])
    assert "clipboard" not in repr(result.data["child_receipts"])


def test_save_template_create_only_denies_existing_regular_before_capture(tmp_path) -> None:
    target = tmp_path / "button.png"
    target.write_bytes(b"existing-template")
    c = ctx(tmp_path)
    capture = c.backends["capture"]
    result = automation.save_template(c, "button", overwrite=False)
    assert result.status == "error"
    assert capture.calls == []
    assert target.read_bytes() == b"existing-template"


def test_save_template_overwrite_preserves_regular_file_compatibility(tmp_path) -> None:
    target = tmp_path / "button.png"
    target.write_bytes(b"existing-template")
    result = automation.save_template(ctx(tmp_path), "button", overwrite=True)
    assert result.status == "ok"
    assert target.is_file() and not target.is_symlink()
    assert target.read_bytes() != b"existing-template"


def test_save_template_overwrite_denies_target_symlink_before_capture_and_encoding(
    tmp_path, monkeypatch
) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-template-sentinel.png"
    outside.write_bytes(b"outside-original")
    target = tmp_path / "button.png"
    try:
        target.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"file symlink unavailable: {exc}")
    c = ctx(tmp_path)
    capture = c.backends["capture"]
    encodes = 0
    original_frame_array = automation._frame_array

    def frame_array_spy(frame):
        nonlocal encodes
        encodes += 1
        return original_frame_array(frame)

    monkeypatch.setattr(automation, "_frame_array", frame_array_spy)
    result = automation.save_template(c, "button", overwrite=True)
    assert result.status == "error"
    assert capture.calls == []
    assert encodes == 0
    assert outside.read_bytes() == b"outside-original"


def test_save_template_create_only_does_not_replace_target_created_during_capture(
    tmp_path,
) -> None:
    target = tmp_path / "button.png"

    class RacingCapture(Capture):
        def capture(self, **kwargs: Any) -> Frame:
            target.write_bytes(b"racer-content")
            return super().capture(**kwargs)

    capture = RacingCapture()
    c = ToolContext(
        backends={"capture": capture}, config={"template_dir": str(tmp_path)}
    )
    result = automation.save_template(c, "button", overwrite=False)
    assert result.status == "error"
    assert target.read_bytes() == b"racer-content"


@pytest.mark.parametrize("published", [True, False])
def test_save_template_reports_partial_publication_without_claiming_prepublication(
    tmp_path, monkeypatch, published: bool
) -> None:
    target = tmp_path / "button.png"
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

    def prepare(root: Path, name: str, mode: OutputMode) -> FailingReservation:
        assert root == tmp_path
        assert name == "button.png"
        assert mode is OutputMode.CREATE_NEW
        return FailingReservation()

    monkeypatch.setattr(automation, "prepare_relative_output", prepare)
    result = automation.save_template(ctx(tmp_path), "button", overwrite=False)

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
