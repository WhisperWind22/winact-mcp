from __future__ import annotations

import asyncio
import inspect
import os
import subprocess
import sys
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from mcp.shared.memory import create_connected_server_and_client_session

from winact_mcp.registry import exposed_specs
from winact_mcp.runtime import RuntimePolicy
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.server import AppConfig, create_app
from winact_mcp.tools import collect_tool_handlers
from winact_mcp.tools.context import ToolContext


@dataclass
class Policy:
    allowed: bool
    calls: list[tuple[str, dict[str, Any]]]

    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        self.calls.append((name, arguments))
        return self.allowed


class SyntheticAdapter:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    def run(self, request: str, *, task: str, backend: str, timeout: int) -> dict[str, Any]:
        self.calls.append(
            {"request": request, "task": task, "backend": backend, "timeout": timeout}
        )
        return {
            "task": task,
            "returncode": 0,
            "stdout": "ok password=secret C:\\Users\\person\\repo\\file.txt",
            "stderr": "token:abc123 /home/person/private/file.txt",
        }


class RaisingAdapter:
    def run(self, request: str, *, task: str, backend: str, timeout: int) -> dict[str, Any]:
        del request, task, backend, timeout
        raise RuntimeError("super secret traceback C:\\Users\\person\\secret.txt")


def handler_for(context: ToolContext):
    from winact_mcp.extensions.ufo import tool_handlers

    return tool_handlers(context)["ufo_run"]


def test_ufo_handler_signature_is_public_legacy_and_typed() -> None:
    handler = handler_for(ToolContext())
    signature = inspect.signature(handler)
    assert list(signature.parameters) == ["request", "task", "backend", "timeout"]
    assert signature.parameters["request"].annotation == "str"
    assert signature.parameters["task"].annotation == "str | None"
    assert signature.parameters["backend"].default == "uia"
    assert signature.parameters["timeout"].default == 300
    assert signature.return_annotation == "ToolResultEnvelope"


def test_ufo_is_disabled_by_registry_until_extension_enabled() -> None:
    assert "ufo_run" not in {spec.name for spec in exposed_specs()}
    assert "ufo_run" in {spec.name for spec in exposed_specs(enabled_extensions=["ufo"])}


def test_ufo_extension_exposure_is_independent_of_runtime_input_policy() -> None:
    for input_enabled in (False, True):
        context = ToolContext(policy=RuntimePolicy(input_enabled=input_enabled))
        disabled_handlers = collect_tool_handlers(context=context, specs=exposed_specs())
        enabled_handlers = collect_tool_handlers(
            context=context,
            specs=exposed_specs(enabled_extensions=["ufo"]),
        )

        assert "ufo_run" not in disabled_handlers
        assert "ufo_run" in enabled_handlers


def test_collect_handlers_includes_ufo_only_when_enabled() -> None:
    names = collect_tool_handlers(
        context=ToolContext(), specs=exposed_specs(enabled_extensions=["ufo"])
    )
    assert "ufo_run" in names


def test_unavailable_requires_injected_adapter_after_policy_approval() -> None:
    policy = Policy(True, [])
    result = handler_for(ToolContext(policy=policy))("open app")
    assert isinstance(result, ToolResultEnvelope)
    assert result.status == "unavailable"
    assert result.error == "ufo_adapter_unavailable"
    assert "inject" in result.data["message"]
    assert "host" not in result.text.casefold()
    assert policy.calls[0][0] == "ufo_run"
    assert policy.calls[0][1] == {
        "request_length": 8,
        "task_provided": False,
        "backend": "uia",
        "timeout": 300,
    }


def test_policy_denial_is_fail_closed_without_calling_adapter() -> None:
    adapter = SyntheticAdapter()
    result = handler_for(ToolContext(backends={"ufo": adapter}))("open app")
    assert result.status == "policy_denied"
    assert result.error == "policy_denied"
    assert adapter.calls == []

    policy = Policy(False, [])
    result = handler_for(ToolContext(backends={"ufo": adapter}, policy=policy))("open app")
    assert result.status == "policy_denied"
    assert adapter.calls == []


def test_disabled_runtime_input_policy_denies_before_adapter_call() -> None:
    adapter = SyntheticAdapter()

    result = handler_for(
        ToolContext(
            backends={"ufo": adapter},
            policy=RuntimePolicy(input_enabled=False),
        )
    )("open app")

    assert adapter.calls == []
    assert result.status == "policy_denied"
    assert result.error == "policy_denied"


def test_disabled_runtime_input_policy_denies_before_factory_resolution() -> None:
    adapter = SyntheticAdapter()
    factory_calls: list[ToolContext] = []

    def factory(context: ToolContext) -> SyntheticAdapter:
        factory_calls.append(context)
        return adapter

    result = handler_for(
        ToolContext(
            config={"ufo": {"adapter_factory": factory}},
            policy=RuntimePolicy(input_enabled=False),
        )
    )("open app")

    assert factory_calls == []
    assert adapter.calls == []
    assert result.status == "policy_denied"
    assert result.error == "policy_denied"


def test_enabled_runtime_input_policy_allows_adapter_call() -> None:
    adapter = SyntheticAdapter()

    result = handler_for(
        ToolContext(
            backends={"ufo": adapter},
            policy=RuntimePolicy(input_enabled=True),
        )
    )("open app", task="task-1", backend="HYBRID", timeout=12)

    assert result.status == "ok"
    assert adapter.calls == [
        {"request": "open app", "task": "task-1", "backend": "hybrid", "timeout": 12}
    ]


def test_disabled_runtime_input_policy_denies_before_missing_adapter_check() -> None:
    result = handler_for(ToolContext(policy=RuntimePolicy(input_enabled=False)))("open app")

    assert result.status == "policy_denied"
    assert result.error == "policy_denied"


def test_enabled_runtime_input_policy_reports_missing_adapter_as_unavailable() -> None:
    result = handler_for(ToolContext(policy=RuntimePolicy(input_enabled=True)))("open app")

    assert result.status == "unavailable"
    assert result.error == "ufo_adapter_unavailable"


def test_validation_rejects_blank_oversized_backend_and_timeout() -> None:
    policy = Policy(True, [])
    adapter = SyntheticAdapter()
    handler = handler_for(ToolContext(backends={"ufo": adapter}, policy=policy))
    assert handler("   ").error == "request_required"
    assert handler("x" * 8001).error == "request_too_large"
    assert handler("ok", task=" ").error == "task_required"
    assert handler("ok", task="x" * 129).error == "task_too_large"
    assert handler("ok", backend="bad").error == "backend_not_allowed"
    assert handler("ok", timeout=0).error == "timeout_out_of_range"
    assert handler("ok", timeout=3601).error == "timeout_out_of_range"
    assert handler("ok", timeout=1.5).error == "timeout_invalid"
    assert adapter.calls == []


def test_adapter_result_is_bounded_redacted_and_called_with_sanitized_args() -> None:
    policy = Policy(True, [])
    adapter = SyntheticAdapter()
    result = handler_for(ToolContext(backends={"ufo_adapter": adapter}, policy=policy))(
        "do thing", task="task-1", backend="HYBRID", timeout=12
    )
    assert result.status == "ok"
    assert result.data["task"] == "task-1"
    assert result.data["backend"] == "hybrid"
    assert result.data["returncode"] == 0
    assert "secret" not in result.data["stdout"]
    assert "Users" not in result.data["stdout"]
    assert "abc123" not in result.data["stderr"]
    assert "home/person" not in result.data["stderr"]
    assert "[REDACTED" in result.text
    assert adapter.calls == [
        {"request": "do thing", "task": "task-1", "backend": "hybrid", "timeout": 12}
    ]


def test_adapter_factory_from_generic_config_is_supported() -> None:
    policy = Policy(True, [])
    adapter = SyntheticAdapter()

    def factory(context: ToolContext) -> SyntheticAdapter:
        assert isinstance(context, ToolContext)
        return adapter

    result = handler_for(ToolContext(config={"ufo": {"adapter_factory": factory}}, policy=policy))(
        "do thing"
    )
    assert result.status == "ok"
    assert adapter.calls[0]["backend"] == "uia"
    assert adapter.calls[0]["task"].startswith("mcp-")


def test_adapter_exception_is_generic_and_redacted() -> None:
    policy = Policy(True, [])
    result = handler_for(ToolContext(backends={"ufo": RaisingAdapter()}, policy=policy))(
        "do thing"
    )
    assert result.status == "error"
    assert result.error == "ufo_adapter_error"
    assert "RuntimeError" not in result.text
    assert "secret" not in result.text.casefold()
    assert "Users" not in result.text


def test_ufo_enabled_app_registers_schema_and_returns_structured_content() -> None:
    policy = Policy(True, [])
    adapter = SyntheticAdapter()
    app = create_app(
        AppConfig(enabled_extensions=frozenset({"ufo"})),
        context=ToolContext(backends={"ufo": adapter}, policy=policy),
    )

    async def scenario() -> None:
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            listed = await session.list_tools()
            by_name = {tool.name: tool for tool in listed.tools}
            assert "session_metrics" in by_name
            tool = by_name["ufo_run"]
            assert tool.inputSchema["required"] == ["request"]
            assert list(tool.inputSchema["properties"]) == [
                "request",
                "task",
                "backend",
                "timeout",
                "response_mode",
            ]
            assert tool.inputSchema["properties"]["request"]["type"] == "string"
            assert tool.inputSchema["properties"]["task"]["default"] is None
            assert tool.inputSchema["properties"]["backend"]["default"] == "uia"
            assert tool.inputSchema["properties"]["timeout"]["default"] == 300
            assert tool.outputSchema is not None
            assert tool.outputSchema["title"] == "ToolResultEnvelope"
            meta = cast(dict[str, Any], tool.meta)
            assert "structured_content_v1" == meta["winact_mcp"][
                "output_schema_status"
            ]

            result = await session.call_tool(
                "ufo_run",
                {
                    "request": "open app",
                    "task": "task-1",
                    "backend": "uia",
                    "timeout": 5,
                },
            )
            assert result.structuredContent is not None
            assert result.structuredContent["status"] == "ok"
            assert result.structuredContent["tool"] == "ufo_run"
            assert result.structuredContent["data"]["task"] == "task-1"
            assert result.structuredContent["data"]["backend"] == "uia"
            assert result.structuredContent["compatibility"] == {"legacy_json_text": True}

    asyncio.run(scenario())


def test_ufo_import_is_safe_with_heavy_process_and_network_imports_blocked() -> None:
    package_root = Path(__file__).resolve().parents[2] / "src"
    script = textwrap.dedent(
        f"""
        import builtins
        import sys
        sys.path.insert(0, {str(package_root)!r})
        blocked = {{
            'subprocess', 'urllib', 'http', 'asyncio', 'win32api',
            'pywinauto', 'pyautogui', 'pydirectinput', 'comtypes', 'ufo'
        }}
        original = builtins.__import__
        def guarded(name, globals=None, locals=None, fromlist=(), level=0):
            if name.split('.')[0] in blocked:
                raise AssertionError(f'blocked import: {{name}}')
            return original(name, globals, locals, fromlist, level)
        builtins.__import__ = guarded
        import winact_mcp.extensions.ufo as ufo
        class Context:
            backends = {{}}
            policy = None
            config = {{}}
        assert 'ufo_run' in ufo.tool_handlers(Context())
        assert not any(name.split('.')[0] in blocked for name in sys.modules)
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
