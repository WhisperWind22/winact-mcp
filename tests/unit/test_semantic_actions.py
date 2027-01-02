from __future__ import annotations

from collections import deque
from types import SimpleNamespace

import pytest
from mcp.server.fastmcp.utilities.func_metadata import func_metadata
from pydantic import ValidationError

from winact_mcp.core.action_engine import TargetGuard, VerifiedActionEngine
from winact_mcp.core.semantic_uia import UiaUnavailable
from winact_mcp.runtime import _action_engine_verify_fn
from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.input_state import HeldInputRegistry
from winact_mcp.tools import semantic_actions
from winact_mcp.tools.context import ToolContext

_PRIVATE = "private observation content 🐦"
_REF = "synthetic-private-ref"
_TOKEN = "synthetic-private-lease-token"
_HWND = 111
_PID = 222


class Clock:
    now = 100.0

    def monotonic(self):
        return self.now

    def sleep(self, delay):
        self.now += delay


class Worker:
    def __init__(self):
        self.replies = deque()
        self.calls = []

    def request(self, operation, arguments, *, timeout):
        self.calls.append((operation, arguments, timeout))
        reply = self.replies.popleft() if self.replies else observed(False)
        if isinstance(reply, Exception):
            raise reply
        return reply() if callable(reply) else reply


def observed(satisfied, *, dispatched=False):
    return {"ok": True, "satisfied": satisfied, "dispatched": dispatched, "unexpected_text": _PRIVATE}


@pytest.fixture
def rig(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(semantic_actions, "time", clock)
    manager = ControlLeaseManager(clock=clock.monotonic, token_factory=lambda: _TOKEN)
    worker = Worker()
    window = {"hwnd": _HWND, "process_id": _PID, "title": _PRIVATE}
    calls = []

    def allow(tool, arguments):
        calls.append((tool, arguments))
        return True

    engine = VerifiedActionEngine(
        topology=SimpleNamespace(snapshot=lambda: SimpleNamespace(generation=1)), resolver=None,
        target_guard=TargetGuard(active_window_fn=lambda: window, hit_test_fn=lambda *_: {}),
        registry=HeldInputRegistry(), lease=manager, verify_fn=_action_engine_verify_fn,
        clock=clock.monotonic, sleep_fn=clock.sleep,
    )
    context = ToolContext(backends={"semantic_uia": worker, "action_engine": engine,
                                    "control_lease": manager, "active_window": lambda: window},
                          policy=SimpleNamespace(allow_tool=allow))
    handlers = semantic_actions.tool_handlers(context)
    manager.acquire(owner="test", ttl_ms=15_000)
    try:
        yield SimpleNamespace(clock=clock, lease=manager, worker=worker, window=window,
                              policy_calls=calls, handlers=handlers, context=context)
    finally:
        manager.close()


def call(rig, name, **kwargs):
    return rig.handlers[name](**{"hwnd": _HWND, "pid": _PID, "ref": _REF,
                                 "control_lease_token": _TOKEN, **kwargs})


def operations(rig):
    return [operation for operation, _, _ in rig.worker.calls]


def test_fill_verifies_independent_delayed_state_and_keeps_material_private(rig):
    rig.worker.replies.extend([observed(False), observed(False, dispatched=True), observed(False), observed(True)])
    result = call(rig, "ui_fill", value=_PRIVATE)
    assert result.status == "ok"
    assert result.data["dispatched"] is True and result.data["verified"] is True
    assert operations(rig) == ["inspect", "mutate", "inspect", "inspect"]
    assert rig.worker.calls[1][1]["value"] == _PRIVATE
    public = result.model_dump_json() + str(rig.policy_calls)
    assert not any(secret in public for secret in (_PRIVATE, _REF, _TOKEN))


@pytest.mark.parametrize(("tool", "kwargs"), [("ui_select", {}), ("ui_toggle", {"value": False})])
def test_already_correct_state_is_verified_without_claiming_side_effect(rig, tool, kwargs):
    rig.worker.replies.extend([observed(True), observed(True), observed(True)])
    result = call(rig, tool, **kwargs)
    assert result.status == "ok"
    assert result.data["verified"] is True and result.data["dispatched"] is False
    assert operations(rig) == ["inspect", "mutate", "inspect"]


@pytest.mark.parametrize("lost", [UiaUnavailable(), {"ok": False, "error": "dispatch_unknown"},
                                  {"ok": False, "error": _PRIVATE}])
def test_lost_mutation_receipt_is_unknown_even_if_readback_matches(rig, lost):
    rig.worker.replies.extend([observed(False), lost, observed(True)])
    result = call(rig, "ui_toggle", value=True)
    assert result.error == "dispatch_unknown"
    assert result.data["dispatched"] is None and result.data["verified"] is False
    assert result.data["observed_satisfied"] is True
    assert operations(rig) == ["inspect", "mutate", "inspect"]
    assert _PRIVATE not in result.model_dump_json()


def test_acknowledged_action_without_matching_readback_is_not_success_or_replayed(rig):
    rig.worker.replies.extend([observed(False), observed(False, dispatched=True)])
    result = call(rig, "ui_fill", value=_PRIVATE)
    assert result.error == "unverified"
    assert result.data["dispatched"] is True and result.data["observed_satisfied"] is False
    assert operations(rig).count("mutate") == 1
    assert rig.clock.now <= 101.001


@pytest.mark.parametrize("error", ["stale_uia_ref", "protected_element", "element_disabled", "element_read_only"])
def test_failed_preflight_never_dispatches(rig, error):
    rig.worker.replies.append({"ok": False, "error": error})
    result = call(rig, "ui_fill", value=_PRIVATE)
    assert result.error == error and result.data["dispatched"] is False
    assert operations(rig) == ["inspect"]


def test_target_is_checked_again_after_inspection_even_when_hwnd_did_not_change(rig):
    def wrong_process():
        rig.window["process_id"] += 1
        return observed(False)

    rig.worker.replies.append(wrong_process)
    result = call(rig, "ui_invoke")
    assert result.error == "target_mismatch" and result.data["dispatched"] is False
    assert operations(rig) == ["inspect"]


def test_expiry_during_preflight_prevents_delivery(rig):
    def expire():
        rig.clock.sleep(20)
        return observed(False)

    rig.worker.replies.append(expire)
    result = call(rig, "ui_invoke")
    assert result.error == "control_lease_expired" and result.data["dispatched"] is False
    assert operations(rig) == ["inspect"]


def test_bad_token_and_absent_policy_fail_closed(rig):
    assert call(rig, "ui_select", control_lease_token="wrong").error == "control_lease_required"
    rig.context.policy = None
    assert call(rig, "ui_select").error == "policy_denied"
    assert rig.worker.calls == []


@pytest.mark.parametrize("target_pid", [_PID, _PID + 1])
def test_target_lease_is_bound_to_the_exact_window_and_pid(rig, target_pid):
    rig.lease.release(token=_TOKEN)
    ticket = rig.lease.enqueue(owner="test", ttl_ms=15_000, target=(_HWND, target_pid), queue_ttl_ms=500)
    claim = rig.lease.claim_request(ticket["queue"]["token"], allowed=lambda *_: True, idle=lambda: True)
    rig.worker.replies.extend([observed(True), observed(True), observed(True)])
    result = call(rig, "ui_select", control_lease_token=claim["lease"]["token"])
    if target_pid == _PID:
        assert result.status == "ok"
    else:
        assert result.error == "target_mismatch" and rig.worker.calls == []


@pytest.mark.parametrize(("initial", "error"), [(False, None), (True, "unverified")])
def test_invoke_requires_a_separately_observed_new_postcondition(rig, initial, error):
    rig.worker.replies.extend([observed(False), observed(initial), observed(False, dispatched=True), observed(True)])
    result = call(rig, "ui_invoke", postcondition={"ref": "confirmation-ref", "pattern": "toggle", "value": True})
    assert result.error == error
    assert result.data["dispatched"] is True
    assert result.data["verified"] is (not initial)
    assert [(op, args["ref"]) for op, args, _ in rig.worker.calls] == [
        ("inspect", _REF), ("inspect", "confirmation-ref"), ("mutate", _REF), ("inspect", "confirmation-ref"),
    ]


def test_invoke_without_postcondition_is_unverified(rig):
    rig.worker.replies.extend([observed(False), observed(False, dispatched=True)])
    result = call(rig, "ui_invoke")
    assert result.error == "unverified" and result.data["dispatched"] is True
    assert operations(rig) == ["inspect", "mutate"]


def test_wait_observes_without_a_lease_or_mutation_and_passes_remaining_budget(rig):
    rig.lease.release(token=_TOKEN)
    rig.worker.replies.extend([observed(False), observed(True)])
    result = rig.handlers["ui_wait"](_HWND, _PID, _REF, "fill", _PRIVATE, timeout_ms=200)
    assert result.status == "ok" and result.data["verified"] is True
    assert operations(rig) == ["inspect", "inspect"]
    first, second = (entry[2] for entry in rig.worker.calls)
    assert 0 < second < first <= 0.201


def test_wait_uses_one_budget_not_one_full_timeout_per_sample(rig):
    result = rig.handlers["ui_wait"](_HWND, _PID, _REF, "select", timeout_ms=125)
    assert result.error == "wait_timeout"
    assert operations(rig) == ["inspect", "inspect", "inspect"]
    assert rig.clock.now == pytest.approx(100.125)


@pytest.mark.parametrize("bad", [{"hwnd": True}, {"pid": str(_PID)}, {"value": "yes"}, {"value": 1}])
def test_mcp_validation_does_not_coerce_target_or_desired_toggle_state(rig, bad):
    meta = func_metadata(rig.handlers["ui_toggle"], structured_output=False)
    with pytest.raises(ValidationError):
        meta.arg_model.model_validate({"hwnd": _HWND, "pid": _PID, "ref": _REF,
                                       "value": True, "control_lease_token": _TOKEN, **bad})
