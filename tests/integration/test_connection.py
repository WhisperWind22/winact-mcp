"""Loopback-only connection diagnostics; no desktop runtime or real input."""

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from importlib.metadata import version
import json
import logging
import socket
from threading import Thread

from mcp.shared.memory import create_connected_server_and_client_session
from mcp.shared.version import SUPPORTED_PROTOCOL_VERSIONS
import pytest

from winact_mcp import __version__, cli, connection
from winact_mcp.backends import desktop_security
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.observe import server_info


def test_server_info_distinguishes_product_sdk_and_protocol_support():
    result = server_info(ToolContext())
    data = result.data
    assert data["server_version"] == __version__
    assert data["mcp_sdk_version"] == version("mcp")
    assert data["mcp_protocol"] == {
        "supported_versions": SUPPORTED_PROTOCOL_VERSIONS,
        "negotiated_version_source": "initialize.result.protocolVersion",
    }
    contract = data["coordinate_contract"]
    assert contract["units"] == "physical_screen_pixels"
    assert contract["screen_origin"] == "primary_monitor_top_left"
    assert contract["negative_coordinates"] is True
    assert contract["checked"]["add_screen_origin"] is False
    assert contract["checked"]["frame_points"] == "zero_based_original_observe_image_pixels"
    image = contract["screenshot"]
    assert image["pixels_per_screen_pixel"] == 1
    assert image["screen_x"] == "left + floor((x + 0.5) * width / displayed_width)"
    assert image["screen_y"] == "top + floor((y + 0.5) * height / displayed_height)"
    assert json.loads(result.text)["coordinate_contract"] == contract


@pytest.fixture
def endpoint(monkeypatch):
    """A stateless HTTP peer with observable requests and configurable wire failures."""
    monkeypatch.setattr(desktop_security, "process_identity", lambda: {"user_sid": "S-1-5-21-1"})
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    monkeypatch.setenv("NO_PROXY", "")
    calls = []
    info = server_info(ToolContext()).model_dump(mode="json")
    info["data"]["desktop_security"] = {"user_sid": "private_marker"}
    info["data"]["build_identity"] = {
        "source_commit": "a" * 40, "source_sha256": "b" * 64, "repository": "private_marker"
    }
    responses = {
        "initialize": {
            "protocolVersion": SUPPORTED_PROTOCOL_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "private_marker", "version": "9.7.5"},
        },
        "notifications/initialized": None,
        "tools/call": {"content": [], "structuredContent": info},
        "tools/list": {
            "tools": [{"name": "private_marker", "inputSchema": {"type": "object"}}],
            "nextCursor": "private_marker",
        },
        "page2": {"tools": [
            {"name": name, "inputSchema": {"type": "object"}}
            for name in ("server_info", "screenshot", "click")
        ]},
    }

    class Peer(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            method = body["method"]
            params = body.get("params", {})
            calls.append((self.path, method, params))
            result = responses["page2" if params.get("cursor") else method]
            if result is None:
                self.send_response(202)
                self.end_headers()
                return
            if result == "redirect":
                self.send_response(307)
                self.send_header("Location", "/private_marker")
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Peer) as server:
        thread = Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        thread.start()
        try:
            yield ["--check-connection", "--port", str(server.server_port)], responses, calls
        finally:
            server.shutdown()
            thread.join(timeout=2)


def test_check_uses_one_read_only_tool_and_lists_all_pages(endpoint, capsys, caplog):
    args, _, calls = endpoint
    caplog.set_level(logging.DEBUG)
    assert cli.main([*args, "--json"]) == 0
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert "private_marker" not in captured.out + captured.err + caplog.text
    assert report["client_registration"] == "not_testable"
    assert report["negotiated_protocol_version"] == SUPPORTED_PROTOCOL_VERSIONS[0]
    assert report["initialize_implementation_name"] == "unrecognized"
    assert report["initialize_implementation_version"] == "9.7.5"
    assert report["winact_version"] == __version__
    assert report["mcp_sdk_version"] == version("mcp")
    assert report["build_identity"] == {"source_commit": "a" * 40, "source_sha256": "b" * 64}
    assert report["transport"] == "streamable-http"
    assert report["coordinate_contract"]["units"] == "physical_screen_pixels"
    assert report["coordinate_contract"]["checked"]["add_screen_origin"] is False
    assert report["tool_profile"] == "unavailable"
    assert report["extension_tools"]["checked"] == []
    assert report["inventory_item_layout"] == "not_advertised"
    assert report["tool_count"] == 4
    assert report["known_tools"] == ["click", "screenshot", "server_info"]
    assert [method for _, method, _ in calls] == [
        "initialize", "notifications/initialized", "tools/call", "tools/list", "tools/list"
    ]
    assert all(path == "/mcp" for path, _, _ in calls)
    assert calls[2][2] == {"name": "server_info", "arguments": {}}


@pytest.mark.parametrize("profile", ["desktop", "poe2", "gw2", "wow", "diagnostics"])
def test_probe_identifies_live_compact_surfaces_and_item_metadata(profile):
    async def scenario():
        app = create_app(AppConfig(tool_profile=profile))
        async with create_connected_server_and_client_session(app, raise_exceptions=True) as session:
            await session.initialize()
            info = await connection._server_info(session)
            assert info["winact_version"] == __version__
            report = await connection._list_tools(session)
            assert report["tool_profile"] == profile
            assert "tool_help" in report["known_tools"]
            assert report["inventory_item_layout"] == ("split" if profile == "poe2" else "not_advertised")
            return set(report["known_tools"])

    names = asyncio.run(scenario())
    if profile == "poe2":
        assert connection._tool_profile(names - {"inspect_item"}) == "unavailable"
        assert connection._tool_profile(names | {"wow_drag_drop"}) == "unavailable"
    if profile == "desktop":
        assert connection._tool_profile(names - {"tool_help"}) == "desktop"


def test_text_report_does_not_guess_a_missing_sdk_or_build(endpoint, capsys):
    args, responses, _ = endpoint
    data = responses["tools/call"]["structuredContent"]["data"]
    del data["mcp_sdk_version"]
    data["coordinate_contract"] = {"units": "private_marker"}
    data["build_identity"] = {"source_commit": "private_marker"}
    assert cli.main(args) == 0
    rendered = capsys.readouterr().out
    assert "private_marker" not in rendered
    assert "Client registration: not testable" in rendered
    assert "server MCP SDK: unavailable" in rendered
    assert "Screen coordinates: unavailable" in rendered
    assert "Checked points: unavailable" in rendered
    assert "Build commit: unavailable" in rendered


@pytest.mark.parametrize(("method", "result", "stage"), [
    ("initialize", "redirect", "initialize"),
    ("initialize", {"private_marker": True}, "initialize"),
    ("tools/call", {"content": [], "isError": True}, "server_info"),
    ("tools/list", {"tools": []}, "tools/list"),
])
def test_failure_is_attributed_without_echoing_payloads(endpoint, capsys, method, result, stage):
    args, responses, calls = endpoint
    responses[method] = result
    assert cli.main([*args, "--json"]) == 1
    captured = capsys.readouterr()
    assert "private_marker" not in captured.out + captured.err
    report = json.loads(captured.out)
    assert report["failed_stage"] == stage
    assert report["stages"]["connection"] == "ok"
    assert report["stages"][stage] == "failed"
    assert all(path == "/mcp" for path, _, _ in calls)
    assert calls[-1][1] == method


def test_no_response_has_an_overall_deadline(endpoint, capsys, monkeypatch):
    args, responses, _ = endpoint
    responses["initialize"] = None  # HTTP 202, no JSON-RPC response.
    monkeypatch.setattr(connection, "_TIMEOUT_SECONDS", 0.5)
    assert cli.main([*args, "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["failed_stage"] == "initialize"
    assert report["error"] == "timeout"


def test_closed_listener_is_not_an_initialization_failure(capsys, monkeypatch):
    monkeypatch.setattr(desktop_security, "process_identity", lambda: {"user_sid": "S-1-5-21-1"})
    with socket.socket() as reserved:
        reserved.bind(("127.0.0.1", 0))
        assert cli.main(["--check-connection", "--port", str(reserved.getsockname()[1]), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["failed_stage"] == "connection"
    assert report["stages"]["initialize"] == "not_run"


@pytest.mark.parametrize("invalid", [
    ["--host", "private_marker"], ["--host", "127.0.0.1@private_marker"], ["--port", "0"],
    ["--port", "65536"], ["--config", "private_marker"], ["--serve"], ["--doctor"],
    ["--transport", "sse"], ["--extension", "native"], ["--tool-profile", "diagnostics"],
])
def test_connection_rejects_non_loopback_or_server_options(invalid, capsys):
    with pytest.raises(SystemExit) as failure:
        cli.main(["--check-connection", *invalid])
    assert failure.value.code == 2
    assert "private_marker" not in capsys.readouterr().err


def test_connection_refuses_networking_as_system(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(desktop_security, "process_identity", lambda: {"user_sid": "S-1-5-18"})
    assert cli.main(["--check-connection"]) == 2
