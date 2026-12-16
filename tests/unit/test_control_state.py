from winact_mcp.state.control_state import ControlLeaseManager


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
