from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.mark.parametrize(
    "arguments",
    [
        ["--doctor", "--serve"],
        ["--doctor", "--serve-dual"],
        ["--json"],
        ["--serve", "--json"],
        ["--doctor", "--transport", "stdio"],
        ["--serve-dual", "--transport", "stdio"],
        ["--serve", "--tool-profile", "everything"],
    ],
)
def test_invalid_cli_combination(arguments):
    from winact_mcp import cli

    with pytest.raises(SystemExit) as error:
        cli.main(arguments)
    assert error.value.code == 2


def test_doctor_does_not_import_runtime_composition_or_claim_desktop(monkeypatch):
    import sys
    from winact_mcp import cli
    from winact_mcp.backends import desktop_owner

    doctor = Mock(return_value=7)
    monkeypatch.setitem(
        sys.modules, "winact_mcp.doctor", SimpleNamespace(run_doctor=doctor)
    )
    monkeypatch.setattr(cli, "_serve", Mock(side_effect=AssertionError))
    monkeypatch.setattr(
        desktop_owner, "acquire_desktop_owner", Mock(side_effect=AssertionError)
    )
    assert cli.main(["--doctor", "--config", "example.toml", "--json"]) == 7
    doctor.assert_called_once_with(config_path="example.toml", json_output=True)


@pytest.mark.parametrize("transport", ["streamable-http", "sse", "stdio", "dual"])
@pytest.mark.parametrize(("profile", "gates"), [
    ("full", set()), ("desktop", set()), ("observe", set()), ("diagnostics", set()),
    ("poe2", {"poe2", "inventory", "checked"}), ("wow", {"wow"}),
    ("gw2", {"gw2", "checked"}),
])
def test_profile_forwarded_and_cli_owns_entire_lifetime(
    monkeypatch, transport, profile, gates
):
    from winact_mcp import cli, deployment, runtime
    from winact_mcp.backends import desktop_owner
    from winact_mcp.tools.context import ToolContext

    events = []

    @contextmanager
    def acquire():
        events.append("acquire")
        try:
            yield
        finally:
            events.append("release")

    class Backend:
        def close(self):
            events.append("close")

    def build(_config):
        events.append("build")
        return ToolContext(backends={"test": Backend()})

    async def serve_single(context, config):
        assert config.transport == transport and config.tool_profile == profile
        assert config.enabled_extensions == gates
        events.append("serve")
        deployment._close_context(context)

    async def serve_dual(context, *, tool_profile, enabled_extensions, **kwargs):
        assert tool_profile == profile
        assert enabled_extensions == gates
        events.append("serve")
        deployment._close_context(context)

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(cli.logging, "basicConfig", Mock())
    monkeypatch.setattr(
        runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True)
    )
    monkeypatch.setattr(desktop_owner, "acquire_desktop_owner", acquire)
    monkeypatch.setattr(runtime, "build_tool_context", build)
    monkeypatch.setattr(deployment, "serve_single", serve_single)
    monkeypatch.setattr(deployment, "serve_dual", serve_dual)
    arguments = (
        ["--serve-dual"]
        if transport == "dual"
        else ["--serve", "--transport", transport]
    )
    assert cli.main(arguments + ["--tool-profile", profile]) == 0
    expected = ["build", "serve", "close"]
    assert events == (
        expected if profile in {"observe", "diagnostics"} else ["acquire", *expected, "release"]
    )


@pytest.mark.parametrize("extension", ["semantic", "unknown"])
def test_compact_profile_dual_rejects_invalid_gates_before_composition(monkeypatch, capsys, extension):
    from winact_mcp import cli, runtime

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True))
    monkeypatch.setattr(runtime, "build_tool_context", Mock(side_effect=AssertionError))
    assert cli.main(["--serve-dual", "--tool-profile", "poe2", "--extension", extension]) == 2
    error = capsys.readouterr().err
    assert ("semantic_requires_stdio_observe" if extension == "semantic" else "unknown extension") in error


def test_busy_desktop_returns_data_free_startup_error_before_composition(
    monkeypatch, capsys
):
    from winact_mcp import cli, runtime
    from winact_mcp.backends import desktop_owner

    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(
        runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True)
    )
    monkeypatch.setattr(runtime, "build_tool_context", Mock(side_effect=AssertionError))
    monkeypatch.setattr(
        desktop_owner,
        "acquire_desktop_owner",
        Mock(side_effect=desktop_owner.DesktopOwnerError("desktop_owner_busy")),
    )
    assert cli.main(["--serve"]) == 2
    output = capsys.readouterr()
    assert output.out == ""
    assert output.err == "winact-mcp: desktop_owner_busy\n"


def test_cleanup_disposes_lease_recovery_and_backends_once(monkeypatch):
    from winact_mcp.deployment import _close_context
    from winact_mcp.state.control_state import ControlLeaseManager
    from winact_mcp.tools import input as input_tools
    from winact_mcp.tools.context import ToolContext

    release = Mock()
    monkeypatch.setattr(input_tools, "stop_all_input", release)
    lease = Mock(spec=ControlLeaseManager)
    backend = Mock()
    context = ToolContext(
        backends={"control_lease": lease, "backend": backend, "alias": backend}
    )
    _close_context(context)
    _close_context(context)
    lease.close.assert_called_once_with()
    release.assert_called_once_with(context, release_common=False)
    backend.close.assert_called_once_with()


def test_cleanup_continues_if_lease_close_fails(monkeypatch):
    from winact_mcp.deployment import _close_context
    from winact_mcp.state.control_state import ControlLeaseManager
    from winact_mcp.tools import input as input_tools
    from winact_mcp.tools.context import ToolContext

    release = Mock()
    monkeypatch.setattr(input_tools, "stop_all_input", release)
    lease = Mock(spec=ControlLeaseManager)
    lease.close.side_effect = RuntimeError("injected failure")
    backend = Mock()
    context = ToolContext(backends={"control_lease": lease, "backend": backend})
    _close_context(context)
    lease.close.assert_called_once_with()
    release.assert_called_once_with(context, release_common=False)
    backend.close.assert_called_once_with()


def test_cli_disposes_context_if_dual_runner_fails_before_listeners(monkeypatch):
    from unittest.mock import AsyncMock
    from winact_mcp import cli, deployment, runtime
    from winact_mcp.tools.context import ToolContext

    backend = Mock()
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(
        runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True)
    )
    monkeypatch.setattr(
        runtime, "build_tool_context", lambda _: ToolContext(backends={"test": backend})
    )
    monkeypatch.setattr(
        deployment, "serve_dual", AsyncMock(side_effect=RuntimeError("runner failed"))
    )
    assert cli.main(["--serve-dual", "--tool-profile", "observe"]) == 2
    backend.close.assert_called_once_with()
