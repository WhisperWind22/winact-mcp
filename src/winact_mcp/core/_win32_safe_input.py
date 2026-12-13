"""Strict Windows handle-relative backend for bounded safe-input reads."""

from __future__ import annotations

from pathlib import Path
from typing import Protocol

from winact_mcp.core._win32_safe_output import _CtypesWindowsApi
from winact_mcp.core.safe_input import SafeInputError
from winact_mcp.core.safe_output import SafeOutputError


class _WindowsReadApiProtocol(Protocol):
    def open_root(self, path: Path) -> object: ...

    def validate_local_filesystem(self, handle: object, path: Path) -> None: ...

    def open_directory(self, parent: object, name: str) -> object: ...

    def inspect(self, handle: object) -> tuple[bool, bool]: ...

    def open_read_leaf(self, parent: object, name: str) -> object: ...

    def inspect_leaf(self, handle: object) -> tuple[bool, bool]: ...

    def file_size(self, handle: object) -> int: ...

    def read_bounded(self, handle: object, max_bytes: int) -> bytes: ...

    def close(self, handle: object) -> None: ...


class _CtypesWindowsReadApi(_CtypesWindowsApi):
    """Read-capable specialization of the lazy shared Windows API binding."""


def _error_status(error: BaseException) -> int | None:
    winerror = getattr(error, "winerror", None)
    if isinstance(winerror, int):
        return winerror
    errno_value = getattr(error, "errno", None)
    return errno_value if isinstance(errno_value, int) else None


def _inspection_result(result: object) -> tuple[bool, bool]:
    if (
        not isinstance(result, tuple)
        or len(result) != 2
        or type(result[0]) is not bool
        or type(result[1]) is not bool
    ):
        raise SafeInputError("unsupported_safe_input")
    return result


def _close_all(
    api: _WindowsReadApiProtocol,
    handles: list[object],
    primary: BaseException | None,
) -> None:
    cleanup: SafeInputError | None = None
    while handles:
        handle = handles.pop()
        try:
            api.close(handle)
        except Exception as exc:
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


def _map_output_error(error: SafeOutputError) -> SafeInputError:
    reason = {
        "unsupported_safe_output": "unsupported_safe_input",
        "unsupported_output_root": "unsupported_input_root",
    }.get(error.reason, "input_read_failed")
    return SafeInputError(reason, status=error.status)


def read_windows_file(
    root: Path,
    components: tuple[str, ...],
    *,
    max_bytes: int,
    api: _WindowsReadApiProtocol | None = None,
) -> tuple[bytes, int]:
    try:
        selected_api = api if api is not None else _CtypesWindowsReadApi()
    except SafeOutputError as exc:
        raise _map_output_error(exc) from exc
    except Exception as exc:
        raise SafeInputError(
            "unsupported_safe_input", status=_error_status(exc)
        ) from exc
    handles: list[object] = []
    primary: BaseException | None = None
    try:
        current = selected_api.open_root(root)
        handles.append(current)
        selected_api.validate_local_filesystem(current, root)
        is_directory, is_reparse = _inspection_result(selected_api.inspect(current))
        if not is_directory or is_reparse:
            raise SafeInputError("unsafe_input_root")

        for component in components[:-1]:
            try:
                current = selected_api.open_directory(current, component)
            except FileNotFoundError as exc:
                raise SafeInputError("input_not_found", status=_error_status(exc)) from exc
            except OSError as exc:
                raise SafeInputError(
                    "unsafe_input_component", status=_error_status(exc)
                ) from exc
            handles.append(current)
            is_directory, is_reparse = _inspection_result(
                selected_api.inspect(current)
            )
            if not is_directory or is_reparse:
                raise SafeInputError("unsafe_input_component")

        try:
            leaf = selected_api.open_read_leaf(current, components[-1])
        except FileNotFoundError as exc:
            raise SafeInputError("input_not_found", status=_error_status(exc)) from exc
        except OSError as exc:
            reason = "not_file" if _error_status(exc) == 267 else "input_read_failed"
            raise SafeInputError(reason, status=_error_status(exc)) from exc
        handles.append(leaf)
        is_regular, is_reparse = _inspection_result(selected_api.inspect_leaf(leaf))
        if is_reparse:
            raise SafeInputError("unsafe_input_leaf")
        if not is_regular:
            raise SafeInputError("not_file")
        stat_size = int(selected_api.file_size(leaf))
        if stat_size > max_bytes:
            raise SafeInputError("too_large", observed_bytes=stat_size)
        data = selected_api.read_bounded(leaf, max_bytes)
        if len(data) > max_bytes:
            raise SafeInputError("too_large", observed_bytes=len(data))
        return data, stat_size
    except BaseException as caught:
        if isinstance(caught, SafeOutputError):
            primary = _map_output_error(caught)
            raise primary from caught
        primary = caught
        if isinstance(caught, SafeInputError) or not isinstance(caught, Exception):
            raise
        raise SafeInputError(
            "input_read_failed", status=_error_status(caught)
        ) from caught
    finally:
        _close_all(selected_api, handles, primary)


__all__ = ["read_windows_file"]
