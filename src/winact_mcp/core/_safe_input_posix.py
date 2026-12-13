"""Descriptor-relative POSIX backend for bounded safe-input reads."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path

from winact_mcp.core.safe_input import SafeInputError

_READ_CHUNK = 1024 * 1024


def _supported() -> bool:
    return (
        os.name == "posix"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
    )


def _error_status(error: BaseException) -> int | None:
    errno_value = getattr(error, "errno", None)
    return errno_value if isinstance(errno_value, int) else None


def _close_all(handles: list[int], primary: BaseException | None) -> None:
    cleanup: SafeInputError | None = None
    while handles:
        handle = handles.pop()
        try:
            os.close(handle)
        except OSError as exc:
            current = SafeInputError(
                "input_cleanup_failed", status=_error_status(exc)
            )
            if cleanup is None:
                cleanup = current
            else:
                cleanup.add_note(f"secondary safe-input cleanup failure: {current}")
    if cleanup is None:
        return
    if primary is not None:
        primary.add_note(f"secondary safe-input cleanup failure: {cleanup}")
        return
    raise cleanup


def _open_component(parent: int, name: str, *, directory: bool) -> int:
    flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
    if directory:
        flags |= os.O_DIRECTORY
    else:
        flags |= getattr(os, "O_NONBLOCK", 0)
    try:
        return os.open(name, flags, dir_fd=parent)
    except FileNotFoundError as exc:
        raise SafeInputError("input_not_found", status=_error_status(exc)) from exc
    except OSError as exc:
        if exc.errno not in {errno.ELOOP, errno.ENOTDIR}:
            reason = "input_read_failed"
        elif directory:
            reason = "unsafe_input_component"
        else:
            reason = "unsafe_input_leaf"
        raise SafeInputError(reason, status=_error_status(exc)) from exc


def _read_bounded(handle: int, max_bytes: int) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total <= max_bytes:
        request = min(_READ_CHUNK, max_bytes + 1 - total)
        try:
            chunk = os.read(handle, request)
        except OSError as exc:
            raise SafeInputError(
                "input_read_failed", status=_error_status(exc)
            ) from exc
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise SafeInputError("too_large", observed_bytes=total)
    return b"".join(chunks)


def read_posix_file(
    root: Path,
    components: tuple[str, ...],
    *,
    max_bytes: int,
) -> tuple[bytes, int]:
    if not _supported():
        raise SafeInputError("unsupported_safe_input")
    handles: list[int] = []
    primary: BaseException | None = None
    try:
        root_flags = os.O_RDONLY | os.O_CLOEXEC | os.O_DIRECTORY | os.O_NOFOLLOW
        try:
            current = os.open(root, root_flags)
        except OSError as exc:
            raise SafeInputError(
                "invalid_input_root", status=_error_status(exc)
            ) from exc
        handles.append(current)
        if not stat.S_ISDIR(os.fstat(current).st_mode):
            raise SafeInputError("invalid_input_root")

        for component in components[:-1]:
            current = _open_component(current, component, directory=True)
            handles.append(current)
            if not stat.S_ISDIR(os.fstat(current).st_mode):
                raise SafeInputError("unsafe_input_component")

        leaf = _open_component(current, components[-1], directory=False)
        handles.append(leaf)
        leaf_stat = os.fstat(leaf)
        if not stat.S_ISREG(leaf_stat.st_mode):
            raise SafeInputError("not_file")
        if leaf_stat.st_size > max_bytes:
            raise SafeInputError("too_large", observed_bytes=int(leaf_stat.st_size))
        return _read_bounded(leaf, max_bytes), int(leaf_stat.st_size)
    except BaseException as caught:
        primary = caught
        if isinstance(caught, SafeInputError) or not isinstance(caught, Exception):
            raise
        raise SafeInputError(
            "input_read_failed", status=_error_status(caught)
        ) from caught
    finally:
        _close_all(handles, primary)


__all__ = ["read_posix_file"]
