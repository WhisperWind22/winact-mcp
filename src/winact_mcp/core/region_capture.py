"""One synchronized foreground capture; only named crops leave this module."""

from __future__ import annotations

import secrets
import time
from typing import Any

from pydantic import Field

from winact_mcp.backends.capture import MAX_CAPTURE_HEIGHT, MAX_CAPTURE_PIXELS, MAX_CAPTURE_WIDTH
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.state.frames import FrameRefusal, Rectangle


class NamedRegion(Rectangle):
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,48}$")


def capture_regions(target: FrameTarget, hwnd: int, regions: list[NamedRegion]) -> tuple[dict[str, Any], Any]:
    import numpy as np

    if not 1 <= len(regions) <= 16 or len({r.id for r in regions}) != len(regions):
        raise FrameRefusal("invalid_regions")
    left = min(r.left for r in regions)
    top = min(r.top for r in regions)
    bounds = Rectangle(left=left, top=top, width=max(r.left + r.width for r in regions) - left,
                       height=max(r.top + r.height for r in regions) - top)
    width, height = max(r.width for r in regions), sum(r.height for r in regions)
    for w, h in ((bounds.width, bounds.height), (width, height)):
        if w > MAX_CAPTURE_WIDTH or h > MAX_CAPTURE_HEIGHT or w * h > MAX_CAPTURE_PIXELS:
            raise FrameRefusal("regions_too_large")

    started = time.time_ns() // 1_000_000
    frame = target.observe(hwnd, bounds, actionable=False)
    # Zero padding is deliberate: never paste the intervening desktop pixels.
    sheet = frame.pixels if len(regions) == 1 else np.zeros((height, width, 3), dtype=np.uint8)
    entries = []
    offset = 0
    for region in regions:
        x, y = region.left - left, region.top - top
        if len(regions) > 1:
            sheet[offset:offset + region.height, :region.width] = frame.pixels[y:y + region.height, x:x + region.width]
        entries.append({
            "id": region.id, "origin": list(frame.screen((x, y))),
            "window_origin": [region.left, region.top],
            "sheet": {"left": 0, "top": offset, "width": region.width, "height": region.height},
        })
        offset += region.height
    return {
        "capture_id": secrets.token_hex(16), "started_unix_ms": started, "hwnd": hwnd,
        "topology_generation": frame.window.generation, "coordinate_space": "virtual_physical_px",
        "scale": 1, "regions": entries, "actionable": False,
    }, sheet
