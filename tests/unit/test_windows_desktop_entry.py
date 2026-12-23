from pathlib import Path
import logging
import runpy
import sys

import pytest

from winact_mcp import cli


_ENTRY = Path(__file__).resolve().parents[2] / "packaging" / "windows_desktop_entry.py"


@pytest.fixture
def frozen_entry(monkeypatch):
    configured = []

    def configure_logging(*, level, handlers: list[logging.Handler]):
        configured.extend(handlers)

    monkeypatch.setattr(logging, "basicConfig", configure_logging)
    monkeypatch.setattr(cli, "main", lambda argv=None: 17)
    for key in ("LOCALAPPDATA", "PROGRAMDATA", "ProgramFiles", "WINACT_MCP_FILE_LOGS"):
        monkeypatch.delenv(key, raising=False)

    def invoke(*args):
        monkeypatch.setattr(sys, "argv", [str(_ENTRY), *args])
        with pytest.raises(SystemExit) as exc:
            runpy.run_path(str(_ENTRY), run_name="__main__")
        assert exc.value.code == 17
        return configured

    yield invoke
    for handler in configured:
        handler.close()


def test_frozen_http_starts_without_administrative_state(frozen_entry):
    handlers = frozen_entry("--serve")

    assert len(handlers) == 1
    assert not isinstance(handlers[0], logging.FileHandler)
    assert handlers[0].stream is sys.stderr


def test_frozen_http_opt_in_uses_per_user_log(frozen_entry, monkeypatch, tmp_path):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("WINACT_MCP_FILE_LOGS", "1")
    handlers = frozen_entry("--serve", "--transport=sse")

    assert len(handlers) == 1
    assert isinstance(handlers[0], logging.FileHandler)
    assert Path(handlers[0].baseFilename) == tmp_path / "WinAct" / "logs" / "server.log"


def test_frozen_stdio_uses_stderr_even_with_file_logging_enabled(
    frozen_entry, monkeypatch, tmp_path
):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    monkeypatch.setenv("WINACT_MCP_FILE_LOGS", "1")
    handlers = frozen_entry("--serve", "--transport=stdio")

    assert len(handlers) == 1
    assert not isinstance(handlers[0], logging.FileHandler)
    assert handlers[0].stream is sys.stderr
    assert not list(tmp_path.iterdir())


def test_frozen_http_remains_usable_if_optional_log_cannot_open(
    frozen_entry, monkeypatch, tmp_path
):
    invalid_root = tmp_path / "not-a-directory"
    invalid_root.write_text("fixture", encoding="utf-8")
    monkeypatch.setenv("LOCALAPPDATA", str(invalid_root))
    monkeypatch.setenv("WINACT_MCP_FILE_LOGS", "1")
    handlers = frozen_entry("--serve", "--transport", "streamable-http")

    assert len(handlers) == 1
    assert not isinstance(handlers[0], logging.FileHandler)
    assert handlers[0].stream is sys.stderr


def test_frozen_installed_server_preserves_protected_logging(
    frozen_entry, monkeypatch, tmp_path
):
    program_files = tmp_path / "program-files"
    program_data = tmp_path / "program-data"
    executable = program_files / "WinAct" / "0.1.1-01234567" / "WinAct.exe"
    protected_logs = program_data / "WinAct" / "logs"
    protected_logs.mkdir(parents=True)
    config = program_data / "WinAct" / "config" / "config.local.toml"
    monkeypatch.setattr(sys, "executable", str(executable))
    monkeypatch.setenv("ProgramFiles", str(program_files))
    monkeypatch.setenv("PROGRAMDATA", str(program_data))
    handlers = frozen_entry("--serve-dual", "--config", str(config), "--extension", "wow")

    assert len(handlers) == 1
    assert isinstance(handlers[0], logging.FileHandler)
    assert Path(handlers[0].baseFilename) == protected_logs / "server.log"


def test_frozen_windowless_http_supplies_streams_for_uvicorn(frozen_entry, monkeypatch):
    from uvicorn.logging import DefaultFormatter

    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    try:
        handlers = frozen_entry("--serve-dual")
        DefaultFormatter()
        assert handlers[0].stream is sys.stderr
        assert sys.stdout.write("uvicorn log") == 11
    finally:
        if sys.stdout is not None:
            sys.stdout.close()
        if sys.stderr is not None:
            sys.stderr.close()


def test_frozen_broker_skips_logging_setup_before_cli_validation(frozen_entry):
    assert frozen_entry("--uac-dispatch", "--serve") == []
