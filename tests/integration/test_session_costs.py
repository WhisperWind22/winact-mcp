"""Protocol size, recovery, and cache isolation against synthetic windows."""
import asyncio
import json

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from tests.integration.test_checked_tools import Desktop, EFFECT, GUARD
from winact_mcp.help_cache import HelpCache
from winact_mcp.server import AppConfig, create_app


def test_stage_time_is_scoped_to_the_call_and_counts_failed_deliveries(monkeypatch):
    from winact_mcp.core import timing
    from winact_mcp.core.input_service import deliver_counted
    from winact_mcp.core.action_engine import ActionBackendError
    from winact_mcp.ocr.reading import read_crop
    from winact_mcp.schemas import ToolResultEnvelope
    from winact_mcp.tools.context import ToolContext
    import numpy as np

    clock = iter([0, 7000, 10000, 13000])
    monkeypatch.setattr(timing, 'perf_counter_ns', lambda: next(clock))
    ctx = ToolContext(backends={'region_ocr': lambda *_a, **_k: {'available': False}})

    def fail():
        raise OSError('not delivered')

    def probe() -> ToolResultEnvelope:
        read_crop(ctx, np.zeros((3, 3, 3), dtype=np.uint8))
        with pytest.raises(ActionBackendError):
            deliver_counted(fail, requested=1, aggregate={'requested': 0, 'inserted': 0}, stage='key')
        return ToolResultEnvelope(tool='tap', status='error', text='test')

    async def scenario():
        app = create_app(AppConfig(tool_profile='desktop'), context=ctx, handlers={'tap': probe})
        await app.call_tool('tap', {})
        assert timing.stage_times.get() is None
        row = ctx.backends['session_metrics'].report()['tools']['tap']
        assert (row['ocr_us'], row['input_us'], row['capture_us']) == (7, 3, 0)
    asyncio.run(scenario())


def test_compact_click_cost_and_lease_scoped_diagnostics():
    d = Desktop()
    d.tool_profile = 'poe2'

    async def scenario():
        async with create_connected_server_and_client_session(d.app('poe2'), raise_exceptions=True) as client:
            await client.initialize()
            sizes = {}
            for mode in ('full', 'compact', 'minimal'):
                d.now = 0
                d.pixels[8:12, 24:28] = 0
                frame = await client.call_tool('observe', {'hwnd': 10})
                args = dict(frame_id=frame.structuredContent['data']['frame_id'], guard=GUARD,
                            control_lease_token=d.token, x=6, y=10, effect=EFFECT)
                if mode != 'compact':
                    args['response_mode'] = mode
                reply = await client.call_tool('act_checked', args)
                data = reply.structuredContent['data']
                assert data['effect_verified'] is True and data['input_sent'] is True
                sizes[mode] = len(json.dumps(reply.structuredContent, separators=(',', ':')))
                if mode == 'full':
                    assert data['action_receipt']['cleanup']['status'] == 'ok'
                else:
                    lookup = dict(operation_id=data['operation_id'], control_lease_token=d.token)
                    receipt = await client.call_tool('session_metrics', lookup)
                    assert receipt.structuredContent['data']['observation']['samples'] == 3
                    assert 'action_receipt' not in data
            assert sizes['compact'] <= sizes['full'] * .30, sizes
            assert sizes['minimal'] <= sizes['compact']
            invalid = await client.call_tool('act_checked', {**args, 'response_mode': 'silent'})
            assert invalid.isError and len(d.events) == 3
            d.lease.release(token=d.token)
            stale = await client.call_tool('session_metrics', lookup)
            assert stale.structuredContent['error'] == 'unknown_operation'
            assert 'observation' not in stale.structuredContent['data']

    try:
        asyncio.run(scenario())
    finally:
        d.lease.close()


@pytest.mark.parametrize('profile', ['full', 'poe2'])
def test_metrics_count_actual_images_and_ambiguous_delivery_without_input_replay(profile):
    d = Desktop()
    d.tool_profile = profile
    d.response = 'normal'

    async def scenario():
        async with create_connected_server_and_client_session(d.app('poe2'), raise_exceptions=True) as client:
            await client.initialize()
            for _ in range(2):
                frame = await client.call_tool('observe', {'hwnd': 10})
            args = dict(frame_id=frame.structuredContent['data']['frame_id'], guard=GUARD,
                        control_lease_token=d.token, x=6, y=10, effect=EFFECT, response_mode='minimal')
            args.update({'options': {'timeout_ms': 0}} if profile == 'poe2' else {'timeout_ms': 0})
            failure = await client.call_tool('act_checked', args)
            data = failure.structuredContent['data']
            assert failure.structuredContent['error'] and data['input_sent'] and not data['effect_verified']
            assert data['action_receipt']['cleanup']['remaining_count'] == 0
            report = await client.call_tool('session_metrics', {})
            tools = report.structuredContent['data']['tools']
            observed = tools['observe']
            assert observed['images'] == observed['calls'] == 2
            assert observed['pixels'] == 2 * 40 * 24 and observed['image_bytes'] > 0
            assert observed['repeated_observations'] == 1
            assert 0 < observed['capture_us'] <= observed['elapsed_us']
            assert observed['input_us'] == observed['ocr_us'] == 0
            assert tools['act_checked']['unverified'] == tools['act_checked']['errors'] == 1
            assert d.token not in report.model_dump_json() and len(d.events) == 1
            summary = (await client.call_tool('session_metrics', {'response_mode': 'minimal'})).structuredContent['data']
            assert 'tools' not in summary and summary['totals']['unverified'] == 1
            assert summary['totals']['images'] == report.structuredContent['data']['totals']['images']

    try:
        asyncio.run(scenario())
    finally:
        d.lease.close()


def test_discovery_cache_reconnect_and_profile_switch():
    async def scenario():
        cache = HelpCache()
        for profile in ('poe2', 'diagnostics'):
            app = create_app(AppConfig(tool_profile=profile))
            async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
                await client.initialize()
                entries = await cache.refresh(client)
                assert ('inspect_many' in entries) == (profile == 'poe2')
                assert 'session_metrics' in entries and 'get_file' not in entries
                assert await cache.refresh(client) is entries
                known = dict(cache._hashes, session_metrics='changed')
                result = await client.call_tool('server_info', {'known_schemas': known})
                delta = result.structuredContent['data']['manifest']
                assert [entry['name'] for entry in delta['changed']] == ['session_metrics']
                assert delta['hashes'].keys() == {'session_metrics'}
    asyncio.run(scenario())
