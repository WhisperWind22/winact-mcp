"""Lease material is not part of launcher errors or diagnostic exports."""

from codecs import BOM_UTF16_BE, BOM_UTF16_LE, BOM_UTF32_BE, BOM_UTF32_LE
from contextlib import nullcontext
from io import BytesIO
import json
import logging
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from winact_mcp import cli, deployment, runtime
from winact_mcp.diagnostics.core import (
    build_diagnostics_bundle,
    read_jsonl_tail,
    serialize_diagnostic,
)
from winact_mcp.tools.context import ToolContext


MARKER = "synthetic-lease-privacy-probe"


@pytest.mark.parametrize("arguments", [
    ["--token", MARKER],
    [f"--control-lease-token={MARKER}"],
    ["--renew_token", MARKER],
    [MARKER],
    ["--config", "unread.toml", "--", MARKER],
    ["--unknown", MARKER],
    [f"--unknown-{MARKER}"],
    ["--transport", MARKER],
    ["--port", MARKER],
])
def test_launcher_usage_does_not_echo_rejected_values(arguments, capsys, caplog):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--doctor", *arguments])
    assert exc.value.code == 2
    output = capsys.readouterr()
    assert "invalid arguments; see --help" in output.err
    assert not output.out
    assert MARKER not in output.err + caplog.text


def test_launcher_diagnostics_do_not_echo_config_inputs(tmp_path, capsys, caplog):
    path = tmp_path / f"{MARKER}.toml"
    path.write_text(f'token = "{MARKER}', encoding="utf-8")
    assert cli.main(["--doctor", "--config", str(path), "--json"]) == 2
    output = capsys.readouterr()
    assert json.loads(output.out)["config"]["code"] == "config_invalid"
    assert MARKER not in output.out + output.err + caplog.text


@pytest.mark.parametrize("phase", ["extension", "config", "compose", "runner"])
def test_startup_and_cleanup_diagnostics_never_log_exception_text(phase, monkeypatch, capsys, caplog):
    from winact_mcp.backends import desktop_owner

    class Backend:
        def close(self):
            raise RuntimeError(MARKER)

    def refuse(*args, **kwargs):
        raise ValueError(MARKER)

    async def serve(*args, **kwargs):
        logging.getLogger("uvicorn.access").info("POST /messages/?session_id=%s", MARKER)
        logging.getLogger("mcp.server.sse").warning("Invalid session ID: %s", MARKER)
        raise RuntimeError(MARKER)

    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(desktop_owner, "acquire_desktop_owner", nullcontext)
    monkeypatch.setattr(runtime, "windows_runtime_status", lambda: SimpleNamespace(available=True))
    monkeypatch.setattr(runtime, "build_tool_context", lambda _: ToolContext(backends={"test": Backend()}))
    monkeypatch.setattr(deployment, "serve_dual", serve)
    args = ["--serve-dual"]
    if phase == "extension":
        args += ["--extension", MARKER]
    elif phase == "config":
        monkeypatch.setattr(runtime.RuntimeConfig, "from_sources", refuse)
    elif phase == "compose":
        monkeypatch.setattr(runtime, "build_tool_context", refuse)
    assert cli.main(args) == 2
    output = capsys.readouterr()
    if phase == "runner":
        assert "Dual desktop startup failed (RuntimeError)" in caplog.text
        assert "Backend shutdown cleanup failed (RuntimeError)" in caplog.text
    assert MARKER not in output.out + output.err + caplog.text


@pytest.mark.parametrize("name", ["token", "control_lease_token", "renew_token", "mcp-session-id", "session_id"])
def test_diagnostic_bundle_and_malformed_log_redact_lease_material(name, tmp_path):
    # The key falls outside the excerpt if it is truncated before redaction.
    trace = tmp_path / "trace.log"
    trace.write_text(
        f'bad-json "{name}": "{MARKER} {"X" * 3000}"\n'
        f"bad-key --{name}='{MARKER} extra'\n"
        f"out-of-band /messages/?{name}={MARKER}&metadata=copied\n",
        encoding="utf-8",
    )
    records, errors = read_jsonl_tail(trace)
    assert errors == 3
    assert MARKER not in serialize_diagnostic(records)
    serialized = serialize_diagnostic({"metadata": {name: MARKER}, "windows": {"session_id": 42}})
    assert MARKER not in serialized
    assert json.loads(serialized)["windows"]["session_id"] == 42
    bundle, _ = build_diagnostics_bundle(manifest={}, file_entries=[("trace.log", trace)])
    with ZipFile(BytesIO(bundle)) as archive:
        log = archive.read("trace.log").decode()
    assert MARKER not in log
    assert "metadata=copied" in log
    assert log.count("[REDACTED]") == 3


@pytest.mark.parametrize("suffix", [".json", ".jsonl", ".log"])
def test_text_attachments_do_not_bypass_redaction_on_bad_encoding_or_nested_values(tmp_path, suffix):
    attachment = tmp_path / f"capture{suffix}"
    if suffix == ".log":
        attachment.write_bytes(b"\xff\x00" + f"token={MARKER}".encode())
    else:
        attachment.write_text(json.dumps({"renew_token": {"malformed": MARKER}}), encoding="utf-8")
    data, _ = build_diagnostics_bundle(manifest={}, file_entries=[(attachment.name, attachment)])
    with ZipFile(BytesIO(data)) as archive:
        body = archive.read(attachment.name).decode()
    assert MARKER not in body
    assert "[REDACTED]" in body


@pytest.mark.parametrize(("bom", "encoding"), [
    (BOM_UTF16_LE, "utf-16-le"),
    (BOM_UTF16_BE, "utf-16-be"),
    (BOM_UTF32_LE, "utf-32-le"),
    (BOM_UTF32_BE, "utf-32-be"),
])
def test_bundle_redacts_sensitive_fields_in_bom_tagged_log(tmp_path, bom, encoding):
    directory = tmp_path / "nested"
    directory.mkdir()
    attachment = directory / "capture.log"
    names = ("token", "control_lease_token", "renew_token", "mcp-session-id", "session_id")
    lines = [f'"{name}": "{MARKER}-{i}"' for i, name in enumerate(names)]
    lines.append("diagnostic=проверено")
    attachment.write_bytes(bom + "\r\n".join(lines).encode(encoding))

    name = "logs/nested/capture.log"
    data, _ = build_diagnostics_bundle(manifest={}, file_entries=[(name, attachment)])
    with ZipFile(BytesIO(data)) as archive:
        content = archive.read(name).decode("utf-8")
    assert MARKER not in content
    assert "\x00" not in content
    assert content.splitlines() == [f'"{key}": "[REDACTED]"' for key in names] + ["diagnostic=проверено"]


@pytest.mark.parametrize(("bom", "encoding"), [
    (BOM_UTF16_LE, "utf-16-le"), (BOM_UTF16_BE, "utf-16-be"),
    (BOM_UTF32_LE, "utf-32-le"), (BOM_UTF32_BE, "utf-32-be"),
])
@pytest.mark.parametrize("tagged", [True, False])
def test_wide_records_and_rotated_attachments_are_decoded_and_redacted(tmp_path, bom, encoding, tagged):
    from winact_mcp.tools import diagnostics

    nested = tmp_path / "logs"
    nested.mkdir()
    rotated = nested / "capture.log.1"
    line = json.dumps({"control_lease_token": MARKER, "status": "ok", "message": "проверено"}, ensure_ascii=False)
    rotated.write_bytes((bom if tagged else b"") + (line + "\r\n").encode(encoding))
    source = tmp_path / "custom.jsonl"
    records = {"control_lease_token": MARKER, "status": "ok", "path": str(rotated)}
    source.write_bytes((bom if tagged else b"") + (json.dumps(records) + "\r\n").encode(encoding))
    context = ToolContext(config={"diagnostics_log": str(source), "diagnostics_output_dir": str(tmp_path)})
    result = diagnostics.diagnostics_bundle(context)
    assert result.status == "ok", result
    with ZipFile(tmp_path / "diagnostics-recent.zip") as archive:
        exported, = json.loads(archive.read("records.json"))
        assert exported["control_lease_token"] == "[REDACTED]" and exported["status"] == "ok"
        attachment = json.loads(archive.read("files/capture.log.1").decode("utf-8"))
        assert attachment == {"control_lease_token": "[REDACTED]", "status": "ok", "message": "проверено"}


def test_wide_tail_aligns_after_partial_line_and_skips_unverifiable_rotated_attachment(tmp_path):
    source = tmp_path / "wide.jsonl"
    line = json.dumps({"token": MARKER, "status": "ok"})
    source.write_bytes(BOM_UTF32_BE + (line * 20 + "\r\n" + line + "\r\n").encode("utf-32-be"))
    rows, errors = read_jsonl_tail(source, max_bytes=4 * (len(line) + 12) + 1)
    assert not errors and rows == [{"status": "ok", "token": "[REDACTED]"}]
    mixed = tmp_path / "capture.log.1.gz"
    mixed.write_bytes(b"\x1f\x8b\x00" + MARKER.encode() + b"\x00")
    bundle, _ = build_diagnostics_bundle(manifest={}, file_entries=[(mixed.name, mixed)])
    with ZipFile(BytesIO(bundle)) as archive:
        assert archive.read(mixed.name) == b"[REDACTED]"
