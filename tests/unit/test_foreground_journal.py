import json
from types import SimpleNamespace

from winact_mcp.diagnostics.events import ActionEventLog
from winact_mcp.diagnostics.foreground import FocusAttempt, ForegroundDrain, ForegroundOwner, _Sample, resolve_owner


def test_foreground_log_keeps_only_game_transitions_and_reports_unknown_and_loss(tmp_path):
    owners = {
        1: ForegroundOwner(81, "chrome.exe", True),
        2: ForegroundOwner(82, "PathOfExileSteam.exe", True),
        3: ForegroundOwner(83, "overlay.exe", False),
        4: ForegroundOwner(84, "C:/secret/file.exe", True),
    }
    log = ActionEventLog(tmp_path)
    drain = ForegroundDrain(log.record_foreground, lambda hwnd, _: owners.get(hwnd))
    attempt = FocusAttempt((2, 82), "native", matched=1, verified=True)
    attempt.done.set()
    for seq, hwnd, activation in [(1, 1, None), (2, 3, None), (3, 2, attempt), (4, 2, None),
                                  (5, 99, None), (6, 2, None), (9, 4, None), (10, 1, None)]:
        drain.consume(_Sample(hwnd, 95, seq, 1_798_590_589_124_000_000, seq, activation, seq == 1))
    log.record("observe", "ok", 1.0)
    assert log.path is not None
    transitions = [r for line in log.path.read_text().splitlines()
                   if (r := json.loads(line))["tool"] == "foreground_transition"]
    assert [r["system_tick"] for r in transitions] == [3, 5, 6, 9]
    entering, missing, unknown_previous, gap = transitions
    assert entering["previous"] == {"pid": 83, "image": "overlay.exe", "visible": False}
    assert entering["foreground"] == {"pid": 82, "image": "PathOfExileSteam.exe", "visible": True}
    assert entering["timestamp_utc"].endswith(".124Z") and entering["winact_verified_focus"] == "native"
    assert missing["foreground"] is None and missing["winact_verified_focus"] is None
    assert unknown_previous["previous"] is None and unknown_previous["lost_events"] == 0
    assert gap["previous"] is None and gap["lost_events"] == 2
    assert gap["foreground"] == {"pid": 84, "image": None, "visible": True}


def test_recycled_or_disappeared_window_does_not_claim_its_process(monkeypatch):
    import sys
    from winact_mcp.backends import win32

    ids = iter([(11, 81), (11, 82), (12, 85)])
    monkeypatch.setitem(sys.modules, "win32gui", SimpleNamespace(IsWindowVisible=lambda _: True))
    monkeypatch.setitem(sys.modules, "win32process", SimpleNamespace(GetWindowThreadProcessId=lambda _: next(ids)))
    monkeypatch.setattr(win32, "_process_basename", lambda _: "PathOfExileSteam.exe")
    assert resolve_owner(1, 11) is None
    assert resolve_owner(1, 11) is None


def test_unverified_or_ambiguous_winact_attempt_is_not_attributed():
    owners = {1: ForegroundOwner(81, "shell.exe", True), 2: ForegroundOwner(82, "PathOfExile2.exe", True)}
    for matched, verified in [(1, False), (2, True)]:
        records = []
        drain = ForegroundDrain(lambda *args, **kw: records.append(kw), lambda hwnd, _: owners.get(hwnd))
        attempt = FocusAttempt((2, 82), "confirmed_preview", matched=matched, verified=verified)
        attempt.done.set()
        drain.consume(_Sample(1, 91, 1, 1, 1, None, True))
        drain.consume(_Sample(2, 92, 2, 2, 2, attempt, False))
        assert records == [{"lost": 0, "route": None}]
