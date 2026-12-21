"""Local MCP listing workflow on generated frames and a synthetic OCR interface."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from jsonschema import validate
from mcp.shared.memory import create_connected_server_and_client_session
import numpy as np
import pytest

from tests.integration.test_checked_tools import Desktop, rect
from winact_mcp.state import scan_results


ITEM = (
    'Item Class: Life Flasks\nRarity: Magic\nGlass Flask of Recovery\n'
    'Perfect Life Flask\n--------\nItem Level: 68\n--------\n30% increased Recovery rate'
)
SAME_BASE = ITEM.replace('30%', '15%')
SHOP = rect(2, 2, 13, 5)
SOURCE = (25, 55)


class Shop(Desktop):
    tool_profile = 'poe2'

    def __init__(self, large=False):
        super().__init__()
        self.response = 'normal'
        self.copy = ITEM
        self.pixels = np.zeros((220, 300, 3), dtype=np.uint8)
        self.window['rect'] = rect(-40, 0, 300, 220)
        self.extra_backends = {'region_ocr': self.ocr}
        self.destination = rect(136, 92, 24 if large else 12, 12)
        self.empty = rect(184, 92, 12, 12)
        self.dialog = self.geometry(58, 18) if large else self.geometry(8, 12)
        for offset in range(0, 145, 12):
            self.pixels[44:189, 112 + offset] = 205
            self.pixels[44 + offset, 112:257] = 205
        self.open = False
        self.confirmations = 0
        self.paint(SHOP, 51)
        self.paint(rect(*SOURCE), 80)

    @staticmethod
    def ocr(pixels, **kwargs):
        values = {51: 'Merchant shop', 52: 'Set price', 53: 'Perfect Life Flask',
                  54: 'Price: 1', 55: 'Price: 3', 56: 'Currency: Exalted Orb', 57: 'Currency: Chaos Orb'}
        marker = int(pixels[0, 0, 0])
        if marker == 61:
            text = '\n'.join(values[int(pixels[y, x, 0])] for x, y in ((1, 1), (1, 6), (1, 11), (7, 11)))
        else:
            text = values.get(marker)
        return {'available': True, 'confidence': .94, 'text': text}

    @staticmethod
    def geometry(x, y):
        return {'heading': {'region': rect(x, y, 16, 4), 'text': 'Set price'},
                'item': rect(x, y + 5, 22, 4), 'amount': rect(x, y + 10, 5, 4),
                'currency': rect(x + 6, y + 10, 16, 4)}

    def paint(self, box, value):
        x, y, w, h = [box[k] for k in ('left', 'top', 'width', 'height')]
        self.pixels[y:y+h, x:x+w] = value

    def modal(self, amount, currency='exalted'):
        if not self.open:
            self.before_modal = self.pixels.copy()
        self.open = True
        heading = self.dialog['heading']['region']
        self.paint(rect(heading['left'] - 1, heading['top'] - 1, 24, 16), 61)
        self.paint(self.dialog['heading']['region'], 52)
        self.paint(self.dialog['item'], 53)
        self.paint(self.dialog['amount'], 54 if amount == 1 else 55)
        self.paint(self.dialog['currency'], 56 if currency == 'exalted' else 57)

    def dismiss(self):
        assert self.open
        self.open = False
        self.pixels[:] = self.before_modal

    def confirm(self, copy):
        # Separate test-interface operation; never called by the verifier.
        self.dismiss()
        self.confirmations += 1
        self.copy = copy
        self.paint(self.destination, 95)

    @property
    def lot_point(self):
        return self.destination['left'] + 3, self.destination['top'] + 3


@asynccontextmanager
async def exchange(shop):
    async with create_connected_server_and_client_session(shop.app('poe2'), raise_exceptions=True) as client:
        await client.initialize()
        compare_schema = next(t.inputSchema for t in (await client.list_tools()).tools
                              if t.name == 'compare_items')

        async def call(tool, **kwargs):
            if tool == 'compare_items':
                validate(instance=kwargs, schema=compare_schema)
            result = await client.call_tool(tool, kwargs)
            assert not result.isError, result.content
            return result.structuredContent

        yield call


async def observe(call):
    row = await call('observe', hwnd=10, capture_mode='id_only', options={'guard_regions': [rect(1, 1)]})
    assert row['status'] == 'ok', row
    return row['data']['frame_id']


async def inspect(call, shop, point):
    row = await call('inspect_item', frame_id=await observe(call), x=point[0], y=point[1],
                     guard=rect(1, 1), control_lease_token=shop.token)
    return row['data']


async def read_only(shop, call, /, **request):
    events = list(shop.events)
    count = shop.confirmations
    result = await call('compare_items', listing_check={'control_lease_token': shop.token, **request})
    assert events == shop.events and count == shop.confirmations
    return result


async def opening(shop, call, expected):
    baseline = await observe(call)
    source = await inspect(call, shop, SOURCE)
    assert source['usable'], source
    return setup(shop, expected, baseline, source)


def setup(shop, expected, baseline, source):
    ref = {'operation_id': source['operation_id'], 'text_ref': source.get('text_ref', 'text:item')}
    return {'phase': 'before', 'hwnd': 10, 'source': ref,
            'expected': {'amount': str(expected), 'currency': 'exalted'}, 'dialog': shop.dialog,
            'shop': {'frame_id': baseline, 'heading': {'region': SHOP, 'text': 'Merchant shop'},
                     'destination': shop.destination, 'empty_reference': shop.empty}}


@pytest.mark.parametrize(('previous', 'expected', 'large'), [(3, 1, False), (1, 3, True)])
def test_preflight_detects_old_price_and_observes_changed_geometry(previous, expected, large):
    shop = Shop(large)

    async def scenario():
        async with exchange(shop) as call:
            request = await opening(shop, call, expected)
            shop.modal(previous)
            stale = (await read_only(shop, call, **request))['data']
            assert stale['differences'] == ['amount_mismatch'] and 'check_id' not in stale
            assert stale['fields']['amount']['value'] == str(previous)
            shop.modal(expected, 'chaos')
            wrong = (await read_only(shop, call, **request))['data']
            assert wrong['differences'] == ['currency_mismatch'] and 'check_id' not in wrong
            shop.modal(expected)
            read = (await read_only(shop, call, **request))['data']
            assert read['status'] == 'price_matched' and not read['confirmation_authorized']
            assert read['instance_identity'] == 'unresolved'
            assert read['fields']['amount'] == {'region': shop.dialog['amount'], 'value': str(expected),
                                                'confidence': .94, 'status': 'confirmed'}
            assert read['fields']['currency']['value'] == 'exalted'

    try:
        asyncio.run(scenario())
    finally:
        shop.lease.close()


@pytest.mark.parametrize(('copy', 'note', 'position', 'verdict'), [
    (ITEM, '~b/o 3 exalted', 'destination', 'listing_verified'),
    (SAME_BASE, '~b/o 3 exalted', 'destination', 'stable_properties_differ'),
    (ITEM, '~b/o 3 chaos', 'destination', 'currency_mismatch'),
    (ITEM, '~b/o 1 exalted', 'destination', 'amount_mismatch'),
    (ITEM, '~price 3 exalted', 'destination', 'price_note_unconfirmed'),
    (ITEM, '~b/o 3 exalted', 'source', 'lot_position_unconfirmed'),
])
def test_postflight_observes_new_lot_without_confirmation_response(copy, note, position, verdict):
    shop = Shop(large=verdict == 'listing_verified')

    async def scenario():
        async with exchange(shop) as call:
            request = await opening(shop, call, 3)
            shop.modal(3)
            pre = (await read_only(shop, call, **request))['data']
            after = {'phase': 'after', 'check_id': pre['check_id']}
            blocked = (await read_only(shop, call, **after))['data']
            assert blocked['status'] == 'dialog_still_open' and not blocked['listing_verified']
            shop.confirm(f'{copy}\n--------\nNote: {note}')  # no confirmation receipt or response reaches MCP
            candidate = (await read_only(shop, call, **after))['data']
            assert candidate['status'] == 'lot_copy_required' and candidate['destination'] == shop.destination
            lot = await inspect(call, shop, shop.lot_point if position == 'destination' else SOURCE)
            assert lot['usable'], lot
            ref = {key: lot[key] for key in ('operation_id', 'text_ref')}
            result = (await read_only(shop, call, **after, lot=ref))['data']
            assert not result['sale_verified'] and not result['confirmation_authorized']
            if verdict in {'listing_verified', 'lot_position_unconfirmed'}:
                assert result['status'] == verdict
            else:
                assert result['status'] == 'mismatch' and verdict in result['differences']
            assert result['listing_verified'] == (verdict == 'listing_verified')
            assert (await read_only(shop, call, **after, lot=ref))['data'] == result
            assert shop.confirmations == 1

    try:
        asyncio.run(scenario())
    finally:
        shop.lease.close()


def test_neighboring_amount_cannot_override_the_actual_modal_price():
    shop = Shop()
    neighbor = rect(86, 32, 5, 4)
    shop.paint(neighbor, 55)

    async def scenario():
        async with exchange(shop) as call:
            request = await opening(shop, call, 3)
            shop.modal(1)
            request = {**request, 'dialog': {**request['dialog'], 'amount': neighbor}}
            result = await read_only(shop, call, **request)
            assert result['error'] == 'listing_dialog_geometry_unconfirmed' and 'check_id' not in result['data']

    try:
        asyncio.run(scenario())
    finally:
        shop.lease.close()


def test_two_matching_occupied_cells_cannot_nominate_an_empty_baseline():
    shop = Shop()
    for slot in (shop.destination, shop.empty):
        shop.paint(rect(slot['left'] + 3, slot['top'] + 3, 3, 3), 180)

    async def scenario():
        async with exchange(shop) as call:
            request = await opening(shop, call, 3)
            shop.modal(3)
            result = (await read_only(shop, call, **request))['data']
            assert result['differences'] == ['shop_baseline_unconfirmed'] and 'check_id' not in result

    try:
        asyncio.run(scenario())
    finally:
        shop.lease.close()


def test_old_lot_on_a_different_tab_is_not_the_result_of_this_dialog():
    shop = Shop()
    tab = rect(20, 8, 12, 3)
    shop.paint(tab, 101)

    async def scenario():
        async with exchange(shop) as call:
            request = await opening(shop, call, 3)
            shop.modal(3)
            before = (await read_only(shop, call, **request))['data']
            # Dismiss the dialog without confirming. A different active tab has
            # the same shop heading, empty witness and a pre-existing matching lot.
            shop.dismiss()
            shop.paint(tab, 102)
            shop.paint(shop.destination, 95)
            shop.copy = f'{ITEM}\n--------\nNote: ~b/o 3 exalted'
            lot = await inspect(call, shop, shop.lot_point)
            assert lot['usable']
            result = (await read_only(shop, call, phase='after', check_id=before['check_id'],
                                      lot={key: lot[key] for key in ('operation_id', 'text_ref')}))['data']
            assert not result['listing_verified'] and shop.confirmations == 0

    try:
        asyncio.run(scenario())
    finally:
        shop.lease.close()


@pytest.mark.parametrize('case', ['expired', 'other_lease', 'other_app', 'unusable', 'missing'])
def test_copy_resolver_never_exposes_expired_foreign_or_invalid_records(case, monkeypatch):
    shop = Shop()

    async def scenario():
        async with exchange(shop) as call:
            offline = await call('compare_items', before=ITEM, after=ITEM)
            assert offline['data']['stable_match'] and 'phase' not in offline['data']
            baseline = await observe(call)
            if case == 'unusable':
                shop.copy = 'Not an item'
            source = await inspect(call, shop, SOURCE)
            shop.modal(1)
            request = setup(shop, 1, baseline, source)
            if case == 'expired':
                monkeypatch.setattr(scan_results, 'time', SimpleNamespace(monotonic=lambda: float('inf')))
            elif case == 'other_lease':
                assert (await call('control_lease_release', token=shop.token))['data']['status'] == 'released'
                shop.token = (await call('control_lease_acquire'))['data']['lease']['token']
            elif case == 'missing':
                request['source']['operation_id'] = '0' * 32
            if case == 'other_app':
                async with exchange(shop) as another:
                    result = await read_only(shop, another, **request)
            else:
                result = await read_only(shop, call, **request)
            assert result['error'] == 'listing_copy_unavailable' and result['data'] == {}

    try:
        asyncio.run(scenario())
    finally:
        shop.lease.close()
