from tests.integration.test_checked_tools import Desktop, rect, run
from winact_mcp.core.action_engine import ActionDeliveryError


_LAYOUT = dict(item='Ghost Dance', title=rect(0, 0), stack=rect(4, 0), sockets=rect(8, 0),
               indicator=rect(12, 0), clear_reference=rect(16, 0), empty_stack_reference=rect(20, 0))


def _desktop(stack=1, empty=0):
    d = Desktop()
    d.lease.release(token=d.token)
    d.response = 'normal'
    d.window['process'] = 'PathOfExileSteam.exe'
    d.pixels[:4, :4] = 99
    d.pixels[:4, 4:8] = stack
    d.pixels[:4, 8:12] = 3
    d.pixels[:4, 12:16] = 50
    d.pixels[:4, 20:24] = empty

    def ocr(pixels, **kwargs):
        n = int(pixels[0, 0, 0])
        text = {0: '', 91: '', 92: '1', 99: 'Ghost Dance'}.get(n, str(n))
        return {'available': True, 'confidence': .96, 'text': text}
    d.extra_backends = {'region_ocr': ocr}
    return d


async def _baseline(d, observe, call):
    queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
    grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
    d.token = grant['data']['lease']['token']
    args = dict(layout=_LAYOUT, control_lease_token=d.token)
    original = (await observe())['frame_id']
    result, _ = await call('poe2_currency_status', frame_id=original, **args)
    assert result['data']['stage'] == 'baseline' and result['data']['next'] == 'observe_only', result
    return original, args


def test_delayed_spend_requires_both_counts_and_disarmed_indicator():
    d = _desktop()

    async def scenario(observe, call):
        original, args = await _baseline(d, observe, call)

        async def review(frame_id=None):
            if frame_id is None:
                frame_id = (await observe())['frame_id']
            result, _ = await call('poe2_currency_status', frame_id=frame_id, click_frame_id=original, **args)
            assert result['data']['input_sent'] is False and result['data']['retry_spend'] is False, result
            return result

        d.pixels[:4, 4:8], d.pixels[:4, 8:12], d.pixels[:4, 12:16] = 0, 4, 0
        result = await review()
        assert result['data']['after'] == result['data']['expected'] == {'stack': 0, 'sockets': 4}, result
        assert result['data']['reason'] == 'receipt_missing' and not result['data']['verified'], result
        d.pixels[:4, 4:8], d.pixels[:4, 8:12], d.pixels[:4, 12:16] = 1, 3, 50

        result, _ = await call('act_checked', frame_id=original, x=6, y=10, effect=_LAYOUT['sockets'], timeout_ms=0)
        assert result['data']['input_sent'] is True, result
        stale = (await observe())['frame_id']
        d.pixels[:4, 12:16] = 51
        result = await review(stale)
        assert result['error'] == 'guard_changed' and result['data']['changed_region'] == 'indicator', result
        assert 'after' not in result['data'], result

        for stack, count, marker, reason in [(1, 3, 50, 'still_armed'), (1, 3, 0, 'disarmed_without_count_changes'),
                                              (0, 3, 0, 'partial_count_change'), (0, 4, 50, 'expected_counts_still_armed'),
                                              (0, 4, 17, 'indicator_unconfirmed'), (2, 4, 0, 'conflicting_count_evidence'),
                                              (91, 4, 0, 'count_unconfirmed')]:
            d.pixels[:4, 4:8], d.pixels[:4, 8:12], d.pixels[:4, 12:16] = stack, count, marker
            result = await review()
            data = result['data']
            assert data['reason'] == reason and not data['verified'] and data['click_sent'], result
            assert data['armed'] is (True if marker == 50 else False if not marker else None)
            assert data['before'] == {'stack': 1, 'sockets': 3}, result

        d.pixels[:4, 4:8], d.pixels[:4, 20:24] = 91, 91
        result = await review()
        assert result['error'] == 'currency_reference_changed', result
        assert result['data']['changed_region'] == 'empty_stack_reference' and not result['data']['verified'], result
        d.pixels[:4, 4:8], d.pixels[:4, 20:24] = 0, 0

        older = (await observe())['frame_id']
        result = await review()
        assert result['data']['verified'] and result['data']['evidence']['stack'] == 'empty_reference', result
        result = await review(older)
        assert result['error'] == 'currency_context_changed' and result['data']['reason'] == 'observation_not_newer', result
        assert not result['data']['verified'] and len(d.events) == 1, result

    run(d, scenario, 'poe2')


def test_empty_stack_reference_cannot_override_positive_ocr():
    d = _desktop(empty=92)

    async def scenario(observe, call):
        original, args = await _baseline(d, observe, call)
        result, _ = await call('act_checked', frame_id=original, x=6, y=10, effect=_LAYOUT['sockets'], timeout_ms=0)
        assert result['data']['input_sent'] is True, result
        d.pixels[:4, 4:8], d.pixels[:4, 8:12], d.pixels[:4, 12:16] = 92, 4, 0
        frame_id = (await observe())['frame_id']
        result, _ = await call('poe2_currency_status', frame_id=frame_id, click_frame_id=original, **args)
        data = result['data']
        assert data['evidence']['stack'] == 'empty_reference_ocr_conflict', result
        assert data['reason'] == 'conflicting_count_evidence' and data['after']['stack'] is None, result
        assert not data['verified'] and not data['retry_spend'] and len(d.events) == 1, result

    run(d, scenario, 'poe2')


def test_partial_click_receipt_cannot_verify_expected_visual_transition():
    d = _desktop()

    def partial_click():
        d.events.append(('ctrl_click', d.cursor))
        raise ActionDeliveryError('INPUT_PARTIAL', requested=4, inserted=1, stage='ctrl_click')

    d.ctrl_click = partial_click
    d.key_up = lambda key: None

    async def scenario(observe, call):
        original, args = await _baseline(d, observe, call)
        result, _ = await call('act_checked', frame_id=original, x=6, y=10, effect=_LAYOUT['sockets'],
                               timeout_ms=0, ctrl=True)
        assert result['data']['input_sent'] is True, result
        d.pixels[:4, 4:8], d.pixels[:4, 8:12], d.pixels[:4, 12:16] = 0, 4, 0
        frame_id = (await observe())['frame_id']
        result, _ = await call('poe2_currency_status', frame_id=frame_id, click_frame_id=original, **args)
        data = result['data']
        assert data['after'] == data['expected'] and data['armed'] is False, result
        assert data['reason'] == 'click_delivery_unconfirmed' and data['click_sent'] is True, result
        assert not data['verified'] and not data['retry_spend'] and len(d.events) == 1, result

    run(d, scenario, 'poe2')
