from __future__ import annotations

from pathlib import Path

import pytest

import release_checks


def write_file(root: Path, relative: str, contents: str = "public source\n") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")
    return path


def make_symlink(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=target.is_dir())
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"This environment cannot create test symlinks: {exc}")


def test_exported_source_without_git_keeps_docs_and_new_source(tmp_path: Path) -> None:
    source = tmp_path / "exported"
    output = tmp_path / "snapshot"
    expected = {
        "src/app.py": "print('example')\n",
        "README.md": "# Public project\n",
        "docs/release.md": "Public implementation notes\n",
        "new_extension.conf": "new-option=true\n",
    }
    for relative, contents in expected.items():
        write_file(source, relative, contents)

    assert not (source / ".git").exists()
    release_checks.materialize_release_snapshot(source, output)

    actual = {
        path.relative_to(output).as_posix(): path.read_text(encoding="utf-8")
        for path in output.rglob("*")
        if path.is_file()
    }
    assert actual == expected
    assert (source / "new_extension.conf").read_text() == "new-option=true\n"


@pytest.mark.parametrize(
    "generated_directory",
    [
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "build",
        "dist",
        "target",
        ".release-evidence",
        ".venv",
        "venv",
        ".git",
        ".planning",
        ".superpowers",
        ".omc",
    ],
)
def test_generated_state_is_never_copied(
    tmp_path: Path, generated_directory: str
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "snapshot"
    write_file(source, "src/app.py")
    generated = write_file(source, f"{generated_directory}/local-state.txt", "local state\n")

    release_checks.materialize_release_snapshot(source, output)

    assert (output / "src/app.py").is_file()
    assert not (output / generated_directory).exists()
    assert generated.read_text() == "local state\n"


@pytest.mark.parametrize("relative_directory", ["", "examples/local/"])
@pytest.mark.parametrize(
    "private_name",
    [".env", ".env.production", "config.local.toml", ".mcp.json", "id_ed25519_fixture", "id_rsa_fixture"],
)
def test_private_configuration_blocks_snapshot(
    tmp_path: Path, private_name: str, relative_directory: str
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "snapshot"
    write_file(source, "README.md")
    write_file(source, relative_directory + private_name, "private configuration placeholder\n")

    with pytest.raises(release_checks.ReleaseGateError):
        release_checks.materialize_release_snapshot(source, output)


@pytest.mark.parametrize("kind", ["file", "directory"])
@pytest.mark.parametrize("invalid_git_metadata", [False, True])
def test_snapshot_rejects_links_to_external_data(
    tmp_path: Path, kind: str, invalid_git_metadata: bool
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "snapshot"
    write_file(source, "README.md")
    if invalid_git_metadata:
        (source / ".git").mkdir()
    external_file = write_file(tmp_path / "outside", "private.txt", "outside data\n")
    target = external_file if kind == "file" else external_file.parent
    make_symlink(source / "linked-data", target)

    with pytest.raises(release_checks.ReleaseGateError):
        release_checks.materialize_release_snapshot(source, output)

    assert external_file.read_text() == "outside data\n"


def test_snapshot_rejects_windows_reparse_directory_attribute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    source = tmp_path / "source"
    output = tmp_path / "snapshot"
    write_file(source, "junction/payload.txt")
    original_lstat = Path.lstat

    def lstat_with_reparse(path: Path):  # type: ignore[no-untyped-def]
        if path == source / "junction":
            return SimpleNamespace(
                st_mode=original_lstat(path).st_mode,
                st_file_attributes=release_checks.stat.FILE_ATTRIBUTE_REPARSE_POINT,
            )
        return original_lstat(path)

    monkeypatch.setattr(Path, "lstat", lstat_with_reparse)

    with pytest.raises(release_checks.ReleaseGateError, match="links"):
        release_checks.materialize_release_snapshot(source, output)


def test_git_candidate_cannot_follow_a_symlink_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "snapshot"
    source.mkdir()
    (source / ".git").mkdir()
    external_file = write_file(tmp_path / "outside", "payload.txt", "outside data\n")
    make_symlink(source / "linked-parent", external_file.parent)
    monkeypatch.setattr(
        release_checks,
        "candidate_source_boundary_files",
        lambda _root: [source / "linked-parent" / "payload.txt"],
    )

    with pytest.raises(release_checks.ReleaseGateError):
        release_checks.materialize_release_snapshot(source, output)

    assert not (output / "linked-parent" / "payload.txt").exists()


def test_unknown_git_candidate_is_kept_for_secret_scanning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "snapshot"
    ordinary = write_file(source, "new/tool-settings.custom", "value to inspect\n")
    (source / ".git").mkdir()
    monkeypatch.setattr(
        release_checks,
        "candidate_source_boundary_files",
        lambda _root: [ordinary],
    )

    release_checks.materialize_release_snapshot(source, output)

    assert (output / "new/tool-settings.custom").read_text() == "value to inspect\n"


def test_release_cli_defaults_to_snapshot_without_history() -> None:
    args = release_checks.build_parser().parse_args(["run-release-gates"])

    assert args.mode == "snapshot"


def test_release_cli_accepts_explicit_history_scope() -> None:
    args = release_checks.build_parser().parse_args(["run-release-gates", "--mode", "history"])

    assert args.mode == "history"


def test_release_cli_rejects_unknown_scope() -> None:
    with pytest.raises(SystemExit) as exc:
        release_checks.build_parser().parse_args(["run-release-gates", "--mode", "all"])

    assert exc.value.code == 2
