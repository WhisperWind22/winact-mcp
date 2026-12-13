#!/usr/bin/env python3
"""Build/probe the optional sidecar without exposing configured paths."""

from __future__ import annotations

import argparse
import json
import platform
import subprocess
import sys
from pathlib import Path

from winact_mcp.extensions.native import NativeSidecarConfig, probe_sidecar


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--executable", type=Path)
    parser.add_argument("--locked-build", action="store_true")
    parser.add_argument("--no-private-paths", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    project_root = Path(__file__).resolve().parents[1]
    crate_root = project_root / "native" / "winact-native"
    executable = args.executable
    if args.locked_build:
        completed = subprocess.run(
            ["cargo", "build", "--release", "--locked"],
            cwd=crate_root,
            check=False,
        )
        if completed.returncode != 0:
            return completed.returncode
        suffix = ".exe" if platform.system() == "Windows" else ""
        executable = crate_root / "target" / "release" / f"winact-native{suffix}"

    config = NativeSidecarConfig(enabled=executable is not None, executable=executable)
    status = probe_sidecar(config)
    payload = status.as_dict()
    rendered = json.dumps(payload, sort_keys=True)
    if args.no_private_paths and executable is not None:
        parent = str(executable.parent)
        if parent and parent in rendered:
            print("sidecar smoke exposed a configured path", file=sys.stderr)
            return 3
    print(rendered)
    if status.available or status.state.value in {"disabled", "unsupported_platform"}:
        return 0
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
