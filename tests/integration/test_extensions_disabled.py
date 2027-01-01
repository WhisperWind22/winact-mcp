from __future__ import annotations

import asyncio
import tomllib
import inspect
import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from types import SimpleNamespace
from pathlib import Path
from typing import Any, cast

from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.backends.base import AvailabilityState, BackendStatus
from winact_mcp.extensions.native import attach_native_capture_backend, native_runtime_status
from winact_mcp.extensions.ufo import tool_handlers as ufo_tool_handlers, ufo_run
from winact_mcp.extensions.wow import play_script, tool_handlers as wow_tool_handlers, wow_drag_drop
from winact_mcp.registry import exposed_specs, normalize_extension_names
from winact_mcp.schemas import validate_structured_payload
from winact_mcp.server import AppConfig, create_app
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools.context import ToolContext


class AllowPolicy:
    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        del name, arguments
        return True


class DenyPolicy:
    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        del name, arguments
        return False


class FakeInput:
    name = "fake-input"

    def __init__(self, *, fail_key_down: bool = False) -> None:
        self.fail_key_down = fail_key_down
        self.events: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []

    def _record(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.events.append((name, args, kwargs))

    def move_to(self, *args: Any, **kwargs: Any) -> None:
        self._record("move_to", *args, **kwargs)

    def move_rel(self, *args: Any, **kwargs: Any) -> None:
        self._record("move_rel", *args, **kwargs)

    def click(self, *args: Any, **kwargs: Any) -> None:
        self._record("click", *args, **kwargs)

    def mouse_down(self, *args: Any, **kwargs: Any) -> None:
        self._record("mouse_down", *args, **kwargs)

    def mouse_up(self, *args: Any, **kwargs: Any) -> None:
        self._record("mouse_up", *args, **kwargs)

    def key_down(self, *args: Any, **kwargs: Any) -> None:
        self._record("key_down", *args, **kwargs)
        if self.fail_key_down:
            raise RuntimeError("synthetic failure")

    def key_up(self, *args: Any, **kwargs: Any) -> None:
        self._record("key_up", *args, **kwargs)


@dataclass
class Frame:
    backend: str = "fake-native"
    width: int = 1
    height: int = 1
    stride: int = 3
    pixel_format: str = "RGB8"
    data: bytes = b"\x00\x00\x00"


class FakeCapture:
    name = "fake-native"

    def capture(self, **_: Any) -> Frame:
        return Frame()

    def diagnostics(self, **_: Any) -> dict[str, Any]:
        return {"status": "ok", "recommended": "fake-native", "backends": []}


class FakeUfoAdapter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run(self, request: str, *, task: str, backend: str, timeout: int) -> dict[str, Any]:
        self.calls.append(
            {"request": request, "task": task, "backend": backend, "timeout": timeout}
        )
        return {
            "task": task,
            "returncode": 0,
            "stdout": "ok token=secret /Users/private/path",
            "stderr": "",
        }


def _extension_context(*, policy: Any | None = None, input_backend: FakeInput | None = None) -> ToolContext:
    return ToolContext(
        backends={
            "input": input_backend or FakeInput(),
            "input_registry": HeldInputRegistry(),
            "sleep": lambda _seconds: None,
            "ufo_adapter": FakeUfoAdapter(),
        },
        policy=policy,
        config={"wow": {"profiles": {"synthetic": {}}}},
    )


async def _listed_names(config: AppConfig, context: ToolContext | None = None) -> list[str]:
    app = create_app(config, context=context)
    async with create_connected_server_and_client_session(
        app, raise_exceptions=True
    ) as session:
        await session.initialize()
        listed = await session.list_tools()
    return [tool.name for tool in listed.tools]


def test_extension_exposure_counts_and_game_alias_are_exact() -> None:
    default_names = asyncio.run(_listed_names(AppConfig()))
    wow_names = asyncio.run(
        _listed_names(AppConfig(enabled_extensions=frozenset({"wow"})))
    )
    game_names = asyncio.run(
        _listed_names(AppConfig(enabled_extensions=normalize_extension_names(["game"])))
    )
    ufo_names = asyncio.run(
        _listed_names(AppConfig(enabled_extensions=frozenset({"ufo"})))
    )
    native_names = asyncio.run(
        _listed_names(AppConfig(enabled_extensions=frozenset({"native"})))
    )
    all_names = asyncio.run(
        _listed_names(AppConfig(enabled_extensions=frozenset({"wow", "ufo", "native"})))
    )

    assert set(default_names) == {s.name for s in exposed_specs()}
    assert len(wow_names) == len(default_names) + 2
    assert set(wow_names) - set(default_names) == {"wow_drag_drop", "play_script"}
    assert game_names == wow_names
    assert len(ufo_names) == len(default_names) + 1
    assert set(ufo_names) - set(default_names) == {"ufo_run"}
    assert native_names == default_names
    assert len(all_names) == len(default_names) + 3
    assert {"wow_drag_drop", "play_script", "ufo_run"}.issubset(all_names)


def test_checked_is_game_free_in_discovery_direct_calls_and_batch() -> None:
    async def scenario() -> None:
        checked = AppConfig(enabled_extensions=frozenset({"checked"}))
        inventory_tools = {"move_verified", "plan_inventory", "grid_scan", "inventory_diff"}
        poe2_tools = {"inspect_item", "compare_items", "compare_loadouts", "inspect_many",
                      "cursor_state", "execute_inventory_plan", "inventory_move_journal",
                      "poe2_character_snapshot", "poe2_skills_snapshot", "poe2_passive_snapshot", "poe2_try_equipment",
                      "poe2_currency_status"}
        games = {"wow_drag_drop", "play_script"} | inventory_tools | poe2_tools
        checked_names = await _listed_names(checked)
        general = set(checked_names)
        assert {"observe", "act_checked", "observe_regions", "operation_status", "operation_history"} <= general
        assert {"operation_cancel", "operation_results", "pan_checked", "hover_scan"} <= general
        assert general.isdisjoint(games)
        inventory = AppConfig(enabled_extensions=frozenset({"inventory"}))
        assert set(await _listed_names(inventory)) == general | inventory_tools
        poe2 = AppConfig(enabled_extensions=frozenset({"poe2"}))
        poe2_names = await _listed_names(poe2)
        assert [name for name in poe2_names if name in general] == checked_names
        assert [name for name in poe2_names if name not in general] == [
            "inspect_item", "move_verified", "plan_inventory", "compare_items", "compare_loadouts", "inspect_many", "grid_scan",
            "cursor_state", "execute_inventory_plan", "inventory_move_journal", "inventory_diff",
            "poe2_character_snapshot", "poe2_skills_snapshot", "poe2_passive_snapshot", "poe2_try_equipment",
            "poe2_currency_status",
        ]
        combined = frozenset({"poe2", "inventory", "wow", "checked"})
        names = await _listed_names(AppConfig(enabled_extensions=combined))
        assert len(names) == len(set(names))
        assert set(names) == general | games
        for profile in ("observe", "desktop"):
            restricted = AppConfig(tool_profile=profile, enabled_extensions=combined)
            assert games.isdisjoint(await _listed_names(restricted))
        async with create_connected_server_and_client_session(create_app(checked)) as session:
            await session.initialize()
            for name in games:
                assert (await session.call_tool(name, {})).isError
                result = await session.call_tool("batch", {"steps": [{"tool": name, "args": {}}]})
                assert result.structuredContent["data"]["steps"][0]["error"] == "unknown_tool"

    asyncio.run(scenario())


def test_include_guarded_false_remains_handler_complete_with_extensions() -> None:
    names = asyncio.run(
        _listed_names(
            AppConfig(
                enabled_extensions=frozenset({"wow", "ufo", "native"}),
                include_guarded=False,
            ),
            context=_extension_context(policy=AllowPolicy()),
        )
    )
    assert len(names) == len(
        exposed_specs(
            enabled_extensions=frozenset({"wow", "ufo", "native"}),
            include_guarded=False,
        )
    )
    assert {"wow_drag_drop", "play_script", "ufo_run"}.issubset(names)
    assert {"get_file", "set_clipboard", "launch_app", "window_close"}.isdisjoint(names)


def test_default_create_app_does_not_eagerly_import_extension_runtime_modules() -> None:
    package_root = Path(__file__).resolve().parents[2] / "src"
    script = textwrap.dedent(
        f"""
        import sys
        sys.path.insert(0, {str(package_root)!r})
        from winact_mcp.server import create_app
        app = create_app()
        assert 'session_metrics' in app._winact_mcp['registered_tools']
        forbidden = {{
            'winact_mcp.tools.checked',
            'winact_mcp.tools.semantic',
            'winact_mcp.extensions.inventory',
            'winact_mcp.extensions.poe2',
            'winact_mcp.extensions.wow',
            'winact_mcp.extensions.ufo',
            'winact_mcp.extensions.ufo.handlers',
            'winact_mcp.extensions.native.runtime',
            'winact_mcp.extensions.native.sidecar',
        }}
        loaded = sorted(forbidden.intersection(sys.modules))
        assert loaded == [], loaded
        print('ok')
        """
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = str(package_root)
    completed = subprocess.run(
        [sys.executable, "-I", "-c", script],
        check=True,
        text=True,
        capture_output=True,
        env=env,
    )
    assert completed.stdout.strip() == "ok"


def test_extension_handler_signatures_and_optional_extras_contract() -> None:
    ctx = _extension_context(policy=AllowPolicy())
    wow_handlers = wow_tool_handlers(ctx)
    ufo_handlers = ufo_tool_handlers(ctx)
    assert tuple(inspect.signature(wow_handlers["wow_drag_drop"]).parameters) == tuple(
        name for name in inspect.signature(wow_drag_drop).parameters if name != "context"
    )
    assert tuple(inspect.signature(wow_handlers["play_script"]).parameters) == tuple(
        name for name in inspect.signature(play_script).parameters if name != "context"
    )
    assert tuple(inspect.signature(ufo_handlers["ufo_run"]).parameters) == tuple(
        name for name in inspect.signature(ufo_run).parameters if name != "context"
    )
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    extras = set(pyproject["project"]["optional-dependencies"])
    assert extras == {"dev", "wow", "ocr", "ufo", "native", "windows"}
    windows_extra = pyproject["project"]["optional-dependencies"]["windows"]
    assert any(requirement.startswith("numpy>=") for requirement in windows_extra)
    assert any(requirement.startswith("pillow>=") for requirement in windows_extra)


async def _call_enabled_extensions(ctx: ToolContext) -> dict[str, dict[str, Any]]:
    app = create_app(
        AppConfig(enabled_extensions=frozenset({"wow", "ufo"})), context=ctx
    )
    async with create_connected_server_and_client_session(
        app, raise_exceptions=True
    ) as session:
        await session.initialize()
        listed = await session.list_tools()
        by_name = {tool.name: tool for tool in listed.tools}
        for name in ("wow_drag_drop", "play_script", "ufo_run"):
            output_schema = by_name[name].outputSchema
            assert output_schema is not None
            assert "text" in output_schema.get("properties", {})
        calls: dict[str, dict[str, Any]] = {
            "wow_drag_drop": {
                "start_x": 1,
                "start_y": 2,
                "end_x": 3,
                "end_y": 4,
                "dry_run": True,
                "save_before": False,
                "save_after": False,
            },
            "play_script": {
                "steps": [{"op": "tap", "key": "space", "duration_ms": 0}],
                "profile": "synthetic",
                "max_total_ms": 100,
            },
            "ufo_run": {"request": "synthetic request", "task": "t1", "backend": "uia", "timeout": 1},
        }
        acquired = await session.call_tool("control_lease_acquire", {"owner": "extension-success-fixture"})
        assert acquired.structuredContent is not None
        assert acquired.structuredContent["data"]["status"] == "acquired"
        token = acquired.structuredContent["data"]["lease"]["token"]
        calls["play_script"]["control_lease_token"] = token
        outputs: dict[str, dict[str, Any]] = {}
        for name, args in calls.items():
            result = await session.call_tool(name, args)
            assert result.isError is not True, name
            assert result.structuredContent is not None, name
            outputs[name] = result.structuredContent
            validate_structured_payload(outputs[name])
        released = await session.call_tool("control_lease_release", {"token": token})
        assert released.structuredContent is not None
        assert released.structuredContent["data"]["status"] == "released"
    return outputs


def test_official_in_process_mcp_calls_exercise_extension_success_paths() -> None:
    outputs = asyncio.run(_call_enabled_extensions(_extension_context(policy=AllowPolicy())))
    assert outputs["wow_drag_drop"]["data"]["status"] == "dry_run"
    assert outputs["play_script"]["data"]["status"] == "ok"
    assert outputs["ufo_run"]["data"]["status"] == "ok"
    assert "secret" not in outputs["ufo_run"]["data"]["stdout"]
    assert "/Users/private" not in outputs["ufo_run"]["data"]["stdout"]


def test_extension_policy_denial_unconfigured_and_validation_paths_are_typed() -> None:
    async def run() -> dict[str, dict[str, Any]]:
        app = create_app(
            AppConfig(enabled_extensions=frozenset({"wow", "ufo"})),
            context=_extension_context(policy=DenyPolicy()),
        )
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            outputs: dict[str, dict[str, Any]] = {}
            calls: dict[str, dict[str, Any]] = {
                "wow_drag_drop": {"start_x": 1, "start_y": 2, "end_x": 3, "end_y": 4},
                "play_script": {"steps": []},
                "ufo_run": {"request": "do", "backend": "uia", "timeout": 1},
            }
            for name, args in calls.items():
                result = await session.call_tool(name, args)
                assert result.isError is not True
                assert result.structuredContent is not None
                outputs[name] = result.structuredContent
            return outputs

    outputs = asyncio.run(run())
    assert outputs["wow_drag_drop"]["status"] == "policy_denied"
    assert outputs["play_script"]["status"] == "policy_denied"
    assert outputs["ufo_run"]["status"] == "policy_denied"
    for payload in outputs.values():
        assert "Traceback" not in payload["text"]

    no_adapter = ufo_run(
        ToolContext(policy=AllowPolicy()), "do", task="t", backend="uia", timeout=1
    )
    assert no_adapter.status == "unavailable"
    invalid = ufo_run(_extension_context(policy=AllowPolicy()), "do", backend="bad")
    assert invalid.status == "error"
    assert invalid.error == "backend_not_allowed"


def test_play_script_releases_held_input_on_error() -> None:
    backend = FakeInput(fail_key_down=True)
    result = play_script(
        _extension_context(policy=AllowPolicy(), input_backend=backend),
        [{"op": "tap", "key": "shift", "duration_ms": 0}],
        max_total_ms=100,
    )
    assert result.status == "error"
    assert result.data["cleanup"]["called"] is True
    assert any(event[0] == "key_up" for event in backend.events)


def test_native_metadata_status_attach_and_mcp_capture_paths_are_explicit() -> None:
    ctx = ToolContext()
    disabled = native_runtime_status()
    assert disabled.state is AvailabilityState.DISABLED
    enabled_config = SimpleNamespace(enabled=True)
    unavailable = native_runtime_status(
        enabled_config,
        probe=lambda *_args, **_kwargs: BackendStatus(
            "native", AvailabilityState.UNAVAILABLE, "synthetic"
        ),
    )
    assert unavailable.state is AvailabilityState.UNAVAILABLE

    def available_probe(*_args: Any, **_kwargs: Any) -> BackendStatus:
        return BackendStatus("native", AvailabilityState.AVAILABLE, "synthetic", ("capture",))

    attached = attach_native_capture_backend(
        ctx,
        enabled_config,
        probe=available_probe,
        backend_factory=lambda _config: FakeCapture(),
    )
    assert attached.available is True
    assert attached.attached_backend is True
    assert ctx.backends["capture"].name == "fake-native"

    async def run() -> tuple[dict[str, Any], dict[str, Any]]:
        app = create_app(AppConfig(enabled_extensions=frozenset({"native"})), context=ctx)
        app_meta = cast(dict[str, Any], getattr(app, "_winact_mcp"))
        assert app_meta["enabled_extensions"] == ("native",)
        native_meta = app_meta["extension_compatibility"]["native"]
        assert native_meta["adds_mcp_tool_names"] is False
        assert native_meta["alternate_behavior_for"] == [
            "screenshot",
            "capture_diagnostics",
            "record_region",
        ]
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            listed = await session.list_tools()
            assert {tool.name for tool in listed.tools} == {s.name for s in exposed_specs()}
            diag = await session.call_tool("capture_diagnostics", {})
            shot = await session.call_tool("screenshot", {})
        assert diag.structuredContent is not None
        assert shot.structuredContent is not None
        return diag.structuredContent, shot.structuredContent

    diag_payload, shot_payload = asyncio.run(run())
    assert diag_payload["tool"] == "capture_diagnostics"
    assert shot_payload["tool"] == "screenshot"


def test_default_disabled_native_status_never_claims_portable_desktop_readiness() -> None:
    status = native_runtime_status(platform_name="Darwin").as_dict()

    assert status["state"] == "disabled"
    assert status["available"] is False
    assert status["attached_backend"] is False
    assert "executable" not in status
    assert "/Users/" not in str(status)
