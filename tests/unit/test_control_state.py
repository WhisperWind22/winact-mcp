import pytest

from winact_mcp.state.control_state import ControlLeaseManager
from winact_mcp.state.recovery_journal import RecoveryJournal


def test_expired_durable_state_keeps_input_barrier(tmp_path):
    journal = RecoveryJournal(tmp_path / "pending", lambda p: p, lambda p: p)
    now = 100.0
    manager = ControlLeaseManager(clock=lambda: now, journal=journal)
    token = manager.acquire(owner="original", ttl_ms=1000)["lease"]["token"]
    manager.stage_recovery(token, "a" * 32, (23, 51))
    manager.close()

    now += 1801
    restored = ControlLeaseManager(clock=lambda: now, journal=journal)
    assert restored.recovery_pending() and restored.target() == (23, 51)
    assert restored.reacquire_recovery(token, 1000, lambda *_: True, lambda: True)["status"] == "busy"
    assert not restored.acknowledge_manual_recovery(token)
    assert not restored.acknowledge_manual_recovery("wrong", operation_id="a" * 32)
    assert not restored.acknowledge_manual_recovery(token, operation_id="b" * 32)
    assert not restored.acquire(owner="original", ttl_ms=1000, force=True)["acquired"]
    # Only an authenticated manual attestation, not expiry, resolves it.
    assert restored.acknowledge_manual_recovery(token, operation_id="a" * 32)
    assert not restored.recovery_pending() and journal.load() is None
    assert not restored.validate(token=token)["ok"]


@pytest.mark.parametrize("successor_used", [False, True])
def test_expired_lost_rotation_accepts_only_unused_predecessor_for_attestation(tmp_path, successor_used):
    journal = RecoveryJournal(tmp_path / "pending", lambda p: p, lambda p: p)
    now = 500.0
    operation = "c" * 32
    manager = ControlLeaseManager(journal=journal, clock=lambda: now)
    original = manager.acquire(owner="original", ttl_ms=1000)["lease"]["token"]
    manager.stage_recovery(original, operation, (23, 51))
    manager.close()

    rotating = ControlLeaseManager(journal=journal, clock=lambda: now)
    allowed, idle = lambda *_: True, lambda: True
    grant = rotating.reacquire_recovery(original, 1000, allowed, idle)
    current = grant["lease"]["token"]
    assert current != original
    assert not rotating.validate(token=original)["ok"]
    assert rotating.reacquire_recovery(original, 1000, allowed, idle)["lease"]["token"] == current
    if successor_used:
        assert rotating.validate(token=current)["ok"]
        assert rotating.reacquire_recovery(original, 1000, allowed, idle)["status"] == "busy"
    rotating.close()

    restored = ControlLeaseManager(journal=journal, clock=lambda: now)
    assert not restored.acknowledge_manual_recovery(original, operation_id=operation)
    now += 1801
    assert restored.reacquire_recovery(original, 1000, allowed, idle)["status"] == "busy"
    assert not restored.validate(token=original)["ok"]
    assert not restored.acknowledge_manual_recovery("foreign", operation_id=operation)
    assert not restored.acknowledge_manual_recovery(original, operation_id="d" * 32)
    assert restored.acknowledge_manual_recovery(original, operation_id=operation) == (not successor_used)
    assert restored.recovery_pending() == successor_used
    if successor_used:
        assert restored.acknowledge_manual_recovery(current, operation_id=operation)
    assert journal.load() is None and not restored.validate(token=current)["ok"]


def test_durable_pre_pickup_record_quarantines_after_restart(tmp_path):
    journal = RecoveryJournal(tmp_path / "pending", lambda p: p, lambda p: p)
    manager = ControlLeaseManager(journal=journal)
    token = manager.acquire(owner="original", ttl_ms=1000)["lease"]["token"]
    manager.stage_recovery(token, "b" * 32, (23, 51))
    manager.close()

    restored = ControlLeaseManager(journal=journal)
    grant = restored.reacquire_recovery(token, 1000, lambda *_: True, lambda: True)
    assert grant["status"] == "acquired" and restored.restored_recovery()
    recovered_token = grant["lease"]["token"]
    entry = journal.load()
    assert entry is not None and entry.equipment_confirmation is None
    assert not restored.acknowledge_manual_recovery(recovered_token, operation_id="b" * 32)
    assert restored.release(token=recovered_token)["released"]
    assert restored.acknowledge_manual_recovery(recovered_token, operation_id="b" * 32)
    assert not restored.recovery_pending() and journal.load() is None
    assert not restored.validate(token=recovered_token)["ok"]
    restored.close()

    journal.path.write_text("damaged")
    with pytest.raises(ValueError, match="^recovery_journal_unreadable$"):
        ControlLeaseManager(journal=journal)


def test_lease_lifecycle_expiry_and_public_redaction() -> None:
    manager = ControlLeaseManager(clock=lambda: 10.0, token_factory=lambda: "test-token")
    acquired = manager.acquire(owner="client", ttl_ms=500)
    assert acquired["acquired"] is True
    assert manager.validate(token="test-token", now=10.2)["ok"] is True
    assert manager.validate(token="wrong", now=10.2)["reason"] == "not_owner"
    assert manager.validate(token="test-token", now=10.5)["reason"] == "expired"
    public = manager.public_status(acquired)
    assert "token" not in public["lease"]
    assert public["lease"]["token_present"] is True


def test_busy_force_replace_and_release_semantics() -> None:
    tokens = iter(["first-token", "second-token"])
    manager = ControlLeaseManager(clock=lambda: 1.0, token_factory=lambda: next(tokens))
    first = manager.acquire(owner="first", ttl_ms=1000)
    busy = manager.acquire(owner="second", ttl_ms=1000)
    assert busy["reason"] == "busy"
    forced = manager.acquire(owner="second", ttl_ms=1000, force=True)
    assert forced["lease"]["token"] == "second-token"
    assert manager.release(token=first["lease"]["token"])["reason"] == "not_owner"
    assert manager.release(token="second-token")["released"] is True
    assert manager.release(token="second-token")["reason"] == "no_active_lease"


def test_only_an_active_token_can_extend_the_lease_without_replacing_it() -> None:
    now = 1.0
    manager = ControlLeaseManager(clock=lambda: now)
    assert manager.acquire(owner="client", ttl_ms=500, renew_token="wrong")["reason"] == "missing"
    first = manager.acquire(owner="client", ttl_ms=1_000)["lease"]
    token = first["token"]
    now = 1.75
    assert manager.remaining_ms() == 250
    for wrong in ("", "wrong", "非ASCII"):
        result = manager.acquire(owner="client", ttl_ms=5_000, renew_token=wrong)
        assert result["reason"] == "not_owner"
        assert token not in str(result)
    assert manager.acquire(owner="client", ttl_ms=5_000)["reason"] == "busy"
    conflict = manager.acquire(owner="client", ttl_ms=5_000, force=True, renew_token=token)
    assert conflict["reason"] == "renew_force_conflict"
    assert manager.status()["lease"] == first
    renewed = manager.acquire(owner="different", ttl_ms=2_000, renew_token=token)
    assert renewed["renewed"] and token not in str(renewed)
    assert manager.status()["lease"] == {**first, "ttl_ms": 2_000, "expires_at": 3.75}
    now = 2.25
    assert manager.validate(token=token)["ok"]
    assert manager.remaining_ms() == 1_500
    manager.acquire(owner="different", ttl_ms=100, renew_token=token)
    assert manager.remaining_ms() == 1_500
    now = 3.75
    assert manager.acquire(owner="client", ttl_ms=500, renew_token=token)["reason"] == "expired"
    assert manager.remaining_ms() == 0
    replacement = manager.acquire(owner="client", ttl_ms=500)["lease"]
    assert replacement["token"] != token
    assert manager.acquire(owner="client", ttl_ms=500, renew_token=token)["reason"] == "not_owner"
    manager.close()
    assert manager.remaining_ms() == 0
    assert manager.acquire(owner="client", ttl_ms=500, renew_token=replacement["token"])["reason"] == "closed"


def test_renewals_bound_time_from_now_without_stacking() -> None:
    now = 1.0
    manager = ControlLeaseManager(clock=lambda: now)
    token = manager.acquire(owner="client", ttl_ms=10**1000)["lease"]["token"]
    assert manager.remaining_ms() == 300_000
    now += 20
    for _ in range(3):
        manager.acquire(owner="client", ttl_ms=10**1000, renew_token=token)
        assert manager.remaining_ms() == 300_000
    assert manager.release(token=token)["released"]
    assert manager.remaining_ms() == 0
