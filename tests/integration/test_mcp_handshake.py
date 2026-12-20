from __future__ import annotations

import asyncio

from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.server import create_app


async def _initialize_and_list() -> tuple[str, int, list[str]]:
    app = create_app()
    async with create_connected_server_and_client_session(
        app, raise_exceptions=True
    ) as session:
        initialized = await session.initialize()
        tools = await session.list_tools()
    return (
        initialized.serverInfo.name,
        len(tools.tools),
        [tool.name for tool in tools.tools],
    )


def test_default_app_initializes_and_lists_core_tools() -> None:
    name, count, names = asyncio.run(_initialize_and_list())
    assert name == "winact-mcp"
    assert count == len(set(names))
    assert "wow_drag_drop" not in names
    assert "play_script" not in names
    assert "ufo_run" not in names
    assert names[0] == "server_info"
    assert {"get_files_zip", "uac_inspect", "uac_respond", "session_metrics"} <= set(names)
