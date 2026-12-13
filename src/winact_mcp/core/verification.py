"""Pure verification decisions with lazy optional image dependencies.

Scalar predicates, retry policy, timing, and diagnostic decisions are stdlib
only. Array and image operations load NumPy, Pillow, or OpenCV only when called.
"""

from __future__ import annotations

import hashlib
import io
import re
import time
from collections.abc import Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator

DEFAULT_PIXEL_EPSILON = 16
DEFAULT_SCENE_THRESHOLD = 0.50
DEFAULT_CHANGE_THRESHOLD = 0.005
DEFAULT_COLOR_TOLERANCE = 12.0
DEFAULT_TEMPLATE_THRESHOLD = 0.9

TIMING_PHASES = (
    "target_guard",
    "before_capture",
    "input",
    "post_wait",
    "after_capture",
    "diff",
    "logging",
)
DIAGNOSTIC_LEVELS = ("off", "minimal", "normal", "debug")
VERIFY_CONDITION_KINDS = (
    "changed",
    "unchanged",
    "color",
    "template_present",
    "template_absent",
    "window_state",
)
TEMPLATE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$")


class OptionalDependencyError(RuntimeError):
    """Raised when an explicitly requested image operation lacks its extra."""


def _numpy() -> Any:
    try:
        import numpy
    except ImportError as exc:  # pragma: no cover - exercised in subprocess tests
        raise OptionalDependencyError(
            "NumPy is required for array verification; install the 'ocr' extra "
            "or provide NumPy separately"
        ) from exc
    return numpy


def _pillow_image() -> Any:
    try:
        from PIL import Image
    except ImportError as exc:  # pragma: no cover - exercised in subprocess tests
        raise OptionalDependencyError(
            "Pillow is required to decode image bytes; install the 'ocr' extra"
        ) from exc
    return Image


def _decode_image(data: bytes) -> Any:
    np = _numpy()
    image_type = _pillow_image()
    with image_type.open(io.BytesIO(data)) as image:
        if image.mode != "RGB":
            image = image.convert("RGB")
        return np.asarray(image, dtype=np.uint8)


def pixel_diff_ratio(
    before_png: bytes,
    after_png: bytes,
    *,
    epsilon: int = DEFAULT_PIXEL_EPSILON,
) -> float:
    """Return the changed-pixel fraction for two encoded images.

    Invalid data or unavailable optional image packages return ``0.0`` so a
    missing verifier cannot create a false-positive action success.
    """
    if not before_png or not after_png:
        return 0.0
    try:
        before = _decode_image(before_png)
        after = _decode_image(after_png)
    except (Exception, OptionalDependencyError):
        return 0.0
    return pixel_diff_ratio_arrays(before, after, epsilon=epsilon)


def pixel_diff_ratio_arrays(
    before_rgb: Any,
    after_rgb: Any,
    *,
    epsilon: int = DEFAULT_PIXEL_EPSILON,
) -> float:
    """Return the changed-pixel fraction for two RGB array-like values."""
    if before_rgb is None or after_rgb is None:
        return 0.0
    np = _numpy()
    before = np.asarray(before_rgb)
    after = np.asarray(after_rgb)
    if before.size == 0 or after.size == 0:
        return 0.0
    if before.ndim != 3 or after.ndim != 3 or before.shape[2] < 3 or after.shape[2] < 3:
        raise ValueError("inputs must be non-empty HxWx3 RGB arrays")
    before = before[:, :, :3]
    after = after[:, :, :3]
    if before.shape != after.shape:
        target_h = min(int(before.shape[0]), int(after.shape[0]))
        target_w = min(int(before.shape[1]), int(after.shape[1]))
        if target_h <= 0 or target_w <= 0:
            return 0.0
        before = _resize_rgb(before, target_w, target_h)
        after = _resize_rgb(after, target_w, target_h)
    diff = np.abs(before.astype(np.int16) - after.astype(np.int16))
    changed = diff.max(axis=2) > int(epsilon)
    return float(np.count_nonzero(changed)) / float(changed.size)


def _resize_rgb(array: Any, width: int, height: int) -> Any:
    """Resize an RGB array with deterministic nearest-neighbor sampling."""
    np = _numpy()
    source = np.asarray(array, dtype=np.uint8)
    try:
        image_type = _pillow_image()
    except OptionalDependencyError:
        image_type = None
    if image_type is not None:
        nearest = getattr(image_type, "Resampling", image_type).NEAREST
        resized = image_type.fromarray(source, mode="RGB").resize(
            (width, height), nearest
        )
        return np.asarray(resized, dtype=np.uint8)
    y_indices = np.floor(
        (np.arange(height, dtype=np.float64) + 0.5) * source.shape[0] / height
    ).astype(int)
    x_indices = np.floor(
        (np.arange(width, dtype=np.float64) + 0.5) * source.shape[1] / width
    ).astype(int)
    y_indices = np.minimum(y_indices, source.shape[0] - 1)
    x_indices = np.minimum(x_indices, source.shape[1] - 1)
    return source[y_indices][:, x_indices]


def is_changed(ratio: float, threshold: float) -> bool:
    """Return whether ``ratio`` strictly exceeds ``threshold``."""
    return float(ratio) > float(threshold)


def classify_change(
    ratio: float,
    *,
    change_threshold: float,
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
) -> dict[str, bool]:
    """Classify a diff ratio as ordinary change and/or scene transition."""
    scene_changed = float(ratio) >= float(scene_threshold)
    changed = scene_changed or float(ratio) > float(change_threshold)
    return {"changed": changed, "scene_changed": scene_changed}


def should_retry(
    *,
    changed: bool,
    attempt: int,
    max_retries: int,
    verify: bool,
) -> bool:
    """Return whether a failed verification has another retry available."""
    return bool(verify) and not bool(changed) and int(attempt) <= int(max_retries)


class ActionTimer:
    """Accumulate monotonic action phase durations in milliseconds."""

    __slots__ = ("_clock", "_start", "_acc")

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._start = clock()
        self._acc: dict[str, float] = {phase: 0.0 for phase in TIMING_PHASES}

    @contextmanager
    def phase(self, name: str) -> Iterator[None]:
        """Measure and accumulate one named phase."""
        started = self._clock()
        try:
            yield
        finally:
            elapsed = (self._clock() - started) * 1000.0
            self._acc[name] = self._acc.get(name, 0.0) + elapsed

    def add(self, name: str, ms: float) -> None:
        """Add an externally measured duration to a phase."""
        self._acc[name] = self._acc.get(name, 0.0) + float(ms)

    def as_dict(self) -> dict[str, float]:
        """Return all canonical phases plus total elapsed wall-clock time."""
        result = {
            f"{phase}_ms": round(self._acc.get(phase, 0.0), 3)
            for phase in TIMING_PHASES
        }
        result["total_ms"] = round((self._clock() - self._start) * 1000.0, 3)
        return result


def adaptive_settle(
    *,
    baseline: Any,
    capture_fn: Callable[[], Any],
    poll_interval_ms: int,
    max_settle_ms: int,
    change_threshold: float,
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
    epsilon: int = DEFAULT_PIXEL_EPSILON,
    sleep_fn: Callable[[float], None] = time.sleep,
    clock_fn: Callable[[], float] = time.monotonic,
    diff_fn: Callable[[Any, Any], float] | None = None,
) -> dict[str, Any]:
    """Poll until a frame changes or the settle deadline is reached."""
    if diff_fn is None:
        def diff_fn(before: Any, after: Any) -> float:
            return pixel_diff_ratio_arrays(before, after, epsilon=epsilon)
    started = clock_fn()
    polls = 0
    diff_ratio = 0.0
    verdict = {"changed": False, "scene_changed": False}
    after = baseline
    poll_seconds = max(0.0, int(poll_interval_ms) / 1000.0)
    deadline_ms = max(0, int(max_settle_ms))
    while True:
        sleep_fn(poll_seconds)
        polls += 1
        frame = capture_fn()
        if frame is not None:
            after = frame
            diff_ratio = float(diff_fn(baseline, frame))
            verdict = classify_change(
                diff_ratio,
                change_threshold=change_threshold,
                scene_threshold=scene_threshold,
            )
            if verdict["changed"]:
                break
        if (clock_fn() - started) * 1000.0 >= deadline_ms:
            break
    return {
        "changed": verdict["changed"],
        "scene_changed": verdict["scene_changed"],
        "diff_ratio": diff_ratio,
        "after": after,
        "settle_polls": polls,
        "settle_elapsed_ms": round((clock_fn() - started) * 1000.0, 3),
    }


def resolve_diagnostic_level(value: Any, default: str = "normal") -> str:
    """Normalize a diagnostic level, falling back to ``default``."""
    if value is None:
        return default
    level = str(value).strip().lower()
    return level if level in DIAGNOSTIC_LEVELS else default


def diag_is_minimal(level: str) -> bool:
    """Return whether rich diagnostic capture is disabled."""
    return resolve_diagnostic_level(level) in {"off", "minimal"}


def diag_writes_screenshots(
    level: str,
    *,
    mismatch: bool,
    screenshot_mode: str,
) -> bool:
    """Return whether before/after screenshots should be written."""
    normalized = resolve_diagnostic_level(level)
    if normalized == "debug":
        return True
    if normalized in {"off", "minimal"}:
        return False
    mode = str(screenshot_mode or "").strip().lower()
    return mode == "always" or (mode == "mismatch" and bool(mismatch))


def normalize_template_id(template_id: str) -> str:
    """Validate a stable, path-free template identifier."""
    normalized = str(template_id or "").strip()
    if not normalized:
        raise ValueError("template_id is required")
    if not TEMPLATE_ID_RE.fullmatch(normalized):
        raise ValueError("template_id must match [A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
    if ".." in normalized or "/" in normalized or "\\" in normalized:
        raise ValueError("template_id must not contain path separators or '..'")
    return normalized


def template_registry_paths(root: Any, template_id: str) -> dict[str, Any]:
    """Return canonical image and metadata paths under ``root``."""
    normalized = normalize_template_id(template_id)
    base = Path(root)
    return {
        "id": normalized,
        "png": base / f"{normalized}.png",
        "json": base / f"{normalized}.json",
    }


def template_metadata(
    template_id: str,
    array: Any,
    *,
    png_path: Any,
    region: Any = None,
    target: Any = None,
    capture_backend: str | None = None,
    created_at: str | None = None,
) -> dict[str, Any]:
    """Build deterministic metadata for a template image array."""
    np = _numpy()
    normalized = normalize_template_id(template_id)
    data = np.asarray(array)
    height = int(data.shape[0]) if data.ndim >= 2 else 0
    width = int(data.shape[1]) if data.ndim >= 2 else 0
    digest = hashlib.sha256(np.ascontiguousarray(data).tobytes()).hexdigest()
    return {
        "id": normalized,
        "path": str(png_path),
        "width": width,
        "height": height,
        "sha256_12": digest[:12],
        "sha256": digest,
        "region": region,
        "target": target,
        "capture_backend": capture_backend,
        "created_at": created_at,
    }


def _as_point_xy(point: Any) -> tuple[int, int]:
    if point is None:
        raise ValueError("point is required")
    if isinstance(point, dict):
        return int(point["x"]), int(point["y"])
    x, y = point
    return int(x), int(y)


def color_at(array: Any, point: Any) -> tuple[int, int, int]:
    """Sample an RGB array at a clamped ``(x, y)`` point."""
    np = _numpy()
    data = np.asarray(array)
    if data.ndim != 3 or data.shape[2] < 3 or data.size == 0:
        raise ValueError("array must be a non-empty HxWx3 RGB array")
    x, y = _as_point_xy(point)
    height, width = int(data.shape[0]), int(data.shape[1])
    pixel = data[min(max(0, y), height - 1), min(max(0, x), width - 1)]
    return int(pixel[0]), int(pixel[1]), int(pixel[2])


def color_distance(rgb: Any, target_rgb: Any) -> float:
    """Return Euclidean distance between two RGB triples."""
    np = _numpy()
    left = np.asarray(rgb, dtype=np.float64).reshape(-1)[:3]
    right = np.asarray(target_rgb, dtype=np.float64).reshape(-1)[:3]
    if left.size != 3 or right.size != 3:
        raise ValueError("rgb values must contain three channels")
    return float(np.sqrt(np.sum((left - right) ** 2)))


def color_matches(
    rgb: Any,
    target_rgb: Any,
    tolerance: float = DEFAULT_COLOR_TOLERANCE,
    *,
    metric: str = "euclidean",
) -> bool:
    """Return whether RGB values match under a documented distance metric."""
    np = _numpy()
    left = np.asarray(rgb, dtype=np.float64).reshape(-1)[:3]
    right = np.asarray(target_rgb, dtype=np.float64).reshape(-1)[:3]
    if left.size != 3 or right.size != 3:
        raise ValueError("rgb values must contain three channels")
    if metric == "per_channel":
        return bool(np.all(np.abs(left - right) <= float(tolerance)))
    if metric != "euclidean":
        raise ValueError(f"unknown color metric: {metric}")
    return color_distance(left, right) <= float(tolerance)


def _template_score_opencv(haystack: Any, needle: Any) -> dict[str, Any] | None:
    try:
        import cv2  # type: ignore[import-not-found]
        np = _numpy()
    except (ImportError, OptionalDependencyError):
        return None
    try:
        result = cv2.matchTemplate(
            haystack.astype(np.float32), needle.astype(np.float32), cv2.TM_CCOEFF_NORMED
        )
        _, maximum, _, location = cv2.minMaxLoc(result)
        return {
            "score": max(0.0, min(1.0, float(maximum))),
            "location": {"x": int(location[0]), "y": int(location[1])},
        }
    except Exception:
        return None


def _box_sum(image: Any, template_height: int, template_width: int) -> Any:
    np = _numpy()
    height, width = image.shape
    integral = np.zeros((height + 1, width + 1), dtype=np.float64)
    integral[1:, 1:] = np.cumsum(np.cumsum(image, axis=0), axis=1)
    return (
        integral[template_height:, template_width:]
        - integral[:-template_height, template_width:]
        - integral[template_height:, :-template_width]
        + integral[:-template_height, :-template_width]
    )


def _template_score_fft(haystack: Any, needle: Any) -> dict[str, Any]:
    np = _numpy()
    haystack_float = haystack.astype(np.float64)
    needle_float = needle.astype(np.float64)
    haystack_height, haystack_width = haystack.shape[:2]
    template_height, template_width = needle.shape[:2]
    elements = template_height * template_width * 3
    centered = needle_float - needle_float.mean()
    template_norm = float(np.sqrt(np.sum(centered * centered)))
    valid_height = haystack_height - template_height + 1
    valid_width = haystack_width - template_width + 1
    numerator = np.zeros((valid_height, valid_width), dtype=np.float64)
    local_sum = np.zeros_like(numerator)
    local_square_sum = np.zeros_like(numerator)
    for channel_index in range(3):
        channel = haystack_float[:, :, channel_index]
        image_fft = np.fft.rfft2(channel, s=(haystack_height, haystack_width))
        kernel_fft = np.fft.rfft2(
            centered[:, :, channel_index], s=(haystack_height, haystack_width)
        )
        correlation = np.fft.irfft2(
            image_fft * np.conj(kernel_fft), s=(haystack_height, haystack_width)
        )
        numerator += correlation[:valid_height, :valid_width]
        local_sum += _box_sum(channel, template_height, template_width)
        local_square_sum += _box_sum(channel * channel, template_height, template_width)
    patch_variance = np.maximum(
        local_square_sum - (local_sum**2) / elements, 0.0
    )
    denominator = np.sqrt(patch_variance) * template_norm
    scores = np.zeros((valid_height, valid_width), dtype=np.float64)
    nonzero = denominator > 0.0
    scores[nonzero] = numerator[nonzero] / denominator[nonzero]
    if template_norm == 0.0:
        value = float(needle_float.flat[0])
        exact_flat = (
            (~nonzero)
            & (patch_variance <= 0.0)
            & (np.abs(local_sum - elements * value) <= 1e-6)
        )
        scores[exact_flat] = 1.0
    index = int(np.argmax(scores))
    y, x = divmod(index, valid_width)
    return {
        "score": max(0.0, min(1.0, float(scores[y, x]))),
        "location": {"x": int(x), "y": int(y)},
    }


def template_score(
    haystack_rgb: Any,
    needle_rgb: Any,
    *,
    use_opencv: bool = False,
) -> dict[str, Any]:
    """Return the best normalized correlation score and top-left location."""
    np = _numpy()
    haystack = np.asarray(haystack_rgb)
    needle = np.asarray(needle_rgb)
    if (
        haystack.ndim != 3
        or needle.ndim != 3
        or haystack.shape[2] < 3
        or needle.shape[2] < 3
        or haystack.size == 0
        or needle.size == 0
    ):
        return {"score": 0.0, "location": None}
    haystack = haystack[:, :, :3]
    needle = needle[:, :, :3]
    if needle.shape[0] > haystack.shape[0] or needle.shape[1] > haystack.shape[1]:
        return {"score": 0.0, "location": None}
    if use_opencv:
        result = _template_score_opencv(haystack, needle)
        if result is not None:
            return result
    return _template_score_fft(haystack, needle)


def _window_state_condition(
    operation: str | None, hwnd: int | None, after: Any
) -> dict[str, Any]:
    """Check the requested target's observed state, not merely a state change."""
    expected_states = {
        "foreground": {"exists": True, "visible": True, "minimized": False, "foreground": True},
        "minimize": {"exists": True, "minimized": True},
        # Windows can restore a minimized window to its previous maximized state.
        "restore": {"exists": True, "visible": True, "minimized": False},
        "maximize": {"exists": True, "visible": True, "minimized": False, "maximized": True},
        "close": {"exists": False},
    }
    verdict: dict[str, Any] = {"kind": "window_state", "matched": None}
    if not isinstance(operation, str) or operation not in expected_states:
        return {**verdict, "error": "unknown_window_operation"}
    verdict["operation"] = operation
    if type(hwnd) is not int or hwnd <= 0:
        return {**verdict, "error": "invalid_window_target"}
    if not isinstance(after, Mapping) or type(after.get("hwnd")) is not int:
        return {**verdict, "error": "window_state_unavailable"}
    if after["hwnd"] != hwnd:
        return {**verdict, "matched": False, "error": "window_target_mismatch"}
    expected = expected_states[operation]
    mismatched = [
        key for key, value in expected.items()
        if isinstance(after.get(key), bool) and after[key] is not value
    ]
    if mismatched:
        return {**verdict, "matched": False, "mismatched": mismatched}
    missing = [key for key in expected if not isinstance(after.get(key), bool)]
    if missing:
        return {**verdict, "error": "window_state_unavailable", "missing": missing}
    return {**verdict, "matched": True}


def evaluate_condition(
    kind: str,
    *,
    before: Any = None,
    after: Any = None,
    array: Any = None,
    point: Any = None,
    rgb: Any = None,
    tolerance: float = DEFAULT_COLOR_TOLERANCE,
    color_metric: str = "euclidean",
    template: Any = None,
    threshold: float = DEFAULT_TEMPLATE_THRESHOLD,
    change_threshold: float = DEFAULT_CHANGE_THRESHOLD,
    scene_threshold: float = DEFAULT_SCENE_THRESHOLD,
    epsilon: int = DEFAULT_PIXEL_EPSILON,
    use_opencv: bool = False,
    operation: str | None = None,
    hwnd: int | None = None,
) -> dict[str, Any]:
    """Evaluate one deterministic verification predicate."""
    if kind == "launch":
        return {"kind": kind, "matched": None, "error": "launch_postcondition_unavailable"}
    if kind == "window_state":
        return _window_state_condition(operation, hwnd, after)
    if kind in {"changed", "unchanged"}:
        if (
            before is None or after is None
            or _numpy().asarray(before).size == 0
            or _numpy().asarray(after).size == 0
        ):
            return {"kind": kind, "matched": None, "error": "verification_input_unavailable"}
        ratio = pixel_diff_ratio_arrays(before, after, epsilon=epsilon)
        verdict = classify_change(
            ratio,
            change_threshold=change_threshold,
            scene_threshold=scene_threshold,
        )
        matched = verdict["changed"] if kind == "changed" else not verdict["changed"]
        return {
            "kind": kind,
            "matched": bool(matched),
            "diff_ratio": ratio,
            "scene_changed": bool(verdict["scene_changed"]),
        }
    if kind == "color":
        np = _numpy()
        data = np.asarray(array)
        if data.ndim != 3 or data.shape[2] < 3 or data.size == 0:
            raise ValueError("array must be a non-empty HxWx3 RGB array")
        sampled = color_at(data, point) if point is not None else tuple(
            int(round(float(value)))
            for value in data.reshape(-1, data.shape[-1])[:, :3]
            .astype(np.float64)
            .mean(axis=0)
        )
        distance = color_distance(sampled, rgb)
        matched = color_matches(sampled, rgb, tolerance, metric=color_metric)
        return {
            "kind": "color",
            "matched": bool(matched),
            "sampled_rgb": [int(channel) for channel in sampled],
            "distance": round(distance, 4),
            "tolerance": float(tolerance),
        }
    if kind in {"template_present", "template_absent"}:
        result = template_score(array, template, use_opencv=use_opencv)
        if result["location"] is None:
            return {"kind": kind, "matched": None, "error": "verification_input_unavailable"}
        present = result["score"] >= float(threshold)
        return {
            "kind": kind,
            "matched": bool(present if kind == "template_present" else not present),
            "score": round(float(result["score"]), 4),
            "location": result["location"],
            "threshold": float(threshold),
        }
    return {"kind": kind, "matched": None, "error": f"unknown_kind:{kind}"}


__all__ = [
    "ActionTimer",
    "DEFAULT_CHANGE_THRESHOLD",
    "DEFAULT_COLOR_TOLERANCE",
    "DEFAULT_PIXEL_EPSILON",
    "DEFAULT_SCENE_THRESHOLD",
    "DEFAULT_TEMPLATE_THRESHOLD",
    "DIAGNOSTIC_LEVELS",
    "OptionalDependencyError",
    "TIMING_PHASES",
    "VERIFY_CONDITION_KINDS",
    "adaptive_settle",
    "classify_change",
    "color_at",
    "color_distance",
    "color_matches",
    "diag_is_minimal",
    "diag_writes_screenshots",
    "evaluate_condition",
    "is_changed",
    "normalize_template_id",
    "pixel_diff_ratio",
    "pixel_diff_ratio_arrays",
    "resolve_diagnostic_level",
    "should_retry",
    "template_metadata",
    "template_registry_paths",
    "template_score",
]
