import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]


def test_stdio_cli_sdk_exchange_and_clean_eof():
    async def run():
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            str(ROOT / "tests/fixtures/offline_stdio_server.py"),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        )
        assert proc.stdin and proc.stdout and proc.stderr

        async def request(method, params, request_id=None):
            message = {"jsonrpc": "2.0", "method": method, "params": params}
            if request_id is not None:
                message["id"] = request_id
            proc.stdin.write(json.dumps(message).encode() + b"\n")
            await proc.stdin.drain()
            if request_id is not None:
                line = await proc.stdout.readline()
                assert line, (await proc.stderr.read()).decode()
                response = json.loads(line)
                assert response["id"] == request_id
                return response["result"]

        try:
            async with asyncio.timeout(20):
                hello = await request(
                    "initialize",
                    {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "fixture", "version": "1"},
                    },
                    1,
                )
                assert hello["serverInfo"]["name"] == "winact-mcp"
                await request("notifications/initialized", {})
                listing = await request("tools/list", {}, 2)
                names = {tool["name"] for tool in listing["tools"]}
                assert "server_info" in names and "click" not in names
                call = await request(
                    "tools/call", {"name": "server_info", "arguments": {}}, 3
                )
                assert call["structuredContent"]["tool"] == "server_info"
                proc.stdin.close()
                assert await proc.wait() == 0
                assert await proc.stdout.read() == b""
                logs = (await proc.stderr.read()).decode()
                assert logs.count("fixture backend closed") == 1
                assert logs.count("fixture key released") == 1
                assert "fixture runtime ready" in logs
        finally:
            if proc.returncode is None:
                proc.kill()
                await proc.wait()

    asyncio.run(run())


@pytest.mark.skipif(sys.platform == "win32", reason="unsupported platform guard")
def test_production_stdio_cli_rejects_non_windows():
    result = subprocess.run(
        [sys.executable, "-m", "winact_mcp", "--serve", "--transport", "stdio"],
        env=dict(os.environ, PYTHONPATH=str(ROOT / "src")),
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 2
    assert result.stdout == ""
    assert "Windows GUI runtime is unsupported" in result.stderr
