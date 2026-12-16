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

from .extensions import BUILTIN_EXTENSIONS, COMPACT_PROFILES
from .registry import exposed_specs, get_tool_spec, public_tool_names
from .schemas import CompactResult, validate_structured_payload

_TIMEOUT_SECONDS = 10
_LEGACY_PROFILES = frozenset({"full", "observe", "desktop"})
_VERSION = re.compile(r"[0-9]{1,5}(?:\.[0-9]{1,5}){2}(?:(?:a|b|rc|\.dev|\.post)[0-9]{1,5})?")


def _version(value: object) -> str:
    return value if isinstance(value, str) and _VERSION.fullmatch(value) else "unavailable"


def _digest(identity: object, key: str, length: int) -> str:
    value = identity.get(key) if isinstance(identity, dict) else None
    if isinstance(value, str) and len(value) == length and re.fullmatch("[0-9a-f]+", value):
        return value
    return "unavailable"


def _coordinates(contract: object) -> dict[str, Any]:
    # Project only recognized conventions, never remote formulas or free text.
    result: dict[str, Any] = {}
    if not isinstance(contract, dict):
        return result
    if (
        contract.get("units") == "physical_screen_pixels"
        and contract.get("screen_origin") == "primary_monitor_top_left"
        and contract.get("axes") == {"x": "right", "y": "down"}
        and contract.get("negative_coordinates") is True
    ):
        result.update(
            units="physical_screen_pixels", screen_origin="primary_monitor_top_left",
            axes={"x": "right", "y": "down"}, negative_coordinates=True,
        )
    checked = contract.get("checked")
    if (
        isinstance(checked, dict)
        and checked.get("observe_region_origin") == "window_top_left"
        and checked.get("frame_points") == "zero_based_original_observe_image_pixels"
        and checked.get("add_screen_origin") is False
    ):
        result["checked"] = {
            "observe_region_origin": "window_top_left",
            "frame_points": "zero_based_original_observe_image_pixels",
            "add_screen_origin": False,
        }
    return result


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
    payload = result.structuredContent
    envelope = (
        CompactResult.model_validate(payload)
        if isinstance(payload, dict) and "text" not in payload
        else validate_structured_payload(payload)
    )
    data = envelope.data
    product = _version(data.get("server_version"))
    if envelope.status != "ok" or envelope.tool != "server_info" or product == "unavailable":
        raise ValueError("invalid server_info")
    build = data.get("build_identity")
    return {
        "winact_version": product,
        "mcp_sdk_version": _version(data.get("mcp_sdk_version")),
        "coordinate_contract": _coordinates(data.get("coordinate_contract")),
        "build_identity": {
            "source_commit": _digest(build, "source_commit", 40),
            "source_sha256": _digest(build, "source_sha256", 64),
        },
        "installed_source_sha256": _digest(data.get("source_identity"), "source_sha256", 64),
    }


def _tool_profile(names: set[str]) -> str:
    # Compact profiles have fixed extension closures. A partial game surface or
    # an unrelated extension must not look like a complete, usable profile.
    if "tool_help" in names:
        surface = names - {"tool_help"}
        profiles = COMPACT_PROFILES
    else:
        # Pre-compact desktop servers did not advertise tool_help.
        surface = {name for name in names if get_tool_spec(name).extension_gate is None}
        profiles = _LEGACY_PROFILES
    for profile in profiles:
        for guarded in (True, False):
            specs = exposed_specs(tool_profile=profile, include_guarded=guarded)
            if surface == {spec.name for spec in specs}:
                return profile
    return "unavailable"


def _item_gate(tool: types.Tool) -> str:
    # The same names were previously shipped under a single checked gate.
    meta = tool.meta
    winact = meta.get("winact_mcp") if isinstance(meta, dict) else None
    policy = winact.get("policy") if isinstance(winact, dict) else None
    gate = policy.get("extension_gate") if isinstance(policy, dict) else None
    if gate == "checked":
        return "legacy_checked_bundle"
    if gate == get_tool_spec(tool.name).extension_gate:
        return "split"
    return "unavailable"


async def _list_tools(session: ClientSession) -> dict[str, Any]:
    # Never print arbitrary provider names, descriptions, schemas or cursors.
    known = set(public_tool_names())
    known.add("tool_help")
    names: set[str] = set()
    item_gates: set[str] = set()
    count = 0
    cursors: set[str] = set()
    page = await session.list_tools()
    while True:
        count += len(page.tools)
        for tool in page.tools:
            if tool.name in known:
                names.add(tool.name)
                if tool.name in ("move_verified", "inspect_item"):
                    item_gates.add(_item_gate(tool))
        cursor = page.nextCursor
        if cursor is None:
            break
        if cursor in cursors:
            raise ValueError("repeated tools/list cursor")
        cursors.add(cursor)
        page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
    if "server_info" not in names:
        raise ValueError("server_info not advertised")
    return {
        "tool_count": count,
        "known_tools": sorted(names),
        "tool_profile": _tool_profile(names) if count == len(names) else "unavailable",
        # Group by the local catalog, not by presumed server launch flags.
        "extension_tools": {
            name: [tool.name for tool in ext.tools if tool.name in names]
            for name, ext in BUILTIN_EXTENSIONS.items() if ext.tools
        },
        "inventory_item_layout": (
            "not_advertised" if not item_gates else
            next(iter(item_gates)) if len(item_gates) == 1 else "unavailable"
        ),
    }


async def _probe(ipv6: bool, port: int) -> dict[str, Any]:
    host = "::1" if ipv6 else "127.0.0.1"
    endpoint = f"http://{'[::1]' if ipv6 else host}:{port}/mcp"
    stages = dict.fromkeys(("connection", "initialize", "server_info", "tools/list"), "not_run")
    report: dict[str, Any] = {
        "endpoint": endpoint,
        "transport": "streamable-http",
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
        print(f"Transport: {report['transport']}")
        print("Client registration: not testable here; check your MCP client separately.")
        for stage, status in report["stages"].items():
            print(f"  {stage}: {status}")
        if "negotiated_protocol_version" in report:
            print(f"Negotiated MCP protocol: {report['negotiated_protocol_version']}")
            print(
                f"Initialize implementation (serverInfo): {report['initialize_implementation_name']} "
                f"{report['initialize_implementation_version']}"
            )
        if "winact_version" in report:
            print(f"WinAct: {report['winact_version']} (server MCP SDK: {report['mcp_sdk_version']})")
            print(f"Build commit: {report['build_identity']['source_commit']}")
            print(f"Build source SHA-256: {report['build_identity']['source_sha256']}")
            print(f"Installed source SHA-256: {report['installed_source_sha256']}")
            coordinates = report["coordinate_contract"]
            print("Screen coordinates: " + (
                "physical pixels, primary top-left, right/down, negatives allowed"
                if "units" in coordinates else "unavailable"
            ))
            print("Checked points: " + (
                "original observe image pixels, zero-based; do not add screen origin"
                if "checked" in coordinates else "unavailable"
            ))
        if "tool_count" in report:
            print(f"Tools: {report['tool_count']} total; recognized: {', '.join(report['known_tools'])}")
            print(f"Tool profile (advertised core): {report['tool_profile']}")
            print("Advertised extension tools (current catalog, not launch flags):")
            for extension, tools in report["extension_tools"].items():
                print(f"  {extension}: {', '.join(tools) or 'none'}")
            print(f"Inventory/item gates: {report['inventory_item_layout']}")
        if "error" in report:
            print(f"Failure: {report['failed_stage']} ({report['error']})")
    return 0 if report["status"] == "ok" else 1
