from __future__ import annotations

import base64
from io import BytesIO
from types import SimpleNamespace

import numpy as np
from PIL import Image
import pytest

from winact_mcp.backends.capture import CaptureFrame
from winact_mcp.extensions.gw2_review import Ask, Coin, PreviewLayout, Slot, SlotsLayout, TradingPostLayout, UpgradeLayout
from winact_mcp.state.frames import Rectangle
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.gw2_review import handlers


class Desktop:
    def __init__(self) -> None:
        self.pixels = np.zeros((150, 210, 3), dtype=np.uint8)
        self.text: dict[int, str] = {}
        self.hwnd = 10
        self.clear = True
        self.captures = 0
        self.after_capture = None
        self.cursor = (0, 0)
        self.tools = handlers(ToolContext(backends={
            "capture_selector": self, "active_window": self.window, "windows": self,
            "display_topology": self, "hit_test": self.hit_test, "region_ocr": self.ocr,
        }))

    def window(self):
        return {"hwnd": self.hwnd, "process_id": 9, "rect": {"left": -210, "top": 0, "width": 210, "height": 150},
                "process": r"C:\Games\GW2\Gw2-64.exe", "title": "Guild Wars 2", "visible": True}

    def snapshot(self):
        return SimpleNamespace(generation=1, virtual_bounds=(-210, 0, 0, 150))

    def hit_test(self, x, y):
        return {"window": self.window()}

    def cursor_position(self):
        return self.cursor

    def regions_unoccluded(self, hwnd, regions):
        return self.clear

    def capture(self, *, requested_backend, region, target, monitor):
        self.captures += 1
        left, top = region.left + 210, region.top
        data = self.pixels[top:top + region.height, left:left + region.width].tobytes()
        if self.after_capture:
            self.after_capture()
        return CaptureFrame("fake", region.width, region.height, region.width * 3, "RGB8", data)

    def ocr(self, pixels, **kwargs):
        return {"available": True, "backend": "fixture", "confidence": 1,
                "text": self.text.get(int(pixels[0, 0, 0]), "")}

    def draw(self, r, color):
        r.crop(self.pixels)[:] = color

    def write(self, r, text):
        if text not in self.text.values():
            self.text[len(self.text) + 1] = text
        code = next(k for k, v in self.text.items() if v == text)
        self.draw(r, (code, 0, 0))


def rect(x, y, width=12, height=10):
    return Rectangle(left=x, top=y, width=width, height=height)


def data(result):
    return result.structuredContent["data"] if hasattr(result, "structuredContent") else result.data


def place_coins(d, x, y, n, color=(176, 97, 72)):
    coin = Coin(digits=rect(x, y), icon=rect(x + 13, y), denomination="copper")
    d.write(coin.digits, str(n))
    # A gradient distinguishes a shaded glyph from a flat matching background.
    coin.icon.crop(d.pixels)[:] = color
    coin.icon.crop(d.pixels)[3:5, 3:5] += 15
    return [coin]


def trading(d):
    lyt = TradingPostLayout(panel=rect(5, 4, 195, 142), item=rect(10, 12, 80),
                            quantity_label=rect(10, 40), quantity=rect(26, 40),
                            quantity_focus_marker=rect(40, 40), unit_label=rect(10, 56),
                            unit_price=place_coins(d, 26, 56, 21), total_label=rect(10, 72),
                            total_price=place_coins(d, 26, 72, 20), buy_button=rect(10, 88),
                            asks=[Ask(quantity=rect(102, y), price=place_coins(d, 120, y, p))
                                  for y, p in ((56, 20), (72, 21))])
    for box, text in ((lyt.item, "Glob of\nEctoplasm"), (lyt.quantity_label, "Quantity"), (lyt.quantity, "5"),
                      (lyt.unit_label, "Max. Price"), (lyt.total_label, "Total Price"), (lyt.buy_button, "Buy Instantly"),
                      (lyt.asks[0].quantity, "2"), (lyt.asks[1].quantity, "4,000")):
        d.write(box, text)
    return lyt, {"item": "Glob of Ectoplasm", "quantity": 5, "max_unit_copper": 21, "max_total_copper": 105}


@pytest.mark.parametrize("scenario, blocker", [
    ("valid", None), ("stale", "total_does_not_match_asks"), ("icon", "total_limit_unconfirmed_or_exceeded"),
    ("focus", "focus_transition_unconfirmed"), ("race", "panel_changed_during_review"), ("wrap", None),
])
def test_trading_post_gate_uses_fresh_amounts_and_seller_tiers(scenario, blocker):
    d = Desktop()
    lyt, request = trading(d)
    tool = d.tools["gw2_trading_post_review"]
    baseline = data(tool(10, lyt, **request))
    d.write(lyt.total_price[0].digits, "20" if scenario == "stale" else "3")
    if scenario != "stale":
        silver = Coin(digits=rect(26, 72), icon=rect(39, 72), denomination="silver")
        copper = place_coins(d, 53, 72, 3)[0]
        lyt = lyt.model_copy(update={"total_price": [silver, copper]})
        d.write(silver.digits, "1")
        d.draw(silver.icon, (150, 153, 158))
        silver.icon.crop(d.pixels)[3:5, 3:5] += 25
        if scenario == "icon":
            d.draw(silver.icon, (210, 178, 50))
    if scenario == "wrap":
        d.write(lyt.item, "Glob of Ectoplasm")
        # The old quantity position now contains an unrelated price value.
        d.write(lyt.quantity, "21")
        lyt = lyt.model_copy(update={"quantity_label": rect(10, 26), "quantity": rect(26, 26),
                                    "quantity_focus_marker": rect(40, 26)})
        d.write(lyt.quantity_label, "Quantity")
        d.write(lyt.quantity, "5")
    if scenario != "focus":
        d.draw(lyt.quantity_focus_marker, (4, 10, 20))
    if scenario == "race":
        d.after_capture = lambda: d.write(lyt.quantity, "4") if d.captures == 2 else None
    result = tool(10, lyt, compare_to=baseline["review_id"], **request)
    assert data(result)["input_sent"] is False
    assert data(result)["calculated_total_copper"] == 103
    if blocker:
        assert data(result)["confirmation_gate"] == "blocked"
        assert blocker in data(result)["blockers"]
    else:
        assert d.captures == 3  # final evidence is checked again after OCR
        assert data(result)["confirmation_gate"] == "ready_for_manual_review"
        assert data(result)["field_changes"]["total_price"] == {"before": 20, "after": 103}
        assert data(result)["matched_asks"] == [{"unit_copper": 20, "quantity": 2}, {"unit_copper": 21, "quantity": 3}]
        image = np.asarray(Image.open(BytesIO(base64.b64decode(result.content[0].data))))
        assert image[lyt.quantity_focus_marker.top - lyt.panel.top, lyt.quantity_focus_marker.left - lyt.panel.left].tolist() == [0, 0, 0]
        assert image[lyt.panel.height + lyt.quantity_focus_marker.top - lyt.panel.top,
                     lyt.quantity_focus_marker.left - lyt.panel.left].tolist() == [4, 10, 20]
    assert tool(10, lyt, compare_to=baseline["review_id"], **request).error == "review_baseline_unavailable"


@pytest.mark.parametrize("state", ["hover", "warning_unreadable", "clicked"])
def test_upgrade_wont_treat_hover_or_unreadable_warning_as_safe(state):
    d = Desktop()
    lyt = UpgradeLayout(panel=rect(5, 4, 195, 142), equipment=rect(10, 10), upgrade=rect(25, 10),
                        selected_slot=rect(40, 10), selection_marker=rect(55, 10), warning=rect(70, 10),
                        upgrade_button=rect(85, 10))
    d.write(lyt.equipment, "Wupwup Impaler")
    d.write(lyt.upgrade, "Superior Sigil of Force")
    d.write(lyt.selected_slot, "Unused Upgrade Slot")
    d.write(lyt.upgrade_button, "Upgrade")
    d.write(lyt.warning, "This will destroy the current upgrade.")
    lyt.warning.crop(d.pixels)[1:] = (230, 30, 20)
    tool = d.tools["gw2_upgrade_review"]
    intent = {"equipment": "Wupwup Impaler", "upgrade": "Superior Sigil of Force"}
    key = data(tool(10, lyt, **intent))["review_id"]
    d.draw(lyt.selection_marker, (30, 70, 5))
    if state == "hover":
        d.cursor = (-150, 15)
    if state != "hover":
        d.draw(lyt.warning, (0, 0, 0))
    if state == "warning_unreadable":
        lyt.warning.crop(d.pixels)[1:] = (230, 30, 20)
    result = data(tool(10, lyt, compare_to=key, **intent))
    assert result["confirmation_gate"] == ("ready_for_manual_review" if state == "clicked" else "blocked")
    if state == "hover":
        assert "empty_slot_selection_unconfirmed" in result["blockers"]
    if state != "clicked":
        assert "replacement_warning_not_proven_clear" in result["blockers"]


@pytest.mark.parametrize("visible_empty", [False, True])
def test_bank_requires_positive_vacancy_evidence(visible_empty):
    d = Desktop()
    lyt = SlotsLayout(panel=rect(5, 4, 195, 142), heading=rect(10, 10),
                      source=Slot(icon=rect(25, 10), tooltip=rect(40, 10)), destination=Slot(icon=rect(55, 10)),
                      source_empty_reference=rect(70, 10))
    assert lyt.source_empty_reference is not None
    empty = lyt.source_empty_reference.crop(d.pixels)
    empty[3:8, 3:8] = (10, 11, 10)
    d.write(lyt.heading, "Bank")
    d.write(lyt.source.tooltip, "Wupwup Guise")
    lyt.source.icon.crop(d.pixels)[3:8, 3:8] = (40, 50, 60)
    tool = d.tools["gw2_slots_review"]
    key = data(tool(10, lyt, "bank", "Wupwup Guise"))["review_id"]
    lyt.destination.icon.crop(d.pixels)[:] = lyt.source.icon.crop(d.pixels)
    d.draw(lyt.source.icon, empty if visible_empty else 0)
    d.draw(lyt.source.tooltip, 0)
    result = data(tool(10, lyt, "bank", "Wupwup Guise", compare_to=key))
    assert result["destination_matches_prior_source_icon"] is True
    assert result["verification"] == ("verified" if visible_empty else "unknown")
    assert result["blockers"] == ([] if visible_empty else ["source_vacancy_unconfirmed"])
    assert result["source_vacancy_evidence"] == ("matched_visible_empty_slot" if visible_empty else None)


@pytest.mark.parametrize("case, status, blockers", [
    ("different_rendering", "matched", []),
    ("lookalike", "mismatch", ["destination_item_unconfirmed"]),
    ("wrong_hover", "unknown", ["destination_item_unconfirmed"]),
    ("missing_title", "unknown", ["destination_item_unconfirmed"]),
    ("collapsed_source", "matched", ["source_vacancy_unconfirmed"]),
])
def test_bank_tooltip_identity_follows_hover_without_treating_a_missing_slot_as_empty(case, status, blockers):
    d = Desktop()
    title = rect(85, 35, 70)
    lyt = SlotsLayout(panel=rect(5, 4, 195, 142), heading=rect(10, 10),
                      source=Slot(icon=rect(25, 10), tooltip=title), destination=Slot(icon=rect(55, 10)),
                      source_empty_reference=rect(70, 10))
    d.write(lyt.heading, "Bank")
    d.write(title, "Wupwup Guise")
    d.cursor = (-184, 11)
    lyt.source.icon.crop(d.pixels)[3:8, 3:8] = (40, 50, 60)
    empty = lyt.source_empty_reference.crop(d.pixels)
    empty[3:8, 3:8] = (10, 11, 10)
    tool = d.tools["gw2_slots_review"]
    intent = {"mode": "bank", "item": "Wupwup Guise", "require_tooltip_identity": True}
    key = data(tool(10, lyt, **intent))["review_id"]

    after = lyt.model_copy(update={"source": Slot(icon=lyt.source.icon),
                                   "destination": Slot(icon=lyt.destination.icon, tooltip=title)})
    lyt.destination.icon.crop(d.pixels)[:] = lyt.source.icon.crop(d.pixels)
    if case == "different_rendering":
        lyt.destination.icon.crop(d.pixels)[3:8, 3:8] = (60, 70, 80)
    d.draw(lyt.source.icon, 0 if case == "collapsed_source" else empty)
    if case == "lookalike":
        d.write(title, "Other Guise")
    if case == "missing_title":
        d.draw(title, 0)
    d.cursor = (-184 if case == "wrong_hover" else -154, 11)

    result = data(tool(10, after, compare_to=key, **intent))
    assert result["blockers"] == blockers
    assert result["verification"] == ("unknown" if blockers else "verified")
    assert result["destination_matches_prior_source_icon"] is (case != "different_rendering")
    assert result["tooltip_identities"]["destination_after"]["status"] == status
    assert result["input_sent"] is False


def test_tooltip_identity_mode_still_rejects_moving_a_bank_slot():
    d = Desktop()
    lyt = SlotsLayout(panel=rect(5, 4, 195, 142), heading=rect(10, 10),
                      source=Slot(icon=rect(25, 10), tooltip=rect(85, 35)),
                      destination=Slot(icon=rect(55, 10)))
    d.write(lyt.heading, "Bank")
    tool = d.tools["gw2_slots_review"]
    intent = {"mode": "bank", "item": "Wupwup Guise", "require_tooltip_identity": True}
    key = data(tool(10, lyt, **intent))["review_id"]
    moved = lyt.model_copy(update={"destination": Slot(icon=rect(55, 25), tooltip=rect(85, 35)),
                                   "source": Slot(icon=lyt.source.icon)})
    assert tool(10, moved, compare_to=key, **intent).error == "review_layout_changed"


def test_equipment_pair_requires_correct_filter_and_keeps_partner_evidence():
    d = Desktop()
    lyt = SlotsLayout(panel=rect(5, 4, 195, 142), heading=rect(10, 10),
                      source=Slot(icon=rect(25, 10), tooltip=rect(40, 10)),
                      destination=Slot(icon=rect(55, 10), tooltip=rect(70, 10)), selected_slot=rect(85, 10),
                      template=rect(100, 10), filters=[rect(115, 10)])
    for box, text in ((lyt.heading, "Equipment"), (lyt.source.tooltip, "Currently Equipped\nMultifaceted Difluorite Earrings"),
                      (lyt.destination.tooltip, "Currently Equipped\nOld Earring"), (lyt.selected_slot, "Invader's Accessory"),
                      (lyt.template, "Template 1"), (lyt.filters[0], "Accessories")):
        d.write(box, text)
    tool = d.tools["gw2_slots_review"]
    intent = {"source_item": "Multifaceted Difluorite Earrings", "expected_slot": "Invader's Accessory",
              "expected_template": "Template 1", "expected_filter": "Accessories"}
    key = data(tool(10, lyt, "equipment", "Magister’s Field Journal", **intent))["review_id"]
    d.write(lyt.destination.tooltip, "Currently Equipped\nMagister’s Field Journal")
    d.write(lyt.filters[0], "Relic")
    d.draw(lyt.destination.icon, (20, 50, 10))
    result = data(tool(10, lyt, "equipment", "Magister’s Field Journal", compare_to=key, **intent))
    assert result["blockers"] == ["equipment_context_unconfirmed"]
    assert result["field_changes"]["filter_1"] == {"before": "Accessories", "after": "Relic"}


@pytest.mark.parametrize("prior_tooltip, status, blockers", [
    ("Currently Equipped\nOld Earring", "different_item", []),
    ("Currently Equipped\nMagister's Field Journal", "already_expected", ["destination_already_had_expected_item"]),
    ("Magister’s Field Journal", "unknown", ["prior_destination_item_unconfirmed"]),
])
def test_equipment_tooltip_identity_distinguishes_replacement_from_icon_change(prior_tooltip, status, blockers):
    d = Desktop()
    lyt = SlotsLayout(panel=rect(5, 4, 195, 142), heading=rect(10, 10),
                      source=Slot(icon=rect(25, 10), tooltip=rect(40, 10)),
                      destination=Slot(icon=rect(55, 10), tooltip=rect(70, 10)), selected_slot=rect(85, 10),
                      template=rect(100, 10), filters=[rect(115, 10)])
    for box, text in ((lyt.heading, "Equipment"), (lyt.source.tooltip, "Currently Equipped\nMultifaceted Difluorite Earrings"),
                      (lyt.destination.tooltip, prior_tooltip), (lyt.selected_slot, "Invader's Accessory"),
                      (lyt.template, "Template 1"), (lyt.filters[0], "Accessories")):
        d.write(box, text)
    tool = d.tools["gw2_slots_review"]
    intent = {"mode": "equipment", "item": "Magister’s Field Journal", "require_tooltip_identity": True,
              "source_item": "Multifaceted Difluorite Earrings", "expected_slot": "Invader's Accessory",
              "expected_template": "Template 1", "expected_filter": "Accessories"}
    key = data(tool(10, lyt, **intent))["review_id"]
    d.write(lyt.destination.tooltip, "Currently Equipped\nMagister’s Field Journal")
    d.draw(lyt.destination.icon, (20, 50, 10))

    result = data(tool(10, lyt, compare_to=key, **intent))
    assert result["blockers"] == blockers
    assert result["verification"] == ("unknown" if blockers else "verified")
    assert result["tooltip_identities"]["destination_before"]["status"] == status


def test_preview_reports_appearance_not_rotation_and_refuses_an_occluded_comparison():
    d = Desktop()
    lyt = PreviewLayout(panel=rect(5, 4, 195, 142), title=rect(10, 10), model=rect(20, 60, 50, 50))
    d.write(lyt.title, "Equipment Preview")
    tool = d.tools["gw2_preview_review"]
    key = data(tool(10, lyt))["review_id"]
    d.draw(lyt.model, (80, 50, 60))
    paired = data(tool(10, lyt, compare_to=key))
    assert paired["comparison"] == "appearance_changed"
    assert paired["orientation"] == "unknown"
    key = data(tool(10, lyt))["review_id"]
    moved = lyt.model_copy(update={"title": rect(25, 20), "model": rect(40, 60, 50, 50)})
    d.write(moved.title, "Equipment Preview")
    paired = data(tool(10, moved, compare_to=key))
    assert paired["comparison"] == "unknown"
    assert paired["blockers"] == ["preview_panel_moved_or_unconfirmed"]
    key = data(tool(10, lyt))["review_id"]
    d.clear = False
    error = tool(10, lyt, compare_to=key)
    assert error.error == "occluded"
    assert d.captures == 5


def test_trading_rejects_baseline_from_replaced_hwnd_even_at_same_pid():
    d = Desktop()
    lyt, intent = trading(d)
    tool = d.tools["gw2_trading_post_review"]
    key = data(tool(10, lyt, **intent))["review_id"]
    d.hwnd = 11
    assert tool(11, lyt, compare_to=key, **intent).error == "review_target_changed"
    assert d.captures == 1
