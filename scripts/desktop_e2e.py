"""Serial, fail-closed Windows-host evidence supervisor.

This is deliberately test infrastructure.  It never changes production server
configuration or uses in-process application objects as installed-wheel proof.
All OS and protocol material is reduced to the closed Phase 5 evidence models
before report construction.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
import ctypes
from ctypes import wintypes
import importlib
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from typing import Protocol
from urllib.parse import urlsplit, urlunsplit
import venv

# The checked-in runner is intentionally test infrastructure, not a package
# entry point.  Direct invocation still needs the repository test models.
if __package__ in {None, ""}:
    _REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
    for _IMPORT_ROOT in (_REPOSITORY_ROOT, _REPOSITORY_ROOT / "src"):
        _IMPORT_ROOT_TEXT = str(_IMPORT_ROOT)
        if _IMPORT_ROOT_TEXT not in sys.path:
            sys.path.insert(0, _IMPORT_ROOT_TEXT)

from tests.desktop_e2e.models import (
    CleanupAudit,
    DesktopE2EReport,
    DiffEntry,
    HostPreflight,
    HostStateProfile,
    NormalizedObservation,
    ScenarioCorpus,
    ScenarioDefinition,
    ScenarioObservation,
    ScenarioRecord,
    ServerTargetIntegrityRelation,
    TERMINAL_OUTCOME_TAXONOMY_V1,
    TerminalOutcome,
    TerminalReasonV1,
    TerminalStatusV1,
    canonical_report_json,
    load_scenario_corpus,
    validate_installed_wheel_version,
    resolve_terminal_outcome,
    validate_final_report,
    validate_scoped_report,
)


DESKTOP_READOBJECTS = 0x0001
DESKTOP_SWITCHDESKTOP = 0x0100
_INPUT_DESKTOP_ACCESS = DESKTOP_READOBJECTS | DESKTOP_SWITCHDESKTOP
_UOI_NAME = 2
_WTS_CLIENT_PROTOCOL_TYPE = 16
_WTS_INFO_EX = 25
_WTS_CURRENT_SERVER_HANDLE = 0
_WTS_SESSION_UNAVAILABLE = 0xFFFFFFFF
_TEMP_LOCK_NAME = "windows-gui-mcp-desktop-e2e.lock"
_VALIDATION_ARTIFACT_FILENAME = "phase-05-windows-host-e2e.json"
_FIXTURE_OBSERVATION_REQUIREMENTS: Mapping[str, Mapping[str, object]] = {
    "transport_discovery": {"foreground": "fixture", "target": "primary"},
    "click_target": {
        "foreground": "fixture",
        "target": "primary",
        "coordinate": "grid",
        "toggle": "on",
    },
    "drag_target": {"foreground": "fixture", "target": "other", "coordinate": "grid"},
    "unicode_bmp": {
        "foreground": "fixture",
        "text_length": 1,
        "text_hash": "559aead08264d579",  # pragma: allowlist secret -- SHA-256 prefix of fixture text A.
    },
    "unicode_supplementary": {
        "foreground": "fixture",
        "text_length": 1,
        "text_hash": "f0443a342c5ef547",  # pragma: allowlist secret -- SHA-256 prefix of fixture emoji.
    },
    "uia_structure": {"foreground": "fixture", "uia": "structural"},
    "capture_metadata": {"foreground": "fixture", "capture": "dimensions"},
    "clipboard_lifecycle": {
        "foreground": "fixture",
        "text_length": 0,
        "text_hash": "empty",
    },
    "sidecar_reset": {"foreground": "fixture", "capture": "dimensions"},
    "coordinate_target": {"foreground": "fixture", "coordinate": "grid"},
    "topology_generation": {"foreground": "fixture", "topology": "stable"},
    "state_classification": {
        "foreground": "fixture",
        "target_integrity": "normal",
    },
    "integrity_classification": {
        "foreground": "fixture",
        "target_integrity": "elevated",
    },
    "desktop_state": {"foreground": "fixture"},
    "rdp_delivery": {"foreground": "fixture"},
    "session_state": {"foreground": "fixture"},
    "recovery_cleanup": {"foreground": "fixture", "target": "primary"},
}
_RUNNER_FAULT_SCENARIOS: Mapping[str, tuple[str, str]] = {
    "sidecar-timeout-reset": ("sidecar_timeout_reset", "sidecar-timeout"),
    "recovery-injected-failure": ("partial_input", "partial-input"),
}


class DesktopApi(Protocol):
    """Minimal native boundary; handles never leave this protocol."""

    def open_input_desktop(self, access: int) -> object: ...

    def desktop_name(self, handle: object) -> str: ...

    def close_desktop(self, handle: object) -> None: ...


class ChildProcess(Protocol):
    """The bounded child disposal operations used for all host children."""

    def close_streams(self) -> None: ...

    def wait(self, timeout: float) -> bool: ...

    def terminate(self) -> None: ...

    def terminate_tree(self) -> bool: ...

    def kill(self) -> None: ...


@dataclass(frozen=True, slots=True)
class InstalledWheel:
    """Only the safe installed command and exact distribution version."""

    root: Path
    python: Path
    command: Path
    version: str


@dataclass(frozen=True, slots=True)
class HostRunResult:
    """No-report preflight result used when launch is forbidden."""

    preflight: HostPreflight
    outcome: TerminalOutcome
    comparison_state: str = "not_compared"


class FixtureController(Protocol):
    """The runner's opaque-token fixture boundary; values never reach reports."""

    def reset(self, scenario_id: str) -> str: ...

    def ready(self, scenario_id: str) -> bool: ...

    def matches(self, scenario_id: str, expected: str) -> bool: ...

    def recover(self, scenario_id: str) -> str: ...


class CleanupController(Protocol):
    """Owner-only cleanup boundary used by one serial matrix process."""

    def release_owner(self, owner: str) -> None: ...

    def snapshot(self) -> CleanupAudit: ...

    def reset_sidecar(self) -> bool: ...


class ScenarioAdapter(Protocol):
    """The public adapter keeps MCP envelopes inside the transport layer."""

    def observe(
        self,
        scenario_id: str,
        *,
        tool_name: str,
        arguments: Mapping[str, object],
    ) -> ScenarioObservation: ...


@dataclass(frozen=True, slots=True)
class MatrixRuntime:
    """Injected host capabilities for one installed-wheel matrix execution."""

    fixture: FixtureController
    cleanup: CleanupController
    adapter_factory: Callable[[str], ScenarioAdapter]
    profile_probe: Callable[[HostStateProfile], HostPreflight]
    topology_operator_approved: bool = False
    owner_factory: Callable[[], str] = lambda: secrets.token_urlsafe(24)
    before_scenario: Callable[[str, str], bool] | None = None
    record_preflight: Callable[[str, str, HostPreflight, bool], bool] | None = None
    require_public_server: bool = True
    require_legacy_oracle: bool = True


_RUNNER_EVIDENCE_CAPABILITY = object()


class _RunnerEvidenceAttestation:
    """Opaque, non-serializable proof minted only by a completed runner session."""

    __slots__ = ("_capability",)

    def __init__(self, capability: object) -> None:
        if capability is not _RUNNER_EVIDENCE_CAPABILITY:
            raise ValueError("runner_evidence_attestation_invalid")
        self._capability = capability


def _require_runner_evidence_attestation(
    attestation: object | None,
) -> _RunnerEvidenceAttestation:
    if (
        not isinstance(attestation, _RunnerEvidenceAttestation)
        or attestation._capability is not _RUNNER_EVIDENCE_CAPABILITY
    ):
        raise ValueError("runner_evidence_attestation_required")
    return attestation


@dataclass(frozen=True, slots=True)
class MatrixScenarioResult:
    """Persistable matrix row with only taxonomy-safe evidence fields."""

    scenario_id: str
    transport: str
    status: TerminalStatusV1
    reason: TerminalReasonV1
    preflight: HostPreflight
    observation: ScenarioObservation
    cleanup: CleanupAudit


NormalizedPairFactory = Callable[
    [ScenarioDefinition, MatrixScenarioResult, MatrixScenarioResult],
    tuple[Mapping[str, object], Mapping[str, object]],
]


@dataclass(frozen=True, slots=True)
class HostMatrixConfig:
    """Host-local runtime seams required to execute a real serial matrix."""

    corpus_path: Path
    installed_wheel_version: str
    public_runtime: MatrixRuntime
    legacy_runtime: MatrixRuntime | None = None
    normalized_pair_factory: NormalizedPairFactory | None = None


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
    except ValueError:
        return False
    return True


def ensure_loopback_url(value: str) -> str:
    """Accept a literal loopback HTTP endpoint without retaining derived data."""

    parsed = urlsplit(value)
    if (
        parsed.scheme != "http"
        or parsed.username is not None
        or parsed.password is not None
        or parsed.hostname not in {"127.0.0.1", "::1"}
        or parsed.port is None
        or parsed.fragment
    ):
        raise ValueError("endpoint_not_loopback")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, ""))


def ensure_external_report_root(
    path: Path, *, temporary_root: Path | None = None
) -> Path:
    """Create a fresh report root only beneath an explicitly external temp root."""

    root = (temporary_root or Path(tempfile.gettempdir())).resolve()
    candidate = path.resolve()
    if candidate == root or not _is_within(candidate, root):
        raise ValueError("report_root_unsafe")
    candidate.mkdir(parents=True, exist_ok=True)
    if any(candidate.iterdir()):
        raise ValueError("report_root_unsafe")
    return candidate


def _approved_artifact_path() -> Path:
    """Return the sole in-repository destination for promoted Phase 5 evidence."""

    repository_root = Path(__file__).resolve().parents[1]
    artifact_parent = repository_root / "artifacts"
    artifact_root = artifact_parent / "validation"
    resolved_root = artifact_root.resolve()
    if (
        artifact_parent.is_symlink()
        or artifact_root.is_symlink()
        or not _is_within(resolved_root, repository_root)
    ):
        raise ValueError("artifact_root_unsafe")
    return resolved_root / _VALIDATION_ARTIFACT_FILENAME


class HostRunLock:
    """A single external temporary lock guarding all GUI focus-sensitive work."""

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or (Path(tempfile.gettempdir()) / _TEMP_LOCK_NAME)
        self._fd: int | None = None

    def acquire(self) -> None:
        if self._fd is not None:
            raise ValueError("host_run_locked")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._fd = os.open(
                str(self.path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600
            )
        except FileExistsError as exc:
            raise ValueError("host_run_locked") from exc

    def release(self) -> None:
        fd = self._fd
        self._fd = None
        if fd is not None:
            os.close(fd)
            try:
                self.path.unlink()
            except FileNotFoundError:
                pass

    def __enter__(self) -> HostRunLock:
        self.acquire()
        return self

    def __exit__(self, _type: object, _value: object, _traceback: object) -> None:
        self.release()


class _WindowsDesktopApi:
    """Transient ctypes wrapper for the active input desktop only."""

    def __init__(self) -> None:
        win_dll = getattr(ctypes, "WinDLL")
        user32 = win_dll("user32", use_last_error=True)
        self._open = user32.OpenInputDesktop
        self._open.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        self._open.restype = wintypes.HANDLE
        self._information = user32.GetUserObjectInformationW
        self._information.argtypes = (
            wintypes.HANDLE,
            wintypes.INT,
            wintypes.LPVOID,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        self._information.restype = wintypes.BOOL
        self._close = user32.CloseDesktop
        self._close.argtypes = (wintypes.HANDLE,)
        self._close.restype = wintypes.BOOL

    def open_input_desktop(self, access: int) -> object:
        handle = self._open(0, False, access)
        if not handle:
            raise OSError("input_desktop_unavailable")
        return handle

    def desktop_name(self, handle: object) -> str:
        needed = wintypes.DWORD(0)
        self._information(handle, _UOI_NAME, None, 0, ctypes.byref(needed))
        if needed.value <= 0:
            raise OSError("input_desktop_unavailable")
        buffer = ctypes.create_unicode_buffer(needed.value)
        if not self._information(
            handle,
            _UOI_NAME,
            buffer,
            ctypes.sizeof(buffer),
            ctypes.byref(needed),
        ):
            raise OSError("input_desktop_unavailable")
        return str(buffer.value)

    def close_desktop(self, handle: object) -> None:
        self._close(handle)


class _WtsInfoExLevel1Prefix(ctypes.Structure):
    _fields_ = (
        ("session_id", wintypes.DWORD),
        ("session_state", wintypes.DWORD),
        ("session_flags", wintypes.LONG),
    )


class _WtsInfoExData(ctypes.Union):
    _fields_ = (
        ("level1", _WtsInfoExLevel1Prefix),
        ("alignment", ctypes.c_longlong),
    )


class _WtsInfoEx(ctypes.Structure):
    _fields_ = (("level", wintypes.DWORD), ("data", _WtsInfoExData))


def _windows_process_session_id() -> int | None:
    """Read only the current process session ID for immediate classification."""

    try:
        win_dll = getattr(ctypes, "WinDLL")
        kernel32 = win_dll("kernel32", use_last_error=True)
        process_id_to_session = kernel32.ProcessIdToSessionId
        process_id_to_session.argtypes = (
            wintypes.DWORD,
            ctypes.POINTER(wintypes.DWORD),
        )
        process_id_to_session.restype = wintypes.BOOL
        session = wintypes.DWORD(_WTS_SESSION_UNAVAILABLE)
        if not process_id_to_session(
            kernel32.GetCurrentProcessId(), ctypes.byref(session)
        ):
            return None
        if session.value == _WTS_SESSION_UNAVAILABLE:
            return None
        return int(session.value)
    except (AttributeError, OSError):
        return None


def _classify_windows_session(session_id: int | None, protocol: int | None) -> str:
    if session_id in {None, 0} or protocol is None:
        return "noninteractive"
    return "rdp" if protocol != 0 else "console"


def _classify_wts_lock_state(
    level: int,
    current_session_id: int,
    reported_session_id: int,
    session_flags: int,
) -> str:
    if level != 1 or reported_session_id != current_session_id:
        return "unavailable"
    if session_flags == 0:
        return "locked"
    if session_flags == 1:
        return "unlocked"
    return "unavailable"


def _windows_session_class() -> str:
    """Classify WTS metadata without preserving an ID or client identity."""

    session_id = _windows_process_session_id()
    if session_id in {None, 0}:
        return "noninteractive"
    try:
        win_dll = getattr(ctypes, "WinDLL")
        wtsapi32 = win_dll("wtsapi32", use_last_error=True)
        query = wtsapi32.WTSQuerySessionInformationW
        query.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.LPWSTR),
            ctypes.POINTER(wintypes.DWORD),
        )
        query.restype = wintypes.BOOL
        release = wtsapi32.WTSFreeMemory
        release.argtypes = (wintypes.LPVOID,)
        release.restype = None
        payload = wintypes.LPWSTR()
        size = wintypes.DWORD(0)
        if not query(
            _WTS_CURRENT_SERVER_HANDLE,
            session_id,
            _WTS_CLIENT_PROTOCOL_TYPE,
            ctypes.byref(payload),
            ctypes.byref(size),
        ):
            return "noninteractive"
        try:
            if size.value < ctypes.sizeof(ctypes.c_ushort):
                return "noninteractive"
            protocol = ctypes.cast(
                payload, ctypes.POINTER(ctypes.c_ushort)
            ).contents.value
        finally:
            release(payload)
    except (AttributeError, OSError):
        return "noninteractive"
    return _classify_windows_session(session_id, int(protocol))


def _windows_session_lock_state() -> str:
    """Reduce the current WTS session flag to locked/unlocked/unavailable."""

    session_id = _windows_process_session_id()
    if session_id in {None, 0}:
        return "unavailable"
    try:
        win_dll = getattr(ctypes, "WinDLL")
        wtsapi32 = win_dll("wtsapi32", use_last_error=True)
        query = wtsapi32.WTSQuerySessionInformationW
        query.argtypes = (
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.DWORD,
            ctypes.POINTER(wintypes.LPVOID),
            ctypes.POINTER(wintypes.DWORD),
        )
        query.restype = wintypes.BOOL
        release = wtsapi32.WTSFreeMemory
        release.argtypes = (wintypes.LPVOID,)
        release.restype = None
        payload = wintypes.LPVOID()
        size = wintypes.DWORD(0)
        if not query(
            _WTS_CURRENT_SERVER_HANDLE,
            session_id,
            _WTS_INFO_EX,
            ctypes.byref(payload),
            ctypes.byref(size),
        ):
            return "unavailable"
        try:
            if not payload or size.value < ctypes.sizeof(_WtsInfoEx):
                return "unavailable"
            info = ctypes.cast(payload, ctypes.POINTER(_WtsInfoEx)).contents
            return _classify_wts_lock_state(
                int(info.level),
                session_id,
                int(info.data.level1.session_id),
                int(info.data.level1.session_flags),
            )
        finally:
            release(payload)
    except (AttributeError, OSError):
        return "unavailable"


def _input_desktop_class(desktop: DesktopApi) -> str:
    handle: object | None = None
    try:
        handle = desktop.open_input_desktop(_INPUT_DESKTOP_ACCESS)
        name = desktop.desktop_name(handle).casefold()
    except Exception:
        return "unavailable"
    finally:
        if handle is not None:
            try:
                desktop.close_desktop(handle)
            except Exception:
                pass
    if name == "default":
        return "available"
    if name in {"winlogon", "lock"}:
        return "locked"
    if name in {"secure", "consent"}:
        return "secure"
    return "unavailable"


def probe_windows_input_desktop(desktop_api: DesktopApi | None = None) -> str:
    """Probe only the active input desktop and return its closed safe class."""

    if os.name != "nt" and desktop_api is None:
        return "unavailable"
    return _input_desktop_class(desktop_api or _WindowsDesktopApi())


def safe_integrity_relation(server: str, target: str) -> str:
    """Reduce integrity classes without retaining token data or process facts."""

    ranks = {"normal": 1, "elevated": 2}
    server_rank = ranks.get(server)
    target_rank = ranks.get(target)
    if server_rank is None or target_rank is None:
        return ServerTargetIntegrityRelation.UNAVAILABLE.value
    if server_rank == target_rank:
        return ServerTargetIntegrityRelation.SAME_INTEGRITY.value
    if server_rank < target_rank:
        return ServerTargetIntegrityRelation.SERVER_LOWER_THAN_TARGET.value
    return ServerTargetIntegrityRelation.SERVER_HIGHER_THAN_TARGET.value


def probe_windows_host_state(
    *,
    platform_name: Callable[[], str] | None = None,
    desktop_api: DesktopApi | None = None,
    session_class: Callable[[], str] | None = None,
    session_lock_state: Callable[[], str] | None = None,
    fixture_foreground: Callable[[], bool] | None = None,
    fixture_integrity: Callable[[], str] | None = None,
    server_integrity: Callable[[], str] | None = None,
    public_server: str = "not_checked",
    legacy_oracle: str = "not_checked",
    declared_capability: str = "available",
    rdp_delivery: str | None = None,
) -> HostPreflight:
    """Build one fresh closed host profile; raw probe material never escapes."""

    platform = (platform_name or (lambda: os.name))().casefold()
    if platform not in {"windows", "nt"}:
        return HostPreflight(
            platform="not_windows",
            interactive_session="not_checked",
            input_desktop="not_checked",
            fixture="not_checked",
            public_server=public_server,
            legacy_oracle=legacy_oracle,
            rdp_delivery="not_checked",
            integrity_relation="not_checked",
            declared_capability=declared_capability,
            observed_profile=HostStateProfile.UNAVAILABLE.value,
            facts_consistency="consistent",
        )

    desktop_state = _input_desktop_class(desktop_api or _WindowsDesktopApi())
    try:
        session = (session_class or _windows_session_class)()
    except Exception:
        session = "unknown"
    if session not in {"console", "rdp", "noninteractive"}:
        session = "unknown"
    if session in {"console", "rdp"}:
        try:
            lock_state = (session_lock_state or _windows_session_lock_state)()
        except Exception:
            lock_state = "unavailable"
        if lock_state == "locked":
            desktop_state = "locked"
    interactive = "available" if session in {"console", "rdp"} else "unavailable"
    if session == "unknown":
        interactive = "unknown"
    elif desktop_state == "unavailable":
        interactive = "unavailable"
    try:
        foreground = bool((fixture_foreground or (lambda: False))())
    except Exception:
        foreground = False
    fixture = "available" if foreground else "unavailable"
    try:
        relation = safe_integrity_relation(
            (server_integrity or (lambda: "unavailable"))(),
            (fixture_integrity or (lambda: "unavailable"))(),
        )
        target_integrity = (fixture_integrity or (lambda: "unavailable"))()
    except Exception:
        relation = ServerTargetIntegrityRelation.UNAVAILABLE.value
        target_integrity = "unavailable"
    if interactive == "unavailable":
        profile = HostStateProfile.UNAVAILABLE.value
    elif desktop_state in {"locked", "secure"}:
        profile = HostStateProfile.LOCKED.value
    elif session == "rdp":
        profile = HostStateProfile.RDP.value
    elif target_integrity == "elevated":
        profile = HostStateProfile.ELEVATED.value
    else:
        profile = HostStateProfile.NORMAL.value
    consistency = "consistent"
    if interactive == "unknown":
        consistency = "unknown"
    elif fixture == "available" and desktop_state != "available":
        consistency = "conflict"
    return HostPreflight(
        platform="windows",
        interactive_session=interactive,
        input_desktop=desktop_state,
        fixture=fixture,
        public_server=public_server,
        legacy_oracle=legacy_oracle,
        rdp_delivery=rdp_delivery or ("available" if session == "rdp" else "not_rdp"),
        integrity_relation=relation,
        declared_capability=declared_capability,
        observed_profile=profile,
        facts_consistency=consistency,
    )


def run_host_preflight(
    *,
    requested_profile: HostStateProfile,
    **probe_kwargs: object,
) -> HostRunResult:
    """Resolve a fresh platform/desktop result before any child can start."""

    require_public_server = probe_kwargs.pop("require_public_server", True)
    require_legacy_oracle = probe_kwargs.pop("require_legacy_oracle", True)
    if not isinstance(require_public_server, bool) or not isinstance(
        require_legacy_oracle, bool
    ):
        raise ValueError("terminal_requirement_flags")
    preflight = probe_windows_host_state(**probe_kwargs)  # type: ignore[arg-type]
    observation = ScenarioObservation(
        scenario_id="state-unavailable",
        delivery="not_started",
        schema_contract="not_applicable",
        fixture_observation="not_applicable",
        product_behavior="not_applicable",
        comparison="not_applicable",
    )
    cleanup = CleanupAudit(
        held_keys=0,
        held_buttons=0,
        active_leases=0,
        sidecar_live=False,
        sidecar_quarantined=False,
        fixture_reset="completed",
    )
    return HostRunResult(
        preflight=preflight,
        outcome=resolve_terminal_outcome(
            preflight,
            observation,
            cleanup,
            requested_profile=requested_profile,
            require_public_server=require_public_server,
            require_legacy_oracle=require_legacy_oracle,
        ),
    )


def run_public(
    *,
    requested_profile: HostStateProfile,
    transport: str,
    report_root: Path,
    public_endpoint: str,
    fixture_endpoint: str,
    legacy_endpoint: str | None = None,
    lock_path: Path | None = None,
    **probe_kwargs: object,
) -> HostRunResult:
    """Run the no-delivery public preflight under all serial ingress guards.

    This intentionally returns before any child start when the current host has
    no Windows input desktop.  A Windows procedure injects its fresh fixture and
    installed-wheel launchers only after this result permits that next phase.
    """

    if transport not in {"streamable_http", "sse"}:
        raise ValueError("transport_invalid")
    ensure_external_report_root(report_root)
    ensure_loopback_url(public_endpoint)
    ensure_loopback_url(fixture_endpoint)
    if legacy_endpoint is not None:
        ensure_loopback_url(legacy_endpoint)
    with HostRunLock(lock_path):
        return run_host_preflight(
            requested_profile=requested_profile,
            require_legacy_oracle=False,
            public_server="available",
            legacy_oracle="available" if legacy_endpoint is not None else "not_checked",
            **probe_kwargs,
        )


def run_legacy(
    *,
    requested_profile: HostStateProfile | str,
    transport: str,
    report_root: Path,
    fixture_endpoint: str,
    legacy_endpoint: str | None,
    lock_path: Path | None = None,
    **probe_kwargs: object,
) -> HostRunResult:
    """Guard a generic legacy-only preflight without discovering private state."""

    if transport not in {"streamable_http", "sse"}:
        raise ValueError("transport_invalid")
    ensure_external_report_root(report_root)
    ensure_loopback_url(fixture_endpoint)
    if legacy_endpoint is not None:
        ensure_loopback_url(legacy_endpoint)
    with HostRunLock(lock_path):
        return run_host_preflight(
            requested_profile=HostStateProfile(requested_profile),
            require_public_server=False,
            public_server="not_checked",
            legacy_oracle="available" if legacy_endpoint is not None else "unavailable",
            **probe_kwargs,
        )


def run_differential(
    *,
    requested_profile: HostStateProfile | str,
    transport: str,
    report_root: Path,
    public_endpoint: str,
    fixture_endpoint: str,
    legacy_endpoint: str | None,
    lock_path: Path | None = None,
    **probe_kwargs: object,
) -> HostRunResult:
    """Guard a paired run; absent oracle evidence remains ``not_compared``."""

    if transport not in {"streamable_http", "sse"}:
        raise ValueError("transport_invalid")
    ensure_external_report_root(report_root)
    ensure_loopback_url(public_endpoint)
    ensure_loopback_url(fixture_endpoint)
    if legacy_endpoint is not None:
        ensure_loopback_url(legacy_endpoint)
    with HostRunLock(lock_path):
        result = run_host_preflight(
            requested_profile=HostStateProfile(requested_profile),
            public_server="available",
            legacy_oracle="available" if legacy_endpoint is not None else "unavailable",
            **probe_kwargs,
        )
    return replace(result, comparison_state="not_compared")


def write_validated_report(
    report: DesktopE2EReport,
    *,
    report_root: Path,
    scenario_corpus: ScenarioCorpus,
    filename: str = "phase-05-windows-host-e2e.json",
    attestation: _RunnerEvidenceAttestation | None = None,
) -> Path:
    """Write canonical evidence only after the final strict report validator passes."""

    root = report_root.resolve()
    target = (root / filename).resolve()
    if not _is_within(target, root) or target.parent != root:
        raise ValueError("report_path_unsafe")
    _require_runner_evidence_attestation(attestation)
    validate_final_report(report, scenario_corpus=scenario_corpus)
    target.write_text(
        canonical_report_json(report, scenario_corpus=scenario_corpus), encoding="utf-8"
    )
    return target


def promote_validated_report(
    source: Path,
    *,
    artifact: Path,
    scenario_corpus: ScenarioCorpus,
    attestation: _RunnerEvidenceAttestation | None = None,
) -> None:
    """Promote only a freshly parsed and revalidated external report."""

    _require_runner_evidence_attestation(attestation)
    source_path = source.resolve()
    temporary_root = Path(tempfile.gettempdir()).resolve()
    if not _is_within(source_path, temporary_root):
        raise ValueError("report_source_unsafe")
    try:
        raw = json.loads(source_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("report_source_invalid") from exc
    validate_final_report(raw, scenario_corpus=scenario_corpus)
    artifact_path = _approved_artifact_path()
    if (
        artifact.name != _VALIDATION_ARTIFACT_FILENAME
        or artifact.resolve() != artifact_path
    ):
        raise ValueError("artifact_path_unsafe")
    artifact_path.parent.mkdir(parents=True, exist_ok=True)
    rendered = canonical_report_json(raw, scenario_corpus=scenario_corpus)
    fd, temporary_name = tempfile.mkstemp(
        prefix=f".{_VALIDATION_ARTIFACT_FILENAME}.",
        suffix=".tmp",
        dir=artifact_path.parent,
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(rendered)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, artifact_path)
    finally:
        try:
            temporary_path.unlink()
        except FileNotFoundError:
            pass


def audit_cleanup(
    input_status: Mapping[str, object],
    control_lease_status: Mapping[str, object],
    sidecar_status: Mapping[str, object],
    *,
    fixture_reset: str,
) -> CleanupAudit:
    """Reduce public cleanup surfaces to counts and closed sidecar facts only."""

    # This local import preserves the adapter -> runner import used by direct
    # test execution while keeping all unredacted transport parsing there.
    from tests.desktop_e2e.adapters import (
        call_control_lease_status,
        call_input_status,
        reduce_sidecar_status,
    )

    held_keys, held_buttons = call_input_status(input_status)
    active_leases = call_control_lease_status(control_lease_status)
    sidecar_live, sidecar_quarantined = reduce_sidecar_status(sidecar_status)
    if fixture_reset not in {"completed", "incomplete", "unknown"}:
        raise ValueError("cleanup_fixture_reset")
    return CleanupAudit(
        held_keys=held_keys,
        held_buttons=held_buttons,
        active_leases=active_leases,
        sidecar_live=sidecar_live,
        sidecar_quarantined=sidecar_quarantined,
        fixture_reset=fixture_reset,
    )


def _not_started_observation(scenario_id: str) -> ScenarioObservation:
    return ScenarioObservation(
        scenario_id=scenario_id,
        delivery="not_started",
        schema_contract="not_applicable",
        fixture_observation="not_applicable",
        product_behavior="not_applicable",
        comparison="not_applicable",
    )


def _unknown_preflight() -> HostPreflight:
    """Return a closed fact record when a fresh probe itself fails."""

    return HostPreflight(
        platform="unknown",
        interactive_session="unknown",
        input_desktop="unknown",
        fixture="unknown",
        public_server="unknown",
        legacy_oracle="not_checked",
        rdp_delivery="unknown",
        integrity_relation="unknown",
        declared_capability="unknown",
        observed_profile="unknown",
        facts_consistency="unknown",
    )


def _profile_contract_matches(
    preflight: HostPreflight, requested_profile: HostStateProfile
) -> bool:
    """Check only declared closed host facts after a fresh native probe."""

    if requested_profile is HostStateProfile.NORMAL:
        return (
            preflight.interactive_session == "available"
            and preflight.input_desktop == "available"
            and preflight.fixture == "available"
            and preflight.integrity_relation
            == ServerTargetIntegrityRelation.SAME_INTEGRITY.value
        )
    if requested_profile is HostStateProfile.ELEVATED:
        return (
            preflight.interactive_session == "available"
            and preflight.input_desktop == "available"
            and preflight.fixture == "available"
            and preflight.integrity_relation
            == ServerTargetIntegrityRelation.SERVER_LOWER_THAN_TARGET.value
        )
    if requested_profile is HostStateProfile.LOCKED:
        return (
            preflight.interactive_session == "available"
            and preflight.input_desktop == "locked"
        )
    if requested_profile is HostStateProfile.RDP:
        return (
            preflight.interactive_session == "available"
            and preflight.input_desktop == "available"
            and preflight.fixture == "available"
            and preflight.rdp_delivery in {"available", "unavailable"}
        )
    return (
        preflight.interactive_session == "unavailable"
        and preflight.input_desktop
        in {
            "unavailable",
            "not_checked",
        }
    )


def _scenario_preflight(
    scenario: ScenarioDefinition, runtime: MatrixRuntime
) -> HostPreflight:
    """Probe before every row; declared profile selects expectations, never outcomes."""

    try:
        preflight = runtime.profile_probe(scenario.requested_profile)
    except Exception:
        return _unknown_preflight()
    # The runner's synthetic timeout proves public exception mapping only. It
    # starts no native child, so cannot attest timeout/quarantine/reset lifecycle.
    if scenario.scenario_id == "sidecar-timeout-reset":
        preflight = replace(preflight, declared_capability="unavailable")
    if (
        "topology_change" in scenario.required_capabilities
        and not runtime.topology_operator_approved
    ):
        preflight = replace(preflight, declared_capability="unavailable")
    if preflight.facts_consistency != "unknown" and (
        preflight.observed_profile == scenario.requested_profile.value
        and not _profile_contract_matches(preflight, scenario.requested_profile)
    ):
        preflight = replace(preflight, facts_consistency="conflict")
    return preflight


def _preflight_allows_delivery(
    preflight: HostPreflight,
    requested_profile: HostStateProfile,
    *,
    require_public_server: bool,
    require_legacy_oracle: bool,
) -> bool:
    """Do not make a public call after a measured host/environment refusal."""

    return (
        preflight.platform == "windows"
        and preflight.interactive_session == "available"
        and preflight.input_desktop == "available"
        and preflight.fixture == "available"
        and (not require_public_server or preflight.public_server == "available")
        and (not require_legacy_oracle or preflight.legacy_oracle == "available")
        and preflight.declared_capability == "available"
        and preflight.observed_profile == requested_profile.value
        and preflight.integrity_relation
        not in {
            ServerTargetIntegrityRelation.SERVER_LOWER_THAN_TARGET.value,
            ServerTargetIntegrityRelation.UNAVAILABLE.value,
        }
        and preflight.rdp_delivery != "unavailable"
        and preflight.facts_consistency == "consistent"
    )


def _cleanup_zero(audit: CleanupAudit) -> bool:
    return (
        audit.held_keys == 0
        and audit.held_buttons == 0
        and audit.active_leases == 0
        and audit.sidecar_live is False
        and audit.sidecar_quarantined is False
        and audit.fixture_reset == "completed"
    )


def _unknown_cleanup() -> CleanupAudit:
    return CleanupAudit(
        held_keys=None,
        held_buttons=None,
        active_leases=None,
        sidecar_live=None,
        sidecar_quarantined=None,
        fixture_reset="unknown",
    )


def _scenario_invocations(
    corpus: ScenarioCorpus,
) -> Mapping[str, tuple[str, Mapping[str, object]]]:
    """Return only the parser-validated concrete requests for this corpus."""

    return {
        scenario.scenario_id: (scenario.tool_name, dict(scenario.tool_arguments))
        for scenario in corpus.scenarios
    }


def run_scenario(
    scenario: ScenarioDefinition,
    *,
    transport: str,
    adapter: ScenarioAdapter,
    runtime: MatrixRuntime,
    tool_name: str | None = None,
    arguments: Mapping[str, object] | None = None,
) -> MatrixScenarioResult:
    """Execute one reset/probe/call/observe/cleanup sequence in a ``finally``."""

    owner = runtime.owner_factory()
    if not isinstance(owner, str) or not owner:
        raise ValueError("matrix_owner_invalid")
    reset = "unknown"
    preflight: HostPreflight | None = None
    delivery_permitted = False
    observation = _not_started_observation(scenario.scenario_id)
    try:
        try:
            reset = runtime.fixture.reset(scenario.scenario_id)
        except Exception:
            reset = "incomplete"
        if reset == "completed" and runtime.before_scenario is not None:
            try:
                if not runtime.before_scenario(scenario.scenario_id, transport):
                    preflight = _unknown_preflight()
                else:
                    preflight = _scenario_preflight(scenario, runtime)
            except Exception:
                preflight = _unknown_preflight()
        else:
            preflight = _scenario_preflight(scenario, runtime)
        delivery_permitted = reset == "completed" and _preflight_allows_delivery(
            preflight,
            scenario.requested_profile,
            require_public_server=runtime.require_public_server,
            require_legacy_oracle=runtime.require_legacy_oracle,
        )
        if runtime.record_preflight is not None:
            try:
                if not runtime.record_preflight(
                    scenario.scenario_id, transport, preflight, delivery_permitted
                ):
                    preflight = _unknown_preflight()
                    delivery_permitted = False
            except Exception:
                preflight = _unknown_preflight()
                delivery_permitted = False
        if delivery_permitted:
            if not runtime.fixture.ready(scenario.scenario_id):
                preflight = replace(preflight, fixture="unavailable")
            else:
                try:
                    observation = adapter.observe(
                        scenario.scenario_id,
                        tool_name=tool_name or scenario.tool_name,
                        arguments=arguments or {},
                    )
                except Exception:
                    observation = replace(observation, schema_contract="invalid")
                if (
                    scenario.scenario_id == "coordinates-mixed-dpi-negative-origin"
                    and observation.delivery == "not_started"
                    and observation.schema_contract == "not_applicable"
                ):
                    preflight = replace(preflight, declared_capability="unavailable")
                if observation.product_behavior == "failed":
                    try:
                        recovered = runtime.fixture.recover(scenario.scenario_id)
                    except Exception:
                        recovered = "incomplete"
                    if recovered != "completed":
                        reset = "incomplete"
                try:
                    observed = runtime.fixture.matches(
                        scenario.scenario_id, scenario.fixture_observation
                    )
                except Exception:
                    observed = False
                if not observed:
                    observation = replace(observation, fixture_observation="mismatch")
    finally:
        try:
            runtime.cleanup.release_owner(owner)
            audit = runtime.cleanup.snapshot()
        except Exception:
            audit = _unknown_cleanup()
        if reset != "completed":
            audit = replace(audit, fixture_reset="incomplete")
        if not _cleanup_zero(audit):
            try:
                recovered = runtime.fixture.recover(scenario.scenario_id)
                sidecar_reset = runtime.cleanup.reset_sidecar()
                audit = runtime.cleanup.snapshot()
            except Exception:
                recovered = "incomplete"
                sidecar_reset = False
                audit = _unknown_cleanup()
            if recovered != "completed" or not sidecar_reset:
                audit = replace(audit, fixture_reset="incomplete")

    if preflight is None:
        raise RuntimeError("matrix_preflight_missing")
    outcome = resolve_terminal_outcome(
        preflight,
        observation,
        audit,
        requested_profile=scenario.requested_profile,
        require_public_server=runtime.require_public_server,
        require_legacy_oracle=runtime.require_legacy_oracle,
    )
    return MatrixScenarioResult(
        scenario_id=scenario.scenario_id,
        transport=transport,
        status=outcome[0],
        reason=outcome[1],
        preflight=preflight,
        observation=observation,
        cleanup=audit,
    )


def execute_public_matrix(
    corpus_path: Path,
    *,
    runtime: MatrixRuntime,
    transports: Sequence[str] = ("streamable_http", "sse"),
    profile: HostStateProfile | None = None,
    allow_undeclared_profile_mismatch: bool = False,
) -> tuple[MatrixScenarioResult, ...]:
    """Run one requested transport/profile slice in fresh serial lifecycles."""

    corpus: ScenarioCorpus = load_scenario_corpus(corpus_path)
    if tuple(transports) != tuple(dict.fromkeys(transports)) or set(transports) - {
        "streamable_http",
        "sse",
    }:
        raise ValueError("matrix_transports_invalid")
    invocations = _scenario_invocations(corpus)
    results: list[MatrixScenarioResult] = []
    for transport in transports:
        adapter = runtime.adapter_factory(transport)
        for scenario in corpus.scenarios:
            if scenario.transport != transport or (
                profile is not None and scenario.requested_profile is not profile
            ):
                continue
            tool_name, arguments = invocations[scenario.scenario_id]
            result = run_scenario(
                scenario,
                transport=transport,
                adapter=adapter,
                runtime=runtime,
                tool_name=tool_name,
                arguments=arguments,
            )
            if not (
                allow_undeclared_profile_mismatch
                and result.status is TerminalStatusV1.BLOCKED
                and result.reason is TerminalReasonV1.HOST_PROFILE_MISMATCH
            ):
                corpus.validate_resolved_outcome(
                    result.scenario_id, (result.status, result.reason)
                )
            results.append(result)
    final_audit = runtime.cleanup.snapshot()
    if not _cleanup_zero(final_audit):
        raise RuntimeError("matrix_final_cleanup_incomplete")
    return tuple(results)


def _scenario_records(
    results: Sequence[MatrixScenarioResult], corpus: ScenarioCorpus
) -> tuple[ScenarioRecord, ...]:
    profiles = {
        scenario.scenario_id: scenario.requested_profile.value
        for scenario in corpus.scenarios
    }
    return tuple(
        sorted(
            (
                ScenarioRecord(
                    scenario_id=result.scenario_id,
                    transport=result.transport,
                    profile=profiles[result.scenario_id],
                    preflight=result.preflight,
                    observation=result.observation,
                    cleanup=result.cleanup,
                    status=result.status,
                    reason=result.reason,
                )
                for result in results
            ),
            key=lambda record: record.scenario_id,
        )
    )


def _summary_result(
    results: Sequence[MatrixScenarioResult], *, profile: str
) -> MatrixScenarioResult:
    if not results:
        raise ValueError("matrix_results_missing")
    # Declared failure alternatives make errors reportable, not successful.
    # Intentional product_behavior_failed fault rows remain expected evidence.
    for result in results:
        if result.status is TerminalStatusV1.FAILED and result.reason in {
            TerminalReasonV1.SCHEMA_CONTRACT_INVALID,
            TerminalReasonV1.FIXTURE_OBSERVATION_MISMATCH,
        }:
            return result
    profile_results = tuple(
        result for result in results if result.preflight.observed_profile == profile
    )
    candidates = profile_results or tuple(results)
    return next(
        (result for result in candidates if result.status is TerminalStatusV1.PASSED),
        candidates[0],
    )


def _final_cleanup(
    runtimes: Sequence[MatrixRuntime],
) -> CleanupAudit:
    audits: list[CleanupAudit] = []
    try:
        audits = [runtime.cleanup.snapshot() for runtime in runtimes]
    except Exception:
        return _unknown_cleanup()
    if not audits:
        return _unknown_cleanup()
    if any(
        audit.held_keys is None
        or audit.held_buttons is None
        or audit.active_leases is None
        or audit.sidecar_live is None
        or audit.sidecar_quarantined is None
        for audit in audits
    ):
        return _unknown_cleanup()
    return CleanupAudit(
        held_keys=sum(
            audit.held_keys for audit in audits if audit.held_keys is not None
        ),
        held_buttons=sum(
            audit.held_buttons for audit in audits if audit.held_buttons is not None
        ),
        active_leases=sum(
            audit.active_leases for audit in audits if audit.active_leases is not None
        ),
        sidecar_live=any(audit.sidecar_live for audit in audits),
        sidecar_quarantined=any(audit.sidecar_quarantined for audit in audits),
        fixture_reset=(
            "completed"
            if all(audit.fixture_reset == "completed" for audit in audits)
            else "incomplete"
        ),
    )


def build_host_matrix_report(
    *,
    mode: str,
    transport: str,
    profile: str,
    config: HostMatrixConfig,
    attestation: _RunnerEvidenceAttestation | None = None,
    allow_unpromotable_profile_mismatch: bool = False,
) -> tuple[DesktopE2EReport, ScenarioCorpus]:
    """Execute exactly one requested transport/profile slice."""

    if mode not in {"public", "legacy", "differential"}:
        raise ValueError("matrix_mode_invalid")
    if transport not in {"streamable_http", "sse"}:
        raise ValueError("matrix_transport_invalid")
    if profile not in {item.value for item in HostStateProfile}:
        raise ValueError("matrix_profile_invalid")
    if allow_unpromotable_profile_mismatch and mode != "public":
        raise ValueError("matrix_profile_diagnostic_public_only")
    validate_installed_wheel_version(config.installed_wheel_version)
    corpus = load_scenario_corpus(config.corpus_path)
    if mode == "legacy":
        if config.legacy_runtime is None:
            raise ValueError("legacy_runtime_required")
        primary_runtime = config.legacy_runtime
    else:
        primary_runtime = config.public_runtime
    primary_results = execute_public_matrix(
        config.corpus_path,
        runtime=primary_runtime,
        transports=(transport,),
        profile=HostStateProfile(profile),
        allow_undeclared_profile_mismatch=allow_unpromotable_profile_mismatch,
    )
    records = _scenario_records(primary_results, corpus)
    normalized: list[NormalizedObservation] = []
    differences: tuple[DiffEntry, ...] = ()
    comparison_state = "not_compared"
    runtimes = [primary_runtime]
    summary = _summary_result(primary_results, profile=profile)

    if mode == "differential":
        if config.legacy_runtime is None:
            raise ValueError("legacy_runtime_required")
        if config.normalized_pair_factory is None:
            raise ValueError("differential_normalizer_required")
        legacy_results = execute_public_matrix(
            config.corpus_path,
            runtime=config.legacy_runtime,
            transports=(transport,),
            profile=HostStateProfile(profile),
        )
        runtimes.append(config.legacy_runtime)
        legacy_by_id = {result.scenario_id: result for result in legacy_results}
        comparison_states: list[str] = []
        collected_differences: list[DiffEntry] = []
        from tests.desktop_e2e.normalizer import (
            compare_scenario_observations,
            normalize_observation,
        )

        for scenario in corpus.scenarios:
            if (
                scenario.transport != transport
                or scenario.requested_profile.value != profile
            ):
                continue
            public_result = next(
                result
                for result in primary_results
                if result.scenario_id == scenario.scenario_id
            )
            legacy_result = legacy_by_id.get(scenario.scenario_id)
            if legacy_result is None:
                raise ValueError("differential_rows_missing")
            public_values, legacy_values = config.normalized_pair_factory(
                scenario, public_result, legacy_result
            )
            comparison = compare_scenario_observations(
                scenario,
                public=public_values,
                legacy=legacy_values,
                public_outcome=(public_result.status, public_result.reason),
                legacy_outcome=(legacy_result.status, legacy_result.reason),
            )
            comparison_states.append(comparison.state)
            collected_differences.extend(comparison.differences)
            normalized.extend(
                NormalizedObservation(scenario.scenario_id, field, value)
                for field, value in normalize_observation(
                    scenario, public_values
                ).items()
            )
        differences = tuple(
            sorted(
                collected_differences,
                key=lambda item: (item.scenario_id, item.category, item.field),
            )
        )
        comparison_state = (
            "matched"
            if comparison_states and set(comparison_states) == {"matched"}
            else "mismatched"
        )
        if comparison_state == "mismatched":
            summary = replace(
                summary, observation=replace(summary.observation, comparison="mismatch")
            )

    final_cleanup = _final_cleanup(runtimes)
    report = DesktopE2EReport(
        version="desktop-e2e/v2",
        wheel_version=config.installed_wheel_version,
        transport=transport,
        profile=profile,
        status=resolve_terminal_outcome(
            summary.preflight,
            summary.observation,
            final_cleanup,
            requested_profile=profile,
            require_public_server=mode != "legacy",
            require_legacy_oracle=mode != "public",
        )[0],
        reason=resolve_terminal_outcome(
            summary.preflight,
            summary.observation,
            final_cleanup,
            requested_profile=profile,
            require_public_server=mode != "legacy",
            require_legacy_oracle=mode != "public",
        )[1],
        preflight=summary.preflight,
        observations=(summary.observation,),
        normalized_observations=tuple(
            sorted(normalized, key=lambda item: (item.scenario_id, item.field))
        ),
        differences=differences,
        cleanup=final_cleanup,
        mode=mode,
        installed_wheel_version=config.installed_wheel_version,
        contract_match=all(
            (result.status, result.reason)
            in next(
                scenario
                for scenario in corpus.scenarios
                if scenario.scenario_id == result.scenario_id
            ).terminal_outcomes
            for result in primary_results
        ),
        comparison_state=comparison_state,
        scenario_records=records,
    )
    profile_mismatch_diagnostic = (
        allow_unpromotable_profile_mismatch
        and report.status is TerminalStatusV1.BLOCKED
        and report.reason is TerminalReasonV1.HOST_PROFILE_MISMATCH
        and report.contract_match is False
        and all(
            record.status is TerminalStatusV1.BLOCKED
            and record.reason is TerminalReasonV1.HOST_PROFILE_MISMATCH
            and record.observation.delivery == "not_started"
            and _cleanup_zero(record.cleanup)
            for record in report.scenario_records
        )
    )
    if not profile_mismatch_diagnostic:
        validate_scoped_report(report, scenario_corpus=corpus)
    return report, corpus


def aggregate_scoped_reports(
    reports: Sequence[DesktopE2EReport],
    *,
    scenario_corpus: ScenarioCorpus,
    attestation: _RunnerEvidenceAttestation | None = None,
) -> DesktopE2EReport:
    """Assemble complete evidence only from validated, distinct scoped reports."""

    # Aggregation is deliberately non-promotable collection.  A runner may
    # mint evidence only after this complete result and its final cleanup are
    # available, not before the legacy/public comparison has begun.
    del attestation
    if not reports:
        raise ValueError("aggregate_reports_missing")
    for report in reports:
        validate_scoped_report(report, scenario_corpus=scenario_corpus)
    first = reports[0]
    if any(
        report.version != first.version
        or report.mode != first.mode
        or report.installed_wheel_version != first.installed_wheel_version
        for report in reports
    ):
        raise ValueError("aggregate_reports_incompatible")
    records = tuple(
        sorted(
            (record for report in reports for record in report.scenario_records),
            key=lambda record: record.scenario_id,
        )
    )
    if len({record.scenario_id for record in records}) != len(records):
        raise ValueError("aggregate_reports_duplicate_scope")
    if any(
        value is None
        for record in records
        for value in (
            record.cleanup.held_keys,
            record.cleanup.held_buttons,
            record.cleanup.active_leases,
            record.cleanup.sidecar_live,
            record.cleanup.sidecar_quarantined,
        )
    ):
        raise ValueError("aggregate_reports_cleanup_unknown")
    reference = next(
        (
            report
            for report in reports
            if report.transport == "streamable_http" and report.profile == "normal"
        ),
        first,
    )
    aggregate = replace(
        reference,
        normalized_observations=tuple(
            sorted(
                (item for report in reports for item in report.normalized_observations),
                key=lambda item: (item.scenario_id, item.field),
            )
        ),
        differences=tuple(
            sorted(
                (item for report in reports for item in report.differences),
                key=lambda item: (item.scenario_id, item.category, item.field),
            )
        ),
        cleanup=CleanupAudit(
            held_keys=sum(record.cleanup.held_keys or 0 for record in records),
            held_buttons=sum(record.cleanup.held_buttons or 0 for record in records),
            active_leases=sum(record.cleanup.active_leases or 0 for record in records),
            sidecar_live=any(record.cleanup.sidecar_live for record in records),
            sidecar_quarantined=any(
                record.cleanup.sidecar_quarantined for record in records
            ),
            fixture_reset="completed"
            if all(record.cleanup.fixture_reset == "completed" for record in records)
            else "incomplete",
        ),
        contract_match=all(
            (record.status, record.reason)
            in next(
                scenario
                for scenario in scenario_corpus.scenarios
                if scenario.scenario_id == record.scenario_id
            ).terminal_outcomes
            for record in records
        ),
        comparison_state=(
            "matched"
            if first.mode == "differential"
            and all(report.comparison_state == "matched" for report in reports)
            else "not_compared"
            if first.mode != "differential"
            else "mismatched"
        ),
        scenario_records=records,
    )
    validate_final_report(aggregate, scenario_corpus=scenario_corpus)
    return aggregate


def load_host_matrix_config(
    factory_spec: str | None,
    *,
    public_endpoint: str | None,
    fixture_endpoint: str,
    legacy_endpoint: str | None,
    transport: str,
) -> HostMatrixConfig:
    """Load the explicitly configured, ignored host-local matrix integration."""

    spec = factory_spec or os.environ.get("WINACT_MCP_E2E_RUNTIME_FACTORY")
    if not isinstance(spec, str) or not spec:
        raise ValueError("host_runtime_unconfigured")
    module_name, separator, attribute = spec.partition(":")
    if (
        separator != ":"
        or not module_name
        or not attribute
        or "." not in module_name
        or any(part in {"", ".", ".."} for part in module_name.split("."))
    ):
        raise ValueError("host_runtime_factory_invalid")
    try:
        module = importlib.import_module(module_name)
        factory = getattr(module, attribute)
    except (AttributeError, ImportError):
        raise ValueError("host_runtime_factory_invalid") from None
    if not callable(factory):
        raise ValueError("host_runtime_factory_invalid")
    try:
        config = factory(
            public_endpoint=public_endpoint,
            fixture_endpoint=fixture_endpoint,
            legacy_endpoint=legacy_endpoint,
            transport=transport,
        )
    except Exception:
        raise ValueError("host_runtime_factory_invalid") from None
    if not isinstance(config, HostMatrixConfig):
        raise ValueError("host_runtime_factory_invalid")
    expected_corpus = (
        Path(__file__).resolve().parents[1]
        / "tests"
        / "desktop_e2e"
        / "scenarios"
        / "v1.json"
    )
    if config.corpus_path.resolve() != expected_corpus.resolve():
        raise ValueError("host_runtime_corpus_invalid")
    validate_installed_wheel_version(config.installed_wheel_version)
    return config


def execute_configured_host_mode(
    *,
    mode: str,
    transport: str,
    profile: str,
    report_root: Path,
    config: HostMatrixConfig,
    runner_session: RunnerOwnedHostSession,
    artifact: Path | None = None,
) -> DesktopE2EReport:
    """Finalize complete public evidence from runner-owned Windows prerequisites."""

    if runner_session.installed_wheel is None or runner_session.public_runtime is None:
        raise ValueError("runner_evidence_required")
    if mode not in {"public", "differential"}:
        # A legacy-only run has no runner-owned public wire proof and therefore
        # cannot be a terminal evidence-producing CLI success.
        raise ValueError("legacy_mode_not_evidence_promotable")
    ensure_external_report_root(report_root)
    # Factory data may describe an optional legacy oracle, but it cannot
    # replace the clean-wheel version, disposable fixture, process, preflight,
    # or public endpoint adapter owned by the runner.
    authoritative_config = replace(
        config,
        installed_wheel_version=runner_session.installed_wheel.version,
        public_runtime=runner_session.public_runtime,
    )

    scenario_corpus = load_scenario_corpus(authoritative_config.corpus_path)
    requested_scopes = tuple(
        sorted(
            {
                (scenario.transport, scenario.requested_profile.value)
                for scenario in scenario_corpus.scenarios
            }
        )
    )
    if (transport, profile) not in requested_scopes:
        raise ValueError("matrix_requested_scope_invalid")
    scoped_reports = [
        build_host_matrix_report(
            mode=mode,
            transport=scope_transport,
            profile=scope_profile,
            config=authoritative_config,
        )[0]
        for scope_transport, scope_profile in requested_scopes
    ]
    report = aggregate_scoped_reports(scoped_reports, scenario_corpus=scenario_corpus)
    attestation = runner_session.final_evidence_attestation(report)
    source = write_validated_report(
        report,
        report_root=report_root,
        scenario_corpus=scenario_corpus,
        attestation=attestation,
    )
    if artifact is not None:
        promote_validated_report(
            source,
            artifact=artifact,
            scenario_corpus=scenario_corpus,
            attestation=attestation,
        )
    return report


def execute_configured_host_scope(
    *,
    mode: str,
    transport: str,
    profile: str,
    report_root: Path,
    config: HostMatrixConfig,
    runner_session: RunnerOwnedHostSession,
) -> DesktopE2EReport:
    """Run one validated diagnostic scope without minting publishable evidence."""

    if runner_session.installed_wheel is None or runner_session.public_runtime is None:
        raise ValueError("runner_evidence_required")
    if mode != "public":
        raise ValueError("scoped_mode_public_only")
    ensure_external_report_root(report_root)
    authoritative_config = replace(
        config,
        installed_wheel_version=runner_session.installed_wheel.version,
        public_runtime=runner_session.public_runtime,
    )
    report, _corpus = build_host_matrix_report(
        mode=mode,
        transport=transport,
        profile=profile,
        config=authoritative_config,
        allow_unpromotable_profile_mismatch=True,
    )
    return report


def _runner_owned_public_config(
    runner_session: RunnerOwnedHostSession,
) -> HostMatrixConfig:
    """Build the public-only matrix config from measured runner capabilities."""

    if runner_session.installed_wheel is None or runner_session.public_runtime is None:
        raise ValueError("runner_evidence_required")
    return HostMatrixConfig(
        corpus_path=(
            Path(__file__).resolve().parents[1]
            / "tests"
            / "desktop_e2e"
            / "scenarios"
            / "v1.json"
        ),
        installed_wheel_version=runner_session.installed_wheel.version,
        public_runtime=runner_session.public_runtime,
    )


def canonical_terminal_taxonomy_json() -> str:
    """Serialize the imported canonical static table without alternate labels."""

    return json.dumps(
        [
            {
                "precedence": rule.precedence,
                "status": rule.status.value,
                "reason": rule.reason.value,
            }
            for rule in TERMINAL_OUTCOME_TAXONOMY_V1
        ],
        sort_keys=True,
        separators=(",", ":"),
    )


class ProcessSupervisor:
    """The native-sidecar bounded disposal progression for every child process."""

    def __init__(self, *, wait_timeout: float = 0.5) -> None:
        self.wait_timeout = wait_timeout

    def dispose(self, process: ChildProcess) -> None:
        process.close_streams()
        if os.name == "nt":
            # Parent termination is not sufficient on Windows: native sidecars
            # can outlive a killed parent. The tree-aware operation is a
            # required cleanup proof, so a failed taskkill /T is fail-closed.
            if not process.terminate_tree() or not process.wait(self.wait_timeout):
                raise RuntimeError("child_tree_termination_incomplete")
            return
        if process.wait(self.wait_timeout):
            return
        process.terminate()
        if process.wait(self.wait_timeout):
            return
        process.kill()
        if not process.wait(self.wait_timeout):
            raise RuntimeError("child_termination_incomplete")


def _close_subprocess_streams(process: subprocess.Popen[str]) -> None:
    for stream in (process.stdin, process.stdout, process.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _isolated_child_environment() -> dict[str, str]:
    """Remove interpreter overrides before launching the clean-wheel command."""

    environment = dict(os.environ)
    for name in (
        "PYTHONHOME",
        "PYTHONPATH",
        "PYTHONSTARTUP",
        "PYTHONUSERBASE",
        "VIRTUAL_ENV",
        "__PYVENV_LAUNCHER__",
    ):
        environment.pop(name, None)
    environment["PYTHONNOUSERSITE"] = "1"
    return environment


def _windows_listener_owned_by_process_tree(root_pid: int, port: int) -> bool:
    """Ask Windows for a listener PID and prove it descends from ``root_pid``.

    The command intentionally emits no process, endpoint, or desktop data. Only
    its exit code crosses into the runner as the bounded ownership fact.
    """

    if os.name != "nt" or root_pid <= 0 or not 0 < port < 65536:
        return False
    script = """
$RootPid = %d
$Port = %d
$parents = @{}
Get-CimInstance Win32_Process -ErrorAction Stop | ForEach-Object {
    $parents[[int]$_.ProcessId] = [int]$_.ParentProcessId
}
$listeners = Get-NetTCPConnection -State Listen -LocalPort $Port -ErrorAction Stop
foreach ($listener in $listeners) {
    $candidatePid = [int]$listener.OwningProcess
    $seen = @{}
    while ($candidatePid -gt 0 -and -not $seen.ContainsKey($candidatePid)) {
        if ($candidatePid -eq $RootPid) { exit 0 }
        $seen[$candidatePid] = $true
        if (-not $parents.ContainsKey($candidatePid)) { break }
        $candidatePid = $parents[$candidatePid]
    }
}
exit 1
""" % (root_pid, port)
    try:
        result = subprocess.run(
            [
                "powershell.exe",
                "-NoLogo",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                script,
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=2,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return result.returncode == 0


class _SubprocessChild:
    def __init__(self, process: subprocess.Popen[str]) -> None:
        self.process = process

    def close_streams(self) -> None:
        _close_subprocess_streams(self.process)

    def wait(self, timeout: float) -> bool:
        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return True

    def terminate(self) -> None:
        self.process.terminate()

    def terminate_tree(self) -> bool:
        if os.name != "nt":
            self.process.terminate()
            return True
        if self.process.pid is None:
            return False
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(self.process.pid), "/T", "/F"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return False
        return result.returncode == 0

    def owns_listener(self, endpoint: str) -> bool:
        """Prove an active loopback listener belongs to this child tree."""

        if self.process.pid is None:
            return False
        parsed = urlsplit(ensure_loopback_url(endpoint))
        return parsed.port is not None and _windows_listener_owned_by_process_tree(
            self.process.pid, parsed.port
        )

    def kill(self) -> None:
        self.process.kill()

    def running(self) -> bool:
        return self.process.poll() is None


def launch_isolated_process(
    command: Sequence[str],
    *,
    cwd: Path,
    input_enabled: bool = False,
    require_control_lease: bool = True,
) -> _SubprocessChild:
    """Launch a fresh local child in a Windows process group for bounded teardown."""

    if not command:
        raise ValueError("process_command_invalid")
    creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    environment = _isolated_child_environment()
    if input_enabled:
        environment["WINACT_MCP_INPUT_ENABLED"] = "1"
    if not require_control_lease:
        environment["WINACT_MCP_REQUIRE_CONTROL_LEASE"] = "0"
    process = subprocess.Popen(
        list(command),
        cwd=cwd,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
        creationflags=creationflags if os.name == "nt" else 0,
    )
    return _SubprocessChild(process)


def _run_checked(
    command: Sequence[str], *, cwd: Path, env: Mapping[str, str] | None = None
) -> str:
    result = subprocess.run(
        list(command),
        cwd=cwd,
        env=dict(env) if env is not None else None,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=120,
    )
    if result.returncode != 0:
        raise RuntimeError("installed_wheel_command_failed")
    return result.stdout


def _build_local_wheel(repository_root: Path, output_root: Path) -> Path:
    wheel_root = output_root / "wheel"
    wheel_root.mkdir(parents=True, exist_ok=True)
    _run_checked(
        [sys.executable, "-m", "build", "--wheel", "--outdir", str(wheel_root)],
        cwd=repository_root,
    )
    wheels = tuple(wheel_root.glob("*.whl"))
    if len(wheels) != 1:
        raise RuntimeError("installed_wheel_build_failed")
    return wheels[0]


def _create_venv(path: Path) -> None:
    venv.EnvBuilder(with_pip=True, clear=True).create(path)


class InstalledWheelSupervisor:
    """Build, install, and prove the exact wheel version in a fresh host venv."""

    def __init__(
        self,
        *,
        repository_root: Path,
        temporary_root: Path,
        wheel_builder: Callable[[Path], Path] | None = None,
        venv_creator: Callable[[Path], None] | None = None,
        command_runner: Callable[..., str] | None = None,
    ) -> None:
        self.repository_root = repository_root.resolve()
        self.temporary_root = temporary_root.resolve()
        self._wheel_builder = wheel_builder or (
            lambda root: _build_local_wheel(root, self.temporary_root)
        )
        self._venv_creator = venv_creator or _create_venv
        self._command_runner = command_runner or _run_checked

    @staticmethod
    def _windows_python(venv_root: Path) -> Path:
        return venv_root / "Scripts" / "python.exe"

    @staticmethod
    def _windows_command(venv_root: Path) -> Path:
        return venv_root / "Scripts" / "winact-mcp.exe"

    def prepare(self) -> InstalledWheel:
        self.temporary_root.mkdir(parents=True, exist_ok=True)
        run_root = Path(
            tempfile.mkdtemp(prefix="desktop-e2e-wheel-", dir=self.temporary_root)
        )
        wheel = self._wheel_builder(self.repository_root).resolve()
        if (
            wheel.suffix != ".whl"
            or not wheel.is_file()
            or _is_within(wheel, self.repository_root)
        ):
            raise ValueError("installed_wheel_invalid")
        venv_root = run_root / "venv"
        self._venv_creator(venv_root)
        python = self._windows_python(venv_root)
        command = self._windows_command(venv_root)
        if not _is_within(python, venv_root) or not _is_within(command, venv_root):
            raise ValueError("installed_wheel_isolation")
        environment = _isolated_child_environment()
        self._command_runner(
            [str(python), "-m", "pip", "install", f"{wheel}[windows]"],
            cwd=run_root,
            env=environment,
        )
        if not command.is_file():
            raise ValueError("installed_wheel_console_script")
        self._command_runner([str(command), "--help"], cwd=run_root, env=environment)
        module_location = self._command_runner(
            [
                str(python),
                "-c",
                "import pathlib, winact_mcp; print(pathlib.Path(winact_mcp.__file__).resolve())",
            ],
            cwd=run_root,
            env=environment,
        ).strip()
        if not module_location or not _is_within(Path(module_location), venv_root):
            raise ValueError("installed_wheel_source_import")
        version = validate_installed_wheel_version(
            self._command_runner(
                [
                    str(python),
                    "-c",
                    "from importlib.metadata import version; print(version('winact-mcp'))",
                ],
                cwd=run_root,
                env=environment,
            ).strip()
        )
        return InstalledWheel(
            root=venv_root, python=python, command=command, version=version
        )


class _RunnerFixtureController:
    """Runner-owned facade for the disposable fixture's facts-only controls."""

    def __init__(self, fixture: object) -> None:
        self._fixture = fixture

    def reset(self, scenario_id: str) -> str:
        response = self._fixture.reset(scenario_id)  # type: ignore[attr-defined]
        return str(response.get("reset", "incomplete"))

    def ready(self, _scenario_id: str) -> bool:
        response = self._fixture.health()  # type: ignore[attr-defined]
        return response.get("ready") == "ready"

    def matches(self, scenario_id: str, expected: str) -> bool:
        try:
            from tests.desktop_e2e.fixture_app import validate_fixture_response

            response = self._fixture.control_observation(scenario_id)  # type: ignore[attr-defined]
            validate_fixture_response(response)
            requirements = _FIXTURE_OBSERVATION_REQUIREMENTS[expected]
        except (AttributeError, KeyError, ValueError):
            return False
        if (
            response.get("scenario") != scenario_id
            or response.get("attestation") != "verified"
            or not isinstance(response.get("observation"), Mapping)
            or not isinstance(response.get("cleanup"), Mapping)
            or response["cleanup"].get("fixture_state") != "completed"
        ):
            return False
        observation = response["observation"]
        return all(
            observation.get(field) == value for field, value in requirements.items()
        )

    def recover(self, scenario_id: str) -> str:
        return self.reset(scenario_id)


class _RunnerUnavailableFixtureController:
    """Fixture-free controller for rows that explicitly forbid GUI delivery."""

    _SCENARIOS = frozenset({"state-locked", "state-unavailable"})

    def reset(self, scenario_id: str) -> str:
        return "completed" if scenario_id in self._SCENARIOS else "incomplete"

    def ready(self, _scenario_id: str) -> bool:
        return False

    def matches(self, _scenario_id: str, _expected: str) -> bool:
        return False

    def recover(self, scenario_id: str) -> str:
        return self.reset(scenario_id)


class _RunnerCleanupController:
    """Reduce runner-owned public cleanup facts and end one owned server row."""

    def __init__(
        self,
        *,
        endpoint_provider: Callable[[], str | None],
        transport_provider: Callable[[], str | None],
        child_live: Callable[[], bool],
        fixture_foreground: Callable[[], bool],
        dispose_child: Callable[[], bool],
    ) -> None:
        self._endpoint_provider = endpoint_provider
        self._transport_provider = transport_provider
        self._child_live = child_live
        self._fixture_foreground = fixture_foreground
        self._dispose_child = dispose_child
        self._audit: CleanupAudit | None = None

    def begin_row(self) -> None:
        """Forget only the prior reduced audit when a fresh child has launched."""

        self._audit = None

    def release_owner(self, _owner: str) -> None:
        # An MCP connection has no runner-created control owner.  Never call a
        # global release API or expose a caller-provided owner to the server.
        return None

    def _endpoint_and_transport(self) -> tuple[str, str]:
        endpoint = self._endpoint_provider()
        transport = self._transport_provider()
        if (
            not isinstance(endpoint, str)
            or not isinstance(transport, str)
            or not self._child_live()
        ):
            raise ValueError("runner_cleanup_child_unavailable")
        expected_path = "/mcp" if transport == "streamable_http" else "/sse"
        if (
            transport not in {"streamable_http", "sse"}
            or urlsplit(endpoint).path != expected_path
        ):
            raise ValueError("runner_cleanup_child_unavailable")
        return endpoint, transport

    def _read_public_cleanup(self) -> tuple[int, int, int]:
        from tests.desktop_e2e.adapters import (
            call_control_lease_status,
            call_input_status,
        )

        endpoint, transport = self._endpoint_and_transport()
        input_status = _runner_sdk_structured_data(
            endpoint, transport, "input_status", {}
        )
        lease_status = _runner_sdk_structured_data(
            endpoint, transport, "control_lease_status", {}
        )
        held_keys, held_buttons = call_input_status(input_status)
        active_leases = call_control_lease_status(lease_status)
        return held_keys, held_buttons, active_leases

    def _emergency_release_allowed(self, held_keys: int, held_buttons: int) -> bool:
        return (
            held_keys + held_buttons > 0
            and self._child_live()
            and bool(self._fixture_foreground())
        )

    def _attempt_bounded_emergency_release(self) -> bool:
        """Use existing public emergency cleanup only inside the owned fixture row."""

        try:
            endpoint, transport = self._endpoint_and_transport()
            _runner_sdk_structured_data(endpoint, transport, "stop_all_input", {})
        except Exception:
            return False
        return True

    def _dispose_with_closed_sidecar_facts(self) -> tuple[bool | None, bool | None]:
        """Return false/false only after the owner proves its endpoint is closed."""

        try:
            disposed = bool(self._dispose_child())
        except Exception:
            disposed = False
        return (False, False) if disposed else (None, None)

    def snapshot(self) -> CleanupAudit:
        """Audit once, then deterministically terminate the runner-owned child tree."""

        if self._audit is not None:
            return self._audit
        held_keys: int | None = None
        held_buttons: int | None = None
        active_leases: int | None = None
        try:
            held_keys, held_buttons, active_leases = self._read_public_cleanup()
            if self._emergency_release_allowed(held_keys, held_buttons):
                if self._attempt_bounded_emergency_release():
                    held_keys, held_buttons, active_leases = self._read_public_cleanup()
        except Exception:
            held_keys = held_buttons = active_leases = None
        sidecar_live, sidecar_quarantined = self._dispose_with_closed_sidecar_facts()
        self._audit = CleanupAudit(
            held_keys=held_keys,
            held_buttons=held_buttons,
            active_leases=active_leases,
            sidecar_live=sidecar_live,
            sidecar_quarantined=sidecar_quarantined,
            fixture_reset="completed",
        )
        return self._audit

    def reset_sidecar(self) -> bool:
        """The bounded snapshot already performed the only owner-scoped reset."""

        return _cleanup_zero(self.snapshot())


async def _runner_sdk_tool_result(
    endpoint: str,
    transport: str,
    tool_name: str,
    arguments: Mapping[str, object],
) -> object:
    """Run one supported MCP client lifecycle against a protected endpoint."""

    from mcp import ClientSession
    from mcp.client.sse import sse_client
    from mcp.client.streamable_http import streamable_http_client

    from winact_mcp.diagnostics.log_policy import private_transport_logs

    expected_path = "/mcp" if transport == "streamable_http" else "/sse"
    if (
        transport not in {"streamable_http", "sse"}
        or urlsplit(endpoint).path != expected_path
    ):
        raise ValueError("runner_public_endpoint_transport")
    transport_context = (
        streamable_http_client(endpoint)
        if transport == "streamable_http"
        else sse_client(endpoint)
    )
    with private_transport_logs():
        async with asyncio.timeout(10), transport_context as streams:
            read_stream, write_stream = streams[:2]
            async with ClientSession(read_stream, write_stream) as session:
                await session.initialize()
                discovered = await session.list_tools()
                if tool_name not in {tool.name for tool in discovered.tools}:
                    raise ValueError("runner_public_tool_undiscoverable")
                return await session.call_tool(tool_name, dict(arguments))


def _runner_sdk_structured_data(
    endpoint: str,
    transport: str,
    tool_name: str,
    arguments: Mapping[str, object],
) -> Mapping[str, object]:
    """Select the public structured data envelope without serializing its text."""

    result = asyncio.run(
        _runner_sdk_tool_result(endpoint, transport, tool_name, arguments)
    )
    if getattr(result, "isError", True) is not False:
        raise ValueError("runner_public_tool_failed")
    structured = getattr(result, "structuredContent", None)
    if not isinstance(structured, Mapping) or structured.get("tool") != tool_name:
        raise ValueError("runner_public_tool_schema")
    data = structured.get("data")
    if not isinstance(data, Mapping):
        raise ValueError("runner_public_tool_schema")
    return data


class _RunnerPublicAdapter:
    """Use one SDK-owned public exchange without retaining protocol material."""

    def __init__(
        self,
        endpoint: str,
        transport: str,
        on_verified_exchange: Callable[[str, str, str], bool] | None = None,
    ) -> None:
        safe_endpoint = ensure_loopback_url(endpoint)
        expected_path = "/mcp" if transport == "streamable_http" else "/sse"
        if urlsplit(safe_endpoint).path != expected_path:
            raise ValueError("runner_public_endpoint_transport")
        self._endpoint = safe_endpoint
        self._transport = transport
        self._on_verified_exchange = on_verified_exchange
        self._attesting_exchange = False

    @property
    def evidence_kind(self) -> str:
        """Expose only whether this concrete adapter established runner proof."""

        return (
            "runner_sdk_attesting"
            if self._attesting_exchange
            else "runner_sdk_non_attesting"
        )

    @staticmethod
    def _bounded_int(value: object, minimum: int = 0, maximum: int = 32768) -> bool:
        return type(value) is int and minimum <= value <= maximum

    @classmethod
    def _rectangle(cls, value: object, *, positive: bool) -> bool:
        return (
            isinstance(value, Mapping)
            and all(
                cls._bounded_int(value.get(key), -(2**31), 2**31 - 1)
                for key in ("left", "top")
            )
            and all(
                cls._bounded_int(value.get(key), int(positive))
                for key in ("width", "height")
            )
        )

    @classmethod
    def _uia_structure(cls, data: Mapping[str, object]) -> bool:
        windows = data.get("windows")
        if (
            data.get("status") != "ok"
            or not isinstance(windows, list)
            or not 1 <= len(windows) <= 500
            or type(data.get("count")) is not int
            or data.get("count") != len(windows)
        ):
            return False
        pending = [(node, 0) for node in windows]
        count = 0
        while pending:
            node, depth = pending.pop()
            count += 1
            if count > 500 or depth > 10 or not isinstance(node, Mapping):
                return False
            children = node.get("children")
            control = node.get("control_type")
            if (
                not isinstance(control, str)
                or not control
                or control == "unknown"
                or not isinstance(children, list)
                or len(children) > 500
                or not cls._rectangle(node.get("bounding_rect"), positive=depth == 0)
                or not cls._bounded_int(node.get("native_window_handle"), 0, 2**64 - 1)
                or not cls._bounded_int(node.get("process_id"), 1, 2**32 - 1)
                or not isinstance(node.get("class_name"), str)
                or len(node["class_name"]) > 128
                or any(
                    type(node.get(key)) is not bool
                    for key in (
                        "is_enabled",
                        "is_offscreen",
                        "has_keyboard_focus",
                        "truncated",
                    )
                )
                or not isinstance(node.get("truncation_reasons"), list)
                or any(
                    reason not in {"depth_limit", "node_limit", "deadline"}
                    for reason in node["truncation_reasons"]
                )
            ):
                return False
            pending.extend((child, depth + 1) for child in children)
        return count > len(windows)

    @classmethod
    def _capture_structure(cls, data: Mapping[str, object]) -> bool:
        backends = data.get("backends")
        return (
            data.get("status") == "ok"
            and isinstance(backends, list)
            and 1 <= len(backends) <= 16
            and all(
                isinstance(row, Mapping)
                and isinstance(row.get("backend"), str)
                and row.get("backend") not in {"", "unknown"}
                and cls._bounded_int(row.get("width"), 1)
                and cls._bounded_int(row.get("height"), 1)
                and row["width"] * row["height"] <= 16_000_000
                for row in backends
            )
        )

    @classmethod
    def _coordinate_structure(cls, data: Mapping[str, object]) -> str:
        monitors = data.get("monitors")
        if (
            data.get("status") != "ok"
            or not isinstance(monitors, list)
            or not 1 <= len(monitors) <= 64
            or not all(cls._rectangle(row, positive=True) for row in monitors)
        ):
            return "invalid"
        # No DPI is inferred from dimensions or the runner's requested profile.
        if any("dpi" not in row for row in monitors):
            return "unavailable"
        if not all(cls._bounded_int(row.get("dpi"), 48, 960) for row in monitors):
            return "invalid"
        if len({row["dpi"] for row in monitors}) < 2 or not any(
            row["left"] < 0 or row["top"] < 0 for row in monitors
        ):
            return "unavailable"
        return "passed"

    @classmethod
    def _reduce_tool_result(
        cls, result: object, tool_name: str, scenario_id: str = ""
    ) -> str:
        """Require scenario evidence, never equate a refusal with fault delivery."""

        if getattr(result, "isError", True) is not False:
            return "invalid"
        structured = getattr(result, "structuredContent", None)
        if not isinstance(structured, Mapping) or structured.get("tool") != tool_name:
            return "invalid"
        data = structured.get("data")
        if not isinstance(data, Mapping):
            return "invalid"
        status = structured.get("status")
        if scenario_id == "sidecar-timeout-reset":
            # Generic capture_unavailable cannot prove a native timeout, much
            # less termination/quarantine/reset of a real sidecar process.
            return (
                "unavailable"
                if tool_name == "capture_diagnostics"
                and status == "unavailable"
                and structured.get("error") == "capture_unavailable"
                and data.get("status") == "unavailable"
                and data.get("error") == "capture_unavailable"
                else "invalid"
            )
        if scenario_id == "recovery-injected-failure":
            receipt = data.get("action_receipt")
            delivery = receipt.get("delivery") if isinstance(receipt, Mapping) else None
            if (
                tool_name == "drag"
                and status == "error"
                and structured.get("error") == "input_partial"
                and data.get("status") == "INPUT_PARTIAL"
                and isinstance(receipt, Mapping)
                and receipt.get("status") == "INPUT_PARTIAL"
                and isinstance(delivery, Mapping)
                and delivery.get("stage") == "drag"
                and cls._bounded_int(delivery.get("requested"), 2, 1_000_000)
                and cls._bounded_int(delivery.get("inserted"), 1, 1_000_000)
                and delivery["inserted"] < delivery["requested"]
            ):
                return "failed"
            return "invalid"
        if status != "ok" or structured.get("error") is not None:
            return "invalid"
        if scenario_id == "uia-snapshot":
            return (
                "passed"
                if tool_name == "uia_snapshot" and cls._uia_structure(data)
                else "invalid"
            )
        if scenario_id == "capture-explicit":
            return (
                "passed"
                if tool_name == "capture_diagnostics" and cls._capture_structure(data)
                else "invalid"
            )
        if scenario_id == "coordinates-mixed-dpi-negative-origin":
            return (
                cls._coordinate_structure(data)
                if tool_name == "screen_info"
                else "invalid"
            )
        return "passed"

    async def _sdk_exchange(
        self, *, tool_name: str, arguments: Mapping[str, object], scenario_id: str = ""
    ) -> str:
        """Run initialize/list/call through the supported MCP 1.x clients."""

        result = await _runner_sdk_tool_result(
            self._endpoint, self._transport, tool_name, arguments
        )
        return self._reduce_tool_result(result, tool_name, scenario_id)

    def observe(
        self,
        scenario_id: str,
        *,
        tool_name: str,
        arguments: Mapping[str, object],
    ) -> ScenarioObservation:
        try:
            outcome = asyncio.run(
                self._sdk_exchange(
                    tool_name=tool_name, arguments=arguments, scenario_id=scenario_id
                )
            )
        except Exception:
            outcome = "invalid"
        if outcome in {"invalid", "unavailable"}:
            return ScenarioObservation(
                scenario_id=scenario_id,
                delivery="not_started",
                schema_contract="invalid" if outcome == "invalid" else "not_applicable",
                fixture_observation="not_applicable",
                product_behavior="not_applicable",
                comparison="not_applicable",
            )
        if self._on_verified_exchange is not None:
            self._attesting_exchange = bool(
                self._on_verified_exchange(self._endpoint, self._transport, scenario_id)
            )
        failed = outcome == "failed"
        return ScenarioObservation(
            scenario_id=scenario_id,
            delivery="started" if failed else "verified",
            schema_contract="valid",
            fixture_observation="matches",
            product_behavior="failed" if failed else "passed",
            comparison="matches",
        )


def probe_clean_venv_integrity(installed_wheel: InstalledWheel) -> str:
    """Classify only the runner clean-venv token as normal/elevated/unavailable."""

    if os.name != "nt":
        return "unavailable"
    probe = (
        installed_wheel.command.parent
        / f".desktop-e2e-integrity-{secrets.token_hex(8)}.py"
    )
    source = """import ctypes
from ctypes import wintypes

class SidAndAttributes(ctypes.Structure):
    _fields_ = [(\"Sid\", wintypes.LPVOID), (\"Attributes\", wintypes.DWORD)]

class TokenMandatoryLabel(ctypes.Structure):
    _fields_ = [(\"Label\", SidAndAttributes)]

try:
    kernel32 = ctypes.windll.kernel32
    advapi32 = ctypes.windll.advapi32
    kernel32.GetCurrentProcess.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    advapi32.OpenProcessToken.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.HANDLE),
    ]
    advapi32.OpenProcessToken.restype = wintypes.BOOL
    advapi32.GetTokenInformation.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPVOID,
        wintypes.DWORD,
        ctypes.POINTER(wintypes.DWORD),
    ]
    advapi32.GetTokenInformation.restype = wintypes.BOOL
    advapi32.GetSidSubAuthorityCount.argtypes = [wintypes.LPVOID]
    advapi32.GetSidSubAuthorityCount.restype = ctypes.POINTER(ctypes.c_ubyte)
    advapi32.GetSidSubAuthority.argtypes = [wintypes.LPVOID, wintypes.DWORD]
    advapi32.GetSidSubAuthority.restype = ctypes.POINTER(wintypes.DWORD)
    token = wintypes.HANDLE()
    if not advapi32.OpenProcessToken(kernel32.GetCurrentProcess(), 0x0008, ctypes.byref(token)):
        raise OSError()
    try:
        needed = wintypes.DWORD()
        advapi32.GetTokenInformation(token, 25, None, 0, ctypes.byref(needed))
        if needed.value <= 0:
            raise OSError()
        buffer = ctypes.create_string_buffer(needed.value)
        if not advapi32.GetTokenInformation(token, 25, buffer, needed.value, ctypes.byref(needed)):
            raise OSError()
        label = ctypes.cast(buffer, ctypes.POINTER(TokenMandatoryLabel)).contents
        count = advapi32.GetSidSubAuthorityCount(label.Label.Sid)
        if not count or count.contents.value <= 0:
            raise OSError()
        rid = advapi32.GetSidSubAuthority(label.Label.Sid, count.contents.value - 1)
        if not rid:
            raise OSError()
        value = int(rid.contents.value)
        print(\"elevated\" if value >= 0x3000 else \"normal\" if value >= 0x2000 else \"unavailable\")
    finally:
        kernel32.CloseHandle(token)
except Exception:
    print(\"unavailable\")
"""
    try:
        probe.write_text(source, encoding="utf-8")
        value = _run_checked(
            [str(installed_wheel.python), str(probe)],
            cwd=installed_wheel.root,
            env=_isolated_child_environment(),
        ).strip()
    except Exception:
        return "unavailable"
    finally:
        try:
            probe.unlink()
        except FileNotFoundError:
            pass
    return value if value in {"normal", "elevated"} else "unavailable"


class RunnerOwnedHostSession:
    """Own Windows wheel, fixture, and installed-server proof for one run."""

    def __init__(
        self,
        *,
        mode: str,
        transport: str,
        public_endpoint: str | None,
        fixture_required: bool = True,
    ) -> None:
        self._mode = mode
        self._transport = transport
        self._public_endpoint = public_endpoint
        self._fixture_required = fixture_required
        self._temporary: tempfile.TemporaryDirectory[str] | None = None
        self._fixture: object | None = None
        self._control: object | None = None
        self._server: _SubprocessChild | None = None
        self.installed_wheel: InstalledWheel | None = None
        self.fixture_endpoint: str | None = None
        self.public_runtime: MatrixRuntime | None = None
        self._wire_verified_records: set[tuple[str, str, str]] = set()
        self._runner_preflight_records: dict[tuple[str, str, str], bool] = {}
        self._active_public_endpoint: str | None = None
        self._active_public_transport: str | None = None
        self._active_scenario_id: str | None = None
        self._active_child_tree_terminated = False
        self._cleanup_controller: _RunnerCleanupController | None = None
        self._fault_bootstrap: Path | None = None

    @staticmethod
    def _canonical_wire_records() -> Mapping[str, tuple[str, str, str]]:
        """Bind each allowed SDK exchange to one declared corpus record."""

        corpus = load_scenario_corpus(
            Path(__file__).resolve().parents[1]
            / "tests"
            / "desktop_e2e"
            / "scenarios"
            / "v1.json"
        )
        return {
            scenario.scenario_id: (
                scenario.scenario_id,
                scenario.transport,
                scenario.requested_profile.value,
            )
            for scenario in corpus.scenarios
        }

    def _mark_wire_exchange_verified(
        self, endpoint: str, transport: str, scenario_id: str
    ) -> bool:
        """Accept only the active row's real SDK exchange as attestation proof."""

        expected_path = "/mcp" if transport == "streamable_http" else "/sse"
        identity = self._canonical_wire_records().get(scenario_id)
        if (
            endpoint != self._active_public_endpoint
            or transport != self._active_public_transport
            or scenario_id != self._active_scenario_id
            or urlsplit(endpoint).path != expected_path
            or self._server is None
            or not self._server.running()
            or identity is None
            or identity[1] != transport
        ):
            return False
        self._wire_verified_records.add(identity)
        return True

    def _record_runner_preflight(
        self,
        scenario_id: str,
        transport: str,
        _preflight: HostPreflight,
        delivery_permitted: bool,
    ) -> bool:
        """Retain only the active row's runner-owned delivery eligibility fact."""

        identity = self._canonical_wire_records().get(scenario_id)
        if (
            scenario_id != self._active_scenario_id
            or transport != self._active_public_transport
            or self._server is None
            or not self._server.running()
            or identity is None
            or identity[1] != transport
        ):
            return False
        self._runner_preflight_records[identity] = delivery_permitted
        return True

    def final_evidence_attestation(
        self, report: DesktopE2EReport
    ) -> _RunnerEvidenceAttestation:
        """Mint promotion capability only after runner-owned evidence completes."""

        if (
            self.installed_wheel is None
            or self._fixture is None
            or self.fixture_endpoint is None
            or self.public_runtime is None
            or self._server is not None
            or self._active_public_endpoint is not None
            or self._active_scenario_id is not None
        ):
            raise ValueError("runner_evidence_lifecycle_incomplete")
        if (
            report.status is not TerminalStatusV1.PASSED
            or not _cleanup_zero(report.cleanup)
            or any(
                not _cleanup_zero(record.cleanup) for record in report.scenario_records
            )
        ):
            raise ValueError("runner_evidence_lifecycle_incomplete")
        expected_records = set(self._canonical_wire_records().values())
        report_records = {
            (record.scenario_id, record.transport, record.profile)
            for record in report.scenario_records
        }
        delivery_eligible_records = {
            (record.scenario_id, record.transport, record.profile)
            for record in report.scenario_records
            if _preflight_allows_delivery(
                record.preflight,
                HostStateProfile(record.profile),
                require_public_server=True,
                require_legacy_oracle=False,
            )
        }
        if (
            len(report.scenario_records) != len(expected_records)
            or report_records != expected_records
            or set(self._runner_preflight_records) != report_records
            or {
                identity
                for identity, delivery_permitted in self._runner_preflight_records.items()
                if delivery_permitted
            }
            != delivery_eligible_records
            or self._wire_verified_records != delivery_eligible_records
        ):
            raise ValueError("runner_evidence_lifecycle_incomplete")
        return _RunnerEvidenceAttestation(_RUNNER_EVIDENCE_CAPABILITY)

    @staticmethod
    def _endpoint_unreachable(endpoint: str) -> bool:
        parsed = urlsplit(ensure_loopback_url(endpoint))
        if parsed.hostname is None or parsed.port is None:
            return False
        try:
            with socket.create_connection((parsed.hostname, parsed.port), timeout=0.2):
                return False
        except OSError:
            return True

    def _dispose_active_server(self) -> bool:
        """End only the current runner child tree and prove its port is closed."""

        child = self._server
        endpoint = self._active_public_endpoint
        if child is None or endpoint is None:
            return False
        if not self._active_child_tree_terminated:
            try:
                ProcessSupervisor().dispose(child)
            except Exception:
                return False
            self._active_child_tree_terminated = True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            if self._endpoint_unreachable(endpoint):
                self._server = None
                self._active_public_endpoint = None
                self._active_public_transport = None
                self._active_scenario_id = None
                self._active_child_tree_terminated = False
                return True
            time.sleep(0.05)
        return False

    def _endpoint_for_transport(self, transport: str) -> str:
        """Derive one exact public route from the runner's literal-loopback binding."""

        if transport not in {"streamable_http", "sse"} or not isinstance(
            self._public_endpoint, str
        ):
            raise ValueError("runner_public_endpoint_transport")
        parsed = urlsplit(ensure_loopback_url(self._public_endpoint))
        if parsed.query or parsed.fragment:
            raise ValueError("runner_public_endpoint_transport")
        path = "/mcp" if transport == "streamable_http" else "/sse"
        return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))

    def _start_row_server(self, _scenario_id: str, transport: str) -> bool:
        """Launch a fresh installed-wheel server immediately before one preflight."""

        if (
            self.installed_wheel is None
            or self._mode == "legacy"
            or self._server is not None
        ):
            return False
        try:
            endpoint = self._endpoint_for_transport(transport)
        except ValueError:
            return False
        if not self._endpoint_unreachable(endpoint):
            return False
        command_transport = (
            "streamable-http" if transport == "streamable_http" else "sse"
        )
        try:
            host = urlsplit(endpoint).hostname or "127.0.0.1"
            port = str(urlsplit(endpoint).port)
            fault = _RUNNER_FAULT_SCENARIOS.get(_scenario_id)
            command: tuple[str, ...]
            if fault is not None:
                if self._fixture is None or self._fault_bootstrap is None:
                    return False
                response = self._fixture.inject_fault(  # type: ignore[attr-defined]
                    _scenario_id, fault[0]
                )
                if (
                    not isinstance(response, Mapping)
                    or response.get("fault") != "accepted"
                ):
                    return False
                command = (
                    str(self.installed_wheel.python),
                    str(self._fault_bootstrap),
                    "--fault",
                    fault[1],
                    "--transport",
                    command_transport,
                    "--host",
                    host,
                    "--port",
                    port,
                )
            else:
                command = (
                    str(self.installed_wheel.command),
                    "--serve",
                    "--transport",
                    command_transport,
                    "--host",
                    host,
                    "--port",
                    port,
                )
            self._server = launch_isolated_process(
                command,
                cwd=self.installed_wheel.root,
                input_enabled=True,
                require_control_lease=False,
            )
            self._active_public_endpoint = endpoint
            self._active_public_transport = transport
            self._active_scenario_id = _scenario_id
            self._active_child_tree_terminated = False
            self._wait_for_bound_server(endpoint)
            if self._cleanup_controller is None:
                return False
            self._cleanup_controller.begin_row()
            return True
        except Exception:
            if self._server is not None:
                self._dispose_active_server()
            return False

    def _wait_for_bound_server(self, endpoint: str) -> None:
        parsed = urlsplit(ensure_loopback_url(endpoint))
        host = parsed.hostname
        port = parsed.port
        if host is None or port is None:
            raise ValueError("runner_public_endpoint_invalid")
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            if self._server is None or not self._server.running():
                raise ValueError("runner_public_server_unavailable")
            try:
                with socket.create_connection((host, port), timeout=0.2):
                    if self._server.owns_listener(endpoint):
                        return
            except OSError:
                pass
            time.sleep(0.1)
        raise ValueError("runner_public_server_unavailable")

    def __enter__(self) -> RunnerOwnedHostSession:
        if os.name != "nt":
            raise ValueError("runner_windows_host_required")
        if self._mode not in {"public", "legacy", "differential"}:
            raise ValueError("matrix_mode_invalid")
        if self._transport not in {"streamable_http", "sse"}:
            raise ValueError("matrix_transport_invalid")
        if self._mode != "legacy" and self._public_endpoint is None:
            raise ValueError("runner_public_endpoint_required")
        self._temporary = tempfile.TemporaryDirectory(prefix="desktop-e2e-host-")
        try:
            repository_root = Path(__file__).resolve().parents[1]
            self.installed_wheel = InstalledWheelSupervisor(
                repository_root=repository_root,
                temporary_root=Path(self._temporary.name),
            ).prepare()
            fault_source = repository_root / "tests" / "desktop_e2e" / "fault_server.py"
            self._fault_bootstrap = Path(self._temporary.name) / "fault_server.py"
            self._fault_bootstrap.write_bytes(fault_source.read_bytes())
            if self._fixture_required:
                from tests.desktop_e2e.fixture_app import launch_fixture

                self._fixture, self._control = launch_fixture(
                    working_directory=Path(self._temporary.name),
                    platform_name="Windows",
                )
                if not self._fixture.start():  # type: ignore[attr-defined]
                    raise ValueError("runner_fixture_unavailable")
                self.fixture_endpoint = self._control.url  # type: ignore[attr-defined]
                fixture_controller: FixtureController = _RunnerFixtureController(
                    self._fixture
                )
            else:
                fixture_controller = _RunnerUnavailableFixtureController()
            adapter_factory: Callable[[str], ScenarioAdapter]
            if self._mode != "legacy":
                assert self._public_endpoint is not None
                self._endpoint_for_transport(self._transport)

                def endpoint_adapter_factory(
                    requested_transport: str,
                ) -> ScenarioAdapter:
                    return _RunnerPublicAdapter(
                        self._endpoint_for_transport(requested_transport),
                        requested_transport,
                        on_verified_exchange=self._mark_wire_exchange_verified,
                    )

                adapter_factory = endpoint_adapter_factory
            else:

                def unavailable_adapter_factory(_transport: str) -> ScenarioAdapter:
                    return _RunnerPublicAdapter(
                        "http://127.0.0.1:1/mcp", "streamable_http"
                    )

                adapter_factory = unavailable_adapter_factory
            self._cleanup_controller = _RunnerCleanupController(
                endpoint_provider=lambda: self._active_public_endpoint,
                transport_provider=lambda: self._active_public_transport,
                child_live=lambda: self._server is not None and self._server.running(),
                fixture_foreground=lambda: bool(
                    getattr(self._fixture, "delivery_attested", False)
                ),
                dispose_child=self._dispose_active_server,
            )
            self.public_runtime = MatrixRuntime(
                fixture=fixture_controller,
                cleanup=self._cleanup_controller,
                adapter_factory=adapter_factory,
                profile_probe=lambda _profile: probe_windows_host_state(
                    fixture_foreground=lambda: bool(
                        getattr(self._fixture, "delivery_attested", False)
                    ),
                    fixture_integrity=lambda: str(
                        getattr(
                            self._fixture, "observed_target_integrity", "unavailable"
                        )
                    ),
                    server_integrity=lambda: (
                        probe_clean_venv_integrity(self.installed_wheel)
                        if self.installed_wheel is not None
                        else "unavailable"
                    ),
                    public_server="available"
                    if self._server is not None
                    else "not_checked",
                    legacy_oracle="not_checked",
                ),
                before_scenario=self._start_row_server
                if self._mode != "legacy"
                else None,
                record_preflight=(
                    self._record_runner_preflight if self._mode != "legacy" else None
                ),
                require_legacy_oracle=False,
            )
            return self
        except Exception:
            self._close()
            raise

    def _close(self) -> None:
        errors: list[Exception] = []
        if self._server is not None:
            try:
                disposed = False
                for _attempt in range(2):
                    if self._dispose_active_server():
                        disposed = True
                        break
                    time.sleep(0.1)
                if not disposed:
                    errors.append(RuntimeError("runner_host_teardown_incomplete"))
            except Exception as exc:
                errors.append(exc)
        if self._fixture is not None:
            try:
                self._fixture.close()  # type: ignore[attr-defined]
            except Exception as exc:
                errors.append(exc)
            self._fixture = None
        self._control = None
        self._fault_bootstrap = None
        if self._temporary is not None:
            self._temporary.cleanup()
            self._temporary = None
        if errors:
            raise ValueError("runner_host_teardown_incomplete") from errors[0]

    def __exit__(self, exc_type: object, _value: object, _traceback: object) -> None:
        try:
            self._close()
        except ValueError:
            if exc_type is None:
                raise


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="desktop_e2e")
    parser.add_argument("--print-terminal-taxonomy", action="store_true")
    parser.add_argument(
        "--mode", choices=("public", "legacy", "differential"), default="public"
    )
    parser.add_argument(
        "--transport", choices=("streamable_http", "sse"), default="streamable_http"
    )
    parser.add_argument(
        "--profile",
        choices=tuple(item.value for item in HostStateProfile),
        default="normal",
    )
    parser.add_argument("--report-root", type=Path)
    parser.add_argument("--public-url")
    parser.add_argument("--fixture-url")
    parser.add_argument("--legacy-url")
    parser.add_argument("--runtime-factory")
    parser.add_argument("--artifact", type=Path)
    parser.add_argument(
        "--scope-only",
        action="store_true",
        help="Run only the requested public transport/profile scope; do not write or promote evidence.",
    )
    return parser


def _emit_prerequisite_outcome(mode: str, reason: TerminalReasonV1) -> int:
    """Return a closed, report-free terminal outcome for known prerequisites."""

    payload: dict[str, str] = {
        "status": TerminalStatusV1.BLOCKED.value,
        "reason": reason.value,
    }
    if mode == "differential":
        payload["comparison_state"] = "not_compared"
    print(json.dumps(payload, sort_keys=True))
    return 1


def _prerequisite_reason(mode: str, error: ValueError) -> TerminalReasonV1 | None:
    """Only enumerated environment failures are prerequisite refusals."""

    failure = str(error)
    known = {
        "runner_windows_host_required": TerminalReasonV1.UNSUPPORTED_PLATFORM,
        "runner_fixture_unavailable": TerminalReasonV1.FIXTURE_UNAVAILABLE,
        "runner_public_server_unavailable": TerminalReasonV1.PUBLIC_SERVER_UNAVAILABLE,
    }
    if mode == "differential" and failure in {
        "host_runtime_unconfigured",
        "legacy_runtime_required",
    }:
        return TerminalReasonV1.LEGACY_ORACLE_UNAVAILABLE
    return known.get(failure)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.print_terminal_taxonomy:
        print(canonical_terminal_taxonomy_json())
        return 0
    if args.report_root is None or args.fixture_url is None:
        _parser().error("--report-root and --fixture-url are required for a host mode")
    if args.mode == "public":
        if args.public_url is None:
            _parser().error("--public-url is required for --mode public")
    elif args.mode == "legacy":
        if args.legacy_url is None:
            _parser().error("--legacy-url is required for --mode legacy")
    else:
        if args.public_url is None:
            _parser().error("--public-url is required for --mode differential")
        if args.legacy_url is None:
            _parser().error("--legacy-url is required for --mode differential")
    if args.mode == "legacy":
        return _emit_prerequisite_outcome(
            args.mode, TerminalReasonV1.LEGACY_ORACLE_UNAVAILABLE
        )
    try:
        ensure_external_report_root(args.report_root)
        if args.public_url is not None:
            ensure_loopback_url(args.public_url)
        ensure_loopback_url(args.fixture_url)
        if args.legacy_url is not None:
            ensure_loopback_url(args.legacy_url)
        with HostRunLock():
            with RunnerOwnedHostSession(
                mode=args.mode,
                transport=args.transport,
                public_endpoint=args.public_url,
                fixture_required=not (
                    args.scope_only and args.profile in {"locked", "unavailable"}
                ),
            ) as runner_session:
                if args.mode == "public":
                    config = _runner_owned_public_config(runner_session)
                else:
                    assert runner_session.fixture_endpoint is not None
                    config = load_host_matrix_config(
                        args.runtime_factory,
                        public_endpoint=args.public_url,
                        fixture_endpoint=runner_session.fixture_endpoint,
                        legacy_endpoint=args.legacy_url,
                        transport=args.transport,
                    )
                if args.scope_only:
                    if args.artifact is not None:
                        raise ValueError("scoped_artifact_forbidden")
                    report = execute_configured_host_scope(
                        mode=args.mode,
                        transport=args.transport,
                        profile=args.profile,
                        report_root=args.report_root,
                        config=config,
                        runner_session=runner_session,
                    )
                else:
                    report = execute_configured_host_mode(
                        mode=args.mode,
                        transport=args.transport,
                        profile=args.profile,
                        report_root=args.report_root,
                        config=config,
                        runner_session=runner_session,
                        artifact=args.artifact,
                    )
    except ValueError as error:
        prerequisite = _prerequisite_reason(args.mode, error)
        if prerequisite is not None:
            return _emit_prerequisite_outcome(args.mode, prerequisite)
        failure = {
            "status": TerminalStatusV1.FAILED.value,
            "reason": TerminalReasonV1.SCHEMA_CONTRACT_INVALID.value,
        }
        if args.mode == "differential":
            failure["comparison_state"] = "not_compared"
        print(json.dumps(failure, sort_keys=True))
        return 1
    payload: dict[str, str] = {
        "status": report.status.value,
        "reason": report.reason.value,
    }
    if args.mode == "differential":
        assert report.comparison_state is not None
        payload["comparison_state"] = report.comparison_state
    print(json.dumps(payload, sort_keys=True))
    return 0 if report.status is TerminalStatusV1.PASSED else 1


if __name__ == "__main__":
    raise SystemExit(main())
