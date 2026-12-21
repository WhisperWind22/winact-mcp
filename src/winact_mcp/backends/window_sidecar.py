"""Resolve and run the WGC helper without enabling the global native backend."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from importlib import import_module, resources
import json
from pathlib import Path
import re
import stat
import subprocess
import sys
from typing import Any

from winact_mcp.extensions.native.sidecar import (
    NativeSidecarClient,
    NativeSidecarConfig,
    NativeSidecarFrame,
    resolve_sidecar_executable,
)

_HELPER = 'winact-native.exe'
_TRUSTED_OWNERS = {'S-1-5-18', 'S-1-5-32-544'}  # SYSTEM, Administrators
# Write data/append/EA/attributes, delete child/object, WRITE_DAC/OWNER, MAXIMUM_ALLOWED,
# GENERIC_ALL/WRITE. The installer grants ordinary users only read/execute.
_MUTATING_ACCESS = 0x000D0156 | 0x52000000


def _bundle_opted_in() -> bool:
    try:
        stamp = resources.files('winact_mcp.data').joinpath('deployment-build.json')
        return json.loads(stamp.read_text(encoding='utf-8')).get('native_window_capture') is True
    except (OSError, TypeError, ValueError, AttributeError):
        return False


def _program_files() -> Path:
    shell = import_module('win32com.shell.shell')
    return Path(shell.SHGetFolderPath(0, 0x0026, 0, 0))  # CSIDL_PROGRAM_FILES


def _protected(path: Path) -> bool:
    security = import_module('win32security')
    descriptor = security.GetNamedSecurityInfo(
        str(path), security.SE_FILE_OBJECT,
        security.OWNER_SECURITY_INFORMATION | security.DACL_SECURITY_INFORMATION,
    )
    sid = security.ConvertSidToStringSid
    if sid(descriptor.GetSecurityDescriptorOwner()) not in _TRUSTED_OWNERS:
        return False
    if not descriptor.GetSecurityDescriptorControl()[0] & 0x1000:  # SE_DACL_PROTECTED
        return False
    acl = descriptor.GetSecurityDescriptorDacl()
    if acl is None:
        return False
    for index in range(acl.GetAceCount()):
        (kind, _), mask, principal = acl.GetAce(index)
        if kind == security.ACCESS_DENIED_ACE_TYPE:
            continue
        if kind != security.ACCESS_ALLOWED_ACE_TYPE or (
            mask & _MUTATING_ACCESS and sid(principal) not in _TRUSTED_OWNERS
        ):
            return False
    return True


def _installed_helper(
    executable: Path, program_files: Path, protected: Callable[[Path], bool] = _protected,
) -> Path | None:
    base = program_files / 'WinAct'
    version_dir = executable.parent
    if (not program_files.is_absolute() or executable.name.casefold() != 'winact.exe'
            or version_dir.parent != base or not re.fullmatch(r'\d+\.\d+\.\d+-[0-9a-f]{8}', version_dir.name)):
        return None
    helper = version_dir / _HELPER
    # Compare the lexical and resolved paths and also reject reparse points that
    # resolve back inside the bundle. Only the installer's immutable layout qualifies.
    for path in (base, version_dir, executable, helper):
        info = path.lstat()
        if (stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & 0x400
                or (stat.S_ISREG(info.st_mode) and info.st_nlink != 1)
                or path.resolve(strict=True) != path or not protected(path)):
            return None
    return helper if helper.is_file() else None


def _helper_path(config: Mapping[str, Any]) -> Path | None:
    if getattr(sys, 'frozen', False):
        executable = Path(sys.executable)
        program_files = _program_files()
        if executable.is_relative_to(program_files / 'WinAct'):
            # Installed launchers can only use their own explicitly opted-in bundle.
            return _installed_helper(executable, program_files) if _bundle_opted_in() else None
    native = NativeSidecarConfig.from_mapping(config)
    return resolve_sidecar_executable(native) if native.enabled else None


def capture_wgc(hwnd: int, config: Mapping[str, Any]) -> NativeSidecarFrame:
    """Read one fresh HWND frame; no cached session or desktop fallback."""
    try:
        helper = _helper_path(config)
    except Exception:
        raise RuntimeError('window_sidecar_unavailable') from None
    if helper is None:
        raise RuntimeError('window_sidecar_unavailable')

    def spawn(args: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        return subprocess.Popen(args, **kwargs, cwd=helper.parent, executable=str(helper),
                                creationflags=0x08000000)  # CREATE_NO_WINDOW

    # Each target gets a fresh capture item and frame pool, never a stale frame
    # from an earlier request (including from an earlier occupant of the HWND).
    client = NativeSidecarClient(NativeSidecarConfig(startup_timeout=2.5), helper, popen=spawn)
    try:
        client.start()
        return client.capture({'hwnd': hwnd}, backend='wgc')
    finally:
        client.close()
