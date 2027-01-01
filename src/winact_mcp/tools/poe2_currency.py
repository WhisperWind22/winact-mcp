"""Reconcile a currency click, without ever issuing or retrying one."""
from __future__ import annotations

from hashlib import sha256
import time
from typing import Any, TYPE_CHECKING

from pydantic import BaseModel, ConfigDict, Field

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


def _measure(app: _Checked, frame: Frame, layout: CurrencyLayout) -> dict[str, Any]:
    boxes = [layout.title, layout.stack, layout.sockets, layout.indicator, layout.clear_reference]
    if layout.empty_stack_reference:
        boxes.append(layout.empty_stack_reference)
    if any(a.overlaps(b) for i, a in enumerate(boxes) for b in boxes[:i]):
        raise FrameRefusal('currency_regions_overlap')
    for a, b in ((layout.indicator, layout.clear_reference), (layout.stack, layout.empty_stack_reference)):
        if b and ((a.width, a.height) != (b.width, b.height) or min(a.width, a.height) < 4):
            raise FrameRefusal('invalid_currency_reference')
    if not matches_process(frame.window.process):
        raise FrameRefusal('unsupported_process')
    app.target.check(frame, *(p for box in boxes for p in region_points(frame, box)))
    app.target.validate(frame, tuple(boxes), (), frame.cursor, {})
    title = read_crop(app.context, layout.title.crop(frame.pixels), min_confidence=.9)
    if title.status != 'confirmed' or not title.text or normalize_text(title.text) != normalize_text(layout.item):
        raise FrameRefusal('currency_target_unconfirmed')
    values: dict[str, Any] = {}
    for name, box in [('stack', layout.stack), ('sockets', layout.sockets)]:
        reading = read_crop(app.context, box.crop(frame.pixels), kind='number', min_confidence=.9)
        n = reading.value
        values[name] = n if type(n) is int and n >= 0 else None
    empty = layout.empty_stack_reference
    if empty and _fingerprint(frame, layout.stack) == _fingerprint(frame, empty):
        values['stack'] = 0 if values['stack'] in (None, 0) else None
    app.target.validate(frame, tuple(boxes), (), frame.cursor, {})
    frame.check_age()
    return values


class CurrencyReview:
    def __init__(self, app: _Checked) -> None:
        self.app = app
        self._baseline: dict[str, Any] | None = None

    def poe2_currency_status(self, frame_id: str, control_lease_token: str, layout: CurrencyLayout,
                             click_frame_id: str | None = None) -> ToolResultEnvelope:
        """First sample the armed state. After act_checked pass its frame ID and a fresh observation."""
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
                    if (not baseline or baseline['expires'] <= time.monotonic() or baseline['generation'] != generation
                            or baseline['id'] != click_frame_id or baseline['layout'] != layout
                            or baseline['window'] != frame.window or baseline['region'] != frame.region
                            or frame.observation_order <= baseline['order']):
                        raise FrameRefusal('currency_context_changed')
                    receipt = app.history.lookup(control_lease_token, click_frame_id)
                    data['click_sent'] = receipt.get('input_sent') if receipt.get('tool') == 'act_checked' else None
                    data['before'] = baseline['values']
                values = _measure(app, frame, layout)
                app.lease.check_expiry()
                clear = _fingerprint(frame, layout.clear_reference)
                marker = _fingerprint(frame, layout.indicator)
                if click_frame_id is None:
                    if marker == clear or not values['stack'] or values['sockets'] not in range(1, 6):
                        raise FrameRefusal('armed_baseline_unconfirmed')
                    self._baseline = dict(id=frame_id, window=frame.window, region=frame.region, generation=generation,
                                          order=frame.observation_order, layout=layout, values=values,
                                          armed=marker, clear=clear, expires=time.monotonic()+60)
                    data.update(stage='baseline', before=values, indicator='armed_reference', next='review_before_spend')
                else:
                    assert baseline is not None
                    if clear != baseline['clear']:
                        raise FrameRefusal('currency_reference_changed')
                    armed = False if marker == clear else True if marker == baseline['armed'] else None
                    before = baseline['values']
                    expected = {'stack': before['stack']-1, 'sockets': before['sockets']+1}
                    verified = data['click_sent'] is True and values == expected and armed is False
                    data.update(stage='reconciliation', expected=expected, after=values, armed=armed,
                                verified=verified, next='complete' if verified else 'observe_only')
                    if not verified:
                        data['reason'] = 'still_armed' if armed else 'currency_outcome_unconfirmed'
                return ToolResultEnvelope(tool=tool, status='ok', data=data, text=_json(data))
            except Exception as exc:
                return ToolResultEnvelope(tool=tool, status='error', data=data, text=_json(data), error=_error(exc))
