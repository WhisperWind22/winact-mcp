from __future__ import annotations

import json
from pathlib import Path

import pytest

from winact_mcp.config.settings import redact_text
from winact_mcp.core.safe_output import SafeOutputError
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools import diagnostics


def make_context(tmp_path: Path) -> ToolContext:
    log = tmp_path / "events.jsonl"
    rows = [
        {
            "action_id": "a1",
            "tool": "server_info",
            "status": "ok",
            "elapsed_ms": 10,
            "path": str(tmp_path / "note.txt"),
        },
        {
            "action_id": "a2",
            "tool": "click",
            "status": "error",
            "elapsed_ms": 30,
            "secret": "token=abc",  # pragma: allowlist secret -- Synthetic log redaction fixture.
        },
    ]
    (tmp_path / "note.txt").write_text("password=hidden", encoding="utf-8")
    log.write_text("\n".join(json.dumps(r) for r in rows), encoding="utf-8")
    return ToolContext(
        config={"diagnostics_log": str(log), "diagnostics_output_dir": str(tmp_path)}
    )


def test_diagnostics_handlers_read_redact_summarize_and_bundle(tmp_path) -> None:
    ctx = make_context(tmp_path)
    status = diagnostics.diagnostics_log_status(ctx)
    assert status.data["exists"] is True
    tail = diagnostics.diagnostics_log_tail(ctx, lines=5)
    assert tail.data["count"] == 2
    assert tail.data["records"][1]["secret"] == "[REDACTED]"
    metrics = diagnostics.diagnostics_metrics(ctx)
    assert metrics.data["metrics"]["status_counts"] == {"ok": 1, "error": 1}
    html = diagnostics.diagnostics_export_html(ctx, "a1")
    html_target = tmp_path / "trace-a1.html"
    assert html_target.is_file()
    assert html.data["path"] == redact_text(str(html_target))
    bundle = diagnostics.diagnostics_bundle(ctx, action_id="a1", include_files=True)
    bundle_target = tmp_path / "diagnostics-a1.zip"
    assert bundle_target.is_file()
    assert bundle.data["path"] == redact_text(str(bundle_target))
    assert "manifest.json" in bundle.data["files"]


def test_diagnostics_status_reuses_only_safe_capability_projection(tmp_path) -> None:
    context = make_context(tmp_path)
    context.config["backend_statuses"] = {
        "capture": {
            "name": "mss",
            "state": "unavailable",
            "available": False,
            "reason": "private /path token=secret",
            "capability": {
                "registered": "yes",
                "enabled": "yes",
                "installed": "yes",
                "compatible": "yes",
                "executable": "not_checked",
                "code": "CAPABILITY_NOT_EXECUTED",
                "features": ["desktop"],
                "stderr": "private diagnostics",
            },
        },
        "unknown": {"capability": {"code": "CAPABILITY_READY"}},
    }

    result = diagnostics.diagnostics_log_status(context)

    assert result.data["backend_statuses"] == {
        "capture": {
            "capability": {
                "registered": "yes",
                "enabled": "yes",
                "installed": "yes",
                "compatible": "yes",
                "executable": "not_checked",
                "code": "CAPABILITY_NOT_EXECUTED",
                "features": ["desktop"],
            }
        }
    }
    assert "private diagnostics" not in result.text
    assert "token=secret" not in result.text


def test_diagnostics_tool_handlers_cover_all_owned_diagnostics_tools(tmp_path) -> None:
    handlers = diagnostics.tool_handlers(make_context(tmp_path))
    assert set(handlers) == {
        "diagnostics_log_status",
        "diagnostics_log_tail",
        "diagnostics_export_html",
        "diagnostics_metrics",
        "diagnostics_bundle",
    }


INVALID_ACTION_IDS = [
    "",
    ".",
    "..",
    ".a",
    "a.",
    "a..b",
    "a...b",
    "_leading",
    "-leading",
    "/absolute",
    "a/b",
    r"a\b",
    r"C:\absolute",
    "C:relative",
    r"\\server\share",
    r"\\?\C:\device",
    "a:stream",
    "white space",
    "line\nbreak",
    "a" * 81,
]


@pytest.mark.parametrize("action_id", INVALID_ACTION_IDS)
@pytest.mark.parametrize("tool_name", ["diagnostics_export_html", "diagnostics_bundle"])
def test_diagnostics_file_writers_reject_non_opaque_action_id_before_work(
    tmp_path, monkeypatch, action_id: str, tool_name: str
) -> None:
    calls = {"prepare": 0, "read": 0, "html": 0, "zip": 0}

    def prepare_spy(*_args, **_kwargs):
        calls["prepare"] += 1
        raise AssertionError("invalid ID reached output preparation")

    def read_spy(*_args, **_kwargs):
        calls["read"] += 1
        return [], 0

    def html_spy(*_args, **_kwargs):
        calls["html"] += 1
        return "unused"

    def zip_spy(*_args, **_kwargs):
        calls["zip"] += 1
        return b"unused", {"files": []}

    monkeypatch.setattr(diagnostics, "prepare_relative_output", prepare_spy)
    monkeypatch.setattr(diagnostics, "read_jsonl_tail", read_spy)
    monkeypatch.setattr(diagnostics, "render_trace_html", html_spy)
    monkeypatch.setattr(diagnostics, "build_diagnostics_bundle", zip_spy)

    handler = getattr(diagnostics, tool_name)
    result = (
        handler(make_context(tmp_path), action_id, include_files=False)
        if tool_name == "diagnostics_bundle"
        else handler(make_context(tmp_path), action_id)
    )

    assert result.status == "error"
    assert calls == {"prepare": 0, "read": 0, "html": 0, "zip": 0}


def test_diagnostics_export_html_rejects_none_action_id_before_work(
    tmp_path, monkeypatch
) -> None:
    reads = 0

    def read_spy(*_args, **_kwargs):
        nonlocal reads
        reads += 1
        return [], 0

    monkeypatch.setattr(diagnostics, "read_jsonl_tail", read_spy)
    result = diagnostics.diagnostics_export_html(make_context(tmp_path), None)  # type: ignore[arg-type]
    assert result.status == "error"
    assert reads == 0


def test_diagnostics_bundle_none_alone_aliases_recent(tmp_path) -> None:
    result = diagnostics.diagnostics_bundle(
        make_context(tmp_path), action_id=None, include_files=False
    )

    assert result.status == "ok"
    assert Path(result.data["path"]).name == "diagnostics-recent.zip"


@pytest.mark.parametrize("action_id", ["a", "A-Z_09", "a.b", "job.2026-07-15", "a" * 80])
@pytest.mark.parametrize("tool_name", ["diagnostics_export_html", "diagnostics_bundle"])
def test_diagnostics_file_writers_accept_valid_opaque_action_ids(
    tmp_path, action_id: str, tool_name: str
) -> None:
    handler = getattr(diagnostics, tool_name)
    result = (
        handler(make_context(tmp_path), action_id, include_files=False)
        if tool_name == "diagnostics_bundle"
        else handler(make_context(tmp_path), action_id)
    )
    assert result.status == "ok"
    target_name = (
        f"diagnostics-{action_id}.zip"
        if tool_name == "diagnostics_bundle"
        else f"trace-{action_id}.html"
    )
    target = tmp_path / target_name
    assert target.is_file()
    assert result.data["path"] == redact_text(str(target))


@pytest.mark.parametrize(
    ("tool_name", "target_name"),
    [
        ("diagnostics_export_html", "trace-a1.html"),
        ("diagnostics_bundle", "diagnostics-a1.zip"),
    ],
)
def test_diagnostics_file_writer_denies_existing_target_symlink_before_log_read(
    tmp_path, monkeypatch, tool_name: str, target_name: str
) -> None:
    outside = tmp_path.parent / f"{tmp_path.name}-{tool_name}-sentinel"
    outside.write_bytes(b"outside-original")
    target = tmp_path / target_name
    try:
        target.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"file symlink unavailable: {exc}")

    reads = 0
    original_read = diagnostics.read_jsonl_tail

    def read_spy(*args, **kwargs):
        nonlocal reads
        reads += 1
        return original_read(*args, **kwargs)

    monkeypatch.setattr(diagnostics, "read_jsonl_tail", read_spy)
    handler = getattr(diagnostics, tool_name)
    result = (
        handler(make_context(tmp_path), "a1", include_files=False)
        if tool_name == "diagnostics_bundle"
        else handler(make_context(tmp_path), "a1")
    )

    assert result.status == "error"
    assert reads == 0
    assert outside.read_bytes() == b"outside-original"


@pytest.mark.parametrize(
    ("tool_name", "target_name"),
    [
        ("diagnostics_export_html", "trace-a1.html"),
        ("diagnostics_bundle", "diagnostics-a1.zip"),
    ],
)
def test_diagnostics_file_writer_preserves_regular_overwrite_compatibility(
    tmp_path, tool_name: str, target_name: str
) -> None:
    target = tmp_path / target_name
    target.write_bytes(b"old-regular-content")
    handler = getattr(diagnostics, tool_name)
    result = (
        handler(make_context(tmp_path), "a1", include_files=False)
        if tool_name == "diagnostics_bundle"
        else handler(make_context(tmp_path), "a1")
    )
    assert result.status == "ok"
    assert target.is_file() and not target.is_symlink()
    assert target.read_bytes() != b"old-regular-content"


@pytest.mark.parametrize(
    ("tool_name", "target_name"),
    [
        ("diagnostics_export_html", "trace-a1.html"),
        ("diagnostics_bundle", "diagnostics-a1.zip"),
    ],
)
@pytest.mark.parametrize("published", [True, False])
def test_diagnostics_file_writer_reports_partial_publication_only_after_commit(
    tmp_path, monkeypatch, tool_name: str, target_name: str, published: bool
) -> None:
    target = tmp_path / target_name
    committed_bytes = 0

    class FailingReservation:
        target_path = target

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return None

        def commit_bytes(self, payload: bytes) -> None:
            nonlocal committed_bytes
            committed_bytes = len(payload)
            if published:
                target.write_bytes(payload)
            raise SafeOutputError("output_cleanup_failed", published=published)

    monkeypatch.setattr(
        diagnostics, "prepare_relative_output", lambda *_args, **_kwargs: FailingReservation()
    )
    handler = getattr(diagnostics, tool_name)
    result = (
        handler(make_context(tmp_path), "a1", include_files=False)
        if tool_name == "diagnostics_bundle"
        else handler(make_context(tmp_path), "a1")
    )

    assert result.status == "error"
    if published:
        assert target.is_file()
        assert result.error == "output_cleanup_failed"
        assert result.data == {
            "status": "error",
            "error": "output_cleanup_failed",
            "published": True,
            "cleanup_complete": False,
            "path": redact_text(str(target)),
            "bytes": committed_bytes,
        }
    else:
        assert not target.exists()
        assert "path" not in result.data
        assert "bytes" not in result.data
        assert "published" not in result.data
