"""Strict descriptor-relative POSIX backend for prepared output."""

from __future__ import annotations

import errno
import inspect
import os
import secrets
import stat
from pathlib import Path

from winact_mcp.core.safe_output import SafeOutputError

_STAGE_PREFIX = ".safe-output-"


def _supported() -> bool:
    try:
        replace_parameters = inspect.signature(os.replace).parameters
    except (TypeError, ValueError):
        return False
    return (
        os.name == "posix"
        and hasattr(os, "O_DIRECTORY")
        and hasattr(os, "O_NOFOLLOW")
        and os.open in os.supports_dir_fd
        and os.stat in os.supports_dir_fd
        and os.link in os.supports_dir_fd
        and os.link in os.supports_follow_symlinks
        and os.unlink in os.supports_dir_fd
        and "src_dir_fd" in replace_parameters
        and "dst_dir_fd" in replace_parameters
    )


def _open_flags(*, directory: bool = False, write: bool = False) -> int:
    flags = os.O_WRONLY if write else os.O_RDONLY
    flags |= os.O_NOFOLLOW
    if directory:
        flags |= os.O_DIRECTORY
    flags |= getattr(os, "O_CLOEXEC", 0)
    return flags


def _inspect_leaf(parent_fd: int, leaf: str) -> os.stat_result | None:
    try:
        return os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return None
    except (NotImplementedError, TypeError) as exc:
        raise SafeOutputError("unsupported_safe_output") from exc
    except OSError as exc:
        raise SafeOutputError("output_inspection_failed", status=exc.errno) from exc


def _validate_leaf(parent_fd: int, leaf: str, *, replace: bool) -> None:
    result = _inspect_leaf(parent_fd, leaf)
    if result is None:
        return
    if stat.S_ISLNK(result.st_mode) or not stat.S_ISREG(result.st_mode):
        raise SafeOutputError("unsafe_destination")
    if not replace:
        raise SafeOutputError("destination_exists")


class _PosixReservation:
    __slots__ = (
        "_parent_fd",
        "_leaf",
        "_replace",
        "_stage",
        "_stage_fd",
        "_published",
        "_closed",
    )

    def __init__(self, parent_fd: int, leaf: str, *, replace: bool) -> None:
        self._parent_fd = parent_fd
        self._leaf = leaf
        self._replace = replace
        self._stage: str | None = None
        self._stage_fd: int | None = None
        self._published = False
        self._closed = False

    def _cleanup_error(self, error: OSError) -> SafeOutputError:
        return SafeOutputError(
            "output_cleanup_failed",
            status=error.errno,
            published=self._published,
        )

    def _remove_stage(self) -> SafeOutputError | None:
        if self._stage is None:
            return None
        try:
            os.unlink(self._stage, dir_fd=self._parent_fd)
        except FileNotFoundError:
            self._stage = None
            return None
        except OSError as exc:
            return self._cleanup_error(exc)
        self._stage = None
        return None

    def _close_stage_fd(self) -> SafeOutputError | None:
        if self._stage_fd is None:
            return None
        stage_fd = self._stage_fd
        # A failed POSIX close has platform-dependent descriptor state; never
        # retry it and risk closing a descriptor reused by another thread.
        self._stage_fd = None
        try:
            os.close(stage_fd)
        except OSError as exc:
            return self._cleanup_error(exc)
        return None

    def _close_parent(self) -> SafeOutputError | None:
        if self._parent_fd < 0:
            return None
        parent_fd = self._parent_fd
        self._parent_fd = -1
        try:
            os.close(parent_fd)
        except OSError as exc:
            return self._cleanup_error(exc)
        return None

    def _create_stage(self) -> tuple[int, str]:
        flags = _open_flags(write=True) | os.O_CREAT | os.O_EXCL
        for _ in range(32):
            name = f"{_STAGE_PREFIX}{secrets.token_hex(12)}"
            try:
                fd = os.open(name, flags, 0o600, dir_fd=self._parent_fd)
                self._stage = name
                self._stage_fd = fd
                return fd, name
            except FileExistsError:
                continue
            except (NotImplementedError, TypeError) as exc:
                raise SafeOutputError("unsupported_safe_output") from exc
            except OSError as exc:
                raise SafeOutputError("output_stage_failed", status=exc.errno) from exc
        raise SafeOutputError("output_stage_failed")

    def commit_bytes(self, payload: bytes | bytearray | memoryview) -> int:
        try:
            view = memoryview(payload).cast("B")
        except (TypeError, ValueError) as exc:
            raise SafeOutputError("invalid_output_payload") from exc
        primary: SafeOutputError | None = None
        try:
            fd, stage = self._create_stage()
            offset = 0
            while offset < len(view):
                written = os.write(fd, view[offset:])
                if written <= 0:
                    raise OSError(errno.EIO, "short output write")
                offset += written
            os.fsync(fd)
        except SafeOutputError as exc:
            primary = exc
        except (NotImplementedError, TypeError) as exc:
            primary = SafeOutputError("unsupported_safe_output")
            primary.__cause__ = exc
        except OSError as exc:
            primary = SafeOutputError("output_commit_failed", status=exc.errno)
            primary.__cause__ = exc
        close_error = self._close_stage_fd()
        if primary is None:
            primary = close_error
        elif close_error is not None:
            primary.add_note(
                f"secondary safe-output cleanup failure: {close_error}"
            )
        if primary is not None:
            raise primary

        try:
            if self._replace:
                _validate_leaf(self._parent_fd, self._leaf, replace=True)
                os.replace(
                    stage,
                    self._leaf,
                    src_dir_fd=self._parent_fd,
                    dst_dir_fd=self._parent_fd,
                )
                self._stage = None
                self._published = True
            else:
                try:
                    os.link(
                        stage,
                        self._leaf,
                        src_dir_fd=self._parent_fd,
                        dst_dir_fd=self._parent_fd,
                        follow_symlinks=False,
                    )
                except FileExistsError as exc:
                    raise SafeOutputError("destination_exists") from exc
                self._published = True
                # Publication is already atomic and irreversible here.  Keep
                # the stage name until unlink succeeds; PreparedOutput.abort
                # retries one transient failure before closing the parent.
                self._remove_stage()
            return len(view)
        except SafeOutputError:
            raise
        except (NotImplementedError, TypeError) as exc:
            raise SafeOutputError("unsupported_safe_output") from exc
        except OSError as exc:
            raise SafeOutputError("output_commit_failed", status=exc.errno) from exc

    def abort(self) -> None:
        if self._closed:
            return
        self._closed = True
        first_error = self._close_stage_fd()
        stage_error = self._remove_stage()
        if first_error is None:
            first_error = stage_error
        elif stage_error is not None:
            first_error.add_note(
                f"secondary safe-output cleanup failure: {stage_error}"
            )
        close_error = self._close_parent()
        if first_error is None:
            first_error = close_error
        elif close_error is not None:
            first_error.add_note(
                f"secondary safe-output cleanup failure: {close_error}"
            )
        if first_error is not None:
            raise first_error


def _close_descriptors(descriptors: list[int]) -> SafeOutputError | None:
    first_error: SafeOutputError | None = None
    while descriptors:
        descriptor = descriptors.pop()
        try:
            os.close(descriptor)
        except OSError as exc:
            cleanup = SafeOutputError("output_cleanup_failed", status=exc.errno)
            if first_error is None:
                first_error = cleanup
            else:
                first_error.add_note(
                    f"secondary safe-output cleanup failure: {cleanup}"
                )
    return first_error


def prepare_posix_output(
    root: Path, components: tuple[str, ...], *, replace: bool
) -> _PosixReservation:
    if not _supported():
        raise SafeOutputError("unsupported_safe_output")
    flags = _open_flags(directory=True)
    opened: list[int] = []
    primary: BaseException | None = None
    try:
        current = os.open(root, flags)
        opened.append(current)
        if not stat.S_ISDIR(os.fstat(current).st_mode):
            raise SafeOutputError("invalid_output_root")
        for component in components[:-1]:
            try:
                child = os.open(component, flags, dir_fd=current)
            except FileNotFoundError as exc:
                raise SafeOutputError("missing_output_parent") from exc
            except OSError as exc:
                reason = (
                    "unsafe_output_component"
                    if exc.errno in {errno.ELOOP, errno.ENOTDIR}
                    else "output_inspection_failed"
                )
                raise SafeOutputError(reason, status=exc.errno) from exc
            opened.append(child)
            if not stat.S_ISDIR(os.fstat(child).st_mode):
                raise SafeOutputError("unsafe_output_component")
            current = child
        _validate_leaf(current, components[-1], replace=replace)
        parent_fd = opened.pop()
    except SafeOutputError as exc:
        primary = exc
    except (NotImplementedError, TypeError) as exc:
        primary = SafeOutputError("unsupported_safe_output")
        primary.__cause__ = exc
    except OSError as exc:
        primary = SafeOutputError("invalid_output_root", status=exc.errno)
        primary.__cause__ = exc

    cleanup = _close_descriptors(opened)
    if primary is not None:
        if cleanup is not None:
            primary.add_note(f"secondary safe-output cleanup failure: {cleanup}")
        raise primary
    if cleanup is not None:
        parent_cleanup = _close_descriptors([parent_fd])
        if parent_cleanup is not None:
            cleanup.add_note(
                f"secondary safe-output cleanup failure: {parent_cleanup}"
            )
        raise cleanup
    return _PosixReservation(parent_fd, components[-1], replace=replace)
