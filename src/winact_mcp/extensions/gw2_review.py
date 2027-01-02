"""Evidence-only reviewers for Guild Wars 2 panels. No input or game API access."""

from __future__ import annotations

from dataclasses import dataclass, field
import re
import time
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from winact_mcp.core.frame_target import same_pixels
from winact_mcp.ocr.reading import normalize_text, read_crop
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools.context import ToolContext

Money = Annotated[StrictInt, Field(ge=1, le=999_999_999)]  # copper
Quantity = Annotated[StrictInt, Field(ge=1, le=250)]
Item = Annotated[str, Field(min_length=1, max_length=160, pattern=r"\S")]
Mode = Literal["bank", "equipment"]


class _Layout(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Coin(_Layout):
    digits: Rectangle = Field(description="Number only, in native window coordinates.")
    icon: Rectangle = Field(description="Tight native crop of the adjacent coin glyph.")
    denomination: Literal["gold", "silver", "copper"]


Price = Annotated[list[Coin], Field(min_length=1, max_length=3)]


class Ask(_Layout):
    quantity: Rectangle
    price: Price


class TradingPostLayout(_Layout):
    panel: Rectangle = Field(description="Full purchase form and visible sell listings, in native window coordinates.")
    item: Rectangle = Field(description="Entire displayed item name, including wrapped lines.")
    quantity_label: Rectangle
    quantity: Rectangle
    quantity_focus_marker: Rectangle = Field(description="Separate input border focus indicator; not the blinking caret.")
    unit_label: Rectangle
    unit_price: Price
    total_label: Rectangle
    total_price: Price
    buy_button: Rectangle
    asks: Annotated[list[Ask], Field(min_length=1, max_length=8,
                                    description="Contiguous seller rows starting at the top, cheapest first.")]


class UpgradeLayout(_Layout):
    panel: Rectangle
    equipment: Rectangle
    upgrade: Rectangle
    selected_slot: Rectangle = Field(description="Selected destination in the dialog, not a hovered slot tooltip.")
    selection_marker: Rectangle = Field(description="Persistent selection indicator; exclude the mouse pointer.")
    warning: Rectangle = Field(description="Entire replacement-warning area, including when empty.")
    upgrade_button: Rectangle


class Slot(_Layout):
    icon: Rectangle
    tooltip: Rectangle | None = None


class SlotsLayout(_Layout):
    panel: Rectangle
    heading: Rectangle
    source: Slot
    destination: Slot
    source_empty_reference: Rectangle | None = Field(
        default=None, description="Known visible empty slot in the source grid, cropped like the source icon.")
    selected_slot: Rectangle | None = None
    template: Rectangle | None = None
    filters: Annotated[list[Rectangle], Field(max_length=2)] = Field(default_factory=list)


class PreviewLayout(_Layout):
    panel: Rectangle
    title: Rectangle
    model: Rectangle


Layout = TradingPostLayout | UpgradeLayout | SlotsLayout | PreviewLayout


def _rectangles(model: BaseModel) -> list[Rectangle]:
    rectangles: list[Rectangle] = []
    for name, value in model:
        if name == "panel":
            continue
        for entry in value if isinstance(value, list) else (value,):
            if isinstance(entry, Rectangle):
                rectangles.append(entry)
            elif isinstance(entry, BaseModel):
                rectangles.extend(_rectangles(entry))
    return rectangles


def validate_layout(layout: Layout) -> None:
    panel = layout.panel
    crops = _rectangles(layout)
    for i, crop in enumerate(crops):
        if (crop.left < panel.left or crop.top < panel.top
                or crop.left + crop.width > panel.left + panel.width
                or crop.top + crop.height > panel.top + panel.height):
            raise FrameRefusal("field_outside_panel")
        if any(crop.overlaps(other) for other in crops[:i]):
            raise FrameRefusal("overlapping_review_fields")
    if isinstance(layout, TradingPostLayout):
        rows = [[ask.quantity, *_rectangles_in_price(ask.price)] for ask in layout.asks]
        if any(max(r.top + r.height for r in first) > min(r.top for r in second)
               for first, second in zip(rows, rows[1:])):
            raise FrameRefusal("ask_rows_not_top_to_bottom")
        for price in (layout.unit_price, layout.total_price, *(ask.price for ask in layout.asks)):
            order = [_UNITS[c.denomination] for c in price]
            points = [(c.digits.left, c.digits.left + c.digits.width, c.icon.left,
                       c.icon.left + c.icon.width) for c in price]
            if (order != sorted(set(order), reverse=True) or any(right > icon for _, right, icon, _ in points)
                    or any(end > left for (_, _, _, end), (left, _, _, _) in zip(points, points[1:]))
                    or max(r.top for r in _rectangles_in_price(price)) >= min(
                        r.top + r.height for r in _rectangles_in_price(price))):
                raise FrameRefusal("invalid_coin_layout")


def _rectangles_in_price(price: Price) -> list[Rectangle]:
    return [r for c in price for r in (c.digits, c.icon)]


_UNITS = {"gold": 10_000, "silver": 100, "copper": 1}


def _coin_icon(pixels: Any) -> str | None:
    """Confirm an explicitly bounded coin glyph, not the colour of a text field."""
    import numpy as np

    height, width = pixels.shape[:2]
    if not 5 <= min(height, width) <= max(height, width) <= 48:
        return None
    # Ignore the background at the edge. Require a bright, compact glyph
    # with a single palette; ambiguous, dim, or mixed icons stay unknown.
    r, g, b = np.moveaxis(pixels[height//4:(height*3+3)//4, width//4:(width*3+3)//4], -1, 0).astype(np.int16)
    light = (r >= 85) & (g >= 40) & (b >= 12)
    count = int(np.count_nonzero(light))
    if count * 2 < r.size or int(r.max()) - int(r.min()) < 12:
        return None
    gold = (r - b >= 55) & (g - b >= 35) & (g * 100 >= r * 76)
    copper = (r - g >= 24) & (g - b >= 8) & (g * 100 <= r * 72)
    silver = (np.maximum(np.maximum(r, g), b) - np.minimum(np.minimum(r, g), b) <= 22)
    matches = [name for name, mask in (("gold", gold), ("copper", copper), ("silver", silver))
               if np.count_nonzero(light & mask) * 5 >= count * 4]
    return matches[0] if len(matches) == 1 else None


@dataclass(slots=True)
class Observation:
    context: ToolContext
    frame: Frame
    panel: Rectangle
    deadline: float
    fields: dict[str, Any] = field(default_factory=dict)

    def crop(self, rect: Rectangle) -> Any:
        x, y = rect.left - self.panel.left, rect.top - self.panel.top
        return self.frame.pixels[y:y + rect.height, x:x + rect.width]

    def text(self, name: str, rect: Rectangle | None, *, number: bool = False) -> str | int | None:
        if rect is None:
            self.fields[name] = {"value": None, "status": "not_supplied"}
            return None
        if time.monotonic() >= self.deadline:
            self.fields[name] = {"source": "ocr", "region": rect.model_dump(), "value": None,
                                 "status": "unavailable", "text": None, "reason": "ocr_deadline"}
            return None
        reading = read_crop(self.context, self.crop(rect), language="en", kind="number" if number else "text",
                            deadline=self.deadline, preserve_lines=not number)
        value: str | int | None = None
        if number:
            if reading.status == "confirmed" and reading.text:
                digits = " ".join(reading.text.split())
                if re.fullmatch(r"[0-9]{1,9}|[0-9]{1,3}(?:,[0-9]{3}){1,2}|[0-9]{1,3}(?: [0-9]{3}){1,2}", digits):
                    value = int(digits.replace(",", "").replace(" ", ""))
        elif reading.status == "confirmed" and isinstance(reading.value, str) and reading.text:
            value = reading.text
        self.fields[name] = {"source": "ocr", "region": rect.model_dump(), "value": value,
                             "status": "confirmed" if value is not None else (
                                 "unavailable" if reading.status == "unavailable" else "unknown"),
                             "text": reading.text, "backend": reading.backend, "confidence": reading.confidence}
        return value

    def price(self, name: str, price: Price) -> int | None:
        total = 0
        valid = True
        for coin in price:
            part = f"{name}.{coin.denomination}"
            n = self.text(f"{part}.digits", coin.digits, number=True)
            denomination = _coin_icon(self.crop(coin.icon))
            self.fields[f"{part}.icon"] = {"source": "coin_icon_palette", "region": coin.icon.model_dump(),
                                          "value": denomination, "requested": coin.denomination,
                                          "status": "confirmed" if denomination == coin.denomination else "unknown"}
            if (not isinstance(n, int) or denomination != coin.denomination
                    or (coin.denomination != "gold" and n >= 100)):
                valid = False
            else:
                total += n * _UNITS[coin.denomination]
        value = total if valid and 0 < total <= 999_999_999 else None
        self.fields[name] = {"source": "coin_digits_and_icons", "value": value, "unit": "copper",
                             "status": "confirmed" if value is not None else "unknown"}
        return value

    def parked(self) -> bool:
        x, y = self.frame.cursor
        box = self.frame.region
        return not (box.left <= x < box.left + box.width and box.top <= y < box.top + box.height)

    def same(self, prior: Observation, before: Rectangle, after: Rectangle) -> bool:
        return same_pixels(prior.crop(before), self.crop(after))

    def same_layout_fields(self, prior: Observation, layout: Layout) -> bool:
        return all(self.same(prior, box, box) for box in _rectangles(layout))


def _is(value: Any, *expected: str) -> bool:
    return isinstance(value, str) and normalize_text(value) in {normalize_text(s) for s in expected}


def _field(obs: Observation, name: str) -> Any:
    return obs.fields[name]["value"]


def _equipped_item(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    lines = [line.strip() for line in value.splitlines() if line.strip()]
    # The tooltip heading, not a stray matching word in a tooltip description.
    if len(lines) >= 2 and _is(lines[0], "Currently Equipped"):
        return lines[1]
    return None


def _matches_item(value: Any, item: str, *, equipped: bool = False) -> bool:
    return _is(_equipped_item(value) if equipped else value, item)


def read_trading(obs: Observation, layout: TradingPostLayout) -> None:
    obs.text("item", layout.item)
    obs.text("quantity_label", layout.quantity_label)
    obs.text("quantity", layout.quantity, number=True)
    obs.text("unit_label", layout.unit_label)
    obs.price("unit_price", layout.unit_price)
    obs.text("total_label", layout.total_label)
    obs.price("total_price", layout.total_price)
    obs.text("buy_button", layout.buy_button)
    for i, ask in enumerate(layout.asks, 1):
        obs.text(f"ask_{i}.quantity", ask.quantity, number=True)
        obs.price(f"ask_{i}.price", ask.price)


def trading_review(before: Observation, current: Observation, old: TradingPostLayout, layout: TradingPostLayout,
                   *, item: str, quantity: int, max_unit_copper: int, max_total_copper: int) -> dict[str, Any]:
    blockers: list[str] = []
    if not all(_matches_item(_field(obs, "item"), item) for obs in (before, current)):
        blockers.append("item_unconfirmed_or_changed")
    if not all(_is(_field(current, name), *labels) for name, labels in (
        ("quantity_label", ("Quantity",)), ("unit_label", ("Max. Price", "Max Price")),
        ("total_label", ("Total Price",)), ("buy_button", ("Buy Instantly",)),
    )):
        blockers.append("form_labels_unconfirmed")
    if not all(_field(obs, "quantity") == quantity for obs in (before, current)):
        blockers.append("quantity_unconfirmed_or_changed")
    marker_changed = ((old.quantity_focus_marker.width, old.quantity_focus_marker.height) ==
                      (layout.quantity_focus_marker.width, layout.quantity_focus_marker.height)
                      and not current.same(before, old.quantity_focus_marker, layout.quantity_focus_marker))
    if not marker_changed or not current.parked():
        blockers.append("focus_transition_unconfirmed")
    unit, total = _field(current, "unit_price"), _field(current, "total_price")
    if unit is None or not 0 < unit <= max_unit_copper:
        blockers.append("unit_limit_unconfirmed_or_exceeded")
    if total is None or not 0 < total <= max_total_copper:
        blockers.append("total_limit_unconfirmed_or_exceeded")
    asks = [(_field(current, f"ask_{i}.quantity"), _field(current, f"ask_{i}.price"))
            for i in range(1, len(layout.asks) + 1)]
    valid = all(n is not None and n > 0 and p is not None for n, p in asks)
    if valid:
        # Multiple listings at one price are one tier. A decreasing price
        # means the supplied crops do not identify ordered seller asks.
        valid = all(a[1] <= b[1] for a, b in zip(asks, asks[1:]))
    remaining, cost = quantity, 0
    consumed: list[dict[str, int]] = []
    if valid and unit is not None:
        for available, price in asks:
            if not remaining or price > unit:
                break
            count = min(remaining, available)
            cost += count * price
            remaining -= count
            if consumed and consumed[-1]["unit_copper"] == price:
                consumed[-1]["quantity"] += count
            else:
                consumed.append({"unit_copper": price, "quantity": count})
    if remaining:
        blockers.append("insufficient_verified_asks")
    elif total != cost:
        blockers.append("total_does_not_match_asks")
    return {"blockers": blockers, "focus_marker_changed": marker_changed, "cursor_outside_panel": current.parked(),
            "matched_asks": consumed, "calculated_total_copper": None if remaining else cost,
            "manual_checks": ["Verify Quantity lost keyboard focus, not just the pointer.",
                              "Verify the coin crops include every denomination and the asks start at the cheapest visible seller.",
                              "If Buy Instantly was already used or delivery is uncertain, check Success, delivery and balance; do not repeat."]}


_REPLACE = re.compile(r"\b(?:replac\w*|destroy\w*|overwrit\w*)\b", re.IGNORECASE)


def read_upgrade(obs: Observation, layout: UpgradeLayout) -> None:
    obs.text("equipment", layout.equipment)
    obs.text("upgrade", layout.upgrade)
    obs.text("selected_slot", layout.selected_slot)
    obs.text("warning", layout.warning)
    obs.text("upgrade_button", layout.upgrade_button)


def upgrade_review(before: Observation, current: Observation, layout: UpgradeLayout,
                   *, equipment: str, upgrade: str) -> dict[str, Any]:
    import numpy as np

    blockers = []
    if not all(_matches_item(_field(obs, "equipment"), equipment) and _matches_item(_field(obs, "upgrade"), upgrade)
               for obs in (before, current)) or not _is(_field(current, "upgrade_button"), "Upgrade"):
        blockers.append("upgrade_identity_unconfirmed")
    marker_changed = not current.same(before, layout.selection_marker, layout.selection_marker)
    if not (_is(_field(current, "selected_slot"), "Unused Upgrade Slot") and marker_changed and current.parked()):
        blockers.append("empty_slot_selection_unconfirmed")
    warning_before = _field(before, "warning")
    warning = current.fields["warning"]
    old_pixels, new_pixels = before.crop(layout.warning), current.crop(layout.warning)

    def red_ink(pixels: Any) -> int:
        r, g, b = np.moveaxis(pixels, -1, 0).astype(np.int16)
        return int(np.count_nonzero((r >= 130) & (r - g >= 70) & (r - b >= 55)))

    red_before, red_after = red_ink(old_pixels), red_ink(new_pixels)
    warning_disappeared = (isinstance(warning_before, str) and _REPLACE.search(warning_before) is not None
                           and warning["status"] != "unavailable" and not warning["text"]
                           and red_before >= 8 and red_after == 0
                           and not same_pixels(old_pixels, new_pixels))
    if not warning_disappeared:
        blockers.append("replacement_warning_not_proven_clear")
    return {"blockers": blockers, "selection_marker_changed": marker_changed,
            "cursor_outside_panel": current.parked(), "warning_red_pixels": {"before": red_before, "after": red_after},
            "manual_checks": ["Verify an explicit click selected the empty slot, not a hover, and the entire warning area is clear.",
                              "After a manual upgrade, verify both upgrade slots in the item tooltip; do not repeat an uncertain input."]}


def read_slots(obs: Observation, layout: SlotsLayout) -> None:
    obs.text("mode", layout.heading)
    obs.text("selected_slot", layout.selected_slot)
    obs.text("template", layout.template)
    obs.text("source_tooltip", layout.source.tooltip)
    obs.text("destination_tooltip", layout.destination.tooltip)
    for i, box in enumerate(layout.filters, 1):
        obs.text(f"filter_{i}", box)


def _hovered_item(obs: Observation, field: str, icon: Rectangle, item: str) -> dict[str, Any]:
    region = obs.frame.region
    left = region.left + icon.left - obs.panel.left
    top = region.top + icon.top - obs.panel.top
    x, y = obs.frame.cursor
    hovered = left <= x < left + icon.width and top <= y < top + icon.height
    name = _field(obs, field)
    status = "unknown" if not hovered or name is None else ("matched" if _matches_item(name, item) else "mismatch")
    return {"observed": name, "cursor_over_slot": hovered, "status": status}


def slots_review(before: Observation, current: Observation, layout: SlotsLayout, *, mode: Mode, item: str,
                 source_item: str | None, expected_slot: str | None, expected_template: str | None,
                 expected_filter: str | None, require_tooltip_identity: bool = False) -> dict[str, Any]:
    import numpy as np

    blockers = []
    mode_label = "Bank" if mode == "bank" else "Equipment"
    if not all(_is(_field(obs, "mode"), mode_label) for obs in (before, current)):
        blockers.append("window_mode_unconfirmed")
    source_changed = not current.same(before, layout.source.icon, layout.source.icon)
    destination_changed = not current.same(before, layout.destination.icon, layout.destination.icon)
    if not destination_changed:
        blockers.append("destination_did_not_change")
    vacancy_source = None
    identities: dict[str, Any] = {}
    if mode == "bank":
        src = before.crop(layout.source.icon)
        icon_matched = bool(np.any(src != src[0, 0]) and same_pixels(src, current.crop(layout.destination.icon)))
        if require_tooltip_identity:
            identities["source_before"] = _hovered_item(before, "source_tooltip", layout.source.icon, item)
            identities["destination_after"] = _hovered_item(current, "destination_tooltip", layout.destination.icon, item)
            for slot, identity in (("source", "source_before"), ("destination", "destination_after")):
                if identities[identity]["status"] != "matched":
                    blockers.append(f"{slot}_item_unconfirmed")
            if not source_changed:
                blockers.append("transfer_not_proven")
        elif not (source_changed and icon_matched and _matches_item(_field(before, "source_tooltip"), item)):
            blockers.append("transfer_not_proven")
        # In tooltip-identity mode the pointer is on the destination after transfer;
        # do not infer source vacancy from an unbound tooltip on that frame.
        if not require_tooltip_identity and _is(_field(current, "source_tooltip"), "Empty", "Empty Slot"):
            vacancy_source = "empty_slot_label"
        elif layout.source_empty_reference is not None:
            ref = layout.source_empty_reference
            empty = current.crop(ref)
            if (source_changed and np.any(empty != empty[0, 0]) and current.same(before, ref, ref)
                    and same_pixels(current.crop(layout.source.icon), empty)):
                vacancy_source = "matched_visible_empty_slot"
        if vacancy_source is None:
            # Missing OCR, a filtered-out slot and a collapsed bag are not an empty source.
            blockers.append("source_vacancy_unconfirmed")
    else:
        icon_matched = None
        if (expected_slot is None or expected_template is None or expected_filter is None or source_item is None
                or not all(_is(_field(obs, "selected_slot"), expected_slot)
                           and _is(_field(obs, "template"), expected_template)
                           and _is(obs.fields.get("filter_1", {}).get("value"), expected_filter)
                           for obs in (before, current))):
            blockers.append("equipment_context_unconfirmed")
        if (source_changed or source_item is None
                or not all(_matches_item(_field(obs, "source_tooltip"), source_item, equipped=True)
                           for obs in (before, current))):
            blockers.append("partner_slot_unconfirmed")
        if not _matches_item(_field(current, "destination_tooltip"), item, equipped=True):
            blockers.append("destination_item_unconfirmed")
        if require_tooltip_identity:
            prior_item = _equipped_item(_field(before, "destination_tooltip"))
            if prior_item is None:
                status = "unknown"
                blockers.append("prior_destination_item_unconfirmed")
            elif _is(prior_item.replace("’", "'"), item.replace("’", "'")):
                status = "already_expected"
                blockers.append("destination_already_had_expected_item")
            else:
                status = "different_item"
            identities["destination_before"] = {"observed": prior_item, "status": status}

    if mode == "bank" or require_tooltip_identity:
        # Equipment's first filter is already checked against the requested value.
        for i in range(1 if mode == "bank" else 2, len(layout.filters) + 1):
            filter_key = f"filter_{i}"
            prior_filter = _field(before, filter_key)
            if prior_filter is None or not _is(_field(current, filter_key), prior_filter):
                blockers.append(f"{filter_key}_changed_or_unconfirmed")
    result: dict[str, Any] = {
        "blockers": blockers, "verification": "unknown" if blockers else "verified",
        "source_changed": source_changed, "destination_changed": destination_changed,
        "destination_matches_prior_source_icon": icon_matched, "source_vacancy_evidence": vacancy_source,
        "manual_checks": ["If a tooltip covers the slot or menu, move the pointer without clicking.",
                          "Verify both filters and that neither relevant bag is collapsed. Do not repeat an unconfirmed transfer or equip."],
    }
    if require_tooltip_identity:
        result["tooltip_identities"] = identities
    return result


def read_preview(obs: Observation, layout: PreviewLayout) -> None:
    obs.text("preview_title", layout.title)


def preview_review(before: Observation, current: Observation, old: PreviewLayout, layout: PreviewLayout) -> dict[str, Any]:
    same_layout = old == layout
    title_stable = same_layout and current.same(before, old.title, layout.title)
    visible = all(_is(_field(obs, "preview_title"), "Equipment Preview", "Preview") for obs in (before, current))
    changed = not current.same(before, old.model, layout.model) if title_stable and visible else None
    return {"blockers": [] if changed is not None else ["preview_panel_moved_or_unconfirmed"],
            "model_pixels_changed": changed, "title_landmark_unchanged": title_stable, "orientation": "unknown",
            "comparison": "unknown" if changed is None else ("appearance_changed" if changed else "unchanged"),
            "manual_checks": ["Inspect the same asymmetric equipment detail to distinguish front and back; model animation is not rotation."]}
