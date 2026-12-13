"""Prepared, handle-anchored file output reservations.

The destination path exposed by this module is metadata only.  Content is
always staged and committed by the platform backend relative to a retained
directory descriptor or handle.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Protocol


class OutputMode(str, Enum):
    CREATE_NEW = "create_new"
    UPSERT_REGULAR = "upsert_regular"


class SafeOutputError(RuntimeError):
    """A sanitized, stable safe-output failure.

    ``published`` is true only when the destination directory entry was
    committed before a later cleanup failure.
    """

    def __init__(
        self,
        reason: str,
        *,
        status: int | None = None,
        published: bool = False,
    ) -> None:
        self.reason = reason
        self.status = status
        self.published = published
        suffix = "" if status is None else f":{status}"
        super().__init__(f"{reason}{suffix}")


@dataclass(frozen=True)
class OutputCommit:
    target_path: Path
    bytes_written: int


class _ReservationBackend(Protocol):
    def commit_bytes(self, payload: bytes | bytearray | memoryview) -> int: ...

    def abort(self) -> None: ...


class PreparedOutput:
    """A one-shot output reservation retaining an authoritative parent."""

    __slots__ = ("target_path", "_backend", "_closed")

    def __init__(self, target_path: Path, backend: _ReservationBackend) -> None:
        self.target_path = target_path
        self._backend = backend
        self._closed = False

    def commit_bytes(self, payload: bytes | bytearray | memoryview) -> OutputCommit:
        if self._closed:
            raise SafeOutputError("reservation_closed")
        self._closed = True
        try:
            size = self._backend.commit_bytes(payload)
        except BaseException as caught:
            primary = _sanitize_backend_error(caught, "output_commit_failed")
            self._finalize(primary)
            if primary is caught:
                raise
            raise primary from caught
        self._finalize(None)
        return OutputCommit(target_path=self.target_path, bytes_written=size)

    def _finalize(self, primary: BaseException | None) -> None:
        try:
            self._backend.abort()
        except BaseException as caught:
            cleanup = _sanitize_backend_error(caught, "output_cleanup_failed")
            if primary is not None:
                _add_cleanup_note(primary, cleanup)
                return
            if cleanup is caught:
                raise
            raise cleanup from caught

    def abort(self) -> None:
        if not self._closed:
            self._closed = True
            self._finalize(None)

    def __enter__(self) -> PreparedOutput:
        if self._closed:
            raise SafeOutputError("reservation_closed")
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if self._closed:
            return
        self._closed = True
        self._finalize(exc if isinstance(exc, BaseException) else None)


def _error_status(error: BaseException) -> int | None:
    winerror = getattr(error, "winerror", None)
    if isinstance(winerror, int):
        return winerror
    errno = getattr(error, "errno", None)
    return errno if isinstance(errno, int) else None


def _sanitize_backend_error(
    error: BaseException, fallback_reason: str
) -> BaseException:
    if isinstance(error, SafeOutputError) or not isinstance(error, Exception):
        return error
    return SafeOutputError(fallback_reason, status=_error_status(error))


def _add_cleanup_note(primary: BaseException, cleanup: BaseException) -> None:
    primary.add_note(f"secondary safe-output cleanup failure: {cleanup}")


def _coerce_mode(mode: OutputMode) -> OutputMode:
    if not isinstance(mode, OutputMode):
        raise SafeOutputError("invalid_output_mode")
    return mode


def _relative_components(relative_name: os.PathLike[str] | str) -> tuple[str, ...]:
    raw = os.fspath(relative_name)
    if not isinstance(raw, str) or not raw or "\x00" in raw or ":" in raw:
        raise SafeOutputError("invalid_output_name")
    posix = PurePosixPath(raw)
    windows = PureWindowsPath(raw)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        raise SafeOutputError("invalid_output_name")
    if "\\" in raw:
        raise SafeOutputError("invalid_output_name")
    raw_components = raw.split("/")
    if any(part in {"", ".", ".."} for part in raw_components):
        raise SafeOutputError("invalid_output_name")
    components = tuple(posix.parts)
    if not components:
        raise SafeOutputError("invalid_output_name")
    return components


def _canonical_root(root: os.PathLike[str] | str) -> Path:
    try:
        canonical = Path(root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise SafeOutputError("invalid_output_root") from exc
    if not canonical.is_dir():
        raise SafeOutputError("invalid_output_root")
    return canonical


def _prepare(
    root: Path,
    components: tuple[str, ...],
    target_path: Path,
    mode: OutputMode,
) -> PreparedOutput:
    replace = mode is OutputMode.UPSERT_REGULAR
    backend: _ReservationBackend
    if os.name == "posix":
        from winact_mcp.core._safe_output_posix import prepare_posix_output

        backend = prepare_posix_output(root, components, replace=replace)
    elif os.name == "nt":
        from winact_mcp.core._win32_safe_output import prepare_windows_output

        backend = prepare_windows_output(root, components, replace=replace)
    else:
        raise SafeOutputError("unsupported_safe_output")
    return PreparedOutput(target_path, backend)


def prepare_relative_output(
    root: os.PathLike[str] | str,
    relative_name: os.PathLike[str] | str,
    mode: OutputMode,
) -> PreparedOutput:
    """Prepare an output below ``root`` without following path components."""
    selected_mode = _coerce_mode(mode)
    components = _relative_components(relative_name)
    canonical_root = _canonical_root(root)
    target = canonical_root.joinpath(*components)
    return _prepare(canonical_root, components, target, selected_mode)


def prepare_absolute_output(
    roots: list[os.PathLike[str] | str] | tuple[os.PathLike[str] | str, ...],
    absolute_target: os.PathLike[str] | str,
    mode: OutputMode,
) -> PreparedOutput:
    """Prepare an absolute target under one of the configured roots."""
    selected_mode = _coerce_mode(mode)
    target = Path(absolute_target)
    raw_target = os.fspath(absolute_target)
    windows_target = PureWindowsPath(raw_target)
    if (
        not target.is_absolute()
        or windows_target.drive and not windows_target.root
        or raw_target.startswith(("\\\\", "//", "\\?\\", "\\.\\"))
        or "\x00" in raw_target
    ):
        raise SafeOutputError("invalid_output_path")

    for configured_root in roots:
        raw_root = Path(configured_root).absolute()
        try:
            relative = target.relative_to(raw_root)
        except ValueError:
            continue
        try:
            components = _relative_components(relative)
            canonical_root = _canonical_root(configured_root)
        except SafeOutputError:
            raise
        metadata_target = canonical_root.joinpath(*components)
        return _prepare(canonical_root, components, metadata_target, selected_mode)
    raise SafeOutputError("output_path_not_allowed")


__all__ = [
    "OutputCommit",
    "OutputMode",
    "PreparedOutput",
    "SafeOutputError",
    "prepare_absolute_output",
    "prepare_relative_output",
]
