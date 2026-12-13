from io import BytesIO
import subprocess
import sys
from threading import Event, current_thread
from unittest.mock import Mock

import pytest

from winact_mcp.backends import semantic_process
from winact_mcp.core.semantic_uia import UiaUnavailable
from winact_mcp.state.uia_refs import StaleReference
from winact_mcp.tools.context import ToolContext
from winact_mcp.tools.semantic import tool_handlers


def test_worker_keeps_com_off_the_bootstrap_thread(monkeypatch):
    bootstrap = current_thread()
    owners = []

    def serve():
        owners.append(current_thread())
        return 0

    monkeypatch.setattr(semantic_process.sys, "platform", "win32")
    monkeypatch.setattr(semantic_process, "_serve_child", serve)
    assert semantic_process.run_semantic_child() == 0
    assert len(owners) == 1 and owners[0] is not bootstrap


def test_hung_generation_is_reaped_and_next_generation_rejects_old_ref(monkeypatch):
    popen = subprocess.Popen
    scripts = iter((
        '''import sys, time
sys.stdin.readline()
print('{"result": {"ref": "first-generation"}}', flush=True)
sys.stdin.readline()
time.sleep(30)
''',
        '''import sys
sys.stdin.readline()
print('{"error": "stale_uia_ref"}', flush=True)
''',
    ))
    children = []

    def launch(_argv, **kwargs):
        child = popen([sys.executable, "-I", "-c", next(scripts)], **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(semantic_process.subprocess, "Popen", launch)
    worker = semantic_process.SemanticProcess()
    try:
        ref = worker.request("snapshot", {"hwnd": 1})["ref"]
        monkeypatch.setattr(semantic_process, "TIMEOUT_SECONDS", 0.25)
        with pytest.raises(UiaUnavailable):
            worker.request("read", {"ref": ref})
        assert children[0].returncode is not None
        monkeypatch.setattr(semantic_process, "TIMEOUT_SECONDS", 5)
        with pytest.raises(StaleReference):
            worker.request("read", {"ref": ref})
        assert len(children) == 2
    finally:
        worker.close()


@pytest.mark.parametrize("failure", ["malformed_reply", "timeout"])
def test_unreaped_generation_is_unavailable_until_reaped_without_more_requests(
    monkeypatch, failure,
):
    """A failed stop must neither reuse old IPC nor create another live child."""
    release_reader = Event()
    replies = iter((b'{"result":{"ref":"old-generation"}}\n', b'not-json\n'))

    def readline(_limit):
        line = next(replies)
        if failure == "timeout" and line == b'not-json\n':
            release_reader.wait(timeout=5)
            return b""
        return line

    old = Mock()
    old.stdin = BytesIO()
    old.stdout.readline.side_effect = readline
    old.stdout.close.side_effect = release_reader.set
    old.poll.return_value = None
    old.wait.side_effect = subprocess.TimeoutExpired("semantic-worker", 1)
    replacement = Mock()
    replacement.stdin = BytesIO()
    replacement.stdout = BytesIO(b'{"error":"stale_uia_ref"}\n')
    replacement.poll.return_value = None
    launch = Mock(side_effect=(old, replacement))
    monkeypatch.setattr(semantic_process.subprocess, "Popen", launch)
    worker = semantic_process.SemanticProcess()
    handlers = tool_handlers(ToolContext(backends={"semantic_uia": worker}))
    try:
        ref = worker.request("snapshot", {"hwnd": 1})["ref"]
        monkeypatch.setattr(semantic_process, "TIMEOUT_SECONDS", 0.25)

        result = handlers["ui_read"](ref=ref)
        assert result.status == "unavailable" and result.error == "uia_unavailable"
        written = old.stdin.getvalue()

        with pytest.raises(UiaUnavailable):
            worker.request("read", {"ref": ref})
        assert old.stdin.getvalue() == written
        assert old.stdout.readline.call_count == 2
        assert launch.call_count == 1
        assert not old.stdin.closed

        old.wait.side_effect = None
        old.wait.return_value = 1
        monkeypatch.setattr(semantic_process, "TIMEOUT_SECONDS", 5)
        with pytest.raises(StaleReference):
            worker.request("read", {"ref": ref})
        assert launch.call_count == 2
        assert old.stdin.closed
        old.stdout.close.assert_called_once()
    finally:
        release_reader.set()
        old.wait.side_effect = None
        worker.close()


def test_failed_close_is_unavailable_and_never_reopens_the_worker(monkeypatch):
    child = Mock()
    child.stdin = BytesIO()
    child.stdout = BytesIO(b'{"result":{}}\n')
    child.poll.return_value = None
    child.wait.side_effect = subprocess.TimeoutExpired("semantic-worker", 1)
    launch = Mock(return_value=child)
    monkeypatch.setattr(semantic_process.subprocess, "Popen", launch)
    worker = semantic_process.SemanticProcess()
    worker.request("snapshot", {"hwnd": 1})
    try:
        with pytest.raises(UiaUnavailable):
            worker.close()
        with pytest.raises(UiaUnavailable):
            worker.request("snapshot", {"hwnd": 1})
        assert launch.call_count == 1
    finally:
        child.wait.side_effect = None
        worker.close()
    assert child.stdin.closed and child.stdout.closed
