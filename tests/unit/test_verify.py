from __future__ import annotations

import io

import numpy as np
from PIL import Image

from winact_mcp.core.verification import (
    ActionTimer,
    adaptive_settle,
    classify_change,
    color_at,
    color_matches,
    diag_writes_screenshots,
    evaluate_condition,
    normalize_template_id,
    pixel_diff_ratio,
    pixel_diff_ratio_arrays,
    should_retry,
    template_metadata,
    template_score,
)


def png(color: tuple[int, int, int], size: tuple[int, int] = (16, 16)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def test_encoded_and_array_pixel_diffs_preserve_threshold_behavior() -> None:
    assert pixel_diff_ratio(png((20, 20, 20)), png((20, 20, 20))) == 0.0
    assert pixel_diff_ratio(png((20, 20, 20)), png((28, 28, 28))) == 0.0
    before = np.zeros((10, 10, 3), dtype=np.uint8)
    after = before.copy()
    after[:5, :, :] = 255
    assert pixel_diff_ratio_arrays(before, after) == 0.5
    resized = np.zeros((12, 12, 3), dtype=np.uint8)
    assert pixel_diff_ratio_arrays(before, resized) == 0.0
    patterned_before = np.arange(5 * 7 * 3, dtype=np.uint8).reshape(5, 7, 3)
    patterned_after = np.arange(4 * 6 * 3, dtype=np.uint8).reshape(4, 6, 3)
    assert pixel_diff_ratio_arrays(patterned_before, patterned_after) == 0.5


def test_change_classification_and_retry_boundaries() -> None:
    assert classify_change(0.005, change_threshold=0.005) == {
        "changed": False,
        "scene_changed": False,
    }
    assert classify_change(0.5, change_threshold=0.9) == {
        "changed": True,
        "scene_changed": True,
    }
    assert should_retry(changed=False, attempt=3, max_retries=3, verify=True)
    assert not should_retry(changed=False, attempt=4, max_retries=3, verify=True)
    assert not should_retry(changed=True, attempt=1, max_retries=3, verify=True)


def test_action_timer_accumulates_repeated_phases() -> None:
    ticks = iter([0.0, 0.1, 0.2, 0.4, 0.7, 1.0])
    timer = ActionTimer(clock=lambda: next(ticks))
    with timer.phase("input"):
        pass
    with timer.phase("input"):
        pass
    result = timer.as_dict()
    assert result["input_ms"] == 400.0
    assert result["total_ms"] == 1000.0
    assert result["diff_ms"] == 0.0


def test_adaptive_settle_stops_on_first_changed_frame() -> None:
    baseline = object()
    frames = iter([object(), object()])
    times = iter([0.0, 0.01, 0.02, 0.03])
    sleeps: list[float] = []
    ratios = iter([0.0, 0.2])
    result = adaptive_settle(
        baseline=baseline,
        capture_fn=lambda: next(frames),
        poll_interval_ms=10,
        max_settle_ms=100,
        change_threshold=0.01,
        sleep_fn=sleeps.append,
        clock_fn=lambda: next(times),
        diff_fn=lambda _before, _after: next(ratios),
    )
    assert result["changed"] is True
    assert result["settle_polls"] == 2
    assert sleeps == [0.01, 0.01]


def test_color_template_and_condition_results() -> None:
    array = np.zeros((6, 7, 3), dtype=np.uint8)
    array[3:5, 4:6] = np.array([20, 100, 220], dtype=np.uint8)
    template = array[3:5, 4:6].copy()
    assert color_at(array, {"x": 4, "y": 3}) == (20, 100, 220)
    assert color_matches((20, 100, 220), (22, 98, 220), tolerance=3)
    match = template_score(array, template)
    assert abs(match["score"] - 1.0) < 1e-12
    assert match["location"] == {"x": 4, "y": 3}
    present = evaluate_condition(
        "template_present", array=array, template=template, threshold=0.99
    )
    assert present["matched"] is True
    unchanged = evaluate_condition("unchanged", before=array, after=array)
    assert unchanged["matched"] is True
    assert evaluate_condition("unknown")["matched"] is None


def test_template_absence_cannot_be_verified_without_valid_image_and_template() -> None:
    template = np.arange(12, dtype=np.uint8).reshape(2, 2, 3)
    for array, needle in ((None, template), (template, None), (np.zeros((0, 0, 3)), template)):
        result = evaluate_condition("template_absent", array=array, template=needle)
        assert result["matched"] is None


def test_unchanged_cannot_be_verified_without_before_and_after_images() -> None:
    array = np.zeros((2, 2, 3), dtype=np.uint8)
    for before, after in ((None, array), (array, None), (np.zeros((0, 0, 3)), array)):
        result = evaluate_condition("unchanged", before=before, after=after)
        assert result["matched"] is None


def test_template_identifiers_and_metadata_are_stable(tmp_path) -> None:
    with np.testing.assert_raises(ValueError):
        normalize_template_id("../escape")
    data = np.arange(12, dtype=np.uint8).reshape(2, 2, 3)
    first = template_metadata("button", data, png_path=tmp_path / "button.png")
    second = template_metadata("button", data.copy(), png_path=tmp_path / "button.png")
    assert first["sha256"] == second["sha256"]
    assert first["width"] == 2 and first["height"] == 2


def test_diagnostic_screenshot_decision() -> None:
    assert diag_writes_screenshots("debug", mismatch=False, screenshot_mode="never")
    assert not diag_writes_screenshots("minimal", mismatch=True, screenshot_mode="always")
    assert diag_writes_screenshots("normal", mismatch=True, screenshot_mode="mismatch")
