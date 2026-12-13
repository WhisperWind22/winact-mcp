from __future__ import annotations

import json
import sys
from pathlib import Path
import tarfile
import zipfile

import pytest

import release_checks


def test_detect_secrets_empty_results_passes(tmp_path: Path) -> None:
    report = tmp_path / "detect.json"
    report.write_text(json.dumps({"results": {}}), encoding="utf-8")

    assert release_checks.detect_secrets_findings(report) == []


def test_detect_secrets_non_empty_results_fail(tmp_path: Path) -> None:
    report = tmp_path / "detect.json"
    report.write_text(
        json.dumps({"results": {"src/app.py": [{"line_number": 7, "type": "Secret Keyword"}]}}),
        encoding="utf-8",
    )

    findings = release_checks.detect_secrets_findings(report)

    assert len(findings) == 1
    assert findings[0].path == "src/app.py"
    assert "Secret Keyword" in findings[0].detail


def test_detect_secrets_malformed_json_fails_closed(tmp_path: Path) -> None:
    report = tmp_path / "detect.json"
    report.write_text("not json", encoding="utf-8")

    with pytest.raises(release_checks.ReleaseGateError):
        release_checks.detect_secrets_findings(report)


def test_missing_approved_secret_scanner_returns_blocked(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(release_checks.shutil, "which", lambda _name: None)
    monkeypatch.setattr(release_checks, "_detect_secrets_command", lambda: None)

    assert release_checks.ensure_secret_scanner(tmp_path) == 86


def test_release_scanner_uses_its_python_without_venv_activation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pytest.importorskip("detect_secrets")
    monkeypatch.setattr(release_checks.shutil, "which", lambda _name: "/unrelated/global/scanner")

    def fake_run(command, **kwargs):  # type: ignore[no-untyped-def]
        assert command[:3] == [sys.executable, "-m", "detect_secrets"]
        assert "--no-verify" in command
        kwargs["stdout"].write('{"results": {}}')
        return release_checks.subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(release_checks.subprocess, "run", fake_run)

    assert release_checks._detect_secrets_scan(tmp_path, tmp_path / "scan.json") == 0


def test_scan_secrets_gitleaks_mode_specific_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        calls.append([str(part) for part in cmd])
        if cmd[:4] == ["git", "rev-list", "--count", "--all"]:
            return release_checks.subprocess.CompletedProcess(cmd, 0, stdout="1\n", stderr="")
        return release_checks.subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    monkeypatch.setattr(release_checks.shutil, "which", lambda name: "/bin/gitleaks" if name == "gitleaks" else None)
    monkeypatch.setattr(release_checks.subprocess, "run", fake_run)

    assert release_checks.ensure_secret_scanner(tmp_path, mode="worktree") == 0
    assert release_checks.ensure_secret_scanner(tmp_path, mode="history") == 0

    assert calls[0] == ["/bin/gitleaks", "dir", str(tmp_path.resolve()), "--redact", "--no-banner"]
    assert calls[-1] == ["/bin/gitleaks", "git", str(tmp_path.resolve()), "--redact", "--no-banner", "--log-opts=--all"]


def test_scan_secrets_history_blocks_empty_history(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        assert cmd[:4] == ["git", "rev-list", "--count", "--all"]
        return release_checks.subprocess.CompletedProcess(cmd, 0, stdout="0\n", stderr="")

    monkeypatch.setattr(release_checks.shutil, "which", lambda name: "/bin/gitleaks" if name == "gitleaks" else None)
    monkeypatch.setattr(release_checks.subprocess, "run", fake_run)

    assert release_checks.ensure_secret_scanner(tmp_path, mode="history") == release_checks.BLOCKED_EXIT


def test_scan_secrets_detect_secrets_history_materializes_reachable_blobs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scanned_roots: list[Path] = []

    def fake_run(cmd, **kwargs):  # type: ignore[no-untyped-def]
        if cmd[:4] == ["git", "rev-list", "--count", "--all"]:
            return release_checks.subprocess.CompletedProcess(cmd, 0, stdout="2\n", stderr="")
        if cmd[:3] == ["git", "rev-list", "--objects"]:
            return release_checks.subprocess.CompletedProcess(cmd, 0, stdout="abc old.txt\ndef new.txt\n", stderr="")
        if cmd[:3] == ["git", "cat-file", "-t"]:
            return release_checks.subprocess.CompletedProcess(cmd, 0, stdout="blob\n", stderr="")
        if cmd[:3] == ["git", "cat-file", "blob"]:
            payload = b'password = "historic-only"\n' if cmd[3] == "abc" else b"safe = True\n"  # pragma: allowlist secret -- synthetic scanner fixture
            return release_checks.subprocess.CompletedProcess(cmd, 0, stdout=payload, stderr=b"")
        if cmd[:2] == ["/bin/detect-secrets", "scan"]:
            scanned_roots.append(Path(cmd[-1]))
            out = kwargs["stdout"]
            out.write('{"results": {"blob-00000000": [{"line_number": 1, "type": "Secret Keyword"}]}}')
            return release_checks.subprocess.CompletedProcess(cmd, 0)
        raise AssertionError(cmd)

    monkeypatch.setattr(release_checks.shutil, "which", lambda name: "/bin/detect-secrets" if name == "detect-secrets" else None)
    monkeypatch.setattr(release_checks, "_detect_secrets_command", lambda: ["/bin/detect-secrets"])
    monkeypatch.setattr(release_checks.subprocess, "run", fake_run)

    assert release_checks.ensure_secret_scanner(tmp_path, tmp_path / "history.json", mode="history") == 1
    assert scanned_roots and scanned_roots[0].name == "blobs"


def test_scan_secrets_missing_scanners_blocks(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(release_checks.shutil, "which", lambda _name: None)
    monkeypatch.setattr(release_checks, "_detect_secrets_command", lambda: None)

    assert release_checks.ensure_secret_scanner(tmp_path, mode="worktree") == release_checks.BLOCKED_EXIT


def test_check_source_boundary_avoids_public_readme_script_workflow_false_positives(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.py").write_text("x=1", encoding="utf-8")
    (target / "README.md").write_text("public README for release scripts", encoding="utf-8")
    (target / "scripts").mkdir()
    (target / "scripts" / "release.py").write_text("print('public script')", encoding="utf-8")
    (target / ".github" / "workflows").mkdir(parents=True)
    (target / ".github" / "workflows" / "ci.yml").write_text("name: CI", encoding="utf-8")
    whitelist = tmp_path / "whitelist.md"
    whitelist.write_text(
        "| Canonical path | Disposition |\n| --- | --- |\n| `SOURCE_REPO/a.py` | code |\n",
        encoding="utf-8",
    )
    denylist = tmp_path / "deny.md"
    denylist.write_text(
        "| Pattern / class | Why |\n| --- | --- |\n"
        "| `README.md, AGENTS.md, local connector/tunnel scripts, and scripts directories` | no |\n"
        "| `.git/** and git history` | no |\n",
        encoding="utf-8",
    )

    assert release_checks.check_source_boundary(source, target, denylist, whitelist) == []

    (target / "config.local.toml").write_text("local", encoding="utf-8")
    findings = release_checks.check_source_boundary(source, target, denylist, whitelist)
    assert any(finding.path == "config.local.toml" for finding in findings)


def test_unpack_zip_rejects_parent_traversal(tmp_path: Path) -> None:
    archive = tmp_path / "bad.whl"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("../escape.txt", "owned")

    with pytest.raises(release_checks.ReleaseGateError, match="unsafe archive member"):
        release_checks.unpack_artifact(archive, tmp_path / "out")


def test_unpack_tar_rejects_symlink(tmp_path: Path) -> None:
    archive = tmp_path / "bad.tar.gz"
    with tarfile.open(archive, "w:gz") as tf:
        info = tarfile.TarInfo("pkg/link")
        info.type = tarfile.SYMTYPE
        info.linkname = "../escape"
        tf.addfile(info)

    with pytest.raises(release_checks.ReleaseGateError, match="unsafe archive link"):
        release_checks.unpack_artifact(archive, tmp_path / "out")


def test_check_artifacts_fails_on_denied_content_and_name(tmp_path: Path) -> None:
    archive = tmp_path / "pkg.whl"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("pkg/config.local.toml", "safe")
        zf.writestr("pkg/module.py", "id_ed25519_fixture")

    findings = release_checks.check_artifacts(
        [archive],
        None,
        ["config.local.toml", "id_ed25519_fixture"],
    )

    assert {finding.path for finding in findings} == {"pkg.whl:pkg/config.local.toml", "pkg.whl:pkg/module.py"}
    assert all("id_ed25519_fixture" not in finding.detail for finding in findings)


def test_check_no_private_markers_allows_fixture_directory(tmp_path: Path) -> None:
    fixture_dir = tmp_path / "tests" / "fixtures"
    fixture_dir.mkdir(parents=True)
    (fixture_dir / "example.txt").write_text("/Users/alice synthetic fixture", encoding="utf-8")
    (tmp_path / "module.py").write_text("/Users/alice unapproved sample", encoding="utf-8")

    findings = release_checks.check_no_private_markers(
        [tmp_path],
        ["/Users/alice"],
        [fixture_dir],
        include_untracked=True,
    )

    assert len(findings) == 1
    assert findings[0].path == "module.py"


def test_migration_matrix_requires_15_columns_and_52_rows(tmp_path: Path) -> None:
    matrix = tmp_path / "matrix.md"
    headers = ["tool_name", "target_module", "migration_decision", *[f"c{i}" for i in range(12)]]
    separator = ["---"] * 15
    rows = [[f"tool_{i}", "target", "migration", *["x" for _ in range(12)]] for i in range(52)]
    matrix.write_text(
        "\n".join("| " + " | ".join(row) + " |" for row in [headers, separator, *rows]),
        encoding="utf-8",
    )

    release_checks.check_migration_matrix(matrix)

    bad = tmp_path / "bad.md"
    bad.write_text("| tool_name | c1 |\n| --- | --- |\n| one | x |\n", encoding="utf-8")
    with pytest.raises(release_checks.ReleaseGateError, match="15-column|15 columns"):
        release_checks.check_migration_matrix(bad)


def test_release_checklist_requires_protocol_and_blocked_gate_structure(tmp_path: Path) -> None:
    checklist = tmp_path / "release-checklist.md"
    checklist.write_text(
        "MCP SDK v2\ntransport spec\nregistry schema\noutput-schema\nApache-2.0\n"
        "dependency provenance\nGate:\nStatus: blocked\nNext exact command:\n",
        encoding="utf-8",
    )

    release_checks.check_release_checklist(checklist)

    checklist.write_text("Apache-2.0 only", encoding="utf-8")
    with pytest.raises(release_checks.ReleaseGateError, match="release checklist missing"):
        release_checks.check_release_checklist(checklist)


def test_provenance_requires_relicensing_and_dependency_evidence(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        'name="winact-mcp"\nversion="0.1.1"\nrequires-python=">=3.11"\n'
        'dependencies=["mcp[cli]>=1.27,<2"]\n'
        "[project.optional-dependencies]\n"
        'dev=["build>=1.2","twine>=5.1","detect-secrets>=1.5","pip-audit>=2.7"]\n'
        "wow=[]\n",
        encoding="utf-8",
    )
    provenance = tmp_path / "provenance.md"
    provenance.write_text(
        "Apache-2.0 relicensing authority; third-party mcp[cli]; pip-audit; no external publish.",
        encoding="utf-8",
    )

    release_checks.check_provenance(provenance, pyproject)

    provenance.write_text("Apache-2.0", encoding="utf-8")
    with pytest.raises(release_checks.ReleaseGateError, match="provenance missing"):
        release_checks.check_provenance(provenance, pyproject)


def test_hash_whitelisted_sources_writes_stable_sha256(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.py").write_text("print('a')\n", encoding="utf-8")
    whitelist = tmp_path / "whitelist.md"
    whitelist.write_text(
        "| Canonical path | Disposition |\n| --- | --- |\n| `SOURCE_REPO/a.py` | code |\n",
        encoding="utf-8",
    )
    output = tmp_path / "hashes.txt"

    release_checks.hash_whitelisted_sources(source, whitelist, output)

    assert "a.py" in output.read_text(encoding="utf-8")
    assert len(output.read_text(encoding="utf-8").split()[0]) == 64


def test_check_source_boundary_reports_denied_private_file(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "a.py").write_text("x=1", encoding="utf-8")
    (target / "id_ed25519_fixture").write_text("synthetic private key file", encoding="utf-8")
    whitelist = tmp_path / "whitelist.md"
    whitelist.write_text(
        "| Canonical path | Disposition |\n| --- | --- |\n| `SOURCE_REPO/a.py` | code |\n",
        encoding="utf-8",
    )
    denylist = tmp_path / "deny.md"
    denylist.write_text("| Pattern / class | Why |\n| --- | --- |\n| `credential and secret material` | no |\n", encoding="utf-8")

    findings = release_checks.check_source_boundary(source, target, denylist, whitelist)

    assert any(finding.path == "id_ed25519_fixture" for finding in findings)


def test_package_metadata_preserves_runtime_constraint_and_dev_tools(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text(
        "[project]\n"
        'name="winact-mcp"\nversion="0.1.1"\nrequires-python=">=3.11"\n'
        'dependencies=["mcp[cli]>=1.27,<2"]\n'
        "[project.optional-dependencies]\n"
        'dev=["build>=1.2","twine>=5.1","detect-secrets>=1.5","pip-audit>=2.7"]\n'
        "wow=[]\n",
        encoding="utf-8",
    )

    release_checks.check_package_metadata(pyproject)

    pyproject.write_text(pyproject.read_text(encoding="utf-8").replace("mcp[cli]>=1.27,<2", "mcp[cli]>=1.28"), encoding="utf-8")
    with pytest.raises(release_checks.ReleaseGateError, match="mcp"):
        release_checks.check_package_metadata(pyproject)


def test_workflows_use_current_actions_and_release_gate_steps() -> None:
    root = Path(__file__).resolve().parents[2]
    workflows = {path.name: path.read_text(encoding="utf-8") for path in (root / ".github" / "workflows").glob("*.yml")}
    joined = "\n".join(workflows.values())

    assert "actions/checkout@v4" not in joined
    assert "actions/setup-python@v5" not in joined
    assert joined.count("actions/checkout@v7") >= 3
    assert joined.count("actions/setup-python@v6") >= 2
    assert "dtolnay/rust-toolchain@stable" in workflows["rust-native.yml"]
    assert "python scripts/run_release_gates.py --root ." in workflows["ci.yml"]
    assert "twine upload" not in joined
    assert "gh release" not in joined
