"""Command-line interface for the WinAct server.

This module intentionally avoids importing Windows-only packages or the MCP
runtime at import time so that metadata commands work in minimal environments.
"""

from __future__ import annotations

import argparse
from contextlib import nullcontext
import logging
import sys
from typing import TYPE_CHECKING, Never

if TYPE_CHECKING:
    from .runtime import RuntimeConfig

from . import __version__
from .extensions import BUILTIN_EXTENSIONS, TOOL_PROFILES, validate_extension_mode


def _extension_help() -> str:
    full = ", ".join(ext.name for ext in BUILTIN_EXTENSIONS.values() if ext.supports_dual)
    parts = [f"Enable an optional extension. Repeat to combine extensions. Full profile: {full}."]
    for ext in BUILTIN_EXTENSIONS.values():
        parts.extend(f"{alias} aliases to {ext.name}." for alias in ext.aliases)
        if ext.includes:
            parts.append(f"{ext.name} includes {', '.join(ext.includes)}.")
        if ext.required_transport:
            parts.append(f"{ext.name} requires --transport {ext.required_transport} --tool-profile {ext.profile}.")
    return " ".join(parts)


class _ArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        # argparse interpolates untrusted values into unknown-argument, type,
        # and choice errors. This launcher has no MCP tool parameters.
        self.usage_error("invalid arguments; see --help")

    def usage_error(self, message: str) -> Never:
        super().error(message)


def build_parser() -> _ArgumentParser:
    parser = _ArgumentParser(
        prog="winact-mcp",
        description="Local Windows GUI automation server for MCP.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    serving = parser.add_mutually_exclusive_group()
    serving.add_argument(
        "--serve-dual",
        action="store_true",
        help="Serve HTTP and SSE with one shared desktop runtime.",
    )
    serving.add_argument(
        "--serve",
        action="store_true",
        help="Start the MCP server with the selected transport.",
    )
    serving.add_argument("--doctor", action="store_true", help="Check local configuration and dependencies.")
    serving.add_argument(
        "--check-connection",
        action="store_true",
        help=(
            "Probe Streamable HTTP at http://127.0.0.1:8767/mcp (10 seconds; "
            "no desktop input or capture). Check registration in your MCP client separately."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit a diagnostic report as JSON.")
    parser.add_argument(
        "--tool-profile", choices=TOOL_PROFILES, default=None,
        help=(
            "Select a tool surface (default: full). Desktop, poe2, gw2, wow and diagnostics "
            "use compact schemas with tool_help. The poe2, gw2 and wow profiles opt into "
            "their respective extensions and dependencies. Diagnostics is read-only."
        ),
    )
    parser.add_argument(
        "--transport",
        choices=("streamable-http", "sse", "stdio"),
        default=None,
        help="MCP transport (default: streamable-http).",
    )
    parser.add_argument(
        "--host", default=None, help="HTTP bind host or probe address (127.0.0.1 or ::1)."
    )
    parser.add_argument(
        "--port", type=int, default=None, help="HTTP bind or probe port."
    )
    parser.add_argument(
        "--sse-port", type=int, default=None, help="SSE port for --serve-dual."
    )
    parser.add_argument(
        "--config",
        default=None,
        help="Path to optional local TOML runtime config (defaults to ignored config.local.toml).",
    )
    parser.add_argument(
        "--extension",
        action="append",
        default=[],
        help=_extension_help(),
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    privileged = {"--uac-dispatch", "--uac-worker"}
    if privileged.intersection(arguments):
        # Fixed privileged mode precedes runtime/config/backend/network imports.
        # Do not accept arbitrary extra arguments in the SYSTEM entry path.
        if len(arguments) != 1:
            print("winact-mcp: invalid privileged invocation", file=sys.stderr)
            return 2
        from .backends import uac_broker
        return uac_broker.dispatch() if arguments[0] == "--uac-dispatch" else uac_broker.worker()
    if arguments and arguments[0] == "--uia-snapshot-worker":
        from .backends.uia_worker import run_snapshot_child

        return run_snapshot_child(arguments[1:])
    if arguments and arguments[0] == "--task-view-worker":
        from .backends.task_view import run_task_view_child

        return run_task_view_child(arguments[1:])
    if arguments == ["--semantic-uia-worker"]:
        from .backends.semantic_process import run_semantic_child

        return run_semantic_child()
    parser = build_parser()
    args = parser.parse_args(arguments)
    if args.json and not (args.doctor or args.check_connection):
        parser.usage_error("--json requires --doctor or --check-connection")
    if args.doctor:
        if any(value is not None for value in (args.transport, args.tool_profile, args.host,
                                                args.port, args.sse_port)) or args.extension:
            parser.usage_error("--doctor accepts only --config and --json")
        from .doctor import run_doctor

        return run_doctor(config_path=args.config, json_output=args.json)
    if args.serve_dual and args.transport == "stdio":
        parser.usage_error("--serve-dual serves only HTTP and SSE")
    if args.check_connection:
        if any(value is not None for value in (
            args.config, args.transport, args.tool_profile, args.sse_port
        )) or args.extension:
            parser.usage_error("--check-connection accepts only --host, --port and --json")
        if args.host not in (None, "127.0.0.1", "::1"):
            parser.usage_error("--check-connection requires a literal 127.0.0.1 or ::1 address")
        if args.port is not None and not 1 <= args.port <= 65535:
            parser.usage_error("--check-connection requires a port from 1 to 65535")
        if not _networking_allowed():
            return 2
        from .connection import run_connection_check

        return run_connection_check(
            ipv6=args.host == "::1", port=args.port or 8767, json_output=args.json
        )
    if args.serve or args.serve_dual:
        args.transport = args.transport or "streamable-http"
        args.tool_profile = args.tool_profile or "full"
        return _serve(args)
    return 0


def _networking_allowed() -> bool:
    if sys.platform == "win32":
        from .backends.desktop_security import process_identity
        try:
            user_sid = process_identity().get("user_sid")
            if not isinstance(user_sid, str) or not user_sid.startswith("S-1-"):
                raise OSError("unknown process identity")
            if user_sid == "S-1-5-18":
                print("winact-mcp: MCP networking must not run as SYSTEM", file=sys.stderr)
                return False
        except Exception:
            print("winact-mcp: cannot verify process identity", file=sys.stderr)
            return False
    return True


def _serve(args: argparse.Namespace) -> int:
    if args.transport == "stdio":
        logging.basicConfig(stream=sys.stderr, level=logging.INFO, force=True)
    if not _networking_allowed():
        return 2
    from .runtime import RuntimeConfig, windows_runtime_status
    status = windows_runtime_status()
    if not status.available:
        print(f"winact-mcp: {status.reason}", file=sys.stderr)
        return 2
    from .backends.desktop_owner import DesktopOwnerError, acquire_desktop_owner
    from .registry import normalize_extension_names

    try:
        extensions = normalize_extension_names(args.extension, tool_profile=args.tool_profile)
    except ValueError:
        print("winact-mcp: unknown extension; see --help", file=sys.stderr)
        return 2
    try:
        validate_extension_mode(extensions, transport=args.transport, tool_profile=args.tool_profile)
    except ValueError as exc:
        # The resolved extension and transport come from fixed catalogs.
        print(f"winact-mcp: {exc}", file=sys.stderr)
        return 2
    try:
        config = RuntimeConfig.from_sources(
            config_path=args.config, host=args.host, port=args.port,
            sse_port=args.sse_port if args.serve_dual else args.port,
            default_sse_port=8766 if args.serve_dual else None,
        )
    except ValueError:
        print("winact-mcp: invalid runtime config; see --doctor", file=sys.stderr)
        return 2
    from .diagnostics.log_policy import private_transport_logs

    try:
        # Even with input disabled, a controller can still manipulate windows.
        read_only = args.tool_profile in {"observe", "diagnostics"}
        ownership = nullcontext() if read_only else acquire_desktop_owner()
        with ownership, private_transport_logs():
            return _serve_runtime(args, config, extensions)
    except DesktopOwnerError as exc:
        print(f"winact-mcp: {exc}", file=sys.stderr)
        return 2


def _serve_runtime(args: argparse.Namespace, config: RuntimeConfig, extensions: frozenset[str]) -> int:
    """Run within the CLI ownership scope, including cleanup before it closes."""
    import asyncio

    from .deployment import _close_context, serve_dual, serve_single
    from .runtime import build_tool_context
    from .server import AppConfig

    try:
        context = build_tool_context(config)
    except ValueError:
        print("winact-mcp: invalid runtime config; see --doctor", file=sys.stderr)
        return 2
    try:
        if args.serve_dual:
            try:
                asyncio.run(serve_dual(
                    context, host=config.bind_host, http_port=config.streamable_http_port,
                    sse_port=config.sse_port, enabled_extensions=extensions,
                    tool_profile=args.tool_profile,
                ))
            except (ValueError, OSError, RuntimeError) as exc:
                logging.getLogger(__name__).error("Dual desktop startup failed (%s)", type(exc).__name__)
                print(f"winact-mcp: dual transport startup failed ({type(exc).__name__})", file=sys.stderr)
                return 2
            return 0

        asyncio.run(serve_single(context, AppConfig(
            enabled_extensions=extensions, transport=args.transport,
            tool_profile=args.tool_profile, host=config.bind_host,
            port=(config.sse_port if args.transport == "sse" else config.streamable_http_port),
        )))
    finally:
        _close_context(context)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
