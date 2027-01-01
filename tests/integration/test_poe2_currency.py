from tests.integration.test_checked_tools import Desktop, rect, run


def test_delayed_spend_requires_both_counts_and_disarmed_indicator():
    d = Desktop()
    d.lease.release(token=d.token)
    d.response = 'normal'
    d.window['process'] = 'PathOfExileSteam.exe'
    d.pixels[:4, :4] = 99
    d.pixels[:4, 4:8] = 1
    d.pixels[:4, 8:12] = 3
    d.pixels[:4, 12:16] = 50
    layout = dict(item='Ghost Dance', title=rect(0, 0, 4, 4), stack=rect(4, 0, 4, 4), sockets=rect(8, 0, 4, 4),
                  indicator=rect(12, 0, 4, 4), clear_reference=rect(16, 0, 4, 4), empty_stack_reference=rect(20, 0, 4, 4))

    def ocr(pixels, **kwargs):
        n = int(pixels[0, 0, 0])
        return {'available': True, 'confidence': .96, 'text': 'Ghost Dance' if n == 99 else str(n) if n else ''}
    d.extra_backends = {'region_ocr': ocr}

    async def scenario(observe, call):
        queue, _ = await call('control_lease_acquire', enqueue=True, target_hwnd=10, target_pid=51)
        grant, _ = await call('control_lease_acquire', claim_token=queue['data']['queue']['token'])
        d.token = grant['data']['lease']['token']
        args = dict(layout=layout, control_lease_token=d.token)
        original = (await observe())['frame_id']
        result, _ = await call('poe2_currency_status', frame_id=original, **args)
        assert result['data']['before'] == {'stack': 1, 'sockets': 3}, result
        result, _ = await call('act_checked', frame_id=original, x=6, y=10, effect=layout['sockets'], timeout_ms=0)
        assert result['data']['input_sent'] is True, result
        for stack, count, marker, verified in [(1, 3, 50, False), (0, 3, 0, False), (0, 4, 50, False),
                                                (0, 4, 17, False), (0, 4, 0, True)]:
            d.pixels[:4, 4:8], d.pixels[:4, 8:12], d.pixels[:4, 12:16] = stack, count, marker
            after = (await observe())['frame_id']
            result, _ = await call('poe2_currency_status', frame_id=after, click_frame_id=original, **args)
            data = result['data']
            assert data['verified'] is verified and data['click_sent'] and not data['retry_spend'], result
            assert data['armed'] is (True if marker == 50 else False if not marker else None)
        assert len(d.events) == 1
    run(d, scenario, 'poe2')
