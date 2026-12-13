"""Handle-anchored, bounded regular-file reads below configured roots.

Configured root paths and their ancestor namespace are operator-trusted until
the backend acquires the root handle for each call.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath


class SafeInputError(RuntimeError):
    """Sanitized safe-input failure with stable machine-readable fields."""

    def __init__(
        self,
        reason: str,
        *,
        status: int | None = None,
        observed_bytes: int | None = None,
    ) -> None:
        self.reason = reason
        self.status = status
        self.observed_bytes = observed_bytes
        suffix = "" if status is None else f":{status}"
        super().__init__(f"{reason}{suffix}")


@dataclass(frozen=True)
class SafeRead:
    target_path: Path
    relative_path: str
    data: bytes
    stat_size: int


def _relative_components(relative_name: os.PathLike[str] | str) -> tuple[str, ...]:
    raw = os.fspath(relative_name)
    if not isinstance(raw, str) or not raw or "\x00" in raw or ":" in raw:
        raise SafeInputError("invalid_input_name")
    posix = PurePosixPath(raw)
    windows = PureWindowsPath(raw)
    if posix.is_absolute() or windows.is_absolute() or windows.drive or windows.root:
        raise SafeInputError("invalid_input_name")
    if "\\" in raw:
        raise SafeInputError("invalid_input_name")
    raw_components = raw.split("/")
    if any(part in {"", ".", ".."} for part in raw_components):
        raise SafeInputError("invalid_input_name")
    components = tuple(posix.parts)
    if not components:
        raise SafeInputError("invalid_input_name")
    return components


def _canonical_root(root: os.PathLike[str] | str) -> Path:
    try:
        canonical = Path(root).resolve(strict=True)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise SafeInputError("invalid_input_root") from exc
    if not canonical.is_dir():
        raise SafeInputError("invalid_input_root")
    return canonical


def _read(root: Path, components: tuple[str, ...], max_bytes: int) -> tuple[bytes, int]:
    if max_bytes < 0:
        raise SafeInputError("invalid_input_limit")
    if os.name == "posix":
        from winact_mcp.core._safe_input_posix import read_posix_file

        return read_posix_file(root, components, max_bytes=max_bytes)
    if os.name == "nt":
        from winact_mcp.core._win32_safe_input import read_windows_file

        return read_windows_file(root, components, max_bytes=max_bytes)
    raise SafeInputError("unsupported_safe_input")


def read_relative_file(
    root: os.PathLike[str] | str,
    relative_name: os.PathLike[str] | str,
    *,
    max_bytes: int,
) -> SafeRead:
    """Read one regular file relative to a retained allowed-root handle."""
    components = _relative_components(relative_name)
    canonical_root = _canonical_root(root)
    data, stat_size = _read(canonical_root, components, int(max_bytes))
    return SafeRead(
        target_path=canonical_root.joinpath(*components),
        relative_path=PurePosixPath(*components).as_posix(),
        data=data,
        stat_size=stat_size,
    )


def _lexical_absolute(path: os.PathLike[str] | str) -> Path:
    raw = os.fspath(path)
    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise SafeInputError("invalid_input_path")
    if raw.startswith(("\\\\", "//", "\\?\\", "\\.\\")):
        raise SafeInputError("invalid_input_path")
    try:
        return Path(os.path.abspath(os.path.expanduser(raw)))
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        raise SafeInputError("invalid_input_path") from exc


def read_absolute_file(
    roots: Sequence[os.PathLike[str] | str],
    absolute_target: os.PathLike[str] | str,
    *,
    max_bytes: int,
) -> SafeRead:
    """Read an absolute/working-directory path under one configured root."""
    target = _lexical_absolute(absolute_target)
    for configured_root in roots:
        canonical_root = _canonical_root(configured_root)
        try:
            relative = target.relative_to(canonical_root)
        except ValueError:
            continue
        if not relative.parts:
            raise SafeInputError("not_file")
        try:
            components = _relative_components(relative.as_posix())
        except SafeInputError as exc:
            raise SafeInputError("invalid_input_path") from exc
        data, stat_size = _read(canonical_root, components, int(max_bytes))
        return SafeRead(
            target_path=canonical_root.joinpath(*components),
            relative_path=PurePosixPath(*components).as_posix(),
            data=data,
            stat_size=stat_size,
        )
    raise SafeInputError("input_path_not_allowed")


__all__ = [
    "SafeInputError",
    "SafeRead",
    "read_absolute_file",
    "read_relative_file",
]
