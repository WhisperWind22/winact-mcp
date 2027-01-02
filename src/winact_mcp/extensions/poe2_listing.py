"""Read-only, lease-bound PoE 2 listing checks; never authorize a confirmation."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
import re
import secrets
import time
from typing import TYPE_CHECKING, Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr

from winact_mcp.core.item_evidence import ocr_session
from winact_mcp.core.tooltip import _changed
from winact_mcp.core.vision import RegionReading, RegionRequest, RegionSpec, read_observed_regions, region_points
from winact_mcp.extensions.grid_calibration import calibrate
from winact_mcp.extensions.poe2 import ITEM_DIVIDER, ItemCopy, validated_copy, matches_process, parse_item
from winact_mcp.extensions.slot_vision import tiled_slot_match
from winact_mcp.ocr.reading import Language, normalize_text
from winact_mcp.state.frames import Frame, FrameRefusal, FrameWindow, Point, Rectangle

if TYPE_CHECKING:
    from winact_mcp.tools.checked import CheckedTools

# A one-shot composition handoff: the comparison factory is loaded before
# checked.py. Only its own checked instance can resolve its evidence later.
COMPOSITION_KEY = '_poe2_listing_composition'

_Ref = Annotated[StrictStr, Field(pattern=r'^[0-9a-f]{32}$')]
_Label = Annotated[StrictStr, Field(min_length=1, max_length=128)]
_Token = Annotated[StrictStr, Field(min_length=1, max_length=128, repr=False)]
Currency = Literal['exalted', 'divine', 'chaos']
_CURRENCIES: dict[str, Currency] = {
    'ex': 'exalted', 'exa': 'exalted', 'exalted': 'exalted', 'exalted orb': 'exalted',
    'сфера возвышения': 'exalted',
    'div': 'divine', 'divine': 'divine', 'divine orb': 'divine', 'божественная сфера': 'divine',
    'chaos': 'chaos', 'chaos orb': 'chaos', 'сфера хаоса': 'chaos',
}
_AMOUNT_PATTERN = r'[0-9]{1,9}(?:[.,][0-9]{1,6})?'
_PRICE_NOTE = re.compile(rf'~b/o\s+({_AMOUNT_PATTERN})\s+(\S+)', re.IGNORECASE)
_NOTE_LABEL = re.compile(r'^(?:(?:Note|Примечание):\s*)?(?=~)', re.IGNORECASE)
_DIALOG_HEADINGS = frozenset({'set price', 'установить цену'})
_SHOP_HEADINGS = frozenset({'merchant shop', 'лавка торговца'})
_PRICE_LABELS = frozenset({'price', 'цена'})
_CURRENCY_LABELS = frozenset({'currency', 'валюта'})


class _Evidence(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True, frozen=True)


class ListingPrice(_Evidence):
    amount: Annotated[StrictStr, Field(pattern=rf'^{_AMOUNT_PATTERN}$', description='Positive decimal amount.')]
    currency: Currency


class ScanCopy(_Evidence):
    """A usable row from the latest strict inspect_item/inspect_many on this lease."""

    operation_id: _Ref
    text_ref: Annotated[StrictStr, Field(pattern=r'^text:[a-zA-Z0-9_.:-]{1,128}$')]


class Landmark(_Evidence):
    region: Rectangle
    text: _Label


class DialogLayout(_Evidence):
    heading: Landmark
    item: Rectangle
    amount: Rectangle
    currency: Rectangle


class ShopBaseline(_Evidence):
    frame_id: Annotated[_Ref, Field(description='Saved observe frame of the shop before opening the dialog.')]
    heading: Landmark
    destination: Annotated[Rectangle, Field(description='Window-relative footprint where the new lot is expected.')]
    empty_reference: Annotated[Rectangle, Field(description='Window-relative empty cell of the same shop grid.')]


class ListingBefore(_Evidence):
    phase: Literal['before']
    control_lease_token: _Token
    hwnd: Annotated[StrictInt, Field(gt=0)]
    source: ScanCopy
    expected: ListingPrice
    dialog: DialogLayout
    shop: ShopBaseline
    language: Language = 'auto'


class ListingAfter(_Evidence):
    phase: Literal['after']
    control_lease_token: _Token
    check_id: _Ref
    lot: ScanCopy | None = None


# Compact discovery replaces model references with generic objects. Use a
# disjunction that remains valid there; each complete model requires its phase.
ListingCheck = ListingBefore | ListingAfter


@dataclass(frozen=True, slots=True, repr=False)
class _Copy:
    text: str
    frame: Frame
    point: Point
    confirmation: str
    tool: str


@dataclass(frozen=True, slots=True, repr=False)
class _Pending:
    key: str
    owner: str
    expires: float
    window: FrameWindow
    shop: ShopBaseline
    dialog: DialogLayout
    expected: ListingPrice
    language: Language
    source_operation_id: str
    source_tool: str
    source: ItemCopy
    empty_slot: bytes
    shop_context: bytes


def _local(frame: Frame, box: Rectangle) -> Rectangle:
    x = frame.window.bounds.left + box.left - frame.region.left
    y = frame.window.bounds.top + box.top - frame.region.top
    if min(x, y) < 0 or x + box.width > frame.region.width or y + box.height > frame.region.height:
        raise FrameRefusal('listing_region_unavailable')
    return box.model_copy(update={'left': x, 'top': y})


def _tile(frame: Frame, box: Rectangle) -> Any:
    return _local(frame, box).crop(frame.pixels)


def _digest(frame: Frame, box: Rectangle) -> bytes:
    import numpy as np

    return sha256(np.ascontiguousarray(_tile(frame, box)).data).digest()


def _contains(parent: Rectangle, child: Rectangle) -> bool:
    return (parent.left <= child.left and parent.top <= child.top
            and child.left + child.width <= parent.left + parent.width
            and child.top + child.height <= parent.top + parent.height)


def _fit_slots(frame: Frame, shop: ShopBaseline) -> bool:
    try:
        grid, size = calibrate(frame.pixels)
    except FrameRefusal:
        return False
    if shop.heading.region.top + shop.heading.region.height > grid.top:
        return False

    def slots(box: Rectangle) -> tuple[int, int] | None:
        if not _contains(grid, box):
            return None
        col, end_col = (round((x - grid.left) * size / grid.width)
                        for x in (box.left, box.left + box.width))
        row, end_row = (round((y - grid.top) * size / grid.height)
                        for y in (box.top, box.top + box.height))
        if (end_col <= col or end_row <= row
                or any(abs(index * span / size + origin - edge) > 1
                       for index, span, origin, edge in (
                           (col, grid.width, grid.left, box.left),
                           (end_col, grid.width, grid.left, box.left + box.width),
                           (row, grid.height, grid.top, box.top),
                           (end_row, grid.height, grid.top, box.top + box.height),
                       ))):
            return None
        return end_col - col, end_row - row

    if slots(shop.empty_reference) != (1, 1) or slots(shop.destination) is None:
        return False
    # The caller-selected reference is not authoritative. Reject textured
    # contents even if the destination is visually identical to that cell.
    import numpy as np

    interior = _tile(frame, shop.empty_reference)[1:-1, 1:-1]
    return bool(interior.size and np.ptp(interior, axis=(0, 1)).max() <= 2)


def _context_digest(frame: Frame, destination: Rectangle) -> bytes | None:
    """Pin all observed shop chrome, including the selected tab, except the one lot."""
    import numpy as np

    if frame.region != frame.window.bounds:
        return None
    slot = _local(frame, destination)
    pixels = frame.pixels
    x, y, r, b = slot.left, slot.top, slot.left + slot.width, slot.top + slot.height
    digest = sha256()
    for part in (pixels[:y], pixels[y:b, :x], pixels[y:b, r:], pixels[b:]):
        if part.size:
            digest.update(np.ascontiguousarray(part).data)
    return digest.digest()


def _observed_dialog(baseline: Frame, frame: Frame) -> Rectangle | None:
    """Only a bounded, isolated, changed rectangle can supply modal fields."""
    import numpy as np

    if baseline.region != frame.region or frame.region != frame.window.bounds:
        return None
    changed = _changed(baseline.pixels, frame.pixels, 0)
    ys, xs = np.flatnonzero(changed.any(axis=1)), np.flatnonzero(changed.any(axis=0))
    if not xs.size or not ys.size:
        return None
    x, y, r, b = int(xs[0]), int(ys[0]), int(xs[-1]) + 1, int(ys[-1]) + 1
    if min(x, y, frame.region.width - r, frame.region.height - b) < 1:
        return None
    patch = changed[y:b, x:r]
    if patch.size > changed.size / 2 or patch.mean() < .9 or not all(
        edge.mean() >= .95 for edge in (patch[0], patch[-1], patch[:, 0], patch[:, -1])
    ):
        return None
    return Rectangle(left=x, top=y, width=r - x, height=b - y)


def _labeled_text(text: str | None, labels: frozenset[str]) -> str | None:
    matches = []
    for line in (text or '').splitlines():
        label, sep, value = normalize_text(line).partition(':')
        if sep and label in labels:
            matches.append(value.strip())
    return matches[0] if len(matches) == 1 and matches[0] else None


def _amount(value: str | None) -> Decimal | None:
    if value is None or re.fullmatch(_AMOUNT_PATTERN, value.strip()) is None:
        return None
    decimal = Decimal(value.strip().replace(',', '.'))
    return decimal if decimal > 0 else None


def _currency(value: str | None) -> Currency | None:
    return _CURRENCIES.get(normalize_text(value)) if value else None


def _value(row: RegionReading) -> str | None:
    return row.text if row.status == 'confirmed' else None


def _equal(row: RegionReading, expected: str) -> bool:
    value = _value(row)
    return value is not None and normalize_text(value) == normalize_text(expected)


def _report(row: RegionReading, box: Rectangle, value: str | None) -> dict[str, Any]:
    return {'region': box.model_dump(), 'value': value, 'confidence': row.confidence,
            'status': row.status if value is not None or row.status != 'confirmed' else 'uncertain'}


def _split_note(text: str) -> tuple[ItemCopy, tuple[Decimal | None, Currency | None] | None]:
    lines = text.rstrip().splitlines()
    notes = [(i, line[marker.end():]) for i, raw in enumerate(lines)
             if (marker := _NOTE_LABEL.match(line := raw.strip()))]
    price = None
    if notes:
        index, note = notes[0]
        if len(notes) != 1 or index != len(lines) - 1:
            raise ValueError('invalid_listing_note')
        lines.pop()
        match = _PRICE_NOTE.fullmatch(note)
        price = (_amount(match[1]), _currency(match[2])) if match else (None, None)
    body = '\n'.join(lines).rstrip().removesuffix('\n' + ITEM_DIVIDER).rstrip()
    return validated_copy(body), price


class ListingChecks:
    """One bounded pending check; no retained pixels, price notes or credentials."""

    def __init__(self) -> None:
        self.checked: CheckedTools | None = None
        self.pending: _Pending | None = None

    @staticmethod
    def _authorize(app: CheckedTools, token: str) -> str:
        if not all(app.context.check_policy(tool, {}) for tool in (
            'compare_items', 'observe', 'screenshot', 'read_regions', 'operation_results', 'get_clipboard',
        )):
            raise FrameRefusal('policy_denied')
        app.lease.check_expiry()
        lease = app.lease.validate(token=token) if token.isascii() else {}
        if not lease.get('ok'):
            raise FrameRefusal('control_lease_required')
        return str(lease['lease']['input_owner'])

    @staticmethod
    def _copy(app: CheckedTools, ref: ScanCopy, token: str) -> _Copy:
        scan = app.scans.find(ref.operation_id, token)
        if (scan is None or scan.operation_id != ref.operation_id or scan.running
                or scan.tool not in ('inspect_item', 'inspect_many')):
            raise FrameRefusal('listing_copy_unavailable')
        row = next((row for row in scan.rows if row.get('text_ref') == ref.text_ref), None)
        text = scan.texts.get(ref.text_ref)
        if (not text or not row or not row.get('usable') or not row.get('fresh')
                or row.get('confirmation') not in ('pid_matched', 'tooltip_confirmed', 'repeat_copy_confirmed')
                or not (scan.strict or row.get('guard_mode') == 'strict')
                or (scan.details and scan.details.get('operation_error'))):
            raise FrameRefusal('listing_copy_unavailable')
        if not app.context.check_policy(scan.tool, {}):
            raise FrameRefusal('listing_copy_unavailable')
        try:
            frame = app.frames.reference(scan.frame_id)
        except FrameRefusal:
            raise FrameRefusal('listing_copy_unavailable') from None
        return _Copy(text, frame, (row['x'], row['y']), row['confirmation'], scan.tool)

    def _read(self, app: CheckedTools, frame: Frame, fields: dict[str, Rectangle], token: str,
              language: Language) -> dict[str, RegionReading]:
        regions: list[RegionRequest] = [
            RegionSpec(id=name, **_local(frame, box).model_dump()) for name, box in fields.items()
        ]

        def check() -> None:
            self._authorize(app, token)
            frame.check_age()
            app.target.check(frame)

        capture = Rectangle(left=0, top=0, width=frame.region.width, height=frame.region.height)
        with ocr_session():
            return {r.id: r for r in read_observed_regions(app.context, app.target, frame, frame.pixels, capture,
                                                          regions, language=language, min_confidence=.8, check=check)}

    def run(self, request: ListingBefore | ListingAfter) -> dict[str, Any]:
        app = self.checked
        if app is None:
            raise FrameRefusal('listing_observation_unavailable')
        token = request.control_lease_token
        with app.lease.operation():
            owner = self._authorize(app, token)
            if isinstance(request, ListingBefore):
                return self._before(app, request, owner, token)
            return self._after(app, request, owner, token)

    def _before(self, app: CheckedTools, req: ListingBefore, owner: str, token: str) -> dict[str, Any]:
        copy = self._copy(app, req.source, token)
        source, note = _split_note(copy.text)
        expected = _amount(req.expected.amount)
        if note is not None or expected is None:
            raise FrameRefusal('invalid_listing_source_or_price')
        item = parse_item(copy.text, standard_only=True)
        shop, dialog = req.shop, req.dialog
        fields = {'heading': dialog.heading.region, 'item': dialog.item,
                  'amount': dialog.amount, 'currency': dialog.currency}
        regions = list(fields.values())
        shop_regions = (shop.heading.region, shop.destination, shop.empty_reference)
        if (any(box.overlaps(other) for group in (regions, shop_regions)
                for i, box in enumerate(group) for other in group[:i])
                or shop.heading.region.overlaps(dialog.heading.region)
                or normalize_text(shop.heading.text) == normalize_text(dialog.heading.text)):
            raise FrameRefusal('invalid_listing_geometry')
        baseline = app.frames.reference(shop.frame_id)
        frame = app.target.observe(req.hwnd, None, actionable=False)
        if frame.window != copy.frame.window or frame.window != baseline.window or not matches_process(frame.window.process):
            raise FrameRefusal('listing_target_mismatch')
        modal = _observed_dialog(baseline, frame)
        if (modal is None or not all(_contains(modal, box) for box in regions)
                or any(modal.overlaps(box) for box in shop_regions)):
            raise FrameRefusal('listing_dialog_geometry_unconfirmed')
        rows = self._read(app, frame, {**fields, 'modal': modal}, token, req.language)
        observed_item = _value(rows['item'])
        price_text = _labeled_text(_value(rows['amount']), _PRICE_LABELS)
        currency_text = _labeled_text(_value(rows['currency']), _CURRENCY_LABELS)
        amount = _amount(price_text)
        currency = _currency(currency_text)
        modal_text = _value(rows['modal'])
        modal_lines = set(map(normalize_text, (modal_text or '').splitlines()))
        labels = {normalize_text(value) for value in (item['name'], item['base_type']) if value}
        reasons = []
        if (normalize_text(dialog.heading.text) not in _DIALOG_HEADINGS or not _equal(rows['heading'], dialog.heading.text)
                or normalize_text(dialog.heading.text) not in modal_lines
                or (observed_item is not None and normalize_text(observed_item) not in modal_lines)
                or price_text != _labeled_text(modal_text, _PRICE_LABELS)
                or currency_text != _labeled_text(modal_text, _CURRENCY_LABELS)):
            reasons.append('dialog_not_confirmed')
        if observed_item is None or normalize_text(observed_item) not in labels:
            reasons.append('item_label_unconfirmed' if observed_item is None else 'item_label_mismatch')
        if amount != expected:
            reasons.append('amount_unconfirmed' if amount is None else 'amount_mismatch')
        if currency != req.expected.currency:
            reasons.append('currency_unconfirmed' if currency is None else 'currency_mismatch')
        heading = self._read(app, baseline, {'shop': shop.heading.region}, token, req.language)['shop']
        shop_context = _context_digest(baseline, shop.destination)
        if (shop_context is None or normalize_text(shop.heading.text) not in _SHOP_HEADINGS
                or not _equal(heading, shop.heading.text) or not _fit_slots(baseline, shop)
                or not tiled_slot_match(_tile(baseline, shop.destination), _tile(baseline, shop.empty_reference))):
            reasons.append('shop_baseline_unconfirmed')
        # A name/base from the dialog is never authority to confirm, even when the price matches.
        data: dict[str, Any] = {'phase': 'before', 'status': 'mismatch' if reasons else 'price_matched',
                                'input_sent': False, 'confirmation_authorized': False,
                                'instance_identity': 'unresolved', 'source_confirmation': copy.confirmation,
                                'differences': reasons, 'coordinate_space': 'window_pixels', 'fields': {
            key: _report(rows[key], box, value) for (key, box), value in zip(fields.items(), (
                _value(rows['heading']), observed_item, str(amount) if amount is not None else None, currency,
            ), strict=True)
        }}
        if not reasons and shop_context is not None:
            key = secrets.token_hex(16)
            self.pending = _Pending(key, owner, time.monotonic() + 60, frame.window, shop, dialog,
                                    req.expected, req.language, req.source.operation_id, copy.tool, source,
                                    _digest(baseline, shop.destination), shop_context)
            data['check_id'] = key
        return data

    def _after(self, app: CheckedTools, req: ListingAfter, owner: str, token: str) -> dict[str, Any]:
        pending = self.pending
        if (pending is None or pending.key != req.check_id or pending.owner != owner
                or pending.expires <= time.monotonic() or not app.context.check_policy(pending.source_tool, {})):
            raise FrameRefusal('listing_check_unavailable')
        shop, dialog = pending.shop, pending.dialog
        frame = app.target.observe(pending.window.hwnd, None, actionable=False)
        if frame.window != pending.window:
            raise FrameRefusal('listing_target_mismatch')
        fields = {'dialog': dialog.heading.region, 'shop': shop.heading.region}
        rows = self._read(app, frame, fields, token, pending.language)
        app.target.check(frame, *(point for box in (shop.destination, shop.empty_reference)
                                 for point in region_points(frame, _local(frame, box))))
        data: dict[str, Any] = {'phase': 'after', 'input_sent': False, 'confirmation_authorized': False,
                                'listing_verified': False, 'sale_verified': False,
                                'coordinate_space': 'window_pixels', 'destination': shop.destination.model_dump(),
                                'fields': {key: _report(row, fields[key], _value(row)) for key, row in rows.items()}}
        if _equal(rows['dialog'], dialog.heading.text):
            return {**data, 'status': 'dialog_still_open'}
        if (not _equal(rows['shop'], shop.heading.text)
                or _context_digest(frame, shop.destination) != pending.shop_context):
            return {**data, 'status': 'shop_state_unconfirmed'}
        signature = _digest(frame, shop.destination)
        if signature == pending.empty_slot or tiled_slot_match(_tile(frame, shop.destination), _tile(frame, shop.empty_reference)):
            return {**data, 'status': 'new_lot_unconfirmed'}
        if req.lot is None:
            return {**data, 'status': 'lot_copy_required'}
        if req.lot.operation_id == pending.source_operation_id:
            raise FrameRefusal('listing_copy_unavailable')
        lot = self._copy(app, req.lot, token)
        slot = _local(lot.frame, shop.destination)
        x, y = lot.point
        if (lot.frame.window != frame.window or not (slot.left <= x < slot.left + slot.width
                and slot.top <= y < slot.top + slot.height) or _digest(lot.frame, shop.destination) != signature
                or _context_digest(lot.frame, shop.destination) != pending.shop_context):
            return {**data, 'status': 'lot_position_unconfirmed'}
        copy, price = _split_note(lot.text)
        amount, currency = price or (None, None)
        difference = []
        if copy.stable != pending.source.stable:
            difference.append('stable_properties_differ')
        if amount != _amount(pending.expected.amount):
            difference.append('price_note_unconfirmed' if amount is None else 'amount_mismatch')
        if currency != pending.expected.currency:
            difference.append('currency_unconfirmed' if currency is None else 'currency_mismatch')
        return {**data, 'status': 'mismatch' if difference else 'listing_verified',
                'listing_verified': not difference, 'instance_identity': 'unresolved',
                'differences': difference, 'price_note': {'amount': str(amount) if amount is not None else None,
                                                            'currency': currency}}
