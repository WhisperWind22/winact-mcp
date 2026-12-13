from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any, Callable

import pytest

from winact_mcp.core.safe_output import (
    OutputMode,
    SafeOutputError,
    prepare_absolute_output,
    prepare_relative_output,
)


def _posix_capable() -> bool:
    return (
        os.name == "posix"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.link in os.supports_dir_fd
        and os.unlink in os.supports_dir_fd
    )


requires_posix_safe_output = pytest.mark.skipif(
    not _posix_capable(), reason="requires descriptor-relative POSIX file APIs"
)


@pytest.mark.parametrize(
    "name",
    [
        "",
        ".",
        "..",
        "./a",
        "a/./b",
        "a//b",
        "a/../b",
        "/absolute",
        r"a\b",
        "a:b",
    ],
)
def test_relative_names_reject_unsafe_components(tmp_path: Path, name: str) -> None:
    with pytest.raises(SafeOutputError) as raised:
        prepare_relative_output(tmp_path, name, OutputMode.CREATE_NEW)
    assert raised.value.reason == "invalid_output_name"


def test_absolute_output_must_be_under_a_configured_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.bin"

    with pytest.raises(SafeOutputError) as raised:
        prepare_absolute_output([root], outside, OutputMode.UPSERT_REGULAR)

    assert raised.value.reason == "output_path_not_allowed"


@requires_posix_safe_output
def test_absolute_output_commits_below_selected_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    nested = root / "nested"
    nested.mkdir(parents=True)
    target = nested / "result.bin"

    prepared = prepare_absolute_output(
        [root], target, OutputMode.UPSERT_REGULAR
    )
    prepared.commit_bytes(b"data")

    assert prepared.target_path == target
    assert target.read_bytes() == b"data"


@requires_posix_safe_output
def test_create_new_commits_once_and_cleans_staging(tmp_path: Path) -> None:
    target = tmp_path / "result.bin"
    with prepare_relative_output(tmp_path, "result.bin", OutputMode.CREATE_NEW) as out:
        result = out.commit_bytes(b"complete")

    assert result.bytes_written == 8
    assert target.read_bytes() == b"complete"
    assert not list(tmp_path.glob(".safe-output-*"))
    with pytest.raises(SafeOutputError, match="reservation_closed"):
        out.commit_bytes(b"again")


@requires_posix_safe_output
def test_create_new_rejects_leaf_created_after_preparation(tmp_path: Path) -> None:
    reservation = prepare_relative_output(tmp_path, "result.bin", OutputMode.CREATE_NEW)
    target = tmp_path / "result.bin"
    target.write_bytes(b"winner")

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"loser")

    assert raised.value.reason == "destination_exists"
    assert target.read_bytes() == b"winner"
    assert not list(tmp_path.glob(".safe-output-*"))


@requires_posix_safe_output
def test_upsert_replaces_entry_without_mutating_hard_link(tmp_path: Path) -> None:
    target = tmp_path / "result.bin"
    other_link = tmp_path / "other.bin"
    target.write_bytes(b"old")
    os.link(target, other_link)

    prepare_relative_output(
        tmp_path, "result.bin", OutputMode.UPSERT_REGULAR
    ).commit_bytes(b"new")

    assert target.read_bytes() == b"new"
    assert other_link.read_bytes() == b"old"


@requires_posix_safe_output
@pytest.mark.parametrize("mode", list(OutputMode))
def test_target_symlink_is_rejected_before_commit(
    tmp_path: Path, mode: OutputMode
) -> None:
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"safe")
    (tmp_path / "result.bin").symlink_to(outside)

    with pytest.raises(SafeOutputError) as raised:
        prepare_relative_output(tmp_path, "result.bin", mode)

    assert raised.value.reason == "unsafe_destination"
    assert outside.read_bytes() == b"safe"


@requires_posix_safe_output
def test_parent_symlink_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "nested").symlink_to(outside, target_is_directory=True)

    with pytest.raises(SafeOutputError) as raised:
        prepare_relative_output(
            root, "nested/result.bin", OutputMode.UPSERT_REGULAR
        )

    assert raised.value.reason == "unsafe_output_component"


@requires_posix_safe_output
def test_parent_descriptor_remains_authoritative_after_path_swap(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    parent = root / "parent"
    outside = tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()
    reservation = prepare_relative_output(
        root, "parent/result.bin", OutputMode.CREATE_NEW
    )

    retained = root / "retained"
    parent.rename(retained)
    parent.symlink_to(outside, target_is_directory=True)
    reservation.commit_bytes(b"anchored")

    assert (retained / "result.bin").read_bytes() == b"anchored"
    assert not (outside / "result.bin").exists()


@requires_posix_safe_output
def test_upsert_parent_descriptor_remains_authoritative_after_path_swap(
    tmp_path: Path,
) -> None:
    root = tmp_path / "root"
    parent = root / "parent"
    outside = tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()
    (parent / "result.bin").write_bytes(b"old")
    reservation = prepare_relative_output(
        root, "parent/result.bin", OutputMode.UPSERT_REGULAR
    )

    retained = root / "retained"
    parent.rename(retained)
    parent.symlink_to(outside, target_is_directory=True)
    reservation.commit_bytes(b"anchored")

    assert (retained / "result.bin").read_bytes() == b"anchored"
    assert not (outside / "result.bin").exists()


@requires_posix_safe_output
@pytest.mark.parametrize("leaf_kind", ["directory", "fifo"])
def test_non_regular_destination_is_rejected(
    tmp_path: Path, leaf_kind: str
) -> None:
    target = tmp_path / "result.bin"
    if leaf_kind == "directory":
        target.mkdir()
    else:
        os.mkfifo(target)

    with pytest.raises(SafeOutputError) as raised:
        prepare_relative_output(
            tmp_path, "result.bin", OutputMode.UPSERT_REGULAR
        )

    assert raised.value.reason == "unsafe_destination"


@requires_posix_safe_output
def test_abort_is_idempotent_and_closes_reservation(tmp_path: Path) -> None:
    reservation = prepare_relative_output(
        tmp_path, "result.bin", OutputMode.UPSERT_REGULAR
    )
    reservation.abort()
    reservation.abort()

    with pytest.raises(SafeOutputError, match="reservation_closed"):
        reservation.commit_bytes(b"data")


@requires_posix_safe_output
def test_write_failure_removes_staging_entry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reservation = prepare_relative_output(
        tmp_path, "result.bin", OutputMode.UPSERT_REGULAR
    )

    def fail_write(fd: int, payload: object) -> int:
        raise OSError("injected write failure")

    _patch_posix_os(monkeypatch, write=fail_write)
    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"data")

    assert raised.value.reason == "output_commit_failed"
    assert not list(tmp_path.glob(".safe-output-*"))


class _OsProxy:
    def __init__(self, overrides: dict[str, Callable[..., Any]]) -> None:
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        return self._overrides.get(name, getattr(os, name))


def _patch_posix_os(
    monkeypatch: pytest.MonkeyPatch, **overrides: Callable[..., Any]
) -> None:
    from winact_mcp.core import _safe_output_posix

    monkeypatch.setattr(_safe_output_posix, "os", _OsProxy(overrides))
    monkeypatch.setattr(_safe_output_posix, "_supported", lambda: True)


@requires_posix_safe_output
@pytest.mark.parametrize("operation", ["short_write", "fsync", "link", "replace"])
def test_posix_operation_failures_are_sanitized_and_remove_stage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    target = tmp_path / "result.bin"
    mode = OutputMode.CREATE_NEW
    overrides: dict[str, Callable[..., Any]] = {}
    if operation == "short_write":
        overrides["write"] = lambda fd, payload: 0
    elif operation == "fsync":
        overrides["fsync"] = lambda fd: (_ for _ in ()).throw(OSError(errno.EIO, "fsync"))
    elif operation == "link":
        overrides["link"] = lambda *args, **kwargs: (_ for _ in ()).throw(
            OSError(errno.EIO, "link")
        )
    else:
        target.write_bytes(b"old")
        mode = OutputMode.UPSERT_REGULAR
        overrides["replace"] = lambda *args, **kwargs: (_ for _ in ()).throw(
            OSError(errno.EIO, "replace")
        )
    _patch_posix_os(monkeypatch, **overrides)
    reservation = prepare_relative_output(tmp_path, "result.bin", mode)

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"data")

    assert raised.value.reason == "output_commit_failed"
    assert not list(tmp_path.glob(".safe-output-*"))
    if operation == "replace":
        assert target.read_bytes() == b"old"
    else:
        assert not target.exists()


@requires_posix_safe_output
def test_create_new_transient_stage_unlink_failure_is_retried(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def transient_unlink(path: str, *, dir_fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(errno.EBUSY, "transient unlink")
        os.unlink(path, dir_fd=dir_fd)

    _patch_posix_os(monkeypatch, unlink=transient_unlink)
    reservation = prepare_relative_output(
        tmp_path, "result.bin", OutputMode.CREATE_NEW
    )

    result = reservation.commit_bytes(b"published")

    assert result.bytes_written == 9
    assert calls == 2
    assert (tmp_path / "result.bin").read_bytes() == b"published"
    assert not list(tmp_path.glob(".safe-output-*"))


@requires_posix_safe_output
def test_create_new_persistent_stage_unlink_failure_reports_published_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0

    def persistent_unlink(path: str, *, dir_fd: int) -> None:
        nonlocal calls
        calls += 1
        raise OSError(errno.EBUSY, "persistent unlink")

    _patch_posix_os(monkeypatch, unlink=persistent_unlink)
    reservation = prepare_relative_output(
        tmp_path, "result.bin", OutputMode.CREATE_NEW
    )

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"published")

    assert raised.value.reason == "output_cleanup_failed"
    assert raised.value.published is True
    assert calls == 2
    assert (tmp_path / "result.bin").read_bytes() == b"published"
    assert len(list(tmp_path.glob(".safe-output-*"))) == 1


@requires_posix_safe_output
def test_primary_commit_error_survives_unlink_and_close_cleanup_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    close_attempts = 0
    root_fd: int | None = None

    def tracking_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal root_fd
        fd = os.open(path, flags, mode, dir_fd=dir_fd)
        if isinstance(path, Path):
            root_fd = fd
        return fd

    def fail_link(*args: object, **kwargs: object) -> None:
        raise OSError(errno.EIO, "primary link failure")

    def fail_unlink(path: str, *, dir_fd: int) -> None:
        raise OSError(errno.EBUSY, "secondary unlink failure")

    def close_then_fail(fd: int) -> None:
        nonlocal close_attempts
        close_attempts += 1
        os.close(fd)
        if fd == root_fd:
            raise OSError(errno.EIO, "secondary close failure")

    _patch_posix_os(
        monkeypatch,
        open=tracking_open,
        link=fail_link,
        unlink=fail_unlink,
        close=close_then_fail,
    )
    reservation = prepare_relative_output(
        tmp_path, "result.bin", OutputMode.CREATE_NEW
    )

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"data")

    assert raised.value.reason == "output_commit_failed"
    assert close_attempts >= 2
    assert not (tmp_path / "result.bin").exists()


@requires_posix_safe_output
def test_parent_close_failure_after_publication_is_sanitized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root_fd: int | None = None

    def tracking_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal root_fd
        fd = os.open(path, flags, mode, dir_fd=dir_fd)
        if isinstance(path, Path):
            root_fd = fd
        return fd

    def close_with_parent_failure(fd: int) -> None:
        os.close(fd)
        if fd == root_fd:
            raise OSError(errno.EIO, "parent close failure")

    _patch_posix_os(monkeypatch, open=tracking_open, close=close_with_parent_failure)
    reservation = prepare_relative_output(
        tmp_path, "result.bin", OutputMode.CREATE_NEW
    )

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"published")

    assert raised.value.reason == "output_cleanup_failed"
    assert raised.value.published is True
    assert (tmp_path / "result.bin").read_bytes() == b"published"
    assert not list(tmp_path.glob(".safe-output-*"))


@requires_posix_safe_output
def test_stage_close_failure_is_sanitized_without_stage_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stage_fd: int | None = None
    stage_close_attempts = 0

    def tracking_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal stage_fd
        fd = os.open(path, flags, mode, dir_fd=dir_fd)
        if isinstance(path, str) and path.startswith(".safe-output-"):
            stage_fd = fd
        return fd

    def close_then_report_failure(fd: int) -> None:
        nonlocal stage_close_attempts
        if fd == stage_fd:
            stage_close_attempts += 1
        os.close(fd)
        if fd == stage_fd:
            raise OSError(errno.EIO, "stage close failure")

    _patch_posix_os(
        monkeypatch, open=tracking_open, close=close_then_report_failure
    )
    reservation = prepare_relative_output(
        tmp_path, "result.bin", OutputMode.CREATE_NEW
    )

    with pytest.raises(SafeOutputError) as raised:
        reservation.commit_bytes(b"not-published")

    assert raised.value.reason == "output_cleanup_failed"
    assert raised.value.published is False
    assert stage_close_attempts == 1
    assert not (tmp_path / "result.bin").exists()
    assert not list(tmp_path.glob(".safe-output-*"))


def test_posix_backend_fails_closed_without_required_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from winact_mcp.core import _safe_output_posix

    monkeypatch.setattr(_safe_output_posix, "_supported", lambda: False)
    with pytest.raises(SafeOutputError) as raised:
        _safe_output_posix.prepare_posix_output(
            tmp_path, ("result.bin",), replace=False
        )

    assert raised.value.reason == "unsupported_safe_output"
