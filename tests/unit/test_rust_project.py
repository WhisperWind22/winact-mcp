from __future__ import annotations

import tomllib
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
CRATE_ROOT = PROJECT_ROOT / "native" / "winact-native"


def test_rust_crate_has_public_metadata_and_locked_candidate() -> None:
    manifest = tomllib.loads((CRATE_ROOT / "Cargo.toml").read_text())
    package = manifest["package"]
    assert package["name"] == "winact-native"
    assert package["version"] == "0.1.0"
    assert package["license"] == "Apache-2.0"
    assert package["publish"] is False
    lock = (CRATE_ROOT / "Cargo.lock").read_text()
    assert "version = 4" in lock
    assert 'name = "winact-native"' in lock


def test_rust_non_windows_boundary_and_tree_hygiene() -> None:
    entrypoint = (CRATE_ROOT / "src" / "main.rs").read_text()
    manifest = (CRATE_ROOT / "Cargo.toml").read_text()
    assert "#[cfg(windows)]" in entrypoint
    assert "#[cfg(not(windows))]" in entrypoint
    assert "target.'cfg(windows)'.dependencies" in manifest
    assert "target/" in (PROJECT_ROOT / ".gitignore").read_text()
    assert not any(part in {"target", "dist", "build"} for part in CRATE_ROOT.relative_to(PROJECT_ROOT).parts)
