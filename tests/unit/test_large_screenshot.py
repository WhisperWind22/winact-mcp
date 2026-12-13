from __future__ import annotations

import base64
from dataclasses import replace
import io
from typing import Any

from mcp.types import CallToolResult
from PIL import Image
import pytest

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.tools import observe
from winact_mcp.tools.context import ToolContext


def frame(pixel_format: str = "RGB8") -> CaptureFrame:
    channels = 3 if pixel_format == "RGB8" else 4
    pixel = b"\x11\x22\x33" if channels == 3 else b"\x11\x22\x33\xff"
    return CaptureFrame(
        backend="mss", width=2560, height=1440, stride=2560 * channels,
        pixel_format=pixel_format, data=pixel * (2560 * 1440),
    )


@pytest.mark.parametrize("pixel_format", ["RGB8", "RGBA8", "BGRA8"])
def test_large_raw_frame_returns_bounded_png(pixel_format: str) -> None:
    captured = frame(pixel_format)

    class Capture:
        def capture(self, **kwargs: object) -> CaptureFrame:
            return captured

    result = observe.screenshot(ToolContext(backends={"capture": Capture()}))
    assert isinstance(result, CallToolResult)
    assert result.structuredContent is not None
    assert result.structuredContent["status"] == "ok"
    image = result.content[0]
    assert image.type == "image"
    payload = base64.b64decode(image.data)
    assert image.mimeType == "image/png"
    assert len(payload) <= observe._MAX_BINARY_BYTES
    with Image.open(io.BytesIO(payload)) as decoded:
        assert decoded.size == (2560, 1440)
        assert decoded.getpixel((0, 0)) == (
            (0x33, 0x22, 0x11) if pixel_format == "BGRA8" else (0x11, 0x22, 0x33)
        )


@pytest.mark.parametrize(
    "changes",
    [
        {"width": 16_000_001},
        {"height": -1},
        {"stride": 1},
        {"data": b"short"},
        {"pixel_format": "unknown"},
    ],
)
def test_malformed_large_frame_is_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        observe._png_or_raw_payload(replace(frame(), **changes))


def test_encoded_payload_limit_still_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(observe, "_MAX_BINARY_BYTES", 8)
    with pytest.raises(ValueError, match="payload_too_large"):
        observe._png_or_raw_payload(frame())


def test_padded_bgra_rows_are_decoded() -> None:
    captured = CaptureFrame(
        backend="mss", width=1, height=2, stride=8, pixel_format="BGRA8",
        data=b"\x11\x22\x33\xffPAD!" * 2,
    )
    media_type, payload, _ = observe._png_or_raw_payload(captured)
    assert media_type == "image/png"
    with Image.open(io.BytesIO(payload)) as decoded:
        assert decoded.getpixel((0, 0)) == (0x33, 0x22, 0x11)
        assert decoded.getpixel((0, 1)) == (0x33, 0x22, 0x11)


def test_raw_frame_limit_precedes_copy() -> None:
    class Oversized:
        width = 2560
        height = 1440
        pixel_format = "RGB8"

        @property
        def data(self) -> Oversized:
            return self

        def __len__(self) -> int:
            return observe._MAX_RAW_FRAME_BYTES + 1

        def __bytes__(self) -> bytes:
            raise AssertionError("oversized raw data must not be copied")

    with pytest.raises(ValueError, match="frame_payload_too_large"):
        observe._png_or_raw_payload(Oversized())
