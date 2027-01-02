"""Exercise the client-visible contract, not the internal handler signature."""

import asyncio
import json

from mcp.shared.memory import create_connected_server_and_client_session
import pytest

from winact_mcp.runtime import RuntimeConfig
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools.context import ToolContext


@pytest.mark.parametrize('profile,budget', [('desktop', 29000), ('poe2', 32000), ('gw2', 32000),
                                            ('wow', 23500), ('diagnostics', 7800)])
def test_discovery_byte_budget(profile, budget):
    async def measure():
        app = create_app(AppConfig(tool_profile=profile))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            tools = (await client.list_tools()).tools
            return [{k: getattr(t, k) for k in ('name', 'description', 'inputSchema')} for t in tools]

    surface = asyncio.run(measure())
    size = len(json.dumps(surface, ensure_ascii=False, separators=(',', ':')).encode())
    assert size <= budget, (profile, size, budget)


def test_compact_help_and_call_agree_without_disclosing_hidden_tools_or_duplicate_results(tmp_path):
    path = tmp_path / 'config.toml'
    path.write_text('[compact.inspect_many]\ndelay_ms=310\ncolumns=2\n', encoding='utf-8')
    context = ToolContext(config=RuntimeConfig.from_sources(config_path=path, environ={}).as_context_config())
    calls = []

    async def inspect_many(points: list[int], delay_ms: int = 250, columns: int = 3,
                           capture_tooltips: bool = False) -> ToolResultEnvelope:
        calls.append((points, delay_ms, columns, capture_tooltips))
        return ToolResultEnvelope(tool='inspect_many', status='error', error='guard_changed', text='duplicate',
                                  data={'input_sent': False, 'effect_verified': False})

    async def scenario():
        app = create_app(AppConfig(tool_profile='poe2'), context=context, handlers={'inspect_many': inspect_many})
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            help_result = await client.call_tool('tool_help', {'name': 'inspect_many'})
            help_data = help_result.structuredContent['data']
            assert help_data['inputSchema']['properties']['options']['properties']['delay_ms']['default'] == 310
            hidden = await client.call_tool('tool_help', {'name': 'play_script'})
            assert hidden.structuredContent['error'] == 'unknown_tool' and not calls
            for extra in [{'options': {'points': [2]}}, {'delay_ms': 1}, {'options': {'delay_ms': 'bad'}},
                          {'options': []}, {'options': {'force': True}}, {'control_lease_token': 'unexpected'}]:
                refusal = await client.call_tool('inspect_many', {'points': [1], **extra})
                assert refusal.isError and not calls
            first = await client.call_tool('inspect_many', {'points': [1]})
            assert not first.content
            assert first.structuredContent == {'status': 'error', 'tool': 'inspect_many', 'error': 'guard_changed',
                                               'lease_remaining_ms': 0,
                                               'data': {'input_sent': False, 'effect_verified': False}}
            await client.call_tool('inspect_many', {'points': [2], **help_data['example']})
            assert calls == [([1], 310, 2, False), ([2], 350, 2, True)]

    asyncio.run(scenario())


def test_minimal_semantic_tree_preserves_partial_and_protected_controls():
    nodes = [dict(ref=f"r{i}", depth=i, role="edit", value=None, password=i == 1,
                  value_status="protected" if i == 1 else "unavailable", partial=i != 1) for i in range(4)]

    class Worker:
        def request(self, operation, arguments):
            return dict(nodes=nodes, complete=False, visited=4, reasons=["provider_error"])

    async def scenario():
        config = AppConfig(transport="stdio", tool_profile="desktop", enabled_extensions=frozenset({"semantic_actions"}))
        app = create_app(config, context=ToolContext(backends={"semantic_uia": Worker()}))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            for name in ("ui_find", "ui_snapshot"):
                full = (await client.call_tool(name, {"hwnd": 1})).structuredContent["data"]
                brief = (await client.call_tool(name, {"hwnd": 1, "response_mode": "minimal"})).structuredContent["data"]
                assert len(json.dumps(brief)) < len(json.dumps(full))
                columns = brief.pop("node_columns")
                rows = brief.pop("node_rows")
                assert dict(brief, nodes=[dict(zip(columns, row, strict=True)) for row in rows]) == full
    asyncio.run(scenario())


def test_minimal_route_preserves_detours_and_never_hides_a_stall():
    async def guidance() -> ToolResultEnvelope:
        return ToolResultEnvelope(tool="gw2_route_guidance", status="ok", text="", data={
            "guidance_status": "on_trail", "movement_check": "possible_obstruction", "position": [1, 2, 3],
            "next_point": [4, 5, 6], "alternatives": [{"route_id": "other"}], "progress_fraction": .7,
            "arrival_status": "location_not_confirmed", "in_combat": False, "input_sent": False})

    async def scenario():
        app = create_app(AppConfig(tool_profile="gw2"), handlers={"gw2_route_guidance": guidance})
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            result = await client.call_tool("gw2_route_guidance", {"response_mode": "minimal"})
            data = result.structuredContent["data"]
            assert data["movement_check"] == "possible_obstruction" and data["alternatives"] == [{"route_id": "other"}]
            assert data["arrival_status"] == "location_not_confirmed" and data["progress_fraction"] == .7
            assert "position" not in data and "next_point" not in data and "next_leg" not in data
    asyncio.run(scenario())


def test_compact_gw2_route_pages_preserve_marks_and_pagination():
    async def scenario():
        app = create_app(AppConfig(tool_profile="gw2"))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            tools = {t.name: t for t in (await client.list_tools()).tools}
            schema = tools["gw2_route_record"].inputSchema["properties"]["request"]
            assert "import" in schema["properties"]["action"]["enum"]
            points = [dict(position=[n, 1, 1], elapsed_s=n, tick=n, mount_index=8, marks=["jump"] if n == 1 else [])
                      for n in (1, 2)]
            route = dict(version=1, target_name="Hill", target_type="other", waypoint=None, destination_attested=False,
                         sections=[dict(map_id=28, starts_after="start", points=points)])
            imported = await client.call_tool("gw2_route_record", {"request": {"action": "import", "route": route}})
            request = dict(action="get", route_id=imported.structuredContent["data"]["route_id"], section_index=0, limit=1)
            page = await client.call_tool("gw2_route_record", {"request": request, "response_mode": "minimal"})
            data = page.structuredContent["data"]
            assert data["next_offset"] == 1 and "points" not in data
            assert dict(zip(data["point_columns"], data["point_rows"][0], strict=True)) == points[0]
            next_page = await client.call_tool("gw2_route_record", {"request": {**request, "offset": 1}})
            assert next_page.structuredContent["data"]["points"] == points[1:]

    asyncio.run(scenario())


def test_compact_batch_options_receive_the_same_validation_as_direct_calls():
    calls = []

    def click(x: int, y: int, post_settle_ms: int = 0) -> ToolResultEnvelope:
        calls.append((x, y, post_settle_ms))
        return ToolResultEnvelope(tool='click', status='ok', text='ok')

    async def scenario():
        from winact_mcp.tools.automation import batch
        from winact_mcp.tools.contracts import bind_tool_handler

        context = ToolContext()
        app = create_app(AppConfig(tool_profile='desktop'), context=context,
                         handlers={'click': click, 'batch': bind_tool_handler(batch, context)})
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as client:
            await client.initialize()
            args = {'x': 3, 'y': 4, 'options': {'post_settle_ms': 150}}
            steps = [{'tool': 'click', 'args': args}, {'tool': 'click', 'args': {**args, 'options': {'x': 8}}}]
            result = await client.call_tool('batch', {'steps': steps})
            assert result.structuredContent['data']['steps'][1]['status'] == 'error'
            assert calls == [(3, 4, 150)]

    asyncio.run(scenario())


@pytest.mark.parametrize('settings', [
    {'click': {'force': True}}, {'inspect_many': {'control_lease_token': 'invalid'}},
    {'inspect_item': {'timeout_ms': True}}, {'hover_scan': {'columns': 0}},
    {'inspect_many': {'capture_tooltips': 'false'}}, {'hover_scan': {'delay_ms': 1501}},
])
def test_configuration_cannot_inject_action_arguments_or_invalid_defaults(settings):
    with pytest.raises(ValueError, match='compact_'):
        RuntimeConfig.from_sources(config_values={'compact': settings}, environ={})
