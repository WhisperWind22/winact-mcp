"""Portable Phase 4 behavior matrix for optional Windows-facing surfaces.

This module deliberately exercises public tool/context seams on a non-Windows
host.  It proves response shaping, capability truthfulness, and redaction; it
does not treat a synthetic or unavailable response as desktop-host evidence.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.extensions.native import native_runtime_status
from winact_mcp.extensions.ufo import ufo_run
from winact_mcp.extensions.wow import wow_drag_drop
from winact_mcp.runtime import RuntimeConfig, build_tool_context
from winact_mcp.registry import exposed_specs
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools.automation import batch, ocr_region
from winact_mcp.tools.clipboard import get_clipboard
from winact_mcp.tools.diagnostics import diagnostics_log_status
from winact_mcp.tools.input import click
from winact_mcp.tools.observe import capture_diagnostics, server_info
from winact_mcp.tools.windows import uia_snapshot


_CAPABILITY_FIELDS = {
    "registered",
    "enabled",
    "installed",
    "compatible",
    "executable",
    "code",
    "features",
}
_PRIVATE_MARKERS = ("/users/", "secret=", "traceback", "stderr", "sidecar diagnostics")


@dataclass(frozen=True)
class MatrixRow:
    """One declared portable outcome; ``None`` means no shared capability row."""

    surface: str
    capability_feature: str | None
    invoke: Callable[[Any], Any]


def _result_data(result: Any) -> Mapping[str, Any]:
    data = getattr(result, "data", result)
    assert isinstance(data, Mapping)
    return data


def _native_status(_: Any) -> Mapping[str, Any]:
    return native_runtime_status(platform_name="Darwin").as_dict()


def _external_provider_status(context: Any) -> Mapping[str, Any]:
    # Providers are disabled unless an explicit allowlist is supplied.  The
    # runtime retains only bounded core-owned attachment values, never objects
    # or configuration records.
    return {
        "status": "unavailable",
        "provider_count": len(context.backends.get("external_provider_statuses", ())),
    }


_ROWS = (
    MatrixRow("capture", "capture", capture_diagnostics),
    MatrixRow("input", "input", lambda context: click(context, x=0, y=0)),
    MatrixRow("window_uia", "windows", uia_snapshot),
    MatrixRow("ocr", "capture", ocr_region),
    MatrixRow("clipboard", None, get_clipboard),
    MatrixRow("diagnostics", None, diagnostics_log_status),
    MatrixRow("batch", None, lambda context: batch(context, [{"tool": "missing"}])),
    MatrixRow("wow", "input", lambda context: wow_drag_drop(context, 0, 0, 1, 1)),
    MatrixRow("ufo_adapter", None, lambda context: ufo_run(context, "synthetic", backend="uia")),
    MatrixRow("native_sidecar", None, _native_status),
    MatrixRow("external_provider", None, _external_provider_status),
)


@pytest.fixture
def portable_context() -> Any:
    return build_tool_context(RuntimeConfig(platform_name="Darwin"))


def test_optional_surface_matrix_declares_truthful_portable_outcomes(
    portable_context: Any,
) -> None:
    """Every planned optional surface is bounded and never claims host success."""
    statuses = _result_data(server_info(portable_context))["backend_statuses"]
    assert set(statuses) >= {"capture", "input", "windows"}

    observed: set[str] = set()
    for row in _ROWS:
        payload = _result_data(row.invoke(portable_context))
        observed.add(row.surface)
        rendered = json.dumps(payload, default=str).casefold()
        assert not any(marker in rendered for marker in _PRIVATE_MARKERS), row.surface

        if row.capability_feature is not None:
            capability = statuses[row.capability_feature]["capability"]
            assert set(capability) == _CAPABILITY_FIELDS
            assert capability["registered"] in {"yes", "no"}
            assert capability["enabled"] in {"yes", "no", "not_checked"}
            assert capability["installed"] in {"yes", "no", "not_checked"}
            assert capability["compatible"] in {"yes", "no", "not_checked"}
            assert capability["executable"] in {"yes", "no", "not_checked"}
            assert capability["executable"] != "yes"

        # Native and provider rows are explicit status records; tool rows use a
        # typed result envelope.  Neither path may promote local execution to a
        # live Windows desktop success.
        assert payload.get("status", payload.get("state")) not in {"ready", "interactive"}

    assert observed == {
        "capture",
        "input",
        "window_uia",
        "ocr",
        "clipboard",
        "diagnostics",
        "batch",
        "wow",
        "ufo_adapter",
        "native_sidecar",
        "external_provider",
    }


def test_default_runtime_capabilities_are_exact_and_not_executed(
    portable_context: Any,
) -> None:
    statuses = _result_data(server_info(portable_context))["backend_statuses"]
    for feature, status in statuses.items():
        capability = status["capability"]
        assert set(capability) == _CAPABILITY_FIELDS, feature
        assert capability["executable"] == "not_checked", feature
        assert isinstance(capability["features"], list), feature


def test_matrix_profiles_reconcile_to_the_frozen_public_registry() -> None:
    """Optional capabilities expose only their declared additions to the base surface."""

    extensions = {
        "default": (frozenset(), set()),
        "wow": (frozenset({"wow"}), {"play_script", "wow_drag_drop"}),
        "ufo": (frozenset({"ufo"}), {"ufo_run"}),
        "native": (frozenset({"native"}), set()),
        "all": (frozenset({"wow", "ufo", "native"}), {"play_script", "wow_drag_drop", "ufo_run"}),
    }

    async def listed(config: AppConfig) -> tuple[str, ...]:
        app = create_app(config)
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            response = await session.list_tools()
        return tuple(tool.name for tool in response.tools)

    base = asyncio.run(listed(AppConfig()))
    assert len(base) == 52
    for mode, (enabled, additions) in extensions.items():
        actual = base if mode == "default" else asyncio.run(listed(AppConfig(enabled_extensions=enabled)))
        assert actual == tuple(spec.name for spec in exposed_specs(enabled_extensions=enabled)), mode
        assert set(actual) == set(base) | additions, mode
        assert len(actual) == len(base) + len(additions), mode
