from __future__ import annotations

import base64
import json
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Iterator

import pytest

from winact_mcp.core.safe_input import SafeInputError, SafeRead
from winact_mcp.tools import files as files_tool
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.files import tool_handlers


class CandidateIteratorSpy(Iterator[Path | str]):
    def __init__(self, candidates: list[Path | str]) -> None:
        self._candidates = iter(candidates)
        self.next_calls = 0
        self.yielded: list[Path | str] = []

    def __iter__(self) -> CandidateIteratorSpy:
        return self

    def __next__(self) -> Path | str:
        self.next_calls += 1
        candidate = next(self._candidates)
        self.yielded.append(candidate)
        return candidate


def data(result):
    return json.loads(result.text)


def list_dir_handler(root: Path):
    return tool_handlers(ToolContext(config={"allowed_file_roots": [str(root)]}))["list_dir"]


def track_candidate_resolution(monkeypatch, candidates: list[Path], *, failing: Path | None = None):
    original_resolve = Path.resolve
    resolution_calls = {candidate: 0 for candidate in candidates}

    def resolve_spy(self, *args, **kwargs):
        if self in resolution_calls:
            resolution_calls[self] += 1
            if self == failing:
                raise OSError("injected candidate resolution failure")
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_spy)
    return resolution_calls


def test_files_default_deny_without_configured_roots(tmp_path) -> None:
    target = tmp_path / "a.txt"
    target.write_text("hello")
    result = tool_handlers(ToolContext())["get_file"](str(target))
    assert result.status == "error"
    assert data(result)["error"] == "allowed_roots_required"


def test_get_file_reads_only_under_allowed_root_and_blocks_escape(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    inside = root / "inside.txt"
    inside.write_text("hello")
    link = root / "link.txt"
    link.symlink_to(outside)
    handlers = tool_handlers(ToolContext(config={"allowed_file_roots": [str(root)]}))

    ok = handlers["get_file"](str(inside))
    assert ok.status == "ok"
    assert base64.b64decode(data(ok)["data_base64"]) == b"hello"

    denied = handlers["get_file"](str(link))
    assert denied.status == "error"
    assert data(denied)["error"] == "path_outside_allowed_root"


def test_get_file_reports_directory_as_not_file(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    result = tool_handlers(
        ToolContext(config={"allowed_file_roots": [str(root)]})
    )["get_file"](str(root))

    assert result.status == "error"
    assert data(result)["error"] == "not_file"


def test_list_dir_bounds_and_skips_symlink_escape(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("a")
    (root / "b.txt").write_text("b")
    (tmp_path / "secret.txt").write_text("x")
    (root / "escape.txt").symlink_to(tmp_path / "secret.txt")
    out = tool_handlers(ToolContext(config={"allowed_file_roots": [str(root)]}))["list_dir"](str(root), limit=10)
    listing = data(out)
    names = {entry["name"] for entry in listing["entries"]}
    assert {"a.txt", "b.txt"} <= names
    assert "escape.txt" not in names
    assert listing["skipped"] >= 1


def test_list_dir_direct_pulls_only_limit_plus_one_candidates(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    candidates = [root / name for name in ("a.txt", "b.txt", "sentinel.txt", "never.txt")]
    for candidate in candidates:
        candidate.write_text(candidate.stem)
    iterator = CandidateIteratorSpy(candidates)
    monkeypatch.setattr(Path, "iterdir", lambda self: iterator)

    listing = data(list_dir_handler(root)(str(root), limit=2))

    assert iterator.yielded == candidates[:3]
    assert [entry["name"] for entry in listing["entries"]] == ["a.txt", "b.txt"]
    assert listing["truncated"] is True


def test_list_dir_direct_does_not_process_extra_candidate_sentinel(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    candidates = [root / name for name in ("a.txt", "b.txt", "sentinel.txt")]
    for candidate in candidates:
        candidate.write_text(candidate.stem)
    iterator = CandidateIteratorSpy(candidates)
    monkeypatch.setattr(Path, "iterdir", lambda self: iterator)
    resolution_calls = track_candidate_resolution(monkeypatch, candidates)

    data(list_dir_handler(root)(str(root), limit=2))

    assert resolution_calls[candidates[0]] >= 1
    assert resolution_calls[candidates[1]] >= 1
    assert resolution_calls[candidates[2]] == 0


def test_list_dir_recursive_pulls_only_limit_plus_one_candidates(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    nested = root / "nested"
    nested.mkdir()
    candidates = [nested / name for name in ("a.txt", "b.txt", "c.txt", "never.txt", "also-never.txt")]
    for candidate in candidates:
        candidate.write_text(candidate.stem)
    iterator = CandidateIteratorSpy(candidates)
    monkeypatch.setattr(Path, "rglob", lambda self, pattern: iterator)
    resolution_calls = track_candidate_resolution(monkeypatch, candidates)

    listing = data(list_dir_handler(root)(str(root), recursive=True, limit=3))

    assert iterator.yielded == candidates[:4]
    assert all(resolution_calls[candidate] >= 1 for candidate in candidates[:3])
    assert all(resolution_calls[candidate] == 0 for candidate in candidates[3:])
    assert listing["truncated"] is True


def test_list_dir_skipped_candidate_consumes_processing_slot(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("outside")
    candidates = [root / "escape.txt", root / "a.txt", root / "sentinel.txt"]
    candidates[0].symlink_to(outside)
    candidates[1].write_text("a")
    candidates[2].write_text("sentinel")
    iterator = CandidateIteratorSpy(candidates)
    monkeypatch.setattr(Path, "iterdir", lambda self: iterator)
    resolution_calls = track_candidate_resolution(monkeypatch, candidates)

    listing = data(list_dir_handler(root)(str(root), limit=2))

    assert [entry["name"] for entry in listing["entries"]] == ["a.txt"]
    assert listing["skipped"] == 1
    assert resolution_calls[candidates[2]] == 0
    assert listing["truncated"] is True


def test_list_dir_excluded_directory_consumes_processing_slot(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    candidates = [root / "excluded", root / "a.txt", root / "sentinel.txt"]
    candidates[0].mkdir()
    candidates[1].write_text("a")
    candidates[2].write_text("sentinel")
    iterator = CandidateIteratorSpy(candidates)
    monkeypatch.setattr(Path, "iterdir", lambda self: iterator)
    resolution_calls = track_candidate_resolution(monkeypatch, candidates)

    listing = data(list_dir_handler(root)(str(root), include_dirs=False, limit=2))

    assert [entry["name"] for entry in listing["entries"]] == ["a.txt"]
    assert resolution_calls[candidates[2]] == 0
    assert listing["truncated"] is True


def test_list_dir_error_candidate_consumes_processing_slot(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    candidates = [root / "error.txt", root / "a.txt", root / "sentinel.txt"]
    for candidate in candidates:
        candidate.write_text(candidate.stem)
    iterator = CandidateIteratorSpy(candidates)
    monkeypatch.setattr(Path, "iterdir", lambda self: iterator)
    resolution_calls = track_candidate_resolution(monkeypatch, candidates, failing=candidates[0])

    listing = data(list_dir_handler(root)(str(root), limit=2))

    assert [entry["name"] for entry in listing["entries"]] == ["a.txt"]
    assert listing["skipped"] == 1
    assert resolution_calls[candidates[2]] == 0
    assert listing["truncated"] is True


def test_list_dir_exact_limit_exhaustion_is_not_truncated(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    candidates = [root / "a.txt", root / "b.txt"]
    for candidate in candidates:
        candidate.write_text(candidate.stem)
    iterator = CandidateIteratorSpy(candidates)
    monkeypatch.setattr(Path, "iterdir", lambda self: iterator)

    listing = data(list_dir_handler(root)(str(root), limit=2))

    assert iterator.yielded == candidates
    assert iterator.next_calls == 3
    assert listing["truncated"] is False


def test_list_dir_glob_pulls_only_limit_plus_one_raw_matches(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    candidates = [root / name for name in ("a.txt", "b.txt", "sentinel.txt", "never.txt")]
    for candidate in candidates:
        candidate.write_text(candidate.stem)
    iterator = CandidateIteratorSpy([str(candidate) for candidate in candidates])
    monkeypatch.setattr(files_tool.globlib, "iglob", lambda raw, recursive: iterator)
    resolution_calls = track_candidate_resolution(monkeypatch, candidates)

    listing = data(list_dir_handler(root)(str(root / "*.txt"), limit=2))

    assert iterator.yielded == [str(candidate) for candidate in candidates[:3]]
    assert resolution_calls[candidates[0]] >= 1
    assert resolution_calls[candidates[1]] >= 1
    assert resolution_calls[candidates[2]] == 0
    assert resolution_calls[candidates[3]] == 0
    assert [entry["name"] for entry in listing["entries"]] == ["a.txt", "b.txt"]
    assert listing["truncated"] is True


def test_list_dir_glob_exact_limit_exhaustion_is_not_truncated(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    candidates = [root / "a.txt", root / "b.txt"]
    for candidate in candidates:
        candidate.write_text(candidate.stem)
    iterator = CandidateIteratorSpy([str(candidate) for candidate in candidates])
    monkeypatch.setattr(files_tool.globlib, "iglob", lambda raw, recursive: iterator)

    listing = data(list_dir_handler(root)(str(root / "*.txt"), limit=2))

    assert iterator.yielded == [str(candidate) for candidate in candidates]
    assert iterator.next_calls == 3
    assert listing["truncated"] is False


def test_get_files_zip_bounds_and_payload(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("a")
    (root / "b.txt").write_text("b")
    handlers = tool_handlers(ToolContext(config={"allowed_file_roots": [str(root)]}))
    result = handlers["get_files_zip"](str(root / "*.txt"))
    body = data(result)
    assert body["status"] == "ok"
    zbytes = base64.b64decode(body["zip_base64"])
    with zipfile.ZipFile(BytesIO(zbytes)) as archive:
        assert set(archive.namelist()) == {"a.txt", "b.txt"}

    too_small = handlers["get_files_zip"](str(root / "*.txt"), max_bytes=1)
    assert too_small.status == "error"
    assert data(too_small)["error"] in {"too_large", "encoded_zip_too_large"}


def test_get_files_zip_skips_directory_matches(tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.txt").write_text("a")
    (root / "nested").mkdir()
    result = tool_handlers(
        ToolContext(config={"allowed_file_roots": [str(root)]})
    )["get_files_zip"](str(root / "*"))
    body = data(result)

    assert result.status == "ok"
    assert body["file_count"] == 1
    assert body["skipped"] == 1


def test_get_file_maps_post_open_growth_to_too_large(monkeypatch, tmp_path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "data.bin"
    target.write_bytes(b"data")

    def grow(*args, **kwargs):
        raise SafeInputError("too_large", observed_bytes=5)

    monkeypatch.setattr(files_tool, "read_absolute_file", grow)
    monkeypatch.setattr(
        files_tool.base64,
        "b64encode",
        lambda payload: pytest.fail("oversized file reached Base64 allocation"),
    )
    result = tool_handlers(
        ToolContext(config={"allowed_file_roots": [str(root)]})
    )["get_file"](str(target), max_bytes=4)

    assert result.status == "error"
    assert data(result) == {
        "status": "error",
        "error": "too_large",
        "bytes": 5,
        "max_bytes": 4,
    }


def test_get_files_zip_uses_safe_reads_and_never_reopens_member_paths(
    monkeypatch, tmp_path
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    first = root / "a.txt"
    second = root / "b.txt"
    first.write_text("a")
    second.write_text("b")
    calls: list[Path] = []

    def safe_read(roots, target, *, max_bytes):
        candidate = Path(target)
        calls.append(candidate)
        payload = candidate.name[:1].encode("ascii")
        return SafeRead(
            target_path=candidate,
            relative_path=candidate.name,
            data=payload,
            stat_size=len(payload),
        )

    monkeypatch.setattr(files_tool, "read_absolute_file", safe_read)
    monkeypatch.setattr(
        zipfile.ZipFile,
        "write",
        lambda *args, **kwargs: pytest.fail("member path was reopened"),
    )

    result = tool_handlers(
        ToolContext(config={"allowed_file_roots": [str(root)]})
    )["get_files_zip"](str(root / "*.txt"))

    assert result.status == "ok"
    assert set(calls) == {first, second}


def test_get_files_zip_rejects_encoded_output_before_base64_allocation(
    monkeypatch, tmp_path
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "a.txt"
    target.write_bytes(b"a")
    calls = 0
    original = files_tool.base64.b64encode

    def track(payload: bytes) -> bytes:
        nonlocal calls
        calls += 1
        return original(payload)

    monkeypatch.setattr(files_tool.base64, "b64encode", track)
    result = tool_handlers(
        ToolContext(config={"allowed_file_roots": [str(root)]})
    )["get_files_zip"](str(target), max_bytes=64)

    assert result.status == "error"
    assert data(result)["error"] == "encoded_zip_too_large"
    assert calls == 0
