"""Profile-scoped discovery for Python MCP clients, without implicit tools/list."""
from __future__ import annotations

from typing import Any

from mcp import ClientSession, types


class HelpCache:
    """Keep one connected endpoint's descriptions in memory across reconnects."""

    def __init__(self) -> None:
        self._key: tuple[str, str, int] | None = None
        self._digest = ''
        self._hashes: dict[str, str] = {}
        self.tools: dict[str, dict[str, Any]] = {}

    @staticmethod
    async def _info(session: ClientSession, args: dict[str, Any]) -> dict[str, Any]:
        result = await session.send_request(types.ClientRequest(types.CallToolRequest(
            params=types.CallToolRequestParams(name='server_info', arguments=args),
        )), types.CallToolResult)
        if result.isError or not result.structuredContent or result.structuredContent.get('status') != 'ok':
            raise ValueError('capability_discovery_failed')
        return result.structuredContent['data']

    @staticmethod
    def _identity(info: dict[str, Any]) -> tuple[str, str, int]:
        manifest = info['manifest']
        return info['source_identity']['source_sha256'], manifest['profile'], manifest['schema_version']

    async def refresh(self, session: ClientSession) -> dict[str, dict[str, Any]]:
        info = await self._info(session, {})
        key = self._identity(info)
        digest = info['manifest']['schema_hash']
        if key == self._key and self._digest == digest:
            return self.tools
        previous = self._hashes if key == self._key else {}
        update = await self._info(session, {'known_schemas': previous})
        delta = update['manifest']
        if self._identity(update) != key or delta['schema_hash'] != digest:
            raise ValueError('server_changed_during_discovery')
        tools = self.tools.copy() if previous else {}
        hashes = previous.copy()
        for name in delta['removed']:
            tools.pop(name, None)
            hashes.pop(name, None)
        tools.update((entry['name'], entry) for entry in delta['changed'])
        hashes.update(delta['hashes'])
        if tools.keys() != hashes.keys() or tools.keys() != set(info['available_tools']):
            raise ValueError('incomplete_capability_manifest')
        self._key, self._digest, self._hashes, self.tools = key, digest, hashes, tools
        return tools
