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
