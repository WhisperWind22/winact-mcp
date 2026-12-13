from __future__ import annotations

import base64
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
from typing import Any, Protocol, cast

import pytest
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from winact_mcp.config.settings import (
    host_is_allowed,
    origin_is_allowed,
    redact_sensitive,
    validate_runtime_config,
)
from winact_mcp.extensions.providers import ProviderRequest
from winact_mcp.runtime import RuntimeConfig
from winact_mcp.server import AppConfig, create_app
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools import automation, input as input_tools, windows
from winact_mcp.schemas import ToolResultEnvelope
from winact_mcp.tools.context import ToolContext


class _ContextBoundToolFn(Protocol):
    args: tuple[ToolContext, ...]


class AllowPolicy:
    input_enabled = True

    def __init__(self, allowed: bool = True) -> None:
        self.allowed = allowed
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def allow_tool(self, name: str, arguments: dict[str, Any]) -> bool:
        self.calls.append((name, arguments))
        return self.allowed


class WinBackend:
    def __init__(self) -> None:
        self.launches: list[dict[str, Any]] = []

    def launch_app(self, **kwargs: Any) -> dict[str, Any]:
        self.launches.append(kwargs)
        return {"pid": 5}

    def window_op(self, hwnd: int, *, op: str, force: bool = False) -> dict[str, Any]:
        return {"ok": True}


class InputBackend:
    name = "fake"

    def __init__(self) -> None:
        self.keys: list[str] = []

    def key_up(self, key: str) -> None:
        self.keys.append(key)

    def mouse_up(self, *, button: str) -> None:  # pragma: no cover - exercised indirectly
        pass


@dataclass
class BigFrame:
    width: int = 20_000_000
    height: int = 1
    stride: int = 0
    pixel_format: str = "RGB8"
    data: bytes = b""
    backend: str = "big"


class BigCapture:
    def capture(self, **kwargs: Any) -> BigFrame:
        return BigFrame()


@dataclass
class _SafeWriterFrame:
    width: int = 2
    height: int = 2
    stride: int = 6
    pixel_format: str = "RGB8"
    data: bytes = b"\x00\x00\x00\xff\xff\xff" * 2
    backend: str = "security-spy"


class _SafeWriterCapture:
    name = "security-spy"

    def __init__(self) -> None:
        self.calls = 0

    def capture(self, **kwargs: Any) -> _SafeWriterFrame:
        self.calls += 1
        return _SafeWriterFrame()


def _target_symlink(target: Path, outside: Path) -> None:
    try:
        target.symlink_to(outside)
    except (NotImplementedError, OSError) as exc:
        reason = f"required target symlink unavailable: {exc}"
        if os.environ.get("WINACT_MCP_STRICT_WINDOWS_GATE") == "1":
            pytest.fail(reason)
        pytest.skip(reason)


def _assert_sanitized_writer_error(result: Any, *private_paths: Path) -> None:
    rendered = json.dumps(getattr(result, "data", {}), default=str) + "\n" + str(
        getattr(result, "text", "")
    )
    for private_path in private_paths:
        assert str(private_path) not in rendered
    assert "Traceback" not in rendered


def test_host_origin_boundary_rejects_before_dispatch() -> None:
    called = False

    def server_info() -> ToolResultEnvelope:
        nonlocal called
        called = True
        return ToolResultEnvelope(status="ok", tool="server_info", text="{}")

    app = create_app(AppConfig(port=8767), handlers={"server_info": server_info})
    client = TestClient(app.streamable_http_app())
    bad_host = client.post("/mcp", headers={"host": "evil.example:8767"}, json={})
    assert bad_host.status_code == 403
    assert bad_host.json()["code"] == "host_not_allowed"
    bad_origin = client.post(
        "/mcp",
        headers={"host": "127.0.0.1:8767", "origin": "http://evil.example:8767"},
        json={},
    )
    assert bad_origin.status_code == 403
    assert bad_origin.json()["code"] == "origin_not_allowed"
    assert called is False


def test_strict_host_and_origin_include_port() -> None:
    assert host_is_allowed("127.0.0.1:8767", ["127.0.0.1"], port=8767)
    assert not host_is_allowed("127.0.0.1:9999", ["127.0.0.1"], port=8767)
    assert origin_is_allowed("http://127.0.0.1:8767", ["http://127.0.0.1:8767"])
    assert not origin_is_allowed("http://127.0.0.1:9999", ["http://127.0.0.1:8767"])


def test_non_loopback_modes_fail_closed_without_real_auth_tls() -> None:
    assert RuntimeConfig(bind_host="0.0.0.0").validation()["status"] == "error"
    try:
        create_app(AppConfig(host="0.0.0.0"))
    except ValueError as exc:
        assert "remote_http_mode_unsupported" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("non-loopback create_app should fail")
    assert validate_runtime_config(
        bind_host="192.0.2.10",
        sse_port=8767,
        streamable_http_port=8767,
        allowed_file_roots=("/tmp",),
        destructive_policy="require_force",
    )["status"] == "error"


def test_launch_app_requires_explicit_allowlist_and_redacted_refusals(tmp_path: Path) -> None:
    exe = tmp_path / "tool.exe"
    exe.write_text("stub")
    backend = WinBackend()
    context = ToolContext(backends={"windows": backend}, policy=AllowPolicy(True), config={"destructive_policy": "require_force"})
    denied = windows.launch_app(context, str(exe), args=["--token=SECRET"], cwd=str(tmp_path), force=True)
    assert denied.status == "policy_denied"
    assert denied.data == {
        "status": "POLICY_DENIED",
        "code": "policy_denied",
        "policy_mode": "require_force",
        "tool": "launch_app",
        "allowed": False,
        "reason": "launch_allowlist_required",
    }
    assert "SECRET" not in denied.text
    assert backend.launches == []

    allowed = ToolContext(
        backends={"windows": backend},
        policy=AllowPolicy(True),
        config={"launch_app": {"allowed_roots": [str(tmp_path)], "max_args": 2}},
    )
    ok = windows.launch_app(allowed, str(exe), args=["--safe"], cwd=str(tmp_path), force=True)
    assert ok.status == "ok"
    assert backend.launches[-1]["args"] == ["--safe"]
    assert windows.launch_app(allowed, "cmd.exe", force=True).data["reason"] == "shell_targets_denied"
    assert windows.launch_app(allowed, r"\\server\share\evil.exe", force=True).data["reason"] == "unsafe_target"


def test_destructive_policy_refusal_matrix_is_structured() -> None:
    denied = ToolContext(backends={"windows": WinBackend()}, policy=AllowPolicy(False), config={"destructive_policy": "deny"})
    result = windows.window_close(denied, 99)
    assert result.status == "policy_denied"
    assert set(result.data) == {"status", "code", "policy_mode", "tool", "allowed", "reason"}
    assert result.data["policy_mode"] == "deny"


def test_redaction_and_payload_macro_bounds() -> None:
    assert redact_sensitive({"Authorization": "Bearer SECRET", "nested": {"token": "abc"}}) == {
        "Authorization": "[REDACTED]",
        "nested": {"token": "[REDACTED]"},
    }
    shot = automation.template_match(ToolContext(backends={"capture": BigCapture()}), template_png_b64="A" * (12 * 1024 * 1024 + 1))
    assert shot.error == "ValueError"
    capture = ToolContext(backends={"capture": BigCapture()})
    # Oversized dimensions are rejected before image response allocation.
    from winact_mcp.tools import observe

    res = observe.screenshot(capture)
    assert res.status == "unavailable"
    batch = automation.batch(ToolContext(), [{"tool": "sleep", "args": {"seconds": 999}, "repeat": 999}], compact=True)
    assert batch.data["expanded_count"] <= 250
    assert batch.data["truncated"] is True


def test_external_provider_request_has_no_core_authority_or_private_material() -> None:
    request = ProviderRequest(provider_id="synthetic", features=("snapshot",))
    private_authority = {
        "tool_context", "registry", "policy", "topology", "redactor",
        "runtime_config", "sidecar", "paths", "diagnostics", "screenshot",
        "logs", "raw_config",
    }
    assert private_authority.isdisjoint(dir(request))


def test_release_operations_bypass_policy_mismatch_and_missing_backend() -> None:
    registry = HeldInputRegistry()
    registry.key_down("shift", "fake")
    no_backend = ToolContext(backends={"input_registry": registry}, policy=AllowPolicy(False))
    key = input_tools.key_up(no_backend, "shift", expected_app="missing", fail_on_mismatch=True)
    assert key.status == "ok"
    assert key.data["status"] == "release_attempted"
    # A failed release (no backend available to actually deliver the
    # key-up) must NOT clear the held-input record -- the key may still be
    # physically down at the OS level, so the registry entry has to survive
    # for later recovery (CR-01 / Pitfall 4).
    assert registry.snapshot()["counts"]["keys"] == 1

    registry.key_down("ctrl", "fake")
    with_backend = ToolContext(backends={"input_registry": registry, "input": InputBackend()}, policy=AllowPolicy(False))
    stopped = input_tools.stop_all_input(with_backend)
    assert stopped.status == "ok"
    assert stopped.data["held_after"]["counts"] == {"keys": 0, "buttons": 0}


def _asgi_request(headers: list[tuple[bytes, bytes]]) -> tuple[int, dict[str, Any], int]:
    import asyncio
    import json as _json

    calls = 0

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        nonlocal calls
        calls += 1
        await send({"type": "http.response.start", "status": 204, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    from winact_mcp.server import HostOriginMiddleware

    guarded = HostOriginMiddleware(
        app,
        allowed_hosts=("127.0.0.1", "localhost", "::1"),
        allowed_origins=(
            "http://127.0.0.1:8767",
            "http://localhost:8767",
            "http://[::1]:8767",
        ),
        port=8767,
        protected_paths=("/mcp",),
    )
    messages: list[Message] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: Message) -> None:
        messages.append(message)

    scope = {"type": "http", "path": "/mcp", "headers": headers}
    asyncio.run(guarded(scope, receive, send))
    start = next(item for item in messages if item["type"] == "http.response.start")
    body = b"".join(item.get("body", b"") for item in messages if item["type"] == "http.response.body")
    payload = _json.loads(body.decode("utf-8")) if body else {}
    return int(start["status"]), payload, calls


def test_asgi_missing_origin_allowed_only_with_valid_host() -> None:
    assert _asgi_request([(b"host", b"127.0.0.1:8767")]) == (204, {}, 1)
    status, payload, calls = _asgi_request([(b"host", b"evil.example:8767")])
    assert status == 403
    assert payload["code"] == "host_not_allowed"
    assert calls == 0


def test_asgi_strict_host_origin_hostile_variants() -> None:
    good_hosts = [b"127.0.0.1:8767", b"localhost:8767", b"[::1]:8767"]
    good_origins = [b"http://127.0.0.1:8767", b"http://localhost:8767", b"http://[::1]:8767"]
    for host, origin in zip(good_hosts, good_origins, strict=True):
        assert _asgi_request([(b"host", host), (b"origin", origin)])[0] == 204

    bad_hosts = [
        b"http://127.0.0.1:8767",
        b"user@127.0.0.1:8767",
        b"127.0.0.1:8767/path",
        b"127.0.0.1:8767?x=1",
        b"127.0.0.1:8767#frag",
        b"127.0.0.1:8767,localhost:8767",
        b"127.0.0.1:notaport",
        b"127.0.0.1:99999",
        b"127.0.0.1:8767 ",
        b"::1",
    ]
    for host in bad_hosts:
        status, payload, calls = _asgi_request([(b"host", host), (b"origin", b"http://127.0.0.1:8767")])
        assert (status, payload["code"], calls) == (403, "host_not_allowed", 0)

    duplicate_host = _asgi_request([(b"host", b"127.0.0.1:8767"), (b"host", b"localhost:8767")])
    assert duplicate_host[0] == 403 and duplicate_host[1]["code"] == "host_not_allowed" and duplicate_host[2] == 0

    bad_origins = [
        b"",
        b"http://127.0.0.1:8767/",
        b"http://127.0.0.1:8767/path",
        b"http://127.0.0.1:8767?x=1",
        b"http://127.0.0.1:8767#frag",
        b"http://user:pass@127.0.0.1:8767",  # pragma: allowlist secret -- Rejected synthetic Basic Auth Origin.
        b"http://127.0.0.1:8767,http://localhost:8767",
        b"ftp://127.0.0.1:8767",
        b"http://127.0.0.1:99999",
        b"http://127.0.0.1:8767 ",
    ]
    for origin in bad_origins:
        status, payload, calls = _asgi_request([(b"host", b"127.0.0.1:8767"), (b"origin", origin)])
        assert (status, payload["code"], calls) == (403, "origin_not_allowed", 0)

    duplicate_origin = _asgi_request([
        (b"host", b"127.0.0.1:8767"),
        (b"origin", b"http://127.0.0.1:8767"),
        (b"origin", b"http://localhost:8767"),
    ])
    assert duplicate_origin[0] == 403 and duplicate_origin[1]["code"] == "origin_not_allowed" and duplicate_origin[2] == 0


def test_diagnostics_redaction_no_leaks_and_bundle_bounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import zipfile

    from winact_mcp.tools import diagnostics

    # Relative attachment references stay resolvable when a home directory in
    # the temporary root is correctly redacted from public output paths.
    monkeypatch.chdir(tmp_path)
    secret_text = "Bearer SECRET token=abc credential:xyz /Users/alice/private /home/bob/x C:\\Users\\carol\\secret"  # pragma: allowlist secret -- Synthetic redaction fixture.
    attachment = tmp_path / "note.txt"
    attachment.write_text(secret_text, encoding="utf-8")
    log = tmp_path / "events.jsonl"
    log.write_text(
        json.dumps({"action_id": "a", "tool": "x", "message": secret_text, "path": attachment.name}) + "\n",
        encoding="utf-8",
    )
    ctx = ToolContext(config={"diagnostics_log": str(log), "diagnostics_output_dir": str(tmp_path)})

    tail = diagnostics.diagnostics_log_tail(ctx, lines=10)
    assert tail.status == "ok" and tail.data["count"] == 1
    rendered = tail.text
    for leaked in ["SECRET", "token=abc", "credential:xyz", "/Users/alice", "/home/bob", "C:\\Users\\carol"]:
        assert leaked not in rendered

    html = diagnostics.diagnostics_export_html(ctx, "a")
    html_path = tmp_path / "trace-a.html"
    assert html.status == "ok"
    assert html.data["path"] == redact_sensitive(str(html_path))
    assert "SECRET" not in html_path.read_text(encoding="utf-8")

    bundle = diagnostics.diagnostics_bundle(ctx, action_id="a", include_files=True)
    bundle_path = tmp_path / "diagnostics-a.zip"
    assert bundle.status == "ok"
    assert bundle.data["path"] == redact_sensitive(str(bundle_path))
    with zipfile.ZipFile(bundle_path) as zf:
        assert "files/note.txt" in zf.namelist()
        combined = b"\n".join(zf.read(name) for name in zf.namelist()).decode("utf-8", errors="ignore")
    for leaked in ["SECRET", "token=abc", "credential:xyz", "/Users/alice", "/home/bob", "C:\\Users\\carol"]:
        assert leaked not in combined

    big = tmp_path / "big.txt"
    big.write_bytes(b"x" * (1024 * 1024 + 1))
    log.write_text(
        json.dumps({"action_id": "b", "tool": "x", "path": big.name}) + "\n",
        encoding="utf-8",
    )
    bounded = diagnostics.diagnostics_bundle(ctx, action_id="b", include_files=True)
    assert bounded.status == "ok"
    assert bounded.data["omitted"] == [{"name": "files/big.txt", "reason": "attachment_too_large"}]


@pytest.mark.parametrize(
    ("tool_name", "target_name"),
    [
        ("diagnostics_export_html", "trace-security.html"),
        ("diagnostics_bundle", "diagnostics-security.zip"),
    ],
)
def test_public_diagnostics_writers_preserve_outside_target_link_sentinel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tool_name: str, target_name: str
) -> None:
    from winact_mcp.tools import diagnostics

    output_root = tmp_path / "private-diagnostics"
    output_root.mkdir()
    outside = tmp_path / "outside-diagnostics-sentinel"
    outside.write_bytes(b"DO-NOT-TOUCH")
    target = output_root / target_name
    _target_symlink(target, outside)
    log = output_root / "events.jsonl"
    log.write_text('{"action_id":"security"}\n', encoding="utf-8")
    reads = 0
    original_read = diagnostics.read_jsonl_tail

    def read_spy(*args: Any, **kwargs: Any) -> Any:
        nonlocal reads
        reads += 1
        return original_read(*args, **kwargs)

    monkeypatch.setattr(diagnostics, "read_jsonl_tail", read_spy)
    context = ToolContext(
        config={
            "diagnostics_log": str(log),
            "diagnostics_output_dir": str(output_root),
        }
    )
    handler = getattr(diagnostics, tool_name)
    result = (
        handler(context, "security", include_files=False)
        if tool_name == "diagnostics_bundle"
        else handler(context, "security")
    )

    assert result.status == "error"
    assert result.error == "SafeOutputError"
    assert reads == 0
    assert outside.read_bytes() == b"DO-NOT-TOUCH"
    _assert_sanitized_writer_error(result, outside)


def test_public_screenshot_writer_denies_target_link_before_capture(
    tmp_path: Path,
) -> None:
    from winact_mcp.tools import observe

    output_root = tmp_path / "private-screenshots"
    output_root.mkdir()
    outside = tmp_path / "outside-screenshot-sentinel"
    outside.write_bytes(b"DO-NOT-TOUCH")
    target = output_root / "shot.png"
    _target_symlink(target, outside)
    capture = _SafeWriterCapture()
    result = observe.save_screenshot(
        ToolContext(
            backends={"capture": capture},
            config={"screenshot_output_roots": [str(output_root)]},
        ),
        path=str(target),
    )

    assert result.status == "error"
    assert result.error == "unsafe_destination"
    assert capture.calls == 0
    assert outside.read_bytes() == b"DO-NOT-TOUCH"
    _assert_sanitized_writer_error(result, outside)


def test_public_template_writer_denies_target_link_before_capture(
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "private-templates"
    output_root.mkdir()
    outside = tmp_path / "outside-template-sentinel"
    outside.write_bytes(b"DO-NOT-TOUCH")
    target = output_root / "button.png"
    _target_symlink(target, outside)
    capture = _SafeWriterCapture()
    result = automation.save_template(
        ToolContext(
            backends={"capture": capture}, config={"template_dir": str(output_root)}
        ),
        "button",
        overwrite=True,
    )

    assert result.status == "error"
    assert result.error == "SafeOutputError"
    assert capture.calls == 0
    assert outside.read_bytes() == b"DO-NOT-TOUCH"
    _assert_sanitized_writer_error(result, outside)


def test_public_wow_evidence_writer_denies_target_link_before_capture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import winact_mcp.extensions.wow as wow

    timestamp = 4_567_890
    monkeypatch.setattr(wow.time, "time", lambda: timestamp / 1000)
    output_root = tmp_path / "private-wow"
    output_root.mkdir()
    outside = tmp_path / "outside-wow-sentinel"
    outside.write_bytes(b"DO-NOT-TOUCH")
    target = output_root / f"{timestamp}-security-before.raw"
    _target_symlink(target, outside)
    capture = _SafeWriterCapture()
    context = ToolContext(
        backends={"capture": capture},
        config={"wow": {}, "wow_output_root": str(output_root)},
        policy=AllowPolicy(),
    )
    result = wow.tool_handlers(context)["wow_drag_drop"](
        1, 2, 3, 4, tag="security", dry_run=True, save_after=False
    )
    payload = json.loads(result.text)

    assert payload["evidence"]["before"] == {
        "saved": False,
        "reason": "SafeOutputError",
    }
    assert capture.calls == 0
    assert outside.read_bytes() == b"DO-NOT-TOUCH"
    _assert_sanitized_writer_error(result, outside)


def test_launch_app_denies_shell_basename_inside_allowed_root(tmp_path: Path) -> None:
    shell = tmp_path / "bash"
    shell.write_text("stub")
    backend = WinBackend()
    ctx = ToolContext(
        backends={"windows": backend},
        policy=AllowPolicy(True),
        config={"launch_app": {"allowed_roots": [str(tmp_path)], "allowed_targets": [str(shell).lower()]}},
    )
    result = windows.launch_app(ctx, str(shell), force=True)
    assert result.status == "policy_denied"
    assert result.data["reason"] == "shell_targets_denied"
    assert backend.launches == []

def _assert_no_private_leak(result: Any) -> None:
    import json as _json
    rendered = _json.dumps(getattr(result, "data", {}), default=str) + "\n" + str(getattr(result, "text", ""))
    for leaked in ["/Users/alice", "/home/bob", "C:\\Users\\carol"]:
        assert leaked not in rendered


def test_launch_app_canonicalizes_allowlists_and_denies_escapes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    sibling = tmp_path / "root-sibling"
    sibling.mkdir()
    safe = root / "safe.exe"
    safe.write_text("stub")
    sibling_exe = sibling / "safe.exe"
    sibling_exe.write_text("stub")
    outside = tmp_path / "outside.exe"
    outside.write_text("stub")
    symlink_path = root / "link.exe"
    symlink: Path | None = symlink_path
    try:
        symlink_path.symlink_to(outside)
    except OSError:
        symlink = None  # pragma: no cover

    backend = WinBackend()
    bare_allowed = ToolContext(
        backends={"windows": backend},
        policy=AllowPolicy(True),
        config={"launch_app": {"allowed_targets": ["safe.exe"]}},
    )
    assert windows.launch_app(bare_allowed, "safe.exe", force=True).status == "policy_denied"
    assert backend.launches == []

    root_allowed = ToolContext(
        backends={"windows": backend},
        policy=AllowPolicy(True),
        config={"launch_app": {"allowed_roots": [str(root)]}},
    )
    relative = windows.launch_app(root_allowed, str(Path("safe.exe")), force=True)
    assert relative.status == "policy_denied"
    assert relative.data["reason"] == "absolute_target_required"
    traversal = windows.launch_app(root_allowed, str(root / ".." / "outside.exe"), force=True)
    assert traversal.status == "policy_denied"
    assert traversal.data["reason"] == "launch_allowlist_required"
    sibling_result = windows.launch_app(root_allowed, str(sibling_exe), force=True)
    assert sibling_result.status == "policy_denied"
    assert sibling_result.data["reason"] == "launch_allowlist_required"
    if symlink is not None:
        escaped = windows.launch_app(root_allowed, str(symlink), force=True)
        assert escaped.status == "policy_denied"
        assert escaped.data["reason"] == "launch_allowlist_required"
    assert windows.launch_app(root_allowed, r"\\server\share\safe.exe", force=True).data["reason"] == "unsafe_target"

    ok_root = windows.launch_app(root_allowed, str(safe), args=["--ok"], force=True)
    assert ok_root.status == "ok"
    assert backend.launches[-1]["target"] == str(safe.resolve())

    exact_allowed = ToolContext(
        backends={"windows": backend},
        policy=AllowPolicy(True),
        config={"launch_app": {"allowed_targets": [str(outside)]}},
    )
    ok_exact = windows.launch_app(exact_allowed, str(outside), force=True)
    assert ok_exact.status == "ok"
    assert backend.launches[-1]["target"] == str(outside.resolve())

    shell = root / "powershell.exe"
    shell.write_text("stub")
    shell_ctx = ToolContext(
        backends={"windows": backend},
        policy=AllowPolicy(True),
        config={"launch_app": {"allowed_targets": [str(shell)]}},
    )
    shell_result = windows.launch_app(shell_ctx, str(shell), force=True)
    assert shell_result.status == "policy_denied"
    assert shell_result.data["reason"] == "shell_targets_denied"


def test_outward_path_privacy_and_screenshot_denial_before_capture(tmp_path: Path) -> None:
    from winact_mcp.tools import diagnostics, observe

    status_ctx = ToolContext(config={"diagnostics_log": "/Users/alice/private/events.jsonl"})
    _assert_no_private_leak(diagnostics.diagnostics_log_status(status_ctx))

    private_root = tmp_path / "private-out"
    private_root.mkdir()
    log = private_root / "events.jsonl"
    log.write_text('{"action_id":"a","message":"/home/bob/x auth=a","path":"C:\\\\Users\\\\carol\\\\secret"}\n', encoding="utf-8")
    diag_ctx = ToolContext(config={"diagnostics_log": str(log), "diagnostics_output_dir": str(private_root)})
    _assert_no_private_leak(diagnostics.diagnostics_log_tail(diag_ctx, lines=1))
    _assert_no_private_leak(diagnostics.diagnostics_export_html(diag_ctx, "a"))
    _assert_no_private_leak(diagnostics.diagnostics_bundle(diag_ctx, "a", include_files=False))

    capture = BigCapture()
    denied_ctx = ToolContext(backends={"capture": capture})
    denied = observe.save_screenshot(denied_ctx, path="/Users/alice/private/out.png")
    assert denied.status == "error"
    assert denied.error == "output_roots_required"
    assert getattr(capture, "capture", None) is not None
    # BigCapture increments no counter, so use a spy for strict ordering.
    class SpyCapture:
        def __init__(self) -> None:
            self.calls = 0
        def capture(self, **kwargs: Any) -> BigFrame:
            self.calls += 1
            return BigFrame(width=1, height=1, data=b"abc")
    spy = SpyCapture()
    denied_spy = observe.save_screenshot(ToolContext(backends={"capture": spy}), path="/Users/alice/private/out.png")
    assert denied_spy.status == "error"
    assert spy.calls == 0
    _assert_no_private_leak(denied_spy)

    out_root = tmp_path / "screens"
    out_root.mkdir()
    spy_ok = SpyCapture()
    ok = observe.save_screenshot(
        ToolContext(backends={"capture": spy_ok}, config={"screenshot_output_roots": [str(out_root)]}),
        path=str(out_root / "shot.raw"),
    )
    assert ok.status in {"ok", "unavailable"}
    if ok.status == "ok":
        _assert_no_private_leak(ok)
        assert spy_ok.calls == 1


def test_file_tools_sanitize_metadata_data_and_text_preserve_binary_payloads(
    tmp_path: Path,
) -> None:
    from winact_mcp.tools import files
    from winact_mcp.tools.files import _envelope

    root = tmp_path / "file-root"
    root.mkdir()
    secret_file = root / "auth=SECRET-token.txt"
    content = b"/Users/alice token=abc C:\\Users\\carol"
    secret_file.write_bytes(content)
    ctx = ToolContext(config={"allowed_file_roots": [str(root)]})

    got = files.get_file(ctx, str(secret_file))
    assert got.status == "ok"
    assert got.data["name"] == "auth=[REDACTED]"
    assert got.data["relative_path"] == "auth=[REDACTED]"
    expected_b64 = base64.b64encode(content).decode("ascii")
    assert got.data["data_base64"] == expected_b64
    assert got.payload is not None
    assert got.payload.data == expected_b64
    assert json.loads(got.text)["data_base64"] == expected_b64

    listing = files.list_dir(ctx, str(root), limit=10)
    assert listing.status == "ok"
    rendered_listing = json.dumps(listing.data, default=str) + "\n" + listing.text
    assert "auth=SECRET" not in rendered_listing
    assert "auth=[REDACTED]" in rendered_listing

    zipped = files.get_files_zip(ctx, str(root / "*.txt"))
    assert zipped.status == "ok"
    assert zipped.payload is not None
    assert zipped.data["zip_base64"] == zipped.payload.data
    assert json.loads(zipped.text)["zip_base64"] == zipped.payload.data

    synthetic = _envelope(
        "get_file",
        {
            "status": "ok",
            "path": "/Users/alice/private /home/bob/x C:\\Users\\carol\\secret",
            "name": "token=abc.txt",
            "data_base64": "dG9rZW49YWJjIC9Vc2Vycy9hbGljZQ==",
        },
    )
    rendered = json.dumps(synthetic.data, default=str) + "\n" + synthetic.text
    for leaked in ["/Users/alice", "/home/bob", "C:\\Users\\carol", "token=abc.txt"]:
        assert leaked not in rendered
    assert synthetic.data["data_base64"] == "dG9rZW49YWJjIC9Vc2Vycy9hbGljZQ=="


def test_auth_redaction_nested_strings_and_keyed_values() -> None:
    redacted = redact_sensitive({"auth": "a", "author": "alice", "nested": ["auth=a", "auth: b", {"auth": "c"}]})
    assert redacted["auth"] == "[REDACTED]"
    assert redacted["author"] == "alice"
    assert redacted["nested"] == ["auth=[REDACTED]", "auth: [REDACTED]", {"auth": "[REDACTED]"}]


def test_production_streamable_and_sse_reject_strict_variants() -> None:
    called = False

    def server_info() -> ToolResultEnvelope:
        nonlocal called
        called = True
        return ToolResultEnvelope(status="ok", tool="server_info", text="{}")

    app = create_app(AppConfig(port=8767), handlers={"server_info": server_info})
    http_client = TestClient(app.streamable_http_app())
    variants = [
        ({"host": "127.0.0.1:8767,localhost:8767"}, "host_not_allowed"),
        ({"host": "[::1]:8767", "origin": "http://[::1]:8767/"}, "origin_not_allowed"),
        ({"host": "127.0.0.1:8767", "origin": "http://user:pass@127.0.0.1:8767"}, "origin_not_allowed"),  # pragma: allowlist secret -- Rejected synthetic Basic Auth Origin.
    ]
    for headers, code in variants:
        called = False
        response = http_client.post("/mcp", headers=headers, json={})
        assert response.status_code == 403
        assert response.json()["code"] == code
        assert called is False

    sse_client = TestClient(app.sse_app())
    bad_sse = sse_client.get("/sse", headers={"host": "evil.example:8767"})
    assert bad_sse.status_code == 403
    assert bad_sse.json()["code"] == "host_not_allowed"
    bad_messages = sse_client.post(
        "/messages", headers={"host": "127.0.0.1:8767", "origin": "http://evil.example:8767"}, json={}
    )
    assert bad_messages.status_code == 403
    assert bad_messages.json()["code"] == "origin_not_allowed"


def test_default_app_config_omits_extension_tools_until_enabled() -> None:
    import asyncio

    from mcp.shared.memory import create_connected_server_and_client_session

    async def _names(config: AppConfig) -> set[str]:
        app = create_app(config)
        async with create_connected_server_and_client_session(
            app, raise_exceptions=True
        ) as session:
            await session.initialize()
            listed = await session.list_tools()
        return {tool.name for tool in listed.tools}

    default_names = asyncio.run(_names(AppConfig()))
    assert {"wow_drag_drop", "play_script", "ufo_run"}.isdisjoint(default_names)

    wow_names = asyncio.run(_names(AppConfig(enabled_extensions=frozenset({"wow"}))))
    assert {"wow_drag_drop", "play_script"}.issubset(wow_names)

    ufo_names = asyncio.run(_names(AppConfig(enabled_extensions=frozenset({"ufo"}))))
    assert "ufo_run" in ufo_names


def test_default_runtime_policy_denies_input_and_extension_tools_until_enabled() -> None:
    from winact_mcp.runtime import RuntimePolicy

    denied = RuntimePolicy(input_enabled=False, destructive_policy="require_force")
    for tool in ("click", "drag", "wow_drag_drop", "play_script", "ufo_run"):
        assert denied.allow_tool(tool, {}) is False
    assert denied.allow_tool("stop_all_input", {}) is True

    enabled = RuntimePolicy(input_enabled=True, destructive_policy="require_force")
    assert enabled.allow_tool("click", {}) is True


def test_default_context_and_app_input_state_are_isolated() -> None:
    c1 = ToolContext()
    c2 = ToolContext()
    assert input_tools._registry(c1) is not input_tools._registry(c2)  # type: ignore[attr-defined]
    input_tools._registry(c1).key_down("shift", "fake")  # type: ignore[attr-defined]
    assert input_tools.input_status(c1).data["held_inputs"]["counts"]["keys"] == 1
    assert input_tools.input_status(c2).data["held_inputs"]["counts"]["keys"] == 0

    app1 = create_app(AppConfig(port=8767))
    app2 = create_app(AppConfig(port=8768))
    tool1 = app1._tool_manager._tools["input_status"]  # type: ignore[attr-defined]
    tool2 = app2._tool_manager._tools["input_status"]  # type: ignore[attr-defined]
    ctx1 = cast(_ContextBoundToolFn, inspect.unwrap(tool1.fn)).args[0]
    ctx2 = cast(_ContextBoundToolFn, inspect.unwrap(tool2.fn)).args[0]
    assert ctx1 is not ctx2
    assert input_tools._registry(ctx1) is not input_tools._registry(ctx2)  # type: ignore[attr-defined]
    input_tools._registry(ctx1).key_down("shift", "fake")  # type: ignore[attr-defined]
    assert input_tools.input_status(ctx1).data["held_inputs"]["counts"]["keys"] == 1
    assert input_tools.input_status(ctx2).data["held_inputs"]["counts"]["keys"] == 0
