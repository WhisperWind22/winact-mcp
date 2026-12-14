"""Explicit, read-only Streamable HTTP diagnostic for a loopback WinAct server."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

import anyio
import httpx
from mcp import ClientSession, types
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from .registry import public_tool_names
from .schemas import validate_structured_payload

_TIMEOUT_SECONDS = 10
_VERSION = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}(?:(?:a|b|rc|\.dev|\.post)[0-9]{1,5})?")


def _version(value: object) -> str:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else "unavailable"


def _digest(identity: object, key: str, length: int) -> str:
    value = identity.get(key) if isinstance(identity, dict) else None
    if isinstance(value, str) and len(value) == length and re.fullmatch("[0-9a-f]+", value):
        return value
    return "unavailable"


async def _server_info(session: ClientSession) -> dict[str, Any]:
    # ClientSession.call_tool implicitly performs tools/list for schema discovery.
    # Validate our own envelope so a discovery failure belongs to the next stage.
    result = await session.send_request(
        types.ClientRequest(types.CallToolRequest(
            params=types.CallToolRequestParams(name="server_info", arguments={})
        )),
        types.CallToolResult,
    )
    if result.isError:
        raise ValueError("server_info failed")
    envelope = validate_structured_payload(result.structuredContent)
    data = envelope.data
    product = _version(data.get("server_version"))
    if envelope.status != "ok" or envelope.tool != "server_info" or product == "unavailable":
        raise ValueError("invalid server_info")
    build = data.get("build_identity")
    return {
        "winact_version": product,
        "mcp_sdk_version": _version(data.get("mcp_sdk_version")),
        "build_identity": {
            "source_commit": _digest(build, "source_commit", 40),
            "source_sha256": _digest(build, "source_sha256", 64),
        },
        "installed_source_sha256": _digest(data.get("source_identity"), "source_sha256", 64),
    }


async def _list_tools(session: ClientSession) -> dict[str, Any]:
    # Never print arbitrary provider names, descriptions, schemas or cursors.
    known = set(public_tool_names())
    names: set[str] = set()
    count = 0
    cursors: set[str] = set()
    page = await session.list_tools()
    while True:
        count += len(page.tools)
        names.update(tool.name for tool in page.tools if tool.name in known)
        cursor = page.nextCursor
        if cursor is None:
            break
        if cursor in cursors:
            raise ValueError("repeated tools/list cursor")
        cursors.add(cursor)
        page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
    if "server_info" not in names:
        raise ValueError("server_info not advertised")
    return {"tool_count": count, "known_tools": sorted(names)}


async def _probe(ipv6: bool, port: int) -> dict[str, Any]:
    host = "::1" if ipv6 else "127.0.0.1"
    endpoint = f"http://{'[::1]' if ipv6 else host}:{port}/mcp"
    stages = dict.fromkeys(("connection", "initialize", "server_info", "tools/list"), "not_run")
    report: dict[str, Any] = {
        "endpoint": endpoint,
        "client_registration": "not_testable",
        "stages": stages,
    }
    stage = "connection"
    try:
        with anyio.fail_after(_TIMEOUT_SECONDS):
            # The SDK opens its HTTP connection lazily, during initialize.
            async with await anyio.connect_tcp(host, port):
                stages[stage] = "ok"
            stage = "initialize"
            async with (
                httpx.AsyncClient(
                    trust_env=False, follow_redirects=False, max_redirects=0, timeout=_TIMEOUT_SECONDS
                ) as client,
                streamable_http_client(endpoint, http_client=client) as (reader, writer, _),
                ClientSession(reader, writer) as session,
            ):
                initialized = await session.initialize()
                report["negotiated_protocol_version"] = initialized.protocolVersion
                report["initialize_implementation_name"] = (
                    "winact-mcp" if initialized.serverInfo.name == "winact-mcp" else "unrecognized"
                )
                report["initialize_implementation_version"] = _version(initialized.serverInfo.version)
                stages[stage] = "ok"
                stage = "server_info"
                report.update(await _server_info(session))
                stages[stage] = "ok"
                stage = "tools/list"
                report.update(await _list_tools(session))
                stages[stage] = "ok"
                stage = "close"
    except* (TimeoutError, httpx.TimeoutException):
        report["error"] = "timeout"
    except* (OSError, httpx.HTTPError, anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.EndOfStream):
        report.setdefault("error", "transport_error")
    except* (McpError, RuntimeError, ValueError):
        report.setdefault("error", "invalid_mcp_response")
    else:
        report["status"] = "ok"
        return report
    stages[stage] = "failed"
    report.update(status="failed", failed_stage=stage)
    return report


def run_connection_check(*, ipv6: bool, port: int, json_output: bool) -> int:
    """Print only allowlisted metadata, never SDK logs, response text or errors."""
    # The SDK can log session IDs and raw invalid responses, even via the root logger.
    previous = logging.root.manager.disable
    logging.disable(logging.CRITICAL)
    try:
        report = anyio.run(_probe, ipv6, port)
    finally:
        logging.disable(previous)
    if json_output:
        print(json.dumps(report, sort_keys=True))
    else:
        print(f"WinAct connection: {report['status']} ({report['endpoint']})")
        print("Client registration: not testable here; check your MCP client separately.")
        for stage, status in report["stages"].items():
            print(f"  {stage}: {status}")
        if "negotiated_protocol_version" in report:
            print(f"Negotiated MCP protocol: {report['negotiated_protocol_version']}")
            print(
                f"Initialize implementation: {report['initialize_implementation_name']} "
                f"{report['initialize_implementation_version']}"
            )
        if "winact_version" in report:
            print(f"WinAct: {report['winact_version']} (server MCP SDK: {report['mcp_sdk_version']})")
            print(f"Build commit: {report['build_identity']['source_commit']}")
            print(f"Build source SHA-256: {report['build_identity']['source_sha256']}")
            print(f"Installed source SHA-256: {report['installed_source_sha256']}")
        if "tool_count" in report:
            print(f"Tools: {report['tool_count']} total; recognized: {', '.join(report['known_tools'])}")
        if "error" in report:
            print(f"Failure: {report['failed_stage']} ({report['error']})")
    return 0 if report["status"] == "ok" else 1
