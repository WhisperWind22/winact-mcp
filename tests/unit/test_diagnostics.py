from __future__ import annotations

import json
from io import BytesIO
import zipfile
from pathlib import Path

import pytest

from winact_mcp.diagnostics.core import (
    build_diagnostics_bundle,
    collect_referenced_files,
    latency_metrics,
    read_jsonl_tail,
    render_trace_html,
    serialize_diagnostic,
)


def test_jsonl_tail_filters_counts_errors_and_redacts(tmp_path) -> None:
    log = tmp_path / "trace.jsonl"
    log.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "action_id": "a1",
                        "tool": "click",
                        "status": "ok",
                        "session_token": "placeholder-value",
                    }
                ),
                "password=placeholder-value invalid-json",
                json.dumps({"action_id": "a2", "tool": "scroll", "status": "ok"}),
            ]
        ),
        encoding="utf-8",
    )
    records, errors = read_jsonl_tail(log, lines=10)
    assert errors == 1
    assert records[0]["session_token"] == "[REDACTED]"
    assert records[1]["raw"].startswith("password=[REDACTED]")
    filtered, _ = read_jsonl_tail(log, action_id="a2")
    assert [record["tool"] for record in filtered] == ["scroll"]


def test_metrics_and_html_are_stable_and_escaped() -> None:
    records = [
        {"tool": "click", "status": "ok", "elapsed_ms": 10},
        {"tool": "click", "status": "error", "elapsed_ms": 20},
        {"tool": "scroll", "status": "ok", "elapsed_ms": 5},
    ]
    metrics = latency_metrics(records)
    assert metrics["count"] == 3
    assert metrics["tools"]["click"]["p50_ms"] == 10.0
    html = render_trace_html("<unsafe>", [{"tool": "<b>", "status": "ok"}])
    assert "&lt;unsafe&gt;" in html
    assert "<h2>&lt;b&gt;</h2>" in html


def test_serialization_and_bundle_redact_and_reject_traversal(tmp_path) -> None:
    serialized = serialize_diagnostic(
        {"path": Path("relative/file"), "credential": "placeholder-value"}
    )
    assert '"credential": "[REDACTED]"' in serialized
    payload, result = build_diagnostics_bundle(
        manifest={"api_key": "placeholder-value"},  # pragma: allowlist secret -- Placeholder redaction fixture.
        json_entries={"records/data.json": {"cookie": "placeholder-value"}},
    )
    assert result["files"] == ["manifest.json", "records/data.json"]
    assert result["bytes"] == len(payload)
    with zipfile.ZipFile(BytesIO(payload)) as archive:
        assert "[REDACTED]" in archive.read("manifest.json").decode()
        assert "[REDACTED]" in archive.read("records/data.json").decode()
    with pytest.raises(ValueError, match="unsafe archive entry"):
        build_diagnostics_bundle(
            manifest={},
            json_entries={"../outside.json": {}},
        )


def test_bundle_redacts_text_attachments_and_preserves_binary_bytes(tmp_path) -> None:
    text_attachment = tmp_path / "diagnostic.txt"
    text_attachment.write_text(
        "api_key=example-alpha\npassword: example-beta\ntoken=example-gamma\n",
        encoding="utf-8",
    )
    log_attachment = tmp_path / "runtime.log"
    log_attachment.write_text("token=example-delta\n", encoding="utf-8")
    binary_payload = b"\x89PNG\r\n\x1a\n\x00api_key=unchanged-binary\xff"
    binary_attachment = tmp_path / "screenshot.png"
    binary_attachment.write_bytes(binary_payload)

    payload, _ = build_diagnostics_bundle(
        manifest={},
        file_entries=[
            ("diagnostic.txt", text_attachment),
            ("runtime.log", log_attachment),
            ("images/screenshot.png", binary_attachment),
        ],
    )

    with zipfile.ZipFile(BytesIO(payload)) as archive:
        text = archive.read("diagnostic.txt").decode("utf-8")
        log = archive.read("runtime.log").decode("utf-8")
        binary = archive.read("images/screenshot.png")
    assert text.count("[REDACTED]") == 3
    assert "example-alpha" not in text
    assert "example-beta" not in text
    assert "example-gamma" not in text
    assert log.splitlines() == ["token=[REDACTED]"]
    assert binary == binary_payload


def test_bundle_builder_is_bounded_and_path_writers_are_not_exported() -> None:
    with pytest.raises(ValueError, match="diagnostics_bundle_too_large"):
        build_diagnostics_bundle(
            manifest={"value": "x" * 1000},
            max_bundle_bytes=100,
        )

    import winact_mcp.diagnostics as diagnostics

    assert "build_diagnostics_bundle" in diagnostics.__all__
    assert "write_trace_html" not in diagnostics.__all__
    assert "write_diagnostics_bundle" not in diagnostics.__all__
    assert not hasattr(diagnostics, "write_trace_html")
    assert not hasattr(diagnostics, "write_diagnostics_bundle")


def test_collect_referenced_files_stays_under_root(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    inside = root / "inside.txt"
    inside.write_text("ok", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("no", encoding="utf-8")
    assert collect_referenced_files(
        [{"inside": str(inside), "outside": str(outside)}], root=root
    ) == [inside.resolve()]
