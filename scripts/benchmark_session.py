"""Offline MCP comparison. Run with PYTHONPATH=<checkout>/src:<checkout> for each build."""
from __future__ import annotations

import asyncio
import base64
from io import BytesIO
import json
from time import perf_counter_ns
from typing import Any

from mcp.shared.memory import create_connected_server_and_client_session
import numpy as np
from PIL import Image, ImageDraw
from pydantic_core import to_json

from tests.integration.test_checked_tools import Desktop, EFFECT, GUARD, rect
from winact_mcp.provenance import source_identity


async def benchmark() -> dict[str, Any]:
    desktop = Desktop()
    desktop.tool_profile = 'poe2'
    desktop.response = 'normal'
    references: dict[bytes, str] = {}

    def decode(pixels: Any, *, language: str, kind: str) -> dict[str, Any]:
        label = references.get(pixels.tobytes())
        return dict(available=True, backend='exact_template', text=label, confidence=1 if label else 0)

    desktop.extra_backends = {'region_ocr': decode}
    report: dict[str, Any] = {'source': source_identity(), 'environment': 'offline synthetic MCP', 'scenarios': {}}
    try:
        async with create_connected_server_and_client_session(desktop.app('poe2'), raise_exceptions=True) as client:
            await client.initialize()
            names = {tool.name for tool in (await client.list_tools()).tools}
            modern = 'session_metrics' in names

            def begin(name: str) -> dict[str, int]:
                row = dict(calls=0, images=0, pixels=0, input_bytes=0, output_bytes=0, text_bytes=0, elapsed_us=0, errors=0)
                report['scenarios'][name] = row
                return row

            async def call(tool: str, **args: Any) -> tuple[dict[str, Any], Any]:
                started = perf_counter_ns()
                result = await client.call_tool(tool, args)
                row['elapsed_us'] += (perf_counter_ns() - started) // 1000
                row['calls'] += 1
                body = result.structuredContent or {}
                row['errors'] += int(result.isError or body.get('status') != 'ok')
                row['input_bytes'] += len(to_json({'name': tool, 'arguments': args}))
                size = len(result.model_dump_json(by_alias=True, exclude_none=True).encode())
                row['output_bytes'] += size
                row['text_bytes'] += size
                image = None
                for part in result.content:
                    if part.type == 'image':
                        image = Image.open(BytesIO(base64.b64decode(part.data)))
                        row['images'] += 1
                        row['pixels'] += image.width * image.height
                        row['text_bytes'] -= len(part.data)
                return body, image

            async def frame() -> str:
                args = {'capture_mode': 'id_only', 'response_mode': 'minimal'} if modern else {}
                result, _ = await call('observe', hwnd=10, **args)
                return result['data']['frame_id']

            # Known synthetic glyphs provide a deterministic decoding oracle, not game OCR accuracy.
            for name, labels in [('character', ['Life 1448', 'Shield 477', 'Gold 153270']),
                                 ('weapon_sets', ['I 50%', 'II 49%']),
                                 ('skills', [f'Skill {i} L{i+10}' for i in range(9)]),
                                 ('passives', [f'Node {i} +{i+2}%' for i in range(30)])]:
                row = begin(name)
                panel = Image.new('RGB', (160, len(labels) * 16), '#121212')
                draw = ImageDraw.Draw(panel)
                regions = []
                for i, label in enumerate(labels):
                    draw.text((2, i * 16), label, fill='#ffd591')
                    regions.append(dict(id=str(i), **rect(0, i * 16, 160, 16)))
                desktop.window['rect'] = rect(-40, 0, *panel.size)
                desktop.pixels = np.asarray(panel)
                references = {panel.crop((0, i*16, 160, i*16+16)).tobytes(): label for i, label in enumerate(labels)}
                decoded = []
                page = 16
                for i in range(0, len(labels), page):
                    if modern:
                        result, _ = await call('read_regions', hwnd=10, regions=regions[i:i+page],
                                               response_mode='minimal', control_lease_token=desktop.token)
                        decoded.extend(entry['value'] for entry in result['data']['regions'])
                        continue
                    result, sheet = await call('observe_regions', hwnd=10, regions=regions[i:i+page])
                    for part in result['data']['regions']:
                        top = part['sheet']['top']
                        decoded.append(references.get(sheet.crop((0, top, 160, top+16)).tobytes()))
                row['correct'] = sum(a == b for a, b in zip(labels, decoded, strict=True))
                assert decoded == labels

            desktop.window['rect'] = rect(-40, 0, 144, 144)
            desktop.pixels = np.zeros((144, 144, 3), np.uint8)
            auth = dict(control_lease_token=desktop.token, guard=GUARD)
            row = begin('items')
            points = [dict(id=str(i), x=6+12*(i%10), y=18+12*(i//10)) for i in range(20)]
            result, _ = await call('inspect_many', frame_id=await frame(), points=points, **auth)
            row['confirmed'] = result['data']['confirmed']
            row['copies'] = desktop.events.count(('ctrl', 'c'))
            assert row['copies'] == row['confirmed'] == 20

            row = begin('tab_update')
            grid = dict(region=rect(0, 0, 144, 144), size=12, rows=12,
                        empty_reference=rect(0, 0, 12, 12), outline_rgb=[200]*3)
            desktop.pixels[12:24, 12:24] = 200
            desktop.pixels[13:23, 13:23] = 80
            if modern:
                grid['response_mode'] = 'minimal'
            prior, _ = await call('grid_scan', frame_id=await frame(), track_changes=True, **grid)
            desktop.pixels[12:24, 12:24] = 0
            desktop.pixels[14:21, 28:32] = 50
            current = await frame()
            delta, _ = await call('grid_scan', frame_id=current, since_id=prior['data']['snapshot_id'], **grid)
            count = len(desktop.events)
            result, _ = await call('inspect_many', frame_id=current, points=delta['data']['changed_points'], **auth)
            row['copies'] = len(desktop.events) - count
            assert result['data']['confirmed'] == row['copies'] == 1

            for case in ('interrupt', 'resize'):
                row = begin(case)
                current = await frame()
                if case == 'interrupt':
                    desktop.window['hwnd'] += 1
                else:
                    desktop.window['rect']['width'] -= 1
                before = len(desktop.events)
                rejected, _ = await call('act_checked', frame_id=current, x=6, y=10, effect=EFFECT, **auth)
                row['unexpected_input'] = len(desktop.events) - before
                assert rejected['error'] and rejected['data']['input_sent'] is False and not row['unexpected_input']
                desktop.window['hwnd'] = 10
                desktop.window['rect']['width'] = 144
                assert await frame()
    finally:
        desktop.lease.close()
    return report


if __name__ == '__main__':
    print(json.dumps(asyncio.run(benchmark()), indent=2))
