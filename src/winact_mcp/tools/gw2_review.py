"""Fresh foreground GW2 panel reviews; baseline IDs never grant input authority."""

from __future__ import annotations

from dataclasses import dataclass
from ntpath import basename
import time
from typing import Annotated, Any, cast

from pydantic import Field, StrictInt

from winact_mcp.core import input_service as inputs
from winact_mcp.core.frame_target import FrameTarget
from winact_mcp.core.item_evidence import ocr_session
from winact_mcp.extensions import gw2_review as review
from winact_mcp.schemas import ImageToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, FrameStore, Rectangle
from winact_mcp.tools.checked_images import _capture_metadata, _image
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.contracts import ToolHandler
from winact_mcp.tools.observe import _capture_frame

_TTL = 60
_MAX_PANEL_PIXELS = 4_000_000
_MAX_PAIR_PIXELS = 8_000_000
_OCR_SECONDS = 15
Hwnd = Annotated[StrictInt, Field(gt=0)]
ReviewId = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$", description="One-use baseline from the same GW2 review tool.")]


@dataclass(slots=True)
class _Baseline:
    tool: str
    layout: review.Layout
    intent: dict[str, Any]
    fields: dict[str, Any]
    unix_ms: int


def _capture(target: FrameTarget, hwnd: int, layout: review.Layout) -> tuple[int, Frame]:
    panel = layout.panel
    if panel.width * panel.height > _MAX_PANEL_PIXELS:
        raise FrameRefusal("review_panel_too_large")
    started = time.time_ns() // 1_000_000
    frame = target.observe(hwnd, panel, actionable=False, ttl_seconds=_TTL,
                           visible_regions=(Rectangle(left=0, top=0, width=panel.width, height=panel.height),))
    if basename(frame.window.process).casefold() not in {"gw2-64.exe", "gw2.exe"}:
        raise FrameRefusal("not_guild_wars_2")
    return started, frame


def _pair(before: Frame, current: Frame) -> tuple[Any, int]:
    import numpy as np

    a, b = before.region, current.region
    width, height = max(a.width, b.width), a.height + b.height
    if width * height > _MAX_PAIR_PIXELS:
        raise FrameRefusal("review_pair_too_large")
    image = np.zeros((height, width, 3), dtype=np.uint8)
    image[:a.height, :a.width] = before.pixels
    image[a.height:, :b.width] = current.pixels
    return image, a.height


def _read(obs: review.Observation, layout: review.Layout) -> None:
    if isinstance(layout, review.TradingPostLayout):
        review.read_trading(obs, layout)
    elif isinstance(layout, review.UpgradeLayout):
        review.read_upgrade(obs, layout)
    elif isinstance(layout, review.SlotsLayout):
        review.read_slots(obs, layout)
    else:
        review.read_preview(obs, layout)


def _compare(before: review.Observation, current: review.Observation, old: review.Layout,
             layout: review.Layout, intent: dict[str, Any]) -> dict[str, Any]:
    if isinstance(layout, review.TradingPostLayout) and isinstance(old, review.TradingPostLayout):
        return review.trading_review(before, current, old, layout, **intent)
    if isinstance(layout, review.PreviewLayout) and isinstance(old, review.PreviewLayout):
        return review.preview_review(before, current, old, layout)
    if layout != old:
        tooltip_fields = {"source": {"tooltip"}, "destination": {"tooltip"}}
        if not (isinstance(layout, review.SlotsLayout) and isinstance(old, review.SlotsLayout)
                and intent["require_tooltip_identity"]
                and layout.model_dump(exclude=tooltip_fields) == old.model_dump(exclude=tooltip_fields)):
            raise FrameRefusal("review_layout_changed")
    if isinstance(layout, review.UpgradeLayout):
        return review.upgrade_review(before, current, layout, **intent)
    return review.slots_review(before, current, cast(review.SlotsLayout, layout), **intent)


def _metadata(obs: review.Observation, layout: review.Layout, unix_ms: int, sheet_top: int) -> dict[str, Any]:
    return {**_capture_metadata(obs.frame), "captured_unix_ms": unix_ms, "cursor": list(obs.frame.cursor),
            "layout_coordinate_space": "window_physical_px", "layout": layout.model_dump(),
            "sheet_panel": {"left": 0, "top": sheet_top, "width": obs.panel.width, "height": obs.panel.height},
            "fields": obs.fields}


def _window_matches(a: Frame, b: Frame) -> bool:
    return a.window == b.window and a.foreground_generation == b.foreground_generation


def handlers(ctx: ToolContext) -> dict[str, ToolHandler]:
    lease = inputs.lease(ctx)
    target = FrameTarget(ctx.backends, lambda region: _capture_frame(ctx, region=region.as_monitor()))
    frames = FrameStore(lease)
    baselines: dict[str, _Baseline] = {}

    def run(tool: str, hwnd: int, layout: review.Layout, compare_to: str | None,
            **intent: Any) -> ImageToolResultEnvelope:
        data: dict[str, Any] = {"actionable": False, "input_sent": False, "confirmation_gate": "blocked"}
        try:
            with lease.operation():
                if not all(ctx.check_policy(name, {}) for name in (tool, "observe", "screenshot")):
                    raise FrameRefusal("policy_denied")
                baseline, prior = None, None
                if compare_to is not None:
                    baseline = baselines.get(compare_to)
                    if baseline is None:
                        raise FrameRefusal("review_baseline_unavailable")
                    if baseline.tool != tool or baseline.intent != intent:
                        raise FrameRefusal("review_intent_mismatch")
                    baselines.pop(compare_to)
                    try:
                        prior = frames.reference(compare_to)
                    finally:
                        frames.discard(compare_to)
                    if prior.window.hwnd != hwnd:
                        raise FrameRefusal("review_target_changed")
                review.validate_layout(layout)
                unix_ms, frame = _capture(target, hwnd, layout)
                if prior is not None and not _window_matches(prior, frame):
                    raise FrameRefusal("review_target_changed")
                if prior is not None:
                    prior.check_age()

            # Local OCR can take seconds; do not hold the input/lease lock while reading pixels.
            deadline = time.monotonic() + _OCR_SECONDS
            current = review.Observation(ctx, frame, layout.panel, deadline)
            with ocr_session():
                _read(current, layout)
            if baseline is None or prior is None:
                data.update(stage="baseline", baseline_ttl_seconds=_TTL, current=_metadata(current, layout, unix_ms, 0),
                            blockers=["fresh_comparison_required"])
                with lease.operation():
                    target.check(frame)
                    key = frames.issue(frame, retain_image=True, actionable=False)
                    data["review_id"] = key
                    result = _image(tool, data, frame.pixels)
                    if isinstance(result, ImageToolResultEnvelope):
                        frames.discard(key)
                        data.pop("review_id")
                        return _image(tool, data, error="review_image_unavailable")
                    baselines[key] = _Baseline(tool, layout, intent, current.fields, unix_ms)
                    while len(baselines) > 4:
                        baselines.pop(next(iter(baselines)))
                return result

            before = review.Observation(ctx, prior, baseline.layout.panel, deadline, baseline.fields)
            data.update(stage="comparison", **_compare(before, current, baseline.layout, layout, intent))
            with lease.operation():
                target.check(frame)
                # The form may change while OCR runs. Revalidate the visible panel
                # and every evidence crop before a purchase/upgrade can pass review.
                if not data["blockers"] and isinstance(layout, (review.TradingPostLayout, review.UpgradeLayout)):
                    checked_ms, checked_frame = _capture(target, hwnd, layout)
                    if not _window_matches(frame, checked_frame):
                        raise FrameRefusal("review_target_changed")
                    checked = review.Observation(ctx, checked_frame, layout.panel, deadline)
                    if not checked.parked() or not checked.same_layout_fields(current, layout):
                        data["blockers"].append("panel_changed_during_review")
                    else:
                        frame = current.frame = checked_frame
                        unix_ms = checked_ms
                        data["confirmation_gate"] = "ready_for_manual_review"
                prior.check_age()
                frame.check_age()
            pixels, offset = _pair(prior, frame)
            changes = {}
            for name in before.fields.keys() | current.fields.keys():
                old, new = before.fields.get(name, {}).get("value"), current.fields.get(name, {}).get("value")
                if old != new:
                    changes[name] = {"before": old, "after": new}
            data.update(before=_metadata(before, baseline.layout, baseline.unix_ms, 0),
                        after=_metadata(current, layout, unix_ms, offset), field_changes=changes)
            result = _image(tool, data, pixels)
            if isinstance(result, ImageToolResultEnvelope):
                data["confirmation_gate"] = "blocked"
                return _image(tool, data, error="review_image_unavailable")
            return result
        except FrameRefusal as exc:
            data["confirmation_gate"] = "blocked"
            return _image(tool, data, error=str(exc))
        except (ImportError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            data["confirmation_gate"] = "blocked"
            return _image(tool, data, error="gw2_review_observation_unavailable")

    def gw2_trading_post_review(hwnd: Hwnd, layout: review.TradingPostLayout, item: review.Item,
                                quantity: review.Quantity, max_unit_copper: review.Money,
                                max_total_copper: review.Money,
                                compare_to: ReviewId | None = None) -> ImageToolResultEnvelope:
        """Review Buy Instantly before and after manually blurring Quantity; never buys."""
        return run("gw2_trading_post_review", hwnd, layout, compare_to, item=item, quantity=quantity,
                   max_unit_copper=max_unit_copper, max_total_copper=max_total_copper)

    def gw2_upgrade_review(hwnd: Hwnd, layout: review.UpgradeLayout, equipment: review.Item,
                           upgrade: review.Item, compare_to: ReviewId | None = None) -> ImageToolResultEnvelope:
        """Review a replacement warning before and after manually selecting an unused slot; never upgrades."""
        return run("gw2_upgrade_review", hwnd, layout, compare_to, equipment=equipment, upgrade=upgrade)

    def gw2_slots_review(hwnd: Hwnd, layout: review.SlotsLayout, mode: review.Mode, item: review.Item,
                         source_item: review.Item | None = None, expected_slot: review.Item | None = None,
                         expected_template: review.Item | None = None, expected_filter: review.Item | None = None,
                         compare_to: ReviewId | None = None,
                         require_tooltip_identity: Annotated[bool, Field(description=(
                             "Bank: manually hover the source before and destination after, supply their item title crops "
                             "and a visible empty source-grid reference. Equipment: supply the prior destination's "
                             "'Currently Equipped' tooltip as well as both current tooltips. "
                             "Only tooltip crops may move between captures."
                         ))] = False) -> ImageToolResultEnvelope:
        """Compare fresh pairs of bank or equipment slots; missing or obscured evidence remains unknown."""
        return run("gw2_slots_review", hwnd, layout, compare_to, mode=mode, item=item, source_item=source_item,
                   expected_slot=expected_slot, expected_template=expected_template, expected_filter=expected_filter,
                   require_tooltip_identity=require_tooltip_identity)

    def gw2_preview_review(hwnd: Hwnd, layout: review.PreviewLayout,
                           compare_to: ReviewId | None = None) -> ImageToolResultEnvelope:
        """Compare native Equipment Preview images after a manual gesture; never infers orientation from pixel motion."""
        return run("gw2_preview_review", hwnd, layout, compare_to)

    return {f.__name__: f for f in (gw2_trading_post_review, gw2_upgrade_review, gw2_slots_review, gw2_preview_review)}
