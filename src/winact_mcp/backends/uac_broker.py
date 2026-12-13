"""On-demand UAC consent broker. No shell, text entry, or caller-chosen paths.

The signed task runs the dispatcher as SYSTEM in session 0. It duplicates only
its own token into the requesting console session and starts the same signed
executable on Winlogon. The worker exits after one bounded request.
"""
from __future__ import annotations

import base64
import hashlib
import io
import importlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import threading
import time

TASK = "CodexMcpUacBroker"
MAX_REQUEST = 8192
MAX_RESPONSE = 16 * 1024 * 1024
PROMPT_TTL = 30
_LOCK = threading.Lock()
_PROMPTS: dict[str, dict] = {}


def ipc_root() -> Path:
    return Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "WinAct" / "uac-ipc"


def _check_ipc_paths() -> None:
    # Installer protects both directories against ordinary-user replacement.
    # Refuse junctions/symlinks even when created by an administrator.
    import stat
    root = ipc_root()
    for path in [root.parent, root, *(root / name for name in ("request.json", "request.tmp", "response.json", "response.tmp"))]:
        try:
            info = path.lstat()
        except FileNotFoundError:
            if path in (root.parent, root):
                raise PermissionError("UAC IPC is not provisioned")
            continue
        if getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise PermissionError("UAC IPC reparse points are forbidden")


def validate_request(request: dict, *, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    if not isinstance(request, dict) or request.get("op") not in {"inspect", "respond"}:
        raise ValueError("unsupported UAC operation")
    allowed = {"op", "nonce", "deadline", "session_id", "user_sid", "decision", "fingerprint"}
    if set(request) - allowed:
        raise ValueError("unknown UAC request fields")
    nonce = request.get("nonce")
    if not isinstance(nonce, str) or len(nonce) != 64 or any(c not in "0123456789abcdef" for c in nonce):
        raise ValueError("invalid request nonce")
    deadline = request.get("deadline")
    if isinstance(deadline, bool) or not isinstance(deadline, (int, float)) or not now < deadline <= now + PROMPT_TTL:
        raise ValueError("expired or invalid UAC request deadline")
    if type(request.get("session_id")) is not int or request["session_id"] <= 0:
        raise ValueError("invalid interactive session")
    if not isinstance(request.get("user_sid"), str) or not request["user_sid"].startswith("S-1-5-21-"):
        raise ValueError("invalid requesting user SID")
    if request["op"] == "respond":
        if request.get("decision") not in {"approve", "deny"}:
            raise ValueError("decision must be approve or deny")
        fp = request.get("fingerprint")
        if not isinstance(fp, str) or len(fp) != 64 or any(c not in "0123456789abcdef" for c in fp):
            raise ValueError("invalid prompt fingerprint")
    return request


def prompt_fingerprint(identity: dict, controls: list[dict]) -> str:
    body = {"identity": identity, "controls": controls}
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _read_request() -> dict:
    _check_ipc_paths()
    path = ipc_root() / "request.json"
    if path.stat().st_size > MAX_REQUEST:
        raise ValueError("UAC request too large")
    return validate_request(json.loads(path.read_text(encoding="utf-8")))


def _write_response(result: dict, nonce: str) -> None:
    _check_ipc_paths()
    root = ipc_root()
    data = json.dumps({**result, "nonce": nonce}, ensure_ascii=False).encode("utf-8")
    if len(data) > MAX_RESPONSE:
        raise ValueError("UAC response too large")
    temp = root / "response.tmp"
    temp.write_bytes(data)
    temp.replace(root / "response.json")


def _check_session(request: dict) -> None:
    win32security = importlib.import_module("win32security")
    win32ts = importlib.import_module("win32ts")
    session = win32ts.WTSGetActiveConsoleSessionId()
    if session != request["session_id"]:
        raise PermissionError("console session changed")
    user = win32ts.WTSQuerySessionInformation(None, session, win32ts.WTSUserName)
    domain = win32ts.WTSQuerySessionInformation(None, session, win32ts.WTSDomainName)
    sid, _, _ = win32security.LookupAccountName(None, domain + "\\" + user)
    if win32security.ConvertSidToStringSid(sid) != request["user_sid"]:
        raise PermissionError("console user changed")


def _require_system() -> None:
    from . import desktop_security
    if desktop_security.process_identity()["user_sid"] != "S-1-5-18":
        raise PermissionError("UAC worker requires SYSTEM")
    if not getattr(sys, "frozen", False):
        raise PermissionError("UAC worker requires the installed signed executable")


def dispatch() -> int:
    """Fixed SYSTEM task entry. Never start MCP networking in this mode."""
    request = None
    try:
        _require_system()
        request = _read_request()
        _check_session(request)
        win32api = importlib.import_module("win32api")
        win32con = importlib.import_module("win32con")
        win32event = importlib.import_module("win32event")
        win32process = importlib.import_module("win32process")
        win32security = importlib.import_module("win32security")
        source = win32security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_ALL_ACCESS)
        privileges = [(win32security.LookupPrivilegeValue(None, name), win32con.SE_PRIVILEGE_ENABLED)
                      for name in ("SeTcbPrivilege", "SeAssignPrimaryTokenPrivilege", "SeIncreaseQuotaPrivilege")]
        win32security.AdjustTokenPrivileges(source, False, privileges)
        token = win32security.DuplicateTokenEx(
            source, win32security.SecurityImpersonation, win32con.TOKEN_ALL_ACCESS,
            win32security.TokenPrimary,
        )
        try:
            win32security.SetTokenInformation(token, win32security.TokenSessionId, request["session_id"])
            startup = win32process.STARTUPINFO()
            startup.lpDesktop = r"WinSta0\Winlogon"
            exe = str(Path(sys.executable).resolve())
            process, thread, _, _ = win32process.CreateProcessAsUser(
                token, exe, subprocess.list2cmdline([exe, "--uac-worker"]), None, None,
                False, win32con.CREATE_NO_WINDOW, None, str(Path(exe).parent), startup,
            )
            try:
                remaining = max(1, int((request["deadline"] - time.time()) * 1000))
                if win32event.WaitForSingleObject(process, remaining) == win32event.WAIT_TIMEOUT:
                    win32api.TerminateProcess(process, 1)
                    raise TimeoutError("UAC worker deadline exceeded")
                if win32process.GetExitCodeProcess(process) != 0:
                    # Preserve the worker's specific refusal (unsupported UI,
                    # changed desktop, credentials) rather than masking it.
                    response = ipc_root() / "response.json"
                    if response.exists() and response.stat().st_size <= MAX_RESPONSE:
                        value = json.loads(response.read_text(encoding="utf-8"))
                        if value.get("nonce") == request["nonce"]:
                            return 0
                    raise RuntimeError("UAC worker failed")
            finally:
                thread.Close()
                process.Close()
        finally:
            token.Close()
            source.Close()
        return 0
    except Exception as exc:
        if request:
            _write_response({"status": "UAC_UNAVAILABLE", "error": str(exc)}, request["nonce"])
        return 1


def read_consent_controls(raw, pid: int):
    controls = []
    buttons = {}
    # Read raw UIA properties: wrapper enumeration silently skips COM failures.
    # A missing credential control must make inspection fail, not be skipped.
    for index in range(raw.Length):
        control = raw.GetElement(index)
        kind = control.CurrentControlType
        if control.CurrentProcessId != pid:
            raise PermissionError("foreign process in consent UI tree")
        if kind in {50003, 50004} or bool(control.CurrentIsPassword):
            raise PermissionError("credential prompts are unsupported")
        name = control.CurrentName
        automation_id = control.CurrentAutomationId
        rect = control.CurrentBoundingRectangle
        entry = {"type": kind, "name": name, "id": automation_id,
                 "rect": [rect.left, rect.top, rect.right, rect.bottom]}
        controls.append(entry)
        if kind == 50000 and name.replace("&", "").strip().lower() in {"yes", "да", "no", "нет"}:
            decision = "approve" if name.replace("&", "").strip().lower() in {"yes", "да"} else "deny"
            if decision in buttons:
                raise PermissionError("ambiguous consent buttons")
            buttons[decision] = control
    if set(buttons) != {"approve", "deny"}:
        raise PermissionError("not a supported Yes/No consent prompt")
    return controls, buttons


def _consent_snapshot(request: dict):
    from . import desktop_security
    win32gui = importlib.import_module("win32gui")
    win32process = importlib.import_module("win32process")
    pywintypes = importlib.import_module("pywintypes")

    _check_session(request)
    if desktop_security.desktop_name().lower() != "winlogon":
        raise PermissionError("no active secure UAC desktop")
    matches = []
    expected = os.path.normcase(os.path.join(os.environ["SystemRoot"], "System32", "consent.exe"))
    for pid in win32process.EnumProcesses():
        if not pid:
            continue
        try:
            path, created = _process_details(pid)
        except (OSError, pywintypes.error):
            # Processes may disappear or deny query access during enumeration.
            continue
        if os.path.normcase(path) != expected:
            continue
        identity = desktop_security.process_identity(pid)
        if identity["session_id"] != request["session_id"] or identity["user_sid"] != "S-1-5-18":
            continue
        matches.append((pid, created))
    if len(matches) != 1:
        raise PermissionError("expected exactly one trusted consent process; lock/logon screens are unsupported")
    pid, created = matches[0]
    windows = []
    def collect(hwnd, _):
        if (win32gui.IsWindowVisible(hwnd)
                and win32process.GetWindowThreadProcessId(hwnd)[1] == pid
                and win32gui.GetClassName(hwnd) in {"Credential Dialog Xaml Host", "#32770"}):
            windows.append(hwnd)
    win32gui.EnumWindows(collect, None)
    if len(windows) != 1:
        raise PermissionError("consent dialog is missing or ambiguous")
    hwnd = windows[0]
    uia = _create_automation()
    dialog = uia.ElementFromHandle(hwnd)
    raw = dialog.FindAll(4, uia.CreateTrueCondition())  # TreeScope_Descendants
    controls, buttons = read_consent_controls(raw, pid)
    if not win32gui.IsWindow(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
        raise PermissionError("consent window changed")
    identity = {"pid": pid, "created": created, "hwnd": hwnd,
                "session_id": request["session_id"], "user_sid": request["user_sid"]}
    fingerprint = prompt_fingerprint(identity, controls)
    return fingerprint, controls, buttons, dialog.CurrentBoundingRectangle


def _invoke(button) -> None:
    from winact_mcp._generated.uiautomation import IUIAutomationInvokePattern
    button.GetCurrentPattern(10000).QueryInterface(IUIAutomationInvokePattern).Invoke()


def _process_details(pid: int) -> tuple[str, float]:
    """Read the full image through Win32 and creation time through pywin32."""
    import ctypes
    from ctypes import wintypes

    win32api = importlib.import_module("win32api")
    win32process = importlib.import_module("win32process")
    process = win32api.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    try:
        kernel32 = getattr(ctypes, "WinDLL")("kernel32", use_last_error=True)
        query = kernel32.QueryFullProcessImageNameW
        query.argtypes = (wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                          ctypes.POINTER(wintypes.DWORD))
        query.restype = wintypes.BOOL
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if not query(int(process), 0, buffer, ctypes.byref(size)):
            raise getattr(ctypes, "WinError")()
        created = win32process.GetProcessTimes(process)["CreationTime"].timestamp()
        return buffer.value, float(created)
    finally:
        process.Close()


def _create_automation():
    from .uia_worker import _load_comtypes_client, _CUI_AUTOMATION_CLSID
    client = _load_comtypes_client()
    from winact_mcp._generated import uiautomation
    return client.CreateObject(
        _CUI_AUTOMATION_CLSID, interface=uiautomation.IUIAutomation,
    )


def worker() -> int:
    """Keep all UIA COM ownership off a possibly STA-initialized entry thread."""
    result = 1

    def run() -> None:
        nonlocal result
        try:
            result = _worker_impl()
        except Exception:
            # Even failure to publish a refusal must remain fail-closed.
            result = 1

    thread = threading.Thread(target=run, name="uac-consent-worker", daemon=False)
    thread.start()
    # The dispatcher owns the process deadline. Never return while this thread
    # can still invoke consent, or move COM objects across apartments.
    thread.join()
    return result


def _worker_impl() -> int:
    request = None
    initialized = False
    buttons = {}
    current_buttons = {}
    try:
        _require_system()
        request = _read_request()
        from .win32 import configure_dpi_awareness
        # First MSS setup changes process awareness; establish it before UIA
        # fingerprints in both inspect and respond to keep bounds consistent.
        configure_dpi_awareness()
        from .uia_worker import _co_initialize
        _co_initialize()
        initialized = True
        fingerprint, controls, buttons, rect = _consent_snapshot(request)
        if request["op"] == "inspect":
            mss = importlib.import_module("mss")
            from PIL import Image
            with mss.mss() as capture:
                shot = capture.grab({"left": rect.left, "top": rect.top,
                                     "width": rect.right - rect.left, "height": rect.bottom - rect.top})
                png = io.BytesIO()
                Image.frombytes("RGB", shot.size, shot.rgb).save(png, format="PNG")
            latest_fp, _, _, _ = _consent_snapshot(request)
            validate_request(request)
            if latest_fp != fingerprint:
                raise PermissionError("UAC prompt changed during capture")
            _write_response({"status": "UAC_PROMPT", "fingerprint": fingerprint,
                             "controls": controls, "image_base64": base64.b64encode(png.getvalue()).decode()}, request["nonce"])
        else:
            if fingerprint != request["fingerprint"]:
                raise PermissionError("UAC prompt changed since inspection")
            # Consume request before effect: a task retry cannot approve twice.
            (ipc_root() / "request.json").unlink()
            validate_request(request)
            _check_session(request)
            current_fp, _, current_buttons, _ = _consent_snapshot(request)
            if current_fp != fingerprint:
                raise PermissionError("UAC prompt changed immediately before response")
            validate_request(request)
            _check_session(request)
            _invoke(current_buttons[request["decision"]])
            _write_response({"status": "UAC_RESPONSE_SENT", "decision": request["decision"],
                             "fingerprint": fingerprint}, request["nonce"])
        return 0
    except Exception as exc:
        if request:
            _write_response({"status": "UAC_UNAVAILABLE", "error": str(exc)}, request["nonce"])
        return 1
    finally:
        if initialized:
            buttons.clear()
            current_buttons.clear()
            from .uia_worker import _co_uninitialize
            _co_uninitialize()


def _task_state(*, start: bool = False) -> int:
    pythoncom = importlib.import_module("pythoncom")
    client = importlib.import_module("win32com.client")
    pythoncom.CoInitialize()
    try:
        service = client.Dispatch("Schedule.Service")
        service.Connect()
        task = service.GetFolder("\\").GetTask(TASK)
        if start:
            task.Run(None)
        return int(task.State)
    finally:
        pythoncom.CoUninitialize()


def _request(op: str, **extra) -> dict:
    from . import desktop_security
    identity = desktop_security.process_identity()
    request = {"op": op, "nonce": secrets.token_hex(32), "deadline": time.time() + 20,
               "session_id": identity["session_id"], "user_sid": identity["user_sid"], **extra}
    validate_request(request)
    while _task_state() in {2, 4}:  # queued/running; IgnoreNew must not drop a request
        if time.time() >= request["deadline"]:
            raise TimeoutError("previous UAC task has not exited; no retry")
        time.sleep(0.1)
    _check_ipc_paths()
    root = ipc_root()
    if not root.is_dir():
        raise PermissionError("UAC broker is not provisioned")
    response = root / "response.json"
    response.unlink(missing_ok=True)
    temp = root / "request.tmp"
    temp.write_text(json.dumps(request), encoding="utf-8")
    temp.replace(root / "request.json")
    _task_state(start=True)
    while time.time() < request["deadline"]:
        if response.exists():
            if response.stat().st_size > MAX_RESPONSE:
                raise ValueError("UAC response too large")
            value = json.loads(response.read_text(encoding="utf-8"))
            if value.get("nonce") == request["nonce"]:
                if _task_state() not in {2, 4}:
                    return value
        time.sleep(0.1)
    raise TimeoutError("UAC broker timed out; no automatic retry")


def inspect_prompt(*, enabled: bool) -> dict:
    if not enabled:
        return {"status": "UAC_DISABLED"}
    with _LOCK:
        result = _request("inspect")
        if result.get("status") == "UAC_PROMPT":
            token = secrets.token_urlsafe(32)
            from . import desktop_security
            _PROMPTS.clear()
            _PROMPTS[token] = {"fingerprint": result["fingerprint"], "expires": time.monotonic() + PROMPT_TTL,
                               "expires_wall": time.time() + PROMPT_TTL,
                               "identity": desktop_security.process_identity()}
            result["prompt_id"] = token
            result["expires_in_seconds"] = PROMPT_TTL
        result.pop("nonce", None)
        return result


def respond(prompt_id: str, decision: str, *, enabled: bool) -> dict:
    if not enabled:
        return {"status": "UAC_DISABLED"}
    if decision not in {"approve", "deny"}:
        return {"status": "INVALID_UAC_DECISION"}
    with _LOCK:
        prompt = _PROMPTS.pop(prompt_id, None)
        if not prompt or time.monotonic() >= prompt["expires"]:
            return {"status": "UAC_PROMPT_EXPIRED"}
        from . import desktop_security
        if desktop_security.process_identity() != prompt["identity"]:
            return {"status": "UAC_SESSION_CHANGED"}
        result = _request("respond", decision=decision, fingerprint=prompt["fingerprint"],
                          deadline=min(time.time() + 20, prompt["expires_wall"]))
        result.pop("nonce", None)
        return result
