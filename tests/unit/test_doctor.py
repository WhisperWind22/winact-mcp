import importlib
import json
import subprocess

import pytest

from winact_mcp.runtime import RuntimeConfig


def _doctor():
    return importlib.import_module("winact_mcp.doctor")


def _dependencies():
    return {
        "mss": True,
        "win32gui": True,
        "win32process": True,
        "win32clipboard": True,
        "comtypes": True,
        "PIL": True,
        "numpy": True,
    }


def test_doctor_never_infers_execution_from_available_dependency_metadata():
    report = _doctor().collect_diagnostics(
        RuntimeConfig(input_enabled=True),
        platform="Windows",
        dependencies=_dependencies(),
    )

    assert report["status"] == "prerequisites_available"
    assert report["execution"] == "not_verified"
    assert report["capabilities"]["capture"]["executable"] == "not_checked"
    assert report["capabilities"]["capture"]["compatible"] == "not_checked"
    assert report["capabilities"]["windows"]["executable"] == "not_checked"
    assert report["capabilities"]["input"]["executable"] == "not_checked"
    assert report["control_lease"] == "required"
    assert "control_lease_acquire" in " ".join(report["next_actions"])


def test_doctor_distinguishes_unsupported_host_and_disabled_input():
    report = _doctor().collect_diagnostics(
        RuntimeConfig(platform_name="Windows"),
        platform="unrecognized-host-marker",
        dependencies=_dependencies(),
    )

    assert report["status"] == "unsupported_platform"
    assert report["platform"] == "unsupported"
    assert report["capabilities"]["input"]["code"] == "CAPABILITY_DISABLED"
    assert "Run" in " ".join(report["next_actions"])
    assert "unrecognized-host-marker" not in json.dumps(report)


def test_doctor_reports_selected_missing_dependencies_with_install_action():
    report = _doctor().collect_diagnostics(
        RuntimeConfig(),
        platform="Windows",
        dependencies={"win32gui": True, "win32process": False},
    )

    assert report["status"] == "prerequisites_missing"
    assert report["dependencies"]["win32process"] == "missing"
    assert report["capabilities"]["capture"]["code"] == "CAPABILITY_NOT_INSTALLED"
    assert report["capabilities"]["windows"]["code"] == "CAPABILITY_NOT_INSTALLED"
    assert report["capabilities"]["input"]["code"] == "CAPABILITY_DISABLED"
    assert "winact-mcp[windows]" in " ".join(report["next_actions"])


@pytest.mark.parametrize(
    ("contents", "code"),
    [
        (None, "config_missing"),
        ("[private_marker]\nopaque = [", "config_invalid"),
        ("[runtime]\nport = 'private_marker'", "config_invalid"),
        ("[runtime]\nhost = 'private_marker'", "config_invalid"),
    ],
)
def test_doctor_reports_bounded_explicit_config_errors(tmp_path, capsys, contents, code):
    path = tmp_path / "private_marker.toml"
    if contents is not None:
        path.write_text(contents, encoding="utf-8")

    assert _doctor().run_doctor(str(path), json_output=True) == 2
    captured = capsys.readouterr()
    report = json.loads(captured.out)
    assert report["status"] == "invalid_config"
    assert report["config"]["code"] == code
    assert report["execution"] == "not_verified"
    assert "private_marker" not in captured.out + captured.err
    assert str(tmp_path) not in captured.out + captured.err


def test_doctor_does_not_run_a_configured_native_capture_executable(
    tmp_path, monkeypatch, capsys
):
    def refuse_subprocess(*args, **kwargs):
        pytest.fail("doctor started a subprocess")

    monkeypatch.setattr(subprocess, "run", refuse_subprocess)
    doctor = _doctor()
    monkeypatch.setattr(doctor, "current_platform_name", lambda: "Windows")
    path = tmp_path / "config.toml"
    executable = tmp_path / "private-sidecar-path"
    executable.write_bytes(b"placeholder")
    path.write_text(
        '[capture]\nbackend = "native"\n[native]\nenabled = true\n'
        f'executable = "{executable.as_posix()}"\n',
        encoding="utf-8",
    )

    doctor.run_doctor(str(path), json_output=True)
    rendered = capsys.readouterr().out
    report = json.loads(rendered)
    assert report["capabilities"]["capture"]["installed"] == "yes"
    assert report["capabilities"]["capture"]["executable"] == "not_checked"
    assert "private-sidecar-path" not in rendered


def test_doctor_text_does_not_echo_unknown_backend_names(tmp_path, capsys):
    path = tmp_path / "config.toml"
    path.write_text('[capture]\nbackend = "never-echo-this-marker"\n', encoding="utf-8")

    _doctor().run_doctor(str(path))
    rendered = capsys.readouterr().out
    assert "not verified" in rendered
    assert "never-echo-this-marker" not in rendered
