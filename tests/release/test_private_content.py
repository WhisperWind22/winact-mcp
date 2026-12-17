from __future__ import annotations

import codecs
import io
from pathlib import Path
import tarfile
import zipfile

import pytest

import release_checks


@pytest.mark.parametrize(
    ("relative_name", "content"),
    [
        ("docs/setup.md", "/home/fixture-account/project"),
        ("scripts/install.ps1", r"$source = 'C:\Users\fixture-account\project'"),
        ("scripts/start.vbs", r'root = "C:\Users\fixture-account\project"'),
        ("packaging/app.spec", r"root = r'C:\Users\fixture-account\project'"),
        (".gitignore", "/Users/fixture-account/project"),
        ("new/settings.custom", "/Users/fixture-account/project"),
    ],
)
def test_private_home_paths_are_found_in_every_source_file_type(
    tmp_path: Path, relative_name: str, content: str
) -> None:
    path = tmp_path / relative_name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("# example configuration\n" + content + "\n", encoding="utf-8")

    findings = release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)

    assert findings
    assert {finding.path for finding in findings} == {relative_name}
    assert all("fixture-account" not in finding.render() for finding in findings)
    assert any("line 2" in finding.detail for finding in findings)


def test_split_python_literals_are_scanned_without_executing_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    marker = tmp_path / "must-not-be-created"
    source = tmp_path / "app.py"
    source.write_text(
        "from pathlib import Path\nPath('must-not-be-created').touch()\n"
        "location = ('C:' + '\\\\' + 'Users' + '\\\\' + 'fixture-account')\n",
        encoding="utf-8",
    )

    findings = release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)

    assert findings
    assert findings[0].path == "app.py"
    assert "line 3" in findings[0].detail
    assert "fixture-account" not in findings[0].render()
    assert not marker.exists()


def test_custom_marker_is_found_after_the_former_read_limit_without_echoing_it(tmp_path: Path) -> None:
    marker = "synthetic-private-value"
    path = tmp_path / "large.txt"
    path.write_text("x" * 2_000_010 + "\n" + marker, encoding="utf-8")

    findings = release_checks.check_no_private_markers([tmp_path], [marker], [], include_untracked=True)

    assert len(findings) == 1
    assert findings[0].path == "large.txt"
    assert "line 2" in findings[0].detail
    assert marker not in findings[0].render()


def test_synthetic_usernames_are_allowed_only_inside_tests(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_redaction.py").write_text(
        'sample = "/Users/alice/private"\n', encoding="utf-8"
    )
    (tmp_path / "README.md").write_text("/Users/alice/private\n", encoding="utf-8")

    findings = release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)

    assert {finding.path for finding in findings} == {"README.md"}


@pytest.mark.parametrize("relative_name", ["docs/tests/setup.md", "src/tests/runtime.py"])
def test_nested_tests_directories_do_not_exempt_private_paths(tmp_path: Path, relative_name: str) -> None:
    path = tmp_path / relative_name
    path.parent.mkdir(parents=True)
    path.write_text('location = "/Users/alice/private"\n', encoding="utf-8")

    findings = release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)

    assert {finding.path for finding in findings} == {relative_name}


def test_document_gate_never_inherits_test_exemptions_from_ancestor_directories(tmp_path: Path) -> None:
    document = tmp_path / "tests" / "checkout" / "docs" / "README.md"
    document.parent.mkdir(parents=True)
    document.write_text("Install from /Users/alice/private\n", encoding="utf-8")

    findings = release_checks.check_docs_public_safe([document])

    assert findings
    assert findings[0].path == str(document)


def test_artifact_test_exemptions_use_only_the_matching_sdist_root(tmp_path: Path) -> None:
    artifact = tmp_path / "example-1.0.tar.gz"
    entries = [
        "example-1.0/tests/test_redaction.py",
        "example-1.0/docs/tests/setup.md",
        "example-1.0/src/tests/runtime.py",
        "other-project/tests/test_config.py",
    ]
    with tarfile.open(artifact, "w:gz") as archive:
        for name in entries:
            content = b'location = "/Users/alice/private"\n'
            member = tarfile.TarInfo(name)
            member.size = len(content)
            archive.addfile(member, io.BytesIO(content))

    findings = release_checks.check_artifacts([artifact], None, [])

    assert {finding.path for finding in findings} == {f"{artifact.name}:{name}" for name in entries[1:]}


@pytest.mark.parametrize("filename", ["install.ps1", "start.vbs"])
@pytest.mark.parametrize(
    ("bom", "encoding"),
    [
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
    ],
)
def test_bom_encoded_scripts_are_decoded_before_privacy_checks(
    tmp_path: Path, filename: str, bom: bytes, encoding: str
) -> None:
    path = tmp_path / filename
    content = '# configuration\nroot = "C:\\Users\\fixture-account\\project"\n'
    path.write_bytes(bom + content.encode(encoding))

    findings = release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)

    assert {finding.path for finding in findings} == {filename}
    assert any("line 2" in finding.detail for finding in findings)
    assert all("fixture-account" not in finding.render() for finding in findings)


@pytest.mark.parametrize(
    ("bom", "encoding"),
    [
        (codecs.BOM_UTF8, "utf-8"),
        (codecs.BOM_UTF16_LE, "utf-16-le"),
        (codecs.BOM_UTF16_BE, "utf-16-be"),
        (codecs.BOM_UTF32_LE, "utf-32-le"),
        (codecs.BOM_UTF32_BE, "utf-32-be"),
    ],
)
def test_artifact_members_use_the_same_bom_aware_privacy_scan(
    tmp_path: Path, bom: bytes, encoding: str
) -> None:
    artifact = tmp_path / "example.whl"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(
            "scripts/install.ps1",
            bom + 'root = "C:\\Users\\fixture-account\\project"\n'.encode(encoding),
        )

    findings = release_checks.check_artifacts([artifact], None, [])

    assert {finding.path for finding in findings} == {"example.whl:scripts/install.ps1"}
    assert all("fixture-account" not in finding.render() for finding in findings)


def test_malformed_bom_encoded_source_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "install.ps1").write_bytes(codecs.BOM_UTF16_LE + b"x")

    with pytest.raises(release_checks.ReleaseGateError, match="malformed.*utf-16"):
        release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)


@pytest.mark.parametrize("prefix", ["C:\\Users\\", "/Users/", "/home/"])
def test_unicode_home_accounts_are_detected_and_redacted(tmp_path: Path, prefix: str) -> None:
    account = "".join(chr(codepoint) for codepoint in (0x418, 0x432, 0x430, 0x43D))
    (tmp_path / "setup.md").write_text(prefix + account + "/project\n", encoding="utf-8")

    findings = release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)

    assert {finding.path for finding in findings} == {"setup.md"}
    assert all(account not in finding.render() for finding in findings)


def test_tests_are_not_blanket_exempted_from_private_paths(tmp_path: Path) -> None:
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_config.py").write_text(
        f'location = "/home/{tmp_path.name}/private"\n', encoding="utf-8"
    )

    findings = release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True)

    assert findings
    assert {finding.path for finding in findings} == {"tests/test_config.py"}


def test_public_placeholders_system_paths_and_pattern_definitions_are_allowed(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text(
        "Paths: /Users/<user>/project, /home/${USER}/project, C:\\Users\\%USERNAME%\\project\n"
        "System: C:\\Users\\Public\\Documents, C:\\Windows\\System32\\UIAutomationCore.dll\n"
        'Pattern: re.compile(r"/Users/[^/\\s]+")\n',
        encoding="utf-8",
    )

    assert release_checks.check_no_private_markers([tmp_path], None, [], include_untracked=True) == []


def test_document_gate_uses_the_same_private_path_rules(tmp_path: Path) -> None:
    path = tmp_path / "README.md"
    path.write_text("Install from /home/fixture-account/build\n", encoding="utf-8")

    findings = release_checks.check_docs_public_safe([path])

    assert findings
    assert all("fixture-account" not in finding.render() for finding in findings)


@pytest.mark.parametrize("internal_directory", [".planning", ".superpowers", ".omc"])
def test_artifacts_reject_internal_workflow_files(tmp_path: Path, internal_directory: str) -> None:
    artifact = tmp_path / "example.whl"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr(f"project/{internal_directory}/notes.md", "internal workflow state")

    findings = release_checks.check_artifacts([artifact], None, [])

    assert findings
    assert all(f"/{internal_directory}/" in finding.path for finding in findings)


def test_portable_checks_nested_modules_and_modified_vendor_files(tmp_path: Path) -> None:
    artifact = tmp_path / "WinAct-0.1.1-windows-x64.zip"
    library = io.BytesIO()
    with zipfile.ZipFile(library, "w", compression=zipfile.ZIP_DEFLATED) as nested:
        nested.writestr("ntpath.pyc", b"ordinary module")
        nested.writestr("other.pyc", b"/home/fixture-account/project")
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("WinAct/_internal/base_library.zip", library.getvalue())
        archive.writestr("WinAct/_internal/cryptography/hazmat/bindings/_rust.pyd", b"/Users/alice/private")
        archive.writestr("WinAct/_internal/other.zip", b"unexpected")
    findings = release_checks.check_artifacts([artifact], None, [])
    assert {f.path.split(":")[-1] for f in findings} == {
        "other.pyc", "WinAct/_internal/cryptography/hazmat/bindings/_rust.pyd", "WinAct/_internal/other.zip",
    }
    assert all("fixture-account" not in f.render() for f in findings)


def test_artifacts_scan_large_members_for_private_paths(tmp_path: Path) -> None:
    artifact = tmp_path / "example.whl"
    with zipfile.ZipFile(artifact, "w") as archive:
        archive.writestr("project/notes.custom", "x" * 5_000_010 + "\n/home/fixture-account/build")

    findings = release_checks.check_artifacts([artifact], None, [])

    assert findings
    assert all("fixture-account" not in finding.render() for finding in findings)


def test_source_boundary_rejects_private_paths_without_echoing_them(tmp_path: Path) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    (source / "app.py").write_text("pass\n", encoding="utf-8")
    (target / "deploy.ps1").write_text(r"$root = 'C:\Users\fixture-account\build'", encoding="utf-8")
    whitelist = tmp_path / "whitelist.md"
    whitelist.write_text("| `SOURCE_REPO/app.py` | public source |\n", encoding="utf-8")
    denylist = tmp_path / "denylist.md"
    denylist.write_text("", encoding="utf-8")

    findings = release_checks.check_source_boundary(source, target, denylist, whitelist)

    assert findings
    assert {finding.path for finding in findings} == {"deploy.ps1"}
    assert all("fixture-account" not in finding.render() for finding in findings)
