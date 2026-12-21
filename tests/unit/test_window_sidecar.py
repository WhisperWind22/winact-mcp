"""Window-specific trust and process lifecycle; no Windows desktop needed."""

import sys

import pytest

from winact_mcp.backends import window_sidecar
from winact_mcp.extensions.native.sidecar import NativeSidecarTimeout


@pytest.fixture
def bundle(tmp_path):
    program_files = tmp_path.resolve() / 'Program Files'
    directory = program_files / 'WinAct' / '0.1.1-deadbeef'
    directory.mkdir(parents=True)
    executable = directory / 'WinAct.exe'
    helper = directory / 'winact-native.exe'
    executable.touch()
    helper.touch()
    return program_files, executable, helper


@pytest.mark.parametrize('change', ['none', 'bad_acl', 'symlink', 'hardlink', 'unversioned'])
def test_bundle_trust_rejects_replacement(bundle, tmp_path, change):
    program_files, executable, helper = bundle
    replacement = tmp_path / 'outside.exe'
    replacement.touch()
    if change in {'symlink', 'hardlink'}:
        helper.unlink()
        if change == 'symlink':
            helper.symlink_to(replacement)
        else:
            helper.hardlink_to(replacement)
    if change == 'unversioned':
        executable = program_files / 'WinAct' / executable.name
    bad = helper.parent if change == 'bad_acl' else None
    path = window_sidecar._installed_helper(executable, program_files, lambda p: p != bad)
    assert path == (helper if change == 'none' else None)


def test_only_packaging_opt_in_or_explicit_portable_config_resolves_helper(bundle, tmp_path, monkeypatch):
    program_files, executable, helper = bundle
    external = tmp_path / 'external.exe'
    external.touch()
    config = {'enabled': True, 'executable': str(external)}
    stamp = tmp_path / 'deployment-build.json'
    monkeypatch.setattr(window_sidecar.resources, 'files', lambda _: tmp_path)
    monkeypatch.setattr(sys, 'frozen', True, raising=False)
    monkeypatch.setattr(sys, 'executable', str(executable))
    monkeypatch.setattr(window_sidecar, '_program_files', lambda: program_files)
    check = window_sidecar._installed_helper
    monkeypatch.setattr(window_sidecar, '_installed_helper', lambda exe, root: check(exe, root, lambda _: True))

    stamp.write_text('{"native_window_capture":false}', encoding='utf-8')
    assert window_sidecar._helper_path(config) is None
    stamp.write_text('{"native_window_capture":true}', encoding='utf-8')
    assert window_sidecar._helper_path({}) == helper
    helper.unlink()
    with pytest.raises(RuntimeError, match='^window_sidecar_unavailable$'):
        window_sidecar.capture_wgc(42, config)  # An installed build never uses the alternate executable.

    monkeypatch.setattr(sys, 'executable', str(tmp_path / 'WinAct.exe'))
    assert window_sidecar._helper_path(config) == external.resolve()
    assert window_sidecar._helper_path({'enabled': True, 'executable': external.name}) is None
    assert window_sidecar._helper_path({}) is None


@pytest.mark.parametrize('timeout', [False, True])
def test_wgc_targets_exact_hwnd_without_fallback_and_closes_session(monkeypatch, bundle, timeout):
    _, _, helper = bundle
    monkeypatch.setattr(window_sidecar, '_helper_path', lambda _: helper)
    events = []
    frame = object()

    class Client:
        def __init__(self, config, executable, **kwargs):
            assert executable == helper
            assert 0 < config.startup_timeout <= 3

        def start(self):
            events.append('start')

        def capture(self, target, *, backend):
            events.append((target, backend))
            if timeout:
                raise NativeSidecarTimeout('timeout')
            return frame

        def close(self):
            events.append('close')

    monkeypatch.setattr(window_sidecar, 'NativeSidecarClient', Client)
    if timeout:
        with pytest.raises(NativeSidecarTimeout):
            window_sidecar.capture_wgc(42, {})
    else:
        assert window_sidecar.capture_wgc(42, {}) is frame
    assert events == ['start', ({'hwnd': 42}, 'wgc'), 'close']
