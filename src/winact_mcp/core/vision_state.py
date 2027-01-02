"""Reusable, read-only visual predicates and bounded polling."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictFloat, StrictInt, model_validator

from winact_mcp.core import input_service as inputs
from winact_mcp.ocr.reading import Language, normalize_text, read_crop
from winact_mcp.state.frames import FrameRefusal, Point, Rectangle
from winact_mcp.tools.context import ToolContext

Milliseconds = Annotated[StrictInt, Field(ge=0, le=5000)]
Confidence = Annotated[StrictFloat, Field(ge=.8, le=1, description='Minimum OCR agreement score for confirmation.')]
PollInterval = Annotated[StrictInt, Field(ge=25, le=1000)]


class _RegionCondition(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    region: Rectangle = Field(description='Area containing only the evidence for this condition.')


class TextCondition(_RegionCondition):
    kind: Literal['text']
    comparison: Literal['equals', 'contains', 'changed'] = 'equals'
    text: str | None = Field(default=None, min_length=1, max_length=256)
    language: Language = 'auto'
    min_confidence: Confidence = .8

    @model_validator(mode='after')
    def _expected(self) -> TextCondition:
        if self.comparison == 'changed' and self.text is not None:
            raise ValueError('changed establishes its own baseline')
        if self.comparison != 'changed' and not (self.text and self.text.strip()):
            raise ValueError('text is required for equality or containment')
        return self


class NumberCondition(_RegionCondition):
    kind: Literal['number']
    comparison: Literal['equals', 'at_least', 'at_most', 'changed'] = 'equals'
    value: StrictInt | StrictFloat | None = Field(default=None, allow_inf_nan=False)
    format: Literal['number', 'percent'] = 'number'
    language: Language = 'auto'
    min_confidence: Confidence = .8

    @model_validator(mode='after')
    def _expected(self) -> NumberCondition:
        if (self.comparison == 'changed') != (self.value is None):
            raise ValueError('value is required except for changed')
        return self


class ColorSample(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    x: int = Field(ge=0)
    y: int = Field(ge=0)
    rgb: Annotated[list[Annotated[StrictInt, Field(ge=0, le=255)]], Field(min_length=3, max_length=3)]
    tolerance: int = Field(default=0, ge=0, le=48)

    def distinct_from(self, other: ColorSample) -> bool:
        """The two permitted RGB ranges must be disjoint in at least one channel."""
        return any(abs(a - b) > self.tolerance + other.tolerance for a, b in zip(self.rgb, other.rgb))


class VisibleCondition(_RegionCondition):
    kind: Literal['color', 'panel', 'tooltip', 'checkbox', 'button', 'loading']
    samples: list[ColorSample] = Field(
        min_length=2, max_length=16,
        description='Distinct region-local pixel samples of the expected state, all of which must match. '
                    'Use a positive signature for hidden, unchecked, disabled or loaded, not a failed visible match.',
    )

    @model_validator(mode='after')
    def _samples_fit(self) -> VisibleCondition:
        if len({(s.x, s.y) for s in self.samples}) != len(self.samples):
            raise ValueError('pixel samples must be distinct')
        if any(s.x >= self.region.width or s.y >= self.region.height for s in self.samples):
            raise ValueError('pixel sample outside condition region')
        return self


class StableCondition(_RegionCondition):
    kind: Literal['stable']
    stable_ms: StrictInt = Field(default=250, ge=25, le=3000)
    max_changed_ratio: StrictFloat = Field(default=.002, ge=0, le=.05)
    tolerance: StrictInt = Field(default=6, ge=0, le=32)


Condition = Annotated[TextCondition | NumberCondition | VisibleCondition | StableCondition, Field(discriminator='kind')]


def is_static(condition: Condition) -> bool:
    return not (isinstance(condition, StableCondition) or
                isinstance(condition, (TextCondition, NumberCondition)) and condition.comparison == 'changed')


@dataclass(slots=True)
class StateProbe:
    condition: Condition
    baseline: Any = None
    since: float = 0

    def points_in(self, capture: Rectangle) -> tuple[Point, ...]:
        """Return the RGB predicate's actual samples relative to its enclosing capture."""
        condition = self.condition
        if not isinstance(condition, VisibleCondition):
            return ()
        dx = condition.region.left - capture.left
        dy = condition.region.top - capture.top
        return tuple((sample.x + dx, sample.y + dy) for sample in condition.samples)

    def evaluate(self, context: ToolContext, pixels: Any, now: float, *,
                 deadline: float | None = None) -> bool | None:
        """Return true for confirmed, false for mismatch, None for insufficient evidence."""
        c = self.condition
        if isinstance(c, VisibleCondition):
            return all(max(abs(int(v) - t) for v, t in zip(pixels[s.y, s.x], s.rgb, strict=True)) <= s.tolerance
                       for s in c.samples)
        if isinstance(c, StableCondition):
            if self.baseline is None or self._changed(pixels, c) > c.max_changed_ratio:
                self.baseline, self.since = pixels, now
            return (now - self.since) * 1000 >= c.stable_ms
        kind: Literal['text', 'number', 'percent'] = 'text' if isinstance(c, TextCondition) else c.format
        read = read_crop(context, pixels, language=c.language, kind=kind,
                         min_confidence=c.min_confidence, deadline=deadline)
        value = read.value
        if value is None:
            return None
        if isinstance(value, str):
            value = normalize_text(value)
        if c.comparison == 'changed':
            if self.baseline is None:
                self.baseline = value
                return None
            return bool(value != self.baseline)
        if isinstance(c, TextCondition):
            assert isinstance(value, str) and c.text is not None
            expected = normalize_text(c.text)
            return expected in value if c.comparison == 'contains' else value == expected
        assert isinstance(value, (int, float)) and c.value is not None
        if c.comparison == 'at_least':
            return value >= c.value
        if c.comparison == 'at_most':
            return value <= c.value
        return value == c.value

    def _changed(self, pixels: Any, c: StableCondition) -> float:
        import numpy as np

        diff = np.maximum(pixels, self.baseline) - np.minimum(pixels, self.baseline)
        return float((diff > c.tolerance).any(axis=2).mean())


@dataclass(frozen=True, slots=True)
class StateResult:
    matched: bool
    samples: int
    last: Literal['confirmed', 'mismatch', 'unknown']
    elapsed_ms: int

    def as_dict(self) -> dict[str, Any]:
        return {'matched': self.matched, 'samples': self.samples, 'state': self.last, 'elapsed_ms': self.elapsed_ms}


def poll_state(context: ToolContext, probe: StateProbe, sample: Callable[[], Any], check: Callable[[], None], *,
               timeout_ms: int, poll_ms: int) -> StateResult:
    """Match as soon as evidence is sufficient; never sends or repeats input."""
    from winact_mcp.core.item_evidence import ocr_session

    initial = time.monotonic()
    deadline = initial + timeout_ms / 1000
    matched = None
    count = 0
    # Also cap the number of attempts when the injected sleep doesn't advance time.
    with ocr_session():
        for _ in range((timeout_ms + poll_ms - 1) // poll_ms + 1):
            check()
            if count and time.monotonic() >= deadline:
                break
            pixels = sample()
            count += 1
            matched = probe.evaluate(context, pixels, time.monotonic(), deadline=deadline if timeout_ms else None)
            check()
            now = time.monotonic()
            if matched and (timeout_ms == 0 or now <= deadline):
                return StateResult(True, count, 'confirmed', int((now - initial) * 1000))
            if now >= deadline:
                break
            inputs.sleep(context, min(poll_ms / 1000, deadline - now))
    elapsed = int((time.monotonic() - initial) * 1000)
    return StateResult(False, count, 'unknown' if matched is None else 'confirmed' if matched else 'mismatch', elapsed)


def validate_static(condition: Condition) -> None:
    if not is_static(condition):
        raise FrameRefusal('state_requires_baseline')