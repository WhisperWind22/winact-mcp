import os
import subprocess
import sys
from pathlib import Path

import pytest


SRC_DIR = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def fake_desktop_owner(monkeypatch):
    from contextlib import nullcontext
    from winact_mcp.backends import desktop_owner

    monkeypatch.setattr(desktop_owner, "acquire_desktop_owner", nullcontext)


def run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(SRC_DIR), env.get("PYTHONPATH", "")) if part
    )
    return subprocess.run(
        [sys.executable, "-m", "winact_mcp", *args],
        check=True,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def test_cli_help() -> None:
    result = run_cli("--help")
    assert "usage: winact-mcp" in result.stdout
    assert "--version" in result.stdout


def test_cli_version() -> None:
    result = run_cli("--version")
    assert result.stdout.strip() == "winact-mcp 0.1.1"


def test_unsupported_runtime_startup_has_no_import_traceback() -> None:
    if sys.platform == "win32":
        return
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (str(SRC_DIR), env.get("PYTHONPATH", "")) if part
    )
    result = subprocess.run(
        [sys.executable, "-m", "winact_mcp", "--serve"],
        check=False,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )
    assert result.returncode == 2
    assert "Windows GUI runtime is unsupported" in result.stderr
    assert "Traceback" not in result.stderr


def test_privileged_modes_dispatch_before_runtime(monkeypatch) -> None:
    from winact_mcp import cli
    from winact_mcp.backends import uac_broker
    from unittest.mock import Mock

    dispatch = Mock(return_value=7)
    worker = Mock(return_value=8)
    parser = Mock(side_effect=AssertionError("must not parse runtime flags"))
    monkeypatch.setattr(uac_broker, "dispatch", dispatch)
    monkeypatch.setattr(uac_broker, "worker", worker)
    monkeypatch.setattr(cli, "build_parser", parser)
    assert cli.main(["--uac-dispatch"]) == 7
    assert cli.main(["--uac-worker"]) == 8
    assert cli.main(["--uac-worker", "--serve"]) == 2
    dispatch.assert_called_once_with()
    worker.assert_called_once_with()


def test_system_identity_cannot_start_server(monkeypatch, capsys) -> None:
    from winact_mcp import cli
    from winact_mcp.backends import desktop_security
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(desktop_security, "process_identity", lambda: {"user_sid": "S-1-5-18"})
    assert cli.main(["--serve"]) == 2
    assert "MCP networking must not run as SYSTEM" in capsys.readouterr().err


def test_unknown_identity_cannot_start_server(monkeypatch, capsys) -> None:
    from winact_mcp import cli
    from winact_mcp.backends import desktop_security
    from unittest.mock import Mock
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(desktop_security, "process_identity", Mock(side_effect=OSError("denied")))
    assert cli.main(["--serve"]) == 2
    assert "cannot verify process identity" in capsys.readouterr().err


def test_dual_cli_passes_config_extensions_and_single_context(fake_desktop_owner, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from winact_mcp import cli, deployment, runtime
    from winact_mcp.tools.context import ToolContext

    context = ToolContext()
    build = Mock(return_value=context)
    serve = AsyncMock()
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True))
    monkeypatch.setattr(runtime, "build_tool_context", build)
    monkeypatch.setattr(deployment, "serve_dual", serve)
    assert cli.main(["--serve-dual", "--config", "desktop.toml", "--extension", "wow"]) == 0
    build.assert_called_once()
    config = build.call_args.args[0]
    assert (config.bind_host, config.streamable_http_port, config.sse_port) == ("127.0.0.1", 8767, 8766)
    serve.assert_awaited_once_with(context, host="127.0.0.1", http_port=8767, sse_port=8766, enabled_extensions=frozenset({"wow"}), tool_profile="full")


def test_dual_cli_cannot_network_as_system(monkeypatch):
    from winact_mcp import cli
    from winact_mcp.backends import desktop_security
    monkeypatch.setattr(cli.sys, "platform", "win32")
    monkeypatch.setattr(desktop_security, "process_identity", lambda: {"user_sid": "S-1-5-18"})
    assert cli.main(["--serve-dual"]) == 2


@pytest.mark.parametrize("failure", [None, "create", "run"])
def test_single_cli_releases_input_and_closes_context_on_every_exit(fake_desktop_owner, monkeypatch, failure):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from winact_mcp import cli, deployment, runtime
    from winact_mcp.state.input_state import HeldInputRegistry
    from winact_mcp.tools.context import ToolContext

    registry = HeldInputRegistry()
    registry.key_down("shift", "sendinput")
    backend = Mock()
    backend.name = "sendinput"
    context = ToolContext(backends={"input_registry": registry, "input": backend})
    error = {"create": RuntimeError("startup failed"), "run": KeyboardInterrupt()}.get(failure)
    serve = AsyncMock(side_effect=error)
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True))
    monkeypatch.setattr(runtime, "build_tool_context", Mock(return_value=context))
    monkeypatch.setattr(deployment, "serve_single", serve)

    if error is not None:
        with pytest.raises(type(error)) as raised:
            cli.main(["--serve"])
        assert raised.value is error
    else:
        assert cli.main(["--serve"]) == 0
    serve.assert_awaited_once()
    assert serve.await_args.args[0] is context
    backend.key_up.assert_called_once_with("shift")
    backend.close.assert_called_once_with()
    assert registry.snapshot()["counts"]["keys"] == 0


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
@pytest.mark.parametrize("explicit", [False, True])
def test_single_cli_uses_resolved_bind_configuration(fake_desktop_owner, monkeypatch, tmp_path, transport, explicit):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from winact_mcp import cli, deployment, runtime
    from winact_mcp.tools.context import ToolContext

    config = tmp_path / "config.toml"
    config.write_text('[runtime]\nhost="localhost"\nstreamable_http_port=9876\nsse_port=9875\n')
    monkeypatch.setenv("WINACT_MCP_HOST", "::1")
    monkeypatch.setenv("WINACT_MCP_PORT", "9877")
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True))
    context = ToolContext()
    build = Mock(return_value=context)
    serve = AsyncMock()
    monkeypatch.setattr(runtime, "build_tool_context", build)
    monkeypatch.setattr(deployment, "serve_single", serve)
    arguments = ["--serve", "--transport", transport, "--config", str(config)]
    if explicit:
        arguments += ["--host", "127.0.0.1", "--port", "9880"]
    assert cli.main(arguments) == 0
    build.assert_called_once()
    serve.assert_awaited_once()
    cfg = build.call_args.args[0]
    served_context, app_cfg = serve.await_args.args
    assert served_context is context and app_cfg.transport == transport
    assert cfg.bind_host == app_cfg.host == ("127.0.0.1" if explicit else "::1")
    assert app_cfg.port == (9880 if explicit else (9877 if transport == "streamable-http" else 9875))


@pytest.mark.parametrize("explicit", [False, True])
def test_dual_cli_honors_configured_sse_port(fake_desktop_owner, monkeypatch, tmp_path, explicit):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from winact_mcp import cli, deployment, runtime
    from winact_mcp.tools.context import ToolContext

    config = tmp_path / "config.toml"
    config.write_text('[runtime]\nhost="::1"\nstreamable_http_port=9876\nsse_port=9875\n')
    monkeypatch.delenv("WINACT_MCP_HOST", raising=False)
    monkeypatch.delenv("WINACT_MCP_PORT", raising=False)
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True))
    context = ToolContext()
    monkeypatch.setattr(runtime, "build_tool_context", Mock(return_value=context))
    serve = AsyncMock()
    monkeypatch.setattr(deployment, "serve_dual", serve)
    arguments = ["--serve-dual", "--config", str(config)]
    if explicit:
        arguments += ["--port", "9880", "--sse-port", "9881"]
    assert cli.main(arguments) == 0
    serve.assert_awaited_once_with(context, host="::1", http_port=9880 if explicit else 9876, sse_port=9881 if explicit else 9875, enabled_extensions=frozenset(), tool_profile="full")


@pytest.mark.parametrize("transport", ["streamable-http", "sse"])
def test_single_cli_preserves_default_port(fake_desktop_owner, monkeypatch, tmp_path, transport):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, Mock
    from winact_mcp import cli, deployment, runtime
    from winact_mcp.tools.context import ToolContext

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WINACT_MCP_HOST", raising=False)
    monkeypatch.delenv("WINACT_MCP_PORT", raising=False)
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True))
    context = ToolContext()
    monkeypatch.setattr(runtime, "build_tool_context", Mock(return_value=context))
    serve = AsyncMock()
    monkeypatch.setattr(deployment, "serve_single", serve)
    assert cli.main(["--serve", "--transport", transport]) == 0
    serve.assert_awaited_once()
    served_context, app_cfg = serve.await_args.args
    assert served_context is context
    assert (app_cfg.transport, app_cfg.port) == (transport, 8767)
