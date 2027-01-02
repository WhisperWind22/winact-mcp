"""Reconcile a currency click, without ever issuing or retrying one."""
from __future__ import annotations

from hashlib import sha256
import time
from typing import Any, TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

from winact_mcp.core.frame_target import GuardChanged, same_pixels
from winact_mcp.core.vision import region_points, require_read
from winact_mcp.extensions.poe2 import matches_process
from winact_mcp.ocr.reading import normalize_text, read_crop
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.state.frames import Frame, FrameRefusal, Rectangle
from winact_mcp.tools.observe import _json
from winact_mcp.tools.vision import _error

if TYPE_CHECKING:
    from winact_mcp.tools.checked import _Checked


class CurrencyLayout(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True)
    item: str = Field(min_length=1, max_length=96)
    title: Rectangle
    stack: Rectangle
    sockets: Rectangle
    indicator: Rectangle = Field(description='Visible in-game application mode indicator, not the OS cursor.')
    clear_reference: Rectangle = Field(description='Same-size unarmed reference patch in the same panel.')
    empty_stack_reference: Rectangle | None = Field(default=None, description='Calibrated empty slot for the last orb.')


def _fingerprint(frame: Frame, box: Rectangle) -> bytes:
    return sha256(box.crop(frame.pixels).tobytes()).digest()


_BOX_NAMES = ('title', 'stack', 'sockets', 'indicator', 'clear_reference', 'empty_stack_reference')


def _measure(app: _Checked, frame: Frame, layout: CurrencyLayout) -> tuple[dict[str, int | None], dict[str, str]]:
    boxes = tuple(box for name in _BOX_NAMES if (box := getattr(layout, name)) is not None)
    if any(a.overlaps(b) for i, a in enumerate(boxes) for b in boxes[:i]):
        raise FrameRefusal('currency_regions_overlap')
    for a, b in ((layout.indicator, layout.clear_reference), (layout.stack, layout.empty_stack_reference)):
        if b and ((a.width, a.height) != (b.width, b.height) or min(a.width, a.height) < 4):
            raise FrameRefusal('invalid_currency_reference')
    if not matches_process(frame.window.process):
        raise FrameRefusal('unsupported_process')
    points = tuple(p for box in boxes for p in region_points(frame, box))
    app.target.validate(frame, boxes, points, frame.cursor, {})
    title = read_crop(app.context, layout.title.crop(frame.pixels), min_confidence=.9)
    if title.status != 'confirmed' or not title.text or normalize_text(title.text) != normalize_text(layout.item):
        raise FrameRefusal('currency_target_unconfirmed')
    values: dict[str, int | None] = {}
    evidence: dict[str, str] = {}
    for name, box in (('stack', layout.stack), ('sockets', layout.sockets)):
        pixels = box.crop(frame.pixels)
        reading = read_crop(app.context, pixels, kind='number', min_confidence=.9)
        n = reading.value
        empty = layout.empty_stack_reference if name == 'stack' else None
        if empty is not None and same_pixels(pixels, empty.crop(frame.pixels)):
            if reading.status == 'confirmed' and n != 0:
                values[name], evidence[name] = None, 'empty_reference_ocr_conflict'
            else:
                values[name], evidence[name] = 0, 'empty_reference'
        elif type(n) is int and n >= 0:
            values[name], evidence[name] = n, 'ocr'
        else:
            values[name] = None
            evidence[name] = 'invalid_count' if reading.status == 'confirmed' else f'ocr_{reading.status}'
    app.target.validate(frame, boxes, points, frame.cursor, {})
    return values, evidence


class CurrencyReview:
    def __init__(self, app: _Checked) -> None:
        self.app = app
        self._baseline: dict[str, Any] | None = None

    def poe2_currency_status(self, frame_id: str, control_lease_token: str, layout: CurrencyLayout,
                             click_frame_id: str | None = None) -> ToolResultEnvelope:
        """Sample the armed state or reconcile it with act_checked and a fresh observation. Never sends input."""
        app, tool = self.app, 'poe2_currency_status'
        data: dict[str, Any] = {'input_sent': False, 'verified': False, 'retry_spend': False,
                                'next': 'observe_only', 'stage': 'observation'}
        with app.lease.operation():
            try:
                require_read(app.context, tool)
                require_read(app.context, 'read_regions')
                app._authorize(tool, control_lease_token)
                generation = app._cursor_lease_generation(control_lease_token)
                frame = app._cursor_observation(frame_id, generation, require_target=True)
                baseline = self._baseline
                if click_frame_id is not None:
                    data['stage'] = 'reconciliation'
                    if (not baseline or baseline['generation'] != generation
                            or baseline['id'] != click_frame_id or baseline['layout'] != layout
                            or baseline['window'] != frame.window or baseline['region'] != frame.region
                            or baseline['foreground_generation'] != frame.foreground_generation):
                        raise FrameRefusal('currency_context_changed')
                    if baseline['expires'] <= time.monotonic():
                        data['reason'] = 'baseline_expired'
                        raise FrameRefusal('currency_context_changed')
                    if frame.observation_order <= baseline['latest_order']:
                        data['reason'] = 'observation_not_newer'
                        raise FrameRefusal('currency_context_changed')
                    receipt = app.history.lookup(control_lease_token, click_frame_id)
                    receipt_tool = receipt.get('tool')
                    click_sent = receipt.get('input_sent') if receipt_tool == 'act_checked' else None
                    if receipt_tool is None:
                        delivery = 'receipt_missing'
                    elif receipt_tool != 'act_checked':
                        delivery = 'receipt_wrong_tool'
                    elif click_sent is False:
                        delivery = 'click_not_sent'
                    elif click_sent is True and receipt['last_confirmed_step'] in ('input_sent', 'verified'):
                        delivery = 'click_confirmed'
                    else:
                        delivery = 'click_delivery_unconfirmed'
                    before = baseline['values']
                    expected = {'stack': before['stack'] - 1, 'sockets': before['sockets'] + 1}
                    data.update(click_sent=click_sent, before=before, expected=expected, evidence={'receipt': delivery})
                values, evidence = _measure(app, frame, layout)
                clear = _fingerprint(frame, layout.clear_reference)
                marker = _fingerprint(frame, layout.indicator)
                empty = _fingerprint(frame, layout.empty_stack_reference) if layout.empty_stack_reference else None
                frame.check_age()
                app.lease.check_expiry()
                if click_frame_id is None:
                    data['evidence'] = {**evidence, 'indicator': 'clear' if marker == clear else 'differs_from_clear'}
                    if marker == clear or not values['stack'] or values['sockets'] not in range(1, 6):
                        raise FrameRefusal('armed_baseline_unconfirmed')
                    self._baseline = dict(id=frame_id, window=frame.window, region=frame.region, generation=generation,
                                          latest_order=frame.observation_order, layout=layout, values=values,
                                          foreground_generation=frame.foreground_generation, empty=empty,
                                          armed=marker, clear=clear, expires=time.monotonic() + 60)
                    data.update(stage='baseline', before=values, indicator='armed_reference')
                else:
                    assert baseline is not None
                    if clear != baseline['clear'] or empty != baseline['empty']:
                        data['changed_region'] = 'clear_reference' if clear != baseline['clear'] else 'empty_stack_reference'
                        raise FrameRefusal('currency_reference_changed')
                    baseline['latest_order'] = frame.observation_order
                    armed = False if marker == clear else True if marker == baseline['armed'] else None
                    data['evidence'].update(evidence, indicator='unknown' if armed is None else 'armed' if armed else 'clear')
                    data.update(after=values, armed=armed)
                    if delivery != 'click_confirmed':
                        data['reason'] = delivery
                    elif ('empty_reference_ocr_conflict' in evidence.values() or 'invalid_count' in evidence.values()
                          or any(n is not None and n not in (before[k], expected[k]) for k, n in values.items())):
                        data['reason'] = 'conflicting_count_evidence'
                    elif None in values.values():
                        data['reason'] = 'count_unconfirmed'
                    elif armed is None:
                        data['reason'] = 'indicator_unconfirmed'
                    elif values == before:
                        data['reason'] = 'still_armed' if armed else 'disarmed_without_count_changes'
                    elif values != expected:
                        data['reason'] = 'partial_count_change'
                    elif armed:
                        data['reason'] = 'expected_counts_still_armed'
                    else:
                        data.update(verified=True, next='complete')
                return ToolResultEnvelope(tool=tool, status='ok', data=data, text=_json(data))
            except Exception as exc:
                if isinstance(exc, GuardChanged):
                    data['changed_region'] = _BOX_NAMES[exc.detail['guard_index']]
                return ToolResultEnvelope(tool=tool, status='error', data=data, text=_json(data), error=_error(exc))
