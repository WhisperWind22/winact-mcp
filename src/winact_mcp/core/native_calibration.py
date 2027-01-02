"""Select calibrated coordinates only against a current, full-size native window capture."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from typing import Any, Literal, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from winact_mcp.core.vision_state import StateProbe, VisibleCondition
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext


class NativeProfile(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')

    width: int = Field(gt=0, le=16384, description='Native window width in physical pixels.')
    height: int = Field(gt=0, le=16384, description='Native window height in physical pixels.')
    dpi: int | None = Field(default=None, gt=0, description='Require this Windows monitor DPI when supplied.')

    def contains(self, box: Rectangle) -> bool:
        return box.left + box.width <= self.width and box.top + box.height <= self.height


class Landmark(VisibleCondition):
    """Positive, multi-color evidence sampled from a known native-size frame."""

    kind: Literal['panel'] = 'panel'

    @model_validator(mode='after')
    def _contrast(self) -> Landmark:
        if not any(
            max(abs(x - y) for x, y in zip(a.rgb, b.rgb)) > a.tolerance + b.tolerance
            for i, a in enumerate(self.samples) for b in self.samples[i + 1:]
        ):
            raise ValueError('signature must distinguish at least two colors even at its stated tolerance')
        return self

    def matches(self, context: ToolContext, pixels: Any, captured_at: float) -> bool:
        try:
            crop = self.region.crop(pixels)
        except FrameRefusal:
            return False
        return StateProbe(self).evaluate(context, crop, captured_at) is True


P = TypeVar('P', bound=NativeProfile)


def observed_dpi(context: ToolContext, frame: Frame) -> int | None:
    """Use one unambiguous DPI across the window; never assume 96 for an unknown monitor."""
    topology = context.backends['display_topology'].snapshot()
    if topology.generation != frame.window.generation:
        raise FrameRefusal('window_or_display_changed')
    window = frame.window.bounds
    values: set[int] = set()
    for monitor in topology.monitors:
        left, top, right, bottom = monitor.bounds
        if (window.left < right and left < window.left + window.width
                and window.top < bottom and top < window.top + window.height):
            if not monitor.dpi_known:
                return None
            values.update((monitor.dpi_x, monitor.dpi_y))
    return values.pop() if len(values) == 1 else None


def native_candidates(profiles: Sequence[P], frame: Frame, pixels: Any, dpi: int | None) -> list[P]:
    window = frame.window.bounds
    width, height = window.width, window.height
    if frame.region != window or pixels.shape[:2] != (height, width):
        return []
    return [p for p in profiles if (p.width, p.height) == (width, height) and (p.dpi is None or p.dpi == dpi)]


def select_profile(candidates: Iterable[P], matches: Callable[[P], bool]
                   ) -> tuple[P | None, Literal['layout_unverified', 'ambiguous_layout'] | None]:
    """Require exactly one profile with current positive landmark evidence, not the first match."""
    selected = None
    for profile in candidates:
        if matches(profile):
            if selected is not None:
                return None, 'ambiguous_layout'
            selected = profile
    return (selected, None) if selected is not None else (None, 'layout_unverified')
