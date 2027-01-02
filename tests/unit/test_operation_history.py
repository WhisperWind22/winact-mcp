import time
from types import SimpleNamespace

import pytest

from winact_mcp.backends.capture import CaptureRegion
from winact_mcp.state import operation_history
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.frames import Frame, FrameWindow, Rectangle
from winact_mcp.state.operation_history import OperationHistory
from winact_mcp.tools.checked import CheckedTools
from winact_mcp.tools.checked_operations import OperationTools
from winact_mcp.tools.context import ToolContext


def receipt(operation_id, sent=True, verified=True, **extra):
    return dict(operation_id=operation_id, input_sent=sent, effect_verified=verified,
                last_confirmed_step="verified" if verified else "none", **extra)


def test_lease_isolation_redaction_and_detached_receipts_for_both_transfer_steps():
    history = OperationHistory()
    history.record("pick", "owner", "move_verified", receipt("transfer", clipboard="private",
                   continuation="private", item={"name": "private"}, image="private", x=8), None)
    history.record("other", "other-owner", "act_checked", receipt("foreign"), None)
    history.record("place", "owner", "move_verified", receipt("transfer", verified=False), "timeout")
    assert history.lookup("other-owner", "pick") == history.lookup("owner", "missing") == {"state": "unknown"}
    recent = history.recent("owner")
    assert [(r["frame_id"], r["operation_id"], r["state"]) for r in recent] == [
        ("place", "transfer", "sent_unverified"), ("pick", "transfer", "verified"),
    ]
    assert not {"item", "clipboard", "continuation", "image", "x"}.intersection(recent[1])
    assert "private" not in str(recent)
    recent[0]["state"] = "not_sent"
    history.lookup("owner", "place")["state"] = "not_sent"
    assert history.lookup("owner", "place")["state"] == "sent_unverified"


@pytest.mark.parametrize(("sent", "moved", "error", "state"), [
    (False, False, "guard_changed", "not_sent"),
    (None, False, "delivery_failed", "unknown"),
    (False, True, "guard_changed", "unknown"),
    (False, False, "operation_unavailable", "unknown"),
    (True, False, "timeout", "sent_unverified"),
])
def test_uncertain_attempts_are_not_reported_as_safe_to_replay(sent, moved, error, state):
    history = OperationHistory()
    history.record("frame", "owner", "act_checked", receipt("operation", sent, False, pointer_moved=moved), error)
    assert history.lookup("owner", "frame")["state"] == state


def test_receipts_expire_independently_without_reads_extending_lifetime(monkeypatch):
    now = 0
    monkeypatch.setattr(operation_history, "time", SimpleNamespace(monotonic=lambda: now))
    history = OperationHistory()
    history.record("old", "owner", "act_checked", receipt("first"), None)
    now = 299
    history.record("new", "owner", "act_checked", receipt("second"), None)
    assert history.lookup("owner", "old")["state"] == "verified"
    now = 300
    assert history.lookup("owner", "old") == {"state": "unknown"}
    assert [r["frame_id"] for r in history.recent("owner")] == ["new"]


def test_replayed_frame_never_replaces_original_receipt():
    lease = ControlLeaseManager()
    checked = CheckedTools(ToolContext(backends={"control_lease": lease}), compact=False)
    try:
        token = lease.acquire(owner="test", ttl_ms=30000)["lease"]["token"]
        bounds = CaptureRegion(0, 0, 1, 1)
        window = FrameWindow(10, 20, "unsupported.exe", "Test", bounds, 1)
        with lease.operation():
            frame_id = checked.frames.issue(Frame(window, bounds, None, (0, 0), time.monotonic() + 30))
        guard = Rectangle(left=0, top=0, width=1, height=1)
        original = checked.inspect_item(frame_id, 0, 0, guard, token)
        assert original.error == "unsupported_process"
        assert lease.acquire(owner="other", ttl_ms=60_000, renew_token=token)["renewed"]
        replay = checked.inspect_item(frame_id, 0, 0, guard, token)
        assert replay.error == "stale_frame"
        operations = OperationTools(checked)
        saved = operations.operation_status(frame_id, token).data
        assert saved["operation_id"] == original.data["operation_id"]
        assert saved["state"] == "not_sent"
        assert operations.operation_history(token).data["operations"] == [saved]
    finally:
        checked.frames.discard()
        lease.close()
