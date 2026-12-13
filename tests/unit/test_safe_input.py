from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any, Callable

import pytest

from winact_mcp.core.safe_input import (
    SafeInputError,
    read_absolute_file,
    read_relative_file,
)


requires_posix_safe_input = pytest.mark.skipif(
    os.name != "posix", reason="requires descriptor-relative POSIX file APIs"
)


@pytest.mark.parametrize(
    "name",
    ["", ".", "..", "./a", "a/./b", "a//b", "a/../b", "/absolute", r"a\b", "a:b"],
)
def test_relative_read_rejects_unsafe_components(tmp_path: Path, name: str) -> None:
    with pytest.raises(SafeInputError) as raised:
        read_relative_file(tmp_path, name, max_bytes=16)
    assert raised.value.reason == "invalid_input_name"


def test_absolute_read_must_be_under_configured_root(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"outside")

    with pytest.raises(SafeInputError) as raised:
        read_absolute_file([root], outside, max_bytes=16)

    assert raised.value.reason == "input_path_not_allowed"


@requires_posix_safe_input
def test_posix_read_returns_bounded_bytes_and_relative_metadata(tmp_path: Path) -> None:
    root = tmp_path / "root"
    target = root / "nested" / "data.bin"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"payload")

    result = read_absolute_file([root], target, max_bytes=7)

    assert result.data == b"payload"
    assert result.relative_path == "nested/data.bin"
    assert result.target_path == target
    assert result.stat_size == 7


@requires_posix_safe_input
def test_posix_read_rejects_leaf_and_parent_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    secret = outside / "secret.bin"
    secret.write_bytes(b"secret")
    (root / "leaf.bin").symlink_to(secret)
    (root / "nested").symlink_to(outside, target_is_directory=True)

    for target in (root / "leaf.bin", root / "nested" / "secret.bin"):
        with pytest.raises(SafeInputError) as raised:
            read_absolute_file([root], target, max_bytes=16)
        assert raised.value.reason in {"unsafe_input_component", "unsafe_input_leaf"}


class _OsProxy:
    def __init__(self, overrides: dict[str, Callable[..., Any]]) -> None:
        self._overrides = overrides

    def __getattr__(self, name: str) -> Any:
        return self._overrides.get(name, getattr(os, name))


def _patch_posix_os(
    monkeypatch: pytest.MonkeyPatch, **overrides: Callable[..., Any]
) -> None:
    from winact_mcp.core import _safe_input_posix

    monkeypatch.setattr(_safe_input_posix, "os", _OsProxy(overrides))
    monkeypatch.setattr(_safe_input_posix, "_supported", lambda: True)


@requires_posix_safe_input
def test_parent_descriptor_remains_authoritative_during_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    parent = root / "nested"
    retained = root / "retained"
    outside = tmp_path / "outside"
    parent.mkdir(parents=True)
    outside.mkdir()
    (parent / "data.bin").write_bytes(b"inside")
    (outside / "data.bin").write_bytes(b"outside")
    swapped = False

    def swap_before_leaf_open(
        path: os.PathLike[str] | str,
        flags: int,
        mode: int = 0o777,
        *,
        dir_fd: int | None = None,
    ) -> int:
        nonlocal swapped
        if path == "data.bin" and dir_fd is not None and not swapped:
            parent.rename(retained)
            parent.symlink_to(outside, target_is_directory=True)
            swapped = True
        return os.open(path, flags, mode, dir_fd=dir_fd)

    _patch_posix_os(monkeypatch, open=swap_before_leaf_open)

    result = read_absolute_file([root], parent / "data.bin", max_bytes=16)

    assert result.data == b"inside"
    assert swapped is True


@requires_posix_safe_input
def test_open_file_handle_remains_authoritative_after_leaf_swap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "data.bin"
    retained = root / "retained.bin"
    outside = tmp_path / "outside.bin"
    target.write_bytes(b"inside")
    outside.write_bytes(b"outside")
    swapped = False

    def swap_before_read(fd: int, size: int) -> bytes:
        nonlocal swapped
        if not swapped:
            target.rename(retained)
            target.symlink_to(outside)
            swapped = True
        return os.read(fd, size)

    _patch_posix_os(monkeypatch, read=swap_before_read)

    result = read_absolute_file([root], target, max_bytes=16)

    assert result.data == b"inside"
    assert swapped is True


@requires_posix_safe_input
def test_growth_after_initial_inspection_is_still_bounded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "root"
    root.mkdir()
    target = root / "data.bin"
    target.write_bytes(b"1234")
    grew = False

    def grow_after_first_read(fd: int, size: int) -> bytes:
        nonlocal grew
        payload = os.read(fd, size)
        if not grew:
            with target.open("ab") as handle:
                handle.write(b"5")
            grew = True
        return payload

    _patch_posix_os(monkeypatch, read=grow_after_first_read)

    with pytest.raises(SafeInputError) as raised:
        read_absolute_file([root], target, max_bytes=4)

    assert raised.value.reason == "too_large"
    assert raised.value.observed_bytes == 5


@requires_posix_safe_input
def test_posix_read_rejects_non_regular_files_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "pipe"
    os.mkfifo(fifo)

    with pytest.raises(SafeInputError) as raised:
        read_relative_file(tmp_path, "pipe", max_bytes=16)

    assert raised.value.reason == "not_file"


def test_posix_backend_fails_closed_without_required_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from winact_mcp.core import _safe_input_posix

    monkeypatch.setattr(_safe_input_posix, "_supported", lambda: False)
    with pytest.raises(SafeInputError) as raised:
        _safe_input_posix.read_posix_file(tmp_path, ("data.bin",), max_bytes=16)

    assert raised.value.reason == "unsupported_safe_input"


@requires_posix_safe_input
def test_posix_failures_are_sanitized(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "data.bin"
    target.write_bytes(b"data")

    def fail_read(fd: int, size: int) -> bytes:
        raise OSError(errno.EIO, "injected private read detail")

    _patch_posix_os(monkeypatch, read=fail_read)
    with pytest.raises(SafeInputError) as raised:
        read_relative_file(tmp_path, "data.bin", max_bytes=16)

    assert raised.value.reason == "input_read_failed"
    assert "private" not in str(raised.value)
