from types import SimpleNamespace

import numpy as np
import pytest

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.region_capture import NamedRegion, capture_regions
from winact_mcp.state.frames import FrameRefusal


def test_one_foreground_capture_exports_only_requested_crops_in_caller_order():
    pixels = np.full((8, 12, 3), 237, dtype=np.uint8)
    pixels[5:7, 9:11] = (1, 2, 3)
    pixels[1:2, 2:5] = (4, 5, 6)
    calls = []

    def capture(scope):
        calls.append(scope)
        x, y = scope.left + 12, scope.top + 4
        crop = pixels[y:y + scope.height, x:x + scope.width]
        return CaptureFrame("mss", scope.width, scope.height, scope.width * 3, "RGB8", crop.tobytes())

    window = dict(hwnd=10, process_id=2, visible=True, title="Private title",
                  rect=dict(left=-12, top=-4, width=12, height=8))
    topology = SimpleNamespace(generation=3, virtual_bounds=(-12, -4, 0, 4))
    target = FrameTarget({"active_window": lambda: window,
                          "display_topology": SimpleNamespace(snapshot=lambda: topology),
                          "windows": SimpleNamespace(cursor_position=lambda: (0, 0))}, capture)
    data, sheet = capture_regions(target, 10, [
        NamedRegion(id="second", left=9, top=5, width=2, height=2),
        NamedRegion(id="first", left=2, top=1, width=3, height=1),
    ])
    assert len(calls) == 1
    assert [(r["id"], r["origin"], r["sheet"]["top"]) for r in data["regions"]] == [
        ("second", [-3, 1], 0), ("first", [-10, -3], 2),
    ]
    assert "frame_id" not in data and "Private title" not in str(data)
    expected = np.zeros((3, 3, 3), dtype=np.uint8)
    expected[:2, :2] = (1, 2, 3)
    expected[2] = (4, 5, 6)
    np.testing.assert_array_equal(sheet, expected)


@pytest.mark.parametrize(("other_id", "offset", "height", "reason"), [
    ("a", 0, 1, "invalid_regions"),
    ("b", 20_000, 1, "regions_too_large"),
    ("b", 0, 9_000, "regions_too_large"),
])
def test_rejects_duplicate_ids_and_oversized_bounds_or_sheet_before_capture(other_id, offset, height, reason):
    target = FrameTarget({}, lambda scope: pytest.fail("unexpected capture"))
    with pytest.raises(FrameRefusal, match=f"^{reason}$"):
        capture_regions(target, 10, [
            NamedRegion(id="a", left=0, top=0, width=1, height=height),
            NamedRegion(id=other_id, left=offset, top=0, width=1, height=height),
        ])
