from __future__ import annotations

import base64
from io import BytesIO
from pathlib import Path
import zipfile

from winact_mcp.tools import files
from winact_mcp.tools.context import ToolContext


def _context(*roots: Path, **config: int) -> ToolContext:
    return ToolContext(config={"allowed_file_roots": [str(root) for root in roots], **config})


def _archive(result) -> zipfile.ZipFile:
    assert result.status == "ok", result.data
    return zipfile.ZipFile(BytesIO(base64.b64decode(result.data["zip_base64"])))


def test_zip_directory_candidates_do_not_hide_later_files(tmp_path, monkeypatch):
    directories = [tmp_path / f"directory-{index}" for index in range(4)]
    for directory in directories:
        directory.mkdir()
    target = tmp_path / "last.txt"
    target.write_bytes(b"last")
    monkeypatch.setattr(files.globlib, "iglob", lambda *args, **kwargs: iter([*directories, target]))

    result = files.get_files_zip(_context(tmp_path, get_files_zip_max_files=1), str(tmp_path / "*"))

    with _archive(result) as archive:
        assert archive.read("last.txt") == b"last"
    assert result.data["skipped"] == 4


def test_zip_candidate_limit_fails_explicitly_without_reading_sentinel(tmp_path, monkeypatch):
    candidates = [tmp_path / str(index) for index in range(5)]
    for candidate in candidates:
        candidate.mkdir()
    observed = []
    yielded = []
    original_read = files.read_absolute_file

    def read(*args, **kwargs):
        observed.append(args[1])
        return original_read(*args, **kwargs)

    def matches(*args, **kwargs):
        for candidate in candidates:
            yielded.append(candidate)
            yield candidate

    monkeypatch.setattr(files, "read_absolute_file", read)
    monkeypatch.setattr(files.globlib, "iglob", matches)

    result = files.get_files_zip(_context(tmp_path, get_files_zip_max_candidates=2), str(tmp_path / "*"))

    assert result.status == "error"
    assert result.error == "too_many_candidates"
    assert "zip_base64" not in result.data
    assert observed == candidates[:2]
    assert yielded == candidates[:3]


def test_zip_exact_candidate_limit_is_complete(tmp_path):
    for index in range(2):
        (tmp_path / f"{index}.txt").write_bytes(str(index).encode())
    result = files.get_files_zip(_context(tmp_path, get_files_zip_max_candidates=2), str(tmp_path / "*.txt"))
    with _archive(result) as archive:
        assert len(archive.namelist()) == 2


def test_zip_file_count_limit_reports_error_after_directories(tmp_path, monkeypatch):
    directory = tmp_path / "directory"
    directory.mkdir()
    targets = [tmp_path / f"{index}.txt" for index in range(2)]
    for target in targets:
        target.write_bytes(b"content")
    monkeypatch.setattr(files.globlib, "iglob", lambda *args, **kwargs: iter([directory, *targets]))

    result = files.get_files_zip(_context(tmp_path, get_files_zip_max_files=1), str(tmp_path / "*"))

    assert result.status == "error"
    assert result.error == "too_many_files"


def test_zip_preserves_relative_directories_with_repeated_basenames(tmp_path):
    for name in ("first", "second"):
        directory = tmp_path / name
        directory.mkdir()
        (directory / "same.txt").write_bytes(name.encode())

    result = files.get_files_zip(_context(tmp_path), str(tmp_path / "**" / "*.txt"), recursive=True)

    with _archive(result) as archive:
        assert set(archive.namelist()) == {"first/same.txt", "second/same.txt"}
        assert archive.read("first/same.txt") == b"first"
        assert archive.read("second/same.txt") == b"second"


def test_zip_multiple_roots_keep_distinct_names_without_absolute_paths(tmp_path):
    roots = [tmp_path / name for name in ("first", "second")]
    for root in roots:
        root.mkdir()
        (root / "same.txt").write_bytes(root.name.encode())

    result = files.get_files_zip(_context(*roots), str(tmp_path / "*" / "same.txt"))

    with _archive(result) as archive:
        assert set(archive.namelist()) == {"root-1/same.txt", "root-2/same.txt"}
        assert archive.read("root-1/same.txt") == b"first"
        assert archive.read("root-2/same.txt") == b"second"


def test_zip_rejects_duplicate_member_names(tmp_path, monkeypatch):
    target = tmp_path / "same.txt"
    target.write_bytes(b"content")
    monkeypatch.setattr(files.globlib, "iglob", lambda *args, **kwargs: iter([target, target]))

    result = files.get_files_zip(_context(tmp_path), str(tmp_path / "*"))

    assert result.status == "error"
    assert result.error == "archive_name_collision"
    assert "zip_base64" not in result.data
