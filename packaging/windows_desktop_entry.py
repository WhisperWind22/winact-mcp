"""Frozen entry point for portable use and the protected scheduled deployment."""

from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from multiprocessing import freeze_support
import os
from pathlib import Path
import sys


def _installed_log_directory(config: str | None) -> Path | None:
    program_files = os.environ.get("ProgramFiles")
    program_data = os.environ.get("PROGRAMDATA")
    if not config or not program_files or not program_data:
        return None
    if not all(Path(value).is_absolute() for value in (config, program_files, program_data)):
        return None
    state = Path(program_data).resolve() / "WinAct"
    install = Path(program_files).resolve() / "WinAct"
    try:
        executable = Path(sys.executable).resolve().relative_to(install)
    except ValueError:
        return None
    # Matches the versioned executable and fixed config provisioned by the installer.
    if (
        len(executable.parts) == 2
        and executable.name.casefold() == "winact.exe"
        and Path(config).resolve() == state / "config" / "config.local.toml"
    ):
        return state / "logs"
    return None


def _server_log_handler(*, transport: str | None, dual: bool, config: str | None) -> logging.Handler:
    if transport == "stdio":
        return logging.StreamHandler()
    try:
        directory = _installed_log_directory(config) if dual else None
        if directory is None and os.environ.get("WINACT_MCP_FILE_LOGS") == "1":
            local_app_data = os.environ.get("LOCALAPPDATA")
            if local_app_data and Path(local_app_data).is_absolute():
                root = Path(local_app_data).resolve()
                candidate = (root / "WinAct" / "logs").resolve()
                if candidate.is_relative_to(root):
                    candidate.mkdir(parents=True, exist_ok=True)
                    directory = candidate
        if directory is not None:
            log_path = directory / "server.log"
            if log_path.resolve() == log_path:
                return RotatingFileHandler(
                    log_path, maxBytes=1_000_000, backupCount=3, encoding="utf-8"
                )
    except (OSError, RuntimeError, ValueError):
        pass
    return logging.StreamHandler()


def main() -> int:
    # PyInstaller's Windows GUI bootloader leaves the console streams unset.
    # Uvicorn inspects them even when the installed server logs to a file.
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")
    from winact_mcp.cli import build_parser, main as cli_main

    arguments = sys.argv[1:]
    if {"--uac-dispatch", "--uac-worker"}.intersection(arguments):
        return cli_main(arguments)
    if {"--serve", "--serve-dual"}.intersection(arguments):
        args = build_parser().parse_args(arguments)
        handler = _server_log_handler(
            transport=args.transport, dual=args.serve_dual, config=args.config
        )
        logging.basicConfig(level=logging.INFO, handlers=[handler])
    return cli_main(arguments)


if __name__ == "__main__":
    freeze_support()
    raise SystemExit(main())
