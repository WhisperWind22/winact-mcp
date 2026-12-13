"""Exercise the real CLI/SDK stdio lifecycle with a data-free backend."""

import logging
import sys
from types import SimpleNamespace

from winact_mcp import cli, runtime
from winact_mcp.backends import desktop_security
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext


class Backend:
    name = "fixture"

    def key_up(self, key):
        assert key == "shift"
        logging.warning("fixture key released")

    def close(self):
        logging.warning("fixture backend closed")


def build(_config):
    logging.warning("fixture runtime ready")
    registry = HeldInputRegistry()
    registry.key_down("shift", "fixture")
    return ToolContext(backends={"input": Backend(), "input_registry": registry})


if __name__ == "__main__":
    logging.basicConfig(stream=sys.stdout, level=logging.INFO)
    runtime.windows_runtime_status = lambda: SimpleNamespace(available=True)
    desktop_security.process_identity = lambda: {"user_sid": "S-1-5-21-123"}
    runtime.build_tool_context = build
    raise SystemExit(
        cli.main(["--serve", "--transport", "stdio", "--tool-profile", "observe"])
    )
