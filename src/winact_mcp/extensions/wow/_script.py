"""Pure validation and receipt helpers for WoW play_script."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, cast

MAX_SCRIPT_STEPS = 100
MAX_SCRIPT_EXPANDED_STEPS = 250
MAX_NESTING = 8
MAX_TOTAL_MS = 600_000
MAX_STEP_DURATION_MS = 60_000
_MAX_TICK_MS = 60_000
_ALLOWED_OPS = frozenset({
    "click", "move_to", "move_rel", "down", "up", "tap", "sleep",
    "wait_region_change", "assert", "assert_color", "if", "if_else",
    "repeat_until", "stop_all",
})
_CONDITION_KINDS = frozenset({
    "changed", "unchanged", "color", "template_present", "template_absent", "ocr",
})
_BRANCH_KEYS = ("then", "then_steps", "else", "else_steps")


def step_op(step: Mapping[str, Any]) -> str | None:
    """Read the operation, using the legacy tool alias for an absent or empty op."""
    op = step.get("op", "")
    if not isinstance(op, str):
        return None
    if not op:
        op = step.get("tool")
    return op if isinstance(op, str) else None


def condition_from_assert_step(step: dict[str, Any], op: str) -> dict[str, Any]:
    """Normalize assert shorthand to a verification condition dictionary."""
    condition = step.get("condition")
    if isinstance(condition, dict):
        return condition
    return {
        "kind": "color" if op == "assert_color" else "changed",
        **{key: value for key, value in step.items() if key not in {"op", "tool"}},
    }


def _validate_condition(condition: Any) -> str | None:
    if not isinstance(condition, dict):
        return "condition_not_dict"
    kind = condition.get("kind", "changed")
    if not isinstance(kind, str):
        return "condition_kind_not_string"
    if kind not in _CONDITION_KINDS:
        return "condition_unknown_kind"
    if kind in {"changed", "unchanged"} and condition.get("region") is None:
        return f"condition_{kind}_requires_region"
    if kind == "color" and condition.get("rgb") is None:
        return "condition_color_requires_rgb"
    if kind in {"template_present", "template_absent"} and not any(
        condition.get(key) for key in ("template_id", "template_png_path", "template_png_b64")
    ):
        return f"condition_{kind}_requires_template"
    if kind == "ocr" and not any(
        condition.get(key) is not None for key in ("contains", "text", "equals", "regex")
    ):
        return "condition_ocr_requires_text_match"
    return None


def _child_lists(step: Mapping[str, Any], op: str) -> Iterator[list[Any]]:
    keys: tuple[str, ...]
    if op == "repeat_until":
        keys = ("steps",)
    elif op in {"if", "if_else"}:
        keys = _BRANCH_KEYS
    else:
        return
    for key in keys:
        value = step.get(key)
        if isinstance(value, list):
            yield value


def _count_steps(steps: list[Any], depth: int = 0) -> tuple[int, str | None]:
    if depth > MAX_NESTING:
        return 0, "nested_steps_too_deep"
    count = 0
    for step in steps:
        if not isinstance(step, dict):
            return count, "step_not_dict"
        count += 1
        op = step_op(step)
        if op is None or op not in _ALLOWED_OPS:
            return count, "unsafe_or_unknown_op"
        for children in _child_lists(step, op):
            if children:
                child_count, error = _count_steps(children, depth + 1)
                count += child_count
                if error:
                    return count, error
    return count, None


def _validate_step(step: dict[str, Any], op: str) -> str | None:
    if op in {"click", "move_to"} and any(step.get(key) is None for key in ("x", "y")):
        return f"{op}_requires_x_y"
    if op == "move_rel" and any(step.get(key) is None for key in ("dx", "dy")):
        return "move_rel_requires_dx_dy"
    if op in {"down", "up"}:
        has_key = step.get("key") is not None
        has_button = step.get("button") is not None
        if has_key == has_button:
            return f"{op}_requires_one_of_key_or_button"
    if op == "tap" and step.get("key") is None:
        return "tap_requires_key"
    if op == "sleep" and step.get("ms") is None and step.get("duration_ms") is None:
        return "sleep_requires_ms"
    if op == "wait_region_change" and step.get("region") is None:
        return "wait_region_change_requires_region"
    if op in {"assert", "assert_color"}:
        return _validate_condition(condition_from_assert_step(step, op))
    if op == "repeat_until":
        children = step.get("steps")
        if not isinstance(children, list):
            return "repeat_until_requires_steps"
        return _validate_condition(step.get("condition")) or _validate_children(
            children, "repeat_until.steps"
        )
    if op in {"if", "if_else"}:
        error = _validate_condition(step.get("condition"))
        if error:
            return error
        then_steps = step.get("then", step.get("then_steps", []))
        else_steps = step.get("else", step.get("else_steps", []))
        if not isinstance(then_steps, list):
            return "if_requires_then_list"
        if else_steps is not None and not isinstance(else_steps, list):
            return "if_requires_else_list"
        return _validate_children(then_steps, "if.then") or _validate_children(
            else_steps or [], "if.else"
        )
    return None


def _validate_children(children: list[Any], label: str) -> str | None:
    for index, child in enumerate(children):
        error = _validate_step(child, cast(str, step_op(child)))
        if error:
            return f"{label}[{index}]:{error}"
    return None


def _coerce_duration_ms(value: Any, key: str) -> tuple[int, str | None]:
    try:
        duration = int(value)
    except (TypeError, ValueError):
        return 0, f"{key}_invalid"
    if duration < 0:
        return duration, f"{key}_negative"
    if duration > MAX_STEP_DURATION_MS:
        return duration, f"{key}_out_of_bounds"
    return duration, None


def _validate_step_durations(step: Mapping[str, Any], op: str) -> str | None:
    for key in ("ms", "duration_ms", "timeout_ms", "poll_ms", "max_ms"):
        if step.get(key) is not None:
            duration, error = _coerce_duration_ms(step[key], key)
            if error and (duration < 0 or "invalid" in error or key in {"timeout_ms", "poll_ms", "max_ms"}):
                return error
    if op == "sleep" and int(step.get("ms", step.get("duration_ms", 0))) > MAX_STEP_DURATION_MS:
        return "sleep_ms_out_of_bounds"
    if op == "tap" and int(step.get("duration_ms", 0)) > MAX_STEP_DURATION_MS:
        return "tap_duration_ms_out_of_bounds"
    if op == "repeat_until" and int(step.get("max_repeats", 1)) > MAX_SCRIPT_EXPANDED_STEPS:
        return "max_repeats_out_of_bounds"
    for children in _child_lists(step, op):
        for child in children:
            child_error = _validate_step_durations(child, cast(str, step_op(child)))
            if child_error:
                return child_error
    return None


def validate_script(
    steps: Any, max_total_ms: int, tick_ms: int | None,
) -> tuple[list[dict[str, Any]] | None, str | None, dict[str, Any]]:
    if not isinstance(steps, list):
        return None, "steps_not_list", {}
    total, error = _count_steps(steps)
    if error:
        return None, error, {"steps_counted": total}
    if total > MAX_SCRIPT_STEPS:
        return None, "too_many_steps", {"steps_requested": total, "max_steps": MAX_SCRIPT_STEPS}
    if not 0 <= max_total_ms <= MAX_TOTAL_MS:
        return None, "max_total_ms_out_of_bounds", {"max_total_ms": max_total_ms}
    if tick_ms is not None and not 0 <= int(tick_ms) <= _MAX_TICK_MS:
        return None, "tick_ms_out_of_bounds", {"tick_ms": tick_ms}
    for index, step in enumerate(steps):
        op = cast(str, step_op(step))
        step_error = _validate_step(step, op)
        if step_error:
            return None, "invalid_step", {"index": index, "op": op, "detail": step_error}
        duration_error = _validate_step_durations(step, op)
        if duration_error:
            return None, duration_error, {"index": index, "op": op}
    return cast(list[dict[str, Any]], steps), None, {"steps_counted": total}


def compact_trace_entry(path: list[Any], op: str, ok: bool, detail: dict[str, Any]) -> dict[str, Any]:
    """Shape a nested script operation into a compact trace record."""
    entry: dict[str, Any] = {
        "index": path[0] if path else 0,
        "path": list(path),
        "op": op,
        "ok": bool(ok),
    }
    for key in ("changed", "matched", "branch", "iterations", "timeout", "release_error_count", "error"):
        if key in detail:
            entry[key] = detail[key]
    return entry


def needs_stop_all_cleanup(status: str, release_on_error: bool) -> bool:
    """Return whether an aborted script requires held-input cleanup."""
    return bool(release_on_error) and status in {"error", "TIMEOUT"}
