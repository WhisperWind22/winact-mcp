import pytest

from winact_mcp.state.uia_refs import StaleReference, UiaRefs, WindowIdentity


WINDOW = WindowIdentity(10, 20, 30)


def test_fifo_cap_expiry_and_tokens_never_retarget():
    now = [0.0]
    refs = UiaRefs(capacity=2, clock=lambda: now[0], token=lambda: "constant")
    first, second, third = (refs.issue(WINDOW, item) for item in "abc")
    assert len({first, second, third}) == 3
    with pytest.raises(StaleReference):
        refs.lookup(first)
    now[0] = 59.99
    assert refs.lookup(second).element == "b"
    now[0] = 60
    with pytest.raises(StaleReference):
        refs.lookup(second)


def test_worker_restart_and_runtime_isolation():
    one = UiaRefs(token=lambda: "constant")
    two = UiaRefs(token=lambda: "constant")
    old = one.issue(WINDOW, "old")
    assert old != two.issue(WINDOW, "other")
    with pytest.raises(StaleReference):
        two.lookup(old)
    one.restart()
    assert one.issue(WINDOW, "new") != old
    with pytest.raises(StaleReference):
        one.lookup(old)


@pytest.mark.parametrize(
    "options",
    [
        {"ttl": float("nan")},
        {"ttl": float("inf")},
        {"ttl": True},
        {"capacity": True},
        {"capacity": 2001},
    ],
)
def test_invalid_limits(options):
    with pytest.raises(ValueError):
        UiaRefs(**options)


def test_window_identity_is_strict():
    with pytest.raises(ValueError):
        WindowIdentity(True, 20, 30)
