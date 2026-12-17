#!/usr/bin/env python3
"""Fail-closed release gate helpers for local and CI release readiness."""

from __future__ import annotations

import argparse
import ast
import codecs
import fnmatch
import hashlib
import importlib.util
import io
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import venv
import tomllib
import zipfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

ROOT_FOR_IMPORTS = Path(__file__).resolve().parents[1]
SRC_FOR_IMPORTS = ROOT_FOR_IMPORTS / "src"
if SRC_FOR_IMPORTS.is_dir() and str(SRC_FOR_IMPORTS) not in sys.path:
    sys.path.insert(0, str(SRC_FOR_IMPORTS))

BLOCKED_EXIT = 86
PRIVATE_HOME_PATH = re.compile(
    r"(?:(?i:\b[A-Z]:[\\/]+Users[\\/]+)|(?<!\w)/(?:Users|home)/)"
    r"(?P<account>[\w.-]+)"
)
# These are the deliberately synthetic names used by redaction tests. The
# exception applies only inside tests/, never to documentation or runtime code.
SYNTHETIC_TEST_ACCOUNTS = frozenset({
    "alice", "bob", "carol", "person", "private", "private-user", "fixture-account",
})
INTERNAL_WORKFLOW_GLOBS = (
    ".planning/**", "**/.planning/**", ".superpowers/**", "**/.superpowers/**",
    ".omc/**", "**/.omc/**",
)


@dataclass(frozen=True)
class Finding:
    path: str
    reason: str
    detail: str = ""

    def render(self) -> str:
        suffix = f" ({self.detail})" if self.detail else ""
        return f"{self.path}: {self.reason}{suffix}"


class ReleaseGateError(RuntimeError):
    """Raised when a release gate fails."""


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _is_source_link(path: Path) -> bool:
    if path.is_symlink():
        return True
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
    except FileNotFoundError:
        return False
    return bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def fail(message: str, code: int = 1) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(code)


def tracked_files(root: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "-z"],
        cwd=root,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        return [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]
    return [root / item.decode() for item in result.stdout.split(b"\0") if item]


def candidate_source_boundary_files(root: Path) -> list[Path]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if result.returncode != 0:
        return [p for p in root.rglob("*") if (p.is_file() or _is_source_link(p)) and ".git" not in p.parts]
    return [root / item.decode() for item in result.stdout.split(b"\0") if item]


def iter_files(root: Path, *, include_untracked: bool = True) -> Iterable[Path]:
    if root.is_file():
        yield root
        return
    if include_untracked:
        for path in root.rglob("*"):
            if path.is_file() and ".git" not in path.parts:
                yield path
    else:
        yield from tracked_files(root)


def _decode_content(data: bytes, name: str) -> str:
    # Check UTF-32 before UTF-16: the little-endian BOMs share a prefix.
    for marks, encoding in (
        ((codecs.BOM_UTF32_LE, codecs.BOM_UTF32_BE), "utf-32"),
        ((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE), "utf-16"),
        ((codecs.BOM_UTF8,), "utf-8-sig"),
    ):
        if data.startswith(marks):
            try:
                return data.decode(encoding)
            except UnicodeDecodeError as exc:
                raise ReleaseGateError(f"{name}: malformed {encoding} content") from exc
    return data.decode("utf-8", errors="replace")


def read_text_lossy(path: Path) -> str:
    # Privacy checks cover all bytes and extensions, including scripts and
    # extensionless configuration. Unknown/binary content is not a scan bypass.
    return _decode_content(path.read_bytes(), str(path))


def _constant_string(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _constant_string(node.left)
        right = _constant_string(node.right)
        if left is not None and right is not None:
            return left + right
    return None


def _content_views(name: str, text: str) -> Iterable[tuple[int, str]]:
    yield 1, text
    if Path(name).suffix.lower() not in {".py", ".spec"}:
        return
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError, RecursionError):
        return  # Raw contents above are still inspected when parsing fails.
    for node in ast.walk(tree):
        try:
            value = _constant_string(node)
        except RecursionError:
            continue
        if value is not None:
            yield node.lineno, value


def _private_content_findings(
    name: str,
    text: str,
    denies: Sequence[str] | None = None,
    *,
    allow_test_fixtures: bool = True,
) -> list[Finding]:
    """Inspect source and literal values without executing code or echoing data."""
    matches: set[tuple[int, str]] = set()
    is_test = allow_test_fixtures and PurePosixPath(name.replace("\\", "/")).parts[:1] == ("tests",)
    for first_line, view in _content_views(name, text):
        if denies is not None:
            for marker in denies:
                offset = view.find(marker) if marker else -1
                if offset >= 0:
                    matches.add((first_line + view.count("\n", 0, offset), "custom deny rule"))
            continue
        for match in PRIVATE_HOME_PATH.finditer(view):
            account = match.group("account")
            if re.match(r"(?i)^[A-Z]:", match.group()) and account.lower() in {"public", "default"}:
                continue
            if is_test and account in SYNTHETIC_TEST_ACCOUNTS:
                continue
            matches.add((first_line + view.count("\n", 0, match.start()), "personal home path"))
    return [Finding(name, "private content found", f"line {line}: {category} [redacted]") for line, category in sorted(matches)]


def parse_markdown_table(path: Path, *, min_columns: int | None = None) -> list[list[str]]:
    rows: list[list[str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line.startswith("|") or not line.endswith("|"):
            continue
        cells = [cell.strip() for cell in line.strip("|").split("|")]
        if cells and all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
            continue
        if min_columns is not None and len(cells) < min_columns:
            continue
        rows.append(cells)
    return rows


def parse_source_paths_from_whitelist(path: Path, source: Path) -> list[Path]:
    if not path.is_file():
        raise ReleaseGateError(f"whitelist missing: {path}")
    files: list[Path] = []
    for row in parse_markdown_table(path):
        first = row[0].strip("` ") if row else ""
        if not first.startswith("SOURCE_REPO/"):
            continue
        relative = first.removeprefix("SOURCE_REPO/")
        files.append(source / relative)
    if not files:
        raise ReleaseGateError(f"no SOURCE_REPO paths found in {path}")
    return files


def hash_whitelisted_sources(source: Path, whitelist: Path, output: Path) -> None:
    source = source.resolve()
    rows = []
    for path in parse_source_paths_from_whitelist(whitelist, source):
        resolved = path.resolve()
        try:
            resolved.relative_to(source)
        except ValueError as exc:
            raise ReleaseGateError(f"whitelist path escapes source: {path}") from exc
        if not resolved.is_file():
            raise ReleaseGateError(f"whitelisted source file missing: {path}")
        digest = hashlib.sha256(resolved.read_bytes()).hexdigest()
        rows.append((str(resolved.relative_to(source)).replace(os.sep, "/"), digest))
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("".join(f"{digest}  {name}\n" for name, digest in sorted(rows)), encoding="utf-8")


def deny_patterns_from_markdown(path: Path) -> list[str]:
    if not path.is_file():
        return []
    patterns: list[str] = []
    for row in parse_markdown_table(path):
        if not row:
            continue
        candidate = row[0].strip("` ")
        if not candidate or candidate.lower() in {"pattern / class", "canonical path"}:
            continue
        patterns.append(candidate)
    return patterns


DENIED_SOURCE_PATH_GLOBS = (
    *INTERNAL_WORKFLOW_GLOBS,
    ".git/**",
    ".worktrees/**",
    "worktrees/**",
    ".env",
    ".env.*",
    "**/.env",
    "**/.env.*",
    "**/.mcp.json",
    "**/config.local.toml",
    "**/.claude/**",
    "**/.omx/**",
    "**/.mcp/**",
    "**/.ssh/**",
    "**/id_rsa*",
    "**/id_dsa*",
    "**/id_ecdsa*",
    "**/id_ed25519*",
    "**/*.log",
    "**/*.jsonl",
    "**/*.zip",
    "**/*.tar",
    "**/*.tar.gz",
    "**/*.whl",
    "**/*.egg",
    "**/*.pyc",
)

GENERATED_SOURCE_BOUNDARY_GLOBS = (
    *INTERNAL_WORKFLOW_GLOBS,
    "__pycache__/**",
    "**/__pycache__/**",
    ".pytest_cache/**",
    ".mypy_cache/**",
    ".ruff_cache/**",
    ".playwright-mcp/**",
    "build/**",
    "dist/**",
    "*.egg-info/**",
    "**/*.egg-info/**",
    "target/**",
    "native/**/target/**",
    ".release-evidence/**",
)


def _matches_any_glob(relative: str, patterns: Sequence[str]) -> str | None:
    normalized = relative.replace("\\", "/")
    for pattern in patterns:
        if fnmatch.fnmatch(normalized, pattern) or fnmatch.fnmatch("/" + normalized, pattern):
            return pattern
    return None


def materialize_release_snapshot(root: Path, output: Path) -> None:
    """Copy publishable current files, never Git history or generated state."""
    root = root.resolve()
    output = output.resolve()
    if not root.is_dir():
        raise ReleaseGateError(f"source directory missing: {root}")
    if output.is_relative_to(root):
        raise ReleaseGateError("release snapshot must be outside the source directory")
    if output.exists() and any(output.iterdir()):
        raise ReleaseGateError("release snapshot destination must be empty")
    excluded = (*GENERATED_SOURCE_BOUNDARY_GLOBS, ".git/**", ".venv/**", "venv/**")
    if (root / ".git").exists():
        candidates = candidate_source_boundary_files(root)
    else:
        # rglob does not follow directory symlinks. Keep the links themselves in
        # the candidate set so an exported tree cannot silently omit one.
        candidates = list(root.rglob("*"))
    output.mkdir(parents=True, exist_ok=True)
    for path in sorted(candidates):
        try:
            relative = path.relative_to(root)
        except ValueError as exc:
            raise ReleaseGateError("release source path escapes its root") from exc
        name = relative.as_posix()
        if _matches_any_glob(name, excluded) or _matches_any_glob(name + "/", excluded):
            continue
        if any(_is_source_link(parent) for parent in (path, *path.parents) if parent != root and parent.is_relative_to(root)):
            raise ReleaseGateError(f"release source must not contain links: {name}")
        if not path.resolve().is_relative_to(root):
            raise ReleaseGateError(f"release source resolves outside its root: {name}")
        if path.is_dir() or not path.exists():
            continue
        if not path.is_file():
            raise ReleaseGateError(f"release source is not a regular file: {name}")
        if _matches_any_glob(name, DENIED_SOURCE_PATH_GLOBS):
            raise ReleaseGateError(f"private or generated source path is not publishable: {name}")
        target = output / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)


def simplified_pattern_hits(name: str, text: str, patterns: Sequence[str]) -> list[str]:
    # Artifact checks need concrete filename/content checks only. Avoid broad natural-language
    # denylist prose because it created false positives for public README/scripts/workflows.
    hits: list[str] = []
    glob_hit = _matches_any_glob(name, DENIED_SOURCE_PATH_GLOBS)
    if glob_hit:
        hits.append(glob_hit)
    return hits


def check_source_boundary(source: Path, target: Path, denylist: Path, whitelist: Path) -> list[Finding]:
    source = source.resolve()
    target = target.resolve()
    if not source.is_dir():
        raise ReleaseGateError(f"source missing: {source}")
    if not target.is_dir():
        raise ReleaseGateError(f"target missing: {target}")
    extra_deny_patterns = deny_patterns_from_markdown(denylist)
    whitelisted_target_paths = {
        (target / whitelisted_source.relative_to(source)).resolve()
        for whitelisted_source in parse_source_paths_from_whitelist(whitelist, source)
    }
    findings: list[Finding] = []
    concrete_denied = (".git/modules", ".mcp.json", "config.local.toml")
    for rel in concrete_denied:
        if (target / rel).exists():
            findings.append(Finding(rel, "denied source/private artifact present"))
    for path in candidate_source_boundary_files(target):
        try:
            relative = path.relative_to(target).as_posix()
        except ValueError:
            relative = str(path)
        if _matches_any_glob(relative, GENERATED_SOURCE_BOUNDARY_GLOBS):
            continue
        if path.resolve() in whitelisted_target_paths:
            continue
        glob_hit = _matches_any_glob(relative, DENIED_SOURCE_PATH_GLOBS) or _matches_any_glob(
            relative, extra_deny_patterns
        )
        if glob_hit:
            findings.append(Finding(relative, "denied source/private artifact path", glob_hit))
            continue
        if path.is_file():
            findings.extend(_private_content_findings(relative, read_text_lossy(path)))
    return findings


def detect_secrets_findings(path: Path) -> list[Finding]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001 - gate must fail closed on malformed scanner output
        raise ReleaseGateError(f"cannot parse detect-secrets JSON {path}: {exc}") from exc
    results = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(results, dict):
        raise ReleaseGateError(f"detect-secrets JSON has no results object: {path}")
    findings: list[Finding] = []
    for file_name, entries in results.items():
        if not entries:
            continue
        if not isinstance(entries, list):
            findings.append(Finding(str(file_name), "malformed detect-secrets finding"))
            continue
        for entry in entries:
            line = entry.get("line_number", "?") if isinstance(entry, dict) else "?"
            typ = entry.get("type", "secret") if isinstance(entry, dict) else "secret"
            findings.append(Finding(str(file_name), "detect-secrets finding", f"line {line}: {typ}"))
    return findings


def path_allowed(path: Path, allow_dirs: Sequence[Path]) -> bool:
    resolved = path.resolve()
    for allowed in allow_dirs:
        try:
            resolved.relative_to(allowed.resolve())
            return True
        except ValueError:
            continue
    return False


def check_no_private_markers(
    roots: Sequence[Path],
    denies: Sequence[str] | None,
    allow_dirs: Sequence[Path],
    *,
    include_untracked: bool = False,
) -> list[Finding]:
    findings: list[Finding] = []
    for root in roots:
        base = root if root.is_dir() else root.parent
        files = iter_files(root, include_untracked=include_untracked)
        for path in files:
            if path_allowed(path, allow_dirs) or not path.is_file():
                continue
            rel = path.relative_to(base).as_posix() if path.is_relative_to(base) else str(path)
            findings.extend(_private_content_findings(rel, read_text_lossy(path), denies))
    return findings


def validate_archive_member(name: str) -> None:
    normalized = name.replace("\\", "/")
    pure = PurePosixPath(normalized)
    if not normalized or normalized.startswith("/") or pure.is_absolute() or ".." in pure.parts:
        raise ReleaseGateError(f"unsafe archive member path: {name}")
    if normalized.startswith(("~", "$")):
        raise ReleaseGateError(f"unsafe archive member path: {name}")
    if re.match(r"^[A-Za-z]:", normalized):
        raise ReleaseGateError(f"unsafe archive member path: {name}")


def archive_members(path: Path) -> list[tuple[str, bytes]]:
    members: list[tuple[str, bytes]] = []
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as zf:
            for info in zf.infolist():
                validate_archive_member(info.filename)
                if info.is_dir():
                    continue
                members.append((info.filename, zf.read(info)))
        return members
    if tarfile.is_tarfile(path):
        with tarfile.open(path) as tf:
            for member in tf.getmembers():
                validate_archive_member(member.name)
                if member.issym() or member.islnk():
                    raise ReleaseGateError(f"unsafe archive link member: {member.name}")
                if not member.isfile():
                    continue
                handle = tf.extractfile(member)
                members.append((member.name, handle.read() if handle else b""))
        return members
    raise ReleaseGateError(f"unsupported artifact type: {path}")


# Upstream Windows wheels embed GitHub-hosted Rust and delvewheel build paths.
# Match the reviewed *member bytes* as well as the name. Re-review on upgrade.
_WINDOWS_VENDOR_SHA256 = {
    "cryptography/hazmat/bindings/_rust.pyd": "2ae1a27cbab160132751b03aea62b83a397ba1c050e17e786204c1061dc3468b",  # pragma: allowlist secret
    "pydantic_core/_pydantic_core.cp312-win_amd64.pyd": "4e5d4f530f6b453112b1d27186c94710c275d19cf765c1f212d9285d032ed2a4",  # pragma: allowlist secret
    "rpds/rpds.cp312-win_amd64.pyd": "f2151350525864528ac0664f461ea49444b787834f05a0c96f34fb3ac2690046",  # pragma: allowlist secret
    "numpy-2.5.5.dist-info/DELVEWHEEL": "cc37620df30a7d0a7b9b48d47bd91f589f42cf40fe69703a769d5df1f8576ea5",  # pragma: allowlist secret
}
_FROZEN_LIB = "WinAct/_internal/base_library.zip"


def _portable_text(name: str, data: bytes, text: str) -> str:
    prefix = "WinAct/_internal/"
    if name.startswith(prefix):
        expected = _WINDOWS_VENDOR_SHA256.get(name[len(prefix):])
        if expected and hashlib.sha256(data).hexdigest() == expected:
            return ""
    if name in {prefix + "python312.dll", _FROZEN_LIB, _FROZEN_LIB + ":ntpath.pyc"}:
        # CPython 3.12 ntpath.splitroot's literal docstring example, not a build path.
        example = "splitroot('C:/{0}') == ('C:', '/', '{0}')".format("Users/Barney")
        return text.replace(example, "")
    return text


def _portable_members(name: str, data: bytes) -> Iterable[tuple[str, bytes]]:
    if name == _FROZEN_LIB:
        with zipfile.ZipFile(io.BytesIO(data)) as library:
            for entry in library.infolist():
                validate_archive_member(entry.filename)
                if not entry.filename.endswith(".pyc"):
                    raise ReleaseGateError("unexpected frozen standard library member")
                yield f"{name}:{entry.filename}", library.read(entry)
    yield name, data


def check_artifacts(artifacts: Sequence[Path], denylist: Path | None, must_not: Sequence[str]) -> list[Finding]:
    patterns = deny_patterns_from_markdown(denylist) if denylist else []
    content_markers = {
        marker
        for marker in must_not
        if PRIVATE_HOME_PATH.search(marker) or "id_" in marker
    }
    name_patterns = [
        pattern
        for pattern in patterns
        if any(token in pattern.lower() for token in (".git", "credential", "secret", "config.local", ".mcp", ".omx", ".claude"))
    ]
    findings: list[Finding] = []
    for artifact in artifacts:
        source_root = ""
        for suffix in (".tar.gz", ".tar.bz2", ".tar.xz", ".tgz", ".tar", ".zip"):
            if artifact.name.endswith(suffix):
                source_root = artifact.name.removesuffix(suffix) + "/"
                break
        portable = artifact.name.startswith("WinAct-") and artifact.name.endswith("-windows-x64.zip")
        members = archive_members(artifact)
        entries = (entry for member in members for entry in _portable_members(*member)) if portable else iter(members)
        for name, data in entries:
            text = _decode_content(data, f"{artifact.name}:{name}")
            for marker in must_not:
                if marker in name or (marker in content_markers and text and marker in text):
                    findings.append(Finding(f"{artifact.name}:{name}", "artifact contains denied marker", "custom deny rule [redacted]"))
            if portable:
                text = _portable_text(name, data, text)
            for pattern in simplified_pattern_hits(name, text, name_patterns):
                if portable and ((name == _FROZEN_LIB and pattern == "**/*.zip")
                                 or (name.startswith(_FROZEN_LIB + ":") and pattern == "**/*.pyc")):
                    continue
                findings.append(Finding(f"{artifact.name}:{name}", "artifact denylist pattern matched", pattern))
            # An sdist adds exactly one distribution root. A directory merely
            # named tests deeper in docs or runtime packages is not a fixture.
            source_name = name.replace("\\", "/").removeprefix(source_root) if source_root else name
            for finding in _private_content_findings(source_name, text):
                findings.append(Finding(f"{artifact.name}:{name}", finding.reason, finding.detail))
    return findings


def unpack_artifact(artifact: Path, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    if zipfile.is_zipfile(artifact):
        with zipfile.ZipFile(artifact) as zf:
            for info in zf.infolist():
                validate_archive_member(info.filename)
                destination = (output / info.filename).resolve()
                try:
                    destination.relative_to(output.resolve())
                except ValueError as exc:
                    raise ReleaseGateError(
                        f"archive member escapes output root: {info.filename}"
                    ) from exc
                if info.is_dir():
                    destination.mkdir(parents=True, exist_ok=True)
                else:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    destination.write_bytes(zf.read(info))
        return
    if tarfile.is_tarfile(artifact):
        with tarfile.open(artifact) as tf:
            for member in tf.getmembers():
                validate_archive_member(member.name)
                if member.issym() or member.islnk():
                    raise ReleaseGateError(f"unsafe archive link member: {member.name}")
                destination = (output / member.name).resolve()
                try:
                    destination.relative_to(output.resolve())
                except ValueError as exc:
                    raise ReleaseGateError(
                        f"archive member escapes output root: {member.name}"
                    ) from exc
                if member.isdir():
                    destination.mkdir(parents=True, exist_ok=True)
                elif member.isfile():
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    handle = tf.extractfile(member)
                    destination.write_bytes(handle.read() if handle else b"")
        return
    raise ReleaseGateError(f"unsupported artifact type: {artifact}")


def _git_commit_count(repo: Path) -> int | None:
    result = subprocess.run(
        ["git", "rev-list", "--count", "--all"],
        cwd=repo,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if result.returncode != 0:
        return None
    try:
        return int(result.stdout.strip() or "0")
    except ValueError:
        return None


def _emit_findings(output: Path) -> int:
    findings = detect_secrets_findings(output)
    if findings:
        for finding in findings:
            print(finding.render(), file=sys.stderr)
        return 1
    return 0


def _detect_secrets_command() -> list[str] | None:
    if importlib.util.find_spec("detect_secrets") is not None:
        return [sys.executable, "-m", "detect_secrets"]
    return None


def _detect_secrets_scan(scan_root: Path, output: Path) -> int:
    command = _detect_secrets_command()
    if command is None:
        print("BLOCKED: detect-secrets is not installed in this Python environment; install the dev extra", file=sys.stderr)
        return BLOCKED_EXIT
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("w", encoding="utf-8") as handle:
        completed = subprocess.run([*command, "scan", "--all-files", "--no-verify", str(scan_root)], check=False, stdout=handle)
    if completed.returncode != 0:
        return completed.returncode
    return _emit_findings(output)


def _materialize_git_history_blobs(repo: Path, output_dir: Path) -> bool:
    objects = subprocess.run(
        ["git", "rev-list", "--objects", "--all"],
        cwd=repo,
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if objects.returncode != 0:
        return False
    seen: set[str] = set()
    blob_index = 0
    for line in objects.stdout.splitlines():
        object_id = line.split(maxsplit=1)[0] if line.strip() else ""
        if not object_id or object_id in seen:
            continue
        seen.add(object_id)
        typ = subprocess.run(
            ["git", "cat-file", "-t", object_id],
            cwd=repo,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        if typ.returncode != 0:
            return False
        if typ.stdout.strip() != "blob":
            continue
        data = subprocess.run(
            ["git", "cat-file", "blob", object_id],
            cwd=repo,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if data.returncode != 0:
            return False
        (output_dir / f"blob-{blob_index:08d}").write_bytes(data.stdout)
        blob_index += 1
    return blob_index > 0


def ensure_secret_scanner(root: Path, output: Path | None = None, *, mode: str = "worktree") -> int:
    root = root.resolve()
    if mode not in {"worktree", "history"}:
        raise ReleaseGateError(f"unsupported secret scan mode: {mode}")
    gitleaks = shutil.which("gitleaks")
    if gitleaks:
        if mode == "history":
            count = _git_commit_count(root)
            if not count:
                print("BLOCKED: git history secret scan requires at least one reachable commit", file=sys.stderr)
                return BLOCKED_EXIT
            return subprocess.run([gitleaks, "git", str(root), "--redact", "--no-banner", "--log-opts=--all"], check=False).returncode
        return subprocess.run([gitleaks, "dir", str(root), "--redact", "--no-banner"], check=False).returncode

    if mode == "history":
        count = _git_commit_count(root)
        if not count:
            print("BLOCKED: git history secret scan requires at least one reachable commit", file=sys.stderr)
            return BLOCKED_EXIT
        with tempfile.TemporaryDirectory(prefix="winact-history-blobs-") as tmp:
            materialized = Path(tmp) / "blobs"
            materialized.mkdir()
            if not _materialize_git_history_blobs(root, materialized):
                print("BLOCKED: unable to materialize reachable git blobs for history secret scan", file=sys.stderr)
                return BLOCKED_EXIT
            output = output or root / ".release-evidence" / "detect-secrets-history.json"
            return _detect_secrets_scan(materialized, output)

    output = output or root / ".release-evidence" / f"detect-secrets-{root.name or 'root'}.json"
    return _detect_secrets_scan(root, output)


def check_package_metadata(pyproject: Path) -> None:
    payload = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    project = payload["project"]
    if project.get("name") != "winact-mcp":
        raise ReleaseGateError("project.name must be winact-mcp")
    from winact_mcp import __version__
    if project.get("version") != __version__:
        raise ReleaseGateError(f"project.version must match package version {__version__}")
    if project.get("requires-python") != ">=3.11":
        raise ReleaseGateError("requires-python must remain >=3.11")
    deps = [dep.replace(" ", "") for dep in project.get("dependencies", [])]
    if "mcp[cli]>=1.27,<2" not in deps:
        raise ReleaseGateError("runtime dependency mcp[cli]>=1.27,<2 is required exactly")
    extras = project.get("optional-dependencies", {})
    for extra, packages in {
        "dev": ("build", "twine", "detect-secrets", "pip-audit"),
        "wow": (),
    }.items():
        if extra not in extras:
            raise ReleaseGateError(f"missing optional dependency group: {extra}")
        for package in packages:
            if not any(str(item).split("[", 1)[0].split(">", 1)[0].split("=", 1)[0] == package for item in extras[extra]):
                raise ReleaseGateError(f"dev dependency missing: {package}")
    if "game" in extras and extras["game"] != extras["wow"]:
        raise ReleaseGateError("game extra may only exactly alias wow")


def check_docs_public_safe(paths: Sequence[Path]) -> list[Finding]:
    findings: list[Finding] = []
    for root in paths:
        for path in iter_files(root):
            if not path.is_file():
                continue
            findings.extend(_private_content_findings(str(path), read_text_lossy(path), allow_test_fixtures=False))
    return findings


def _contains_all_concepts(text: str, concepts: Mapping[str, Sequence[str]]) -> list[str]:
    lowered = text.lower()
    missing: list[str] = []
    for label, alternatives in concepts.items():
        if not any(option.lower() in lowered for option in alternatives):
            missing.append(label)
    return missing


def check_release_checklist(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    missing = _contains_all_concepts(
        text,
        {
            "MCP SDK/protocol recheck": ("mcp sdk v2", "mcp python sdk"),
            "transport spec/protocol baseline": ("transport spec", "protocol baseline"),
            "registry schema/requirements": ("registry schema", "registry submission", "registry entry"),
            "output schema": ("output-schema", "outputschema"),
            "Apache/provenance": ("apache-2.0", "provenance"),
            "dependency provenance": ("dependency provenance", "dependency resolution", "sbom"),
            "blocked gate name": ("Gate:", "gate: <gate name>"),
            "blocked status": ("Status: blocked", "Status: BLOCKED"),
            "blocked next step": ("Next exact command:", "Next action:"),
        },
    )
    if missing:
        raise ReleaseGateError(f"release checklist missing required items: {', '.join(missing)}")


def _matrix_tool_name(cell: str) -> str:
    stripped = cell.strip()
    match = re.match(r"`([^`]+)`", stripped)
    if match:
        parts = match.group(1).split()
        return parts[0] if parts else stripped
    return stripped


def check_migration_matrix(path: Path, *, required_columns: int = 15, required_rows: int = 52) -> None:
    rows = parse_markdown_table(path)
    candidate_tables = [
        row
        for row in rows
        if row
        and len(row) >= required_columns
        and (
            row[0].strip().lower() == "tool_name"
            or "tool" in row[0].strip().lower()
        )
        and any("target" in cell.lower() for cell in row)
        and any("migration" in cell.lower() for cell in row)
    ]
    if not candidate_tables:
        raise ReleaseGateError("migration matrix missing 15-column tool table")
    header = max(candidate_tables, key=len)
    if len(header) != required_columns:
        raise ReleaseGateError(f"migration matrix must have {required_columns} columns; found {len(header)}")
    header_index = rows.index(header)
    tool_rows: list[list[str]] = []
    for row in rows[header_index + 1 :]:
        if len(row) != len(header):
            if tool_rows:
                break
            continue
        first = row[0].strip().lower()
        if first in {"profile", "source behavior"}:
            break
        tool_rows.append(row)
    unique_tools = {_matrix_tool_name(row[0]) for row in tool_rows if row and row[0].strip()}
    if len(tool_rows) != required_rows or len(unique_tools) != required_rows:
        raise ReleaseGateError(
            f"migration matrix must have {required_rows} tool rows and unique names; "
            f"found rows={len(tool_rows)} unique={len(unique_tools)}"
        )


def check_provenance(path: Path, pyproject: Path) -> None:
    text = path.read_text(encoding="utf-8")
    missing = _contains_all_concepts(
        text,
        {
            "Apache-2.0": ("Apache-2.0",),
            "relicensing/authority representation": ("relicensing authority", "authority representation", "repository-owner"),
            "third-party/dependency provenance": ("third-party", "dependency provenance", "direct declared python dependencies"),
            "audit/recheck": ("pip-audit", "audit checks", "audit"),
            "no external publish": ("no external publish", "does not authorize", "publication still requires"),
        },
    )
    if missing:
        raise ReleaseGateError(f"provenance missing required evidence: {', '.join(missing)}")
    check_package_metadata(pyproject)


def check_http_policy() -> None:
    from winact_mcp.config.settings import host_is_allowed, origin_is_allowed, validate_runtime_config

    assert host_is_allowed("127.0.0.1:8767", ("127.0.0.1", "localhost"), port=8767)
    assert not host_is_allowed("attacker.example:8767", ("127.0.0.1",), port=8767)
    assert origin_is_allowed("http://127.0.0.1:8767", ("http://127.0.0.1:8767",))
    assert not origin_is_allowed("http://evil.example", ("http://127.0.0.1:8767",))
    report = validate_runtime_config(
        bind_host="0.0.0.0",
        sse_port=8766,
        streamable_http_port=8767,
        allowed_file_roots=["/tmp"],
        destructive_policy="require_force",
    )
    assert report["status"] == "error"
    assert "bind_host_not_loopback_remote_unsupported" in report["errors"]


def check_destructive_policy() -> None:
    from winact_mcp.config.settings import destructive_policy_decision

    risky = {"window_close"}
    assert not destructive_policy_decision("window_close", risky_tools=risky)["allowed"]
    assert destructive_policy_decision("window_close", force=True, risky_tools=risky)["allowed"]
    assert not destructive_policy_decision("window_close", mode="deny", force=True, risky_tools=risky)["allowed"]
    assert destructive_policy_decision("window_close", mode="allow", risky_tools=risky)["allowed"]


def check_compatibility_manifest(root: Path) -> None:
    from winact_mcp.contract import build_manifest, load_committed_manifest

    live = build_manifest()
    committed = load_committed_manifest()
    if live != committed:
        raise ReleaseGateError(
            "compatibility manifest drift: regenerate and commit "
            "src/winact_mcp/data/compatibility-manifest.json"
        )


def _run_checked(command: Sequence[str], *, cwd: Path) -> None:
    completed = subprocess.run(list(command), cwd=cwd, check=False)
    if completed.returncode != 0:
        raise ReleaseGateError(f"command failed ({completed.returncode}): {' '.join(command)}")


def _capture_checked(command: Sequence[str], *, cwd: Path) -> str:
    completed = subprocess.run(list(command), cwd=cwd, check=False, stdout=subprocess.PIPE, text=True)
    if completed.returncode != 0:
        raise ReleaseGateError(f"command failed ({completed.returncode}): {' '.join(command)}")
    return completed.stdout


def _first_artifact(root: Path, suffix: str) -> Path:
    matches = sorted((root / "dist").glob(f"*{suffix}"))
    if not matches:
        raise ReleaseGateError(f"missing built artifact: *{suffix}")
    return matches[0]


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _venv_script(venv_dir: Path, name: str) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / f"{name}.exe"
    return venv_dir / "bin" / name


def run_release_gates(args: argparse.Namespace) -> int:
    root = args.root.resolve()
    mode = args.mode
    if mode not in {"snapshot", "history"}:
        raise ReleaseGateError(f"unsupported release scope: {mode}")
    with tempfile.TemporaryDirectory(prefix="winact-release-snapshot-") as temp:
        source = Path(temp) / "source"
        materialize_release_snapshot(root, source)
        evidence = root / ".release-evidence"
        evidence.mkdir(exist_ok=True)
        manifest = {
            path.relative_to(source).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(source.rglob("*")) if path.is_file()
        }
        (evidence / "source-snapshot-sha256.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        print(f"Release scope: {mode}; Git history {'included' if mode == 'history' else 'not inspected'}.", flush=True)
        if mode == "history":
            rc = ensure_secret_scanner(root, evidence / "detect-secrets-history.json", mode="history")
            if rc != 0:
                return rc
        return _run_snapshot_release_gates(source, root)


def _run_snapshot_release_gates(source: Path, root: Path) -> int:
    evidence = root / ".release-evidence"
    check_package_metadata(source / "pyproject.toml")
    check_http_policy()
    check_destructive_policy()
    check_compatibility_manifest(source)
    docs = [source / name for name in ("README.md", "SECURITY.md", "CONTRIBUTING.md", "CHANGELOG.md", "docs", "examples") if (source / name).exists()]
    findings = check_docs_public_safe(docs)
    if findings:
        for finding in findings:
            print(finding.render(), file=sys.stderr)
        return 1
    private_findings = check_no_private_markers([source], None, [], include_untracked=True)
    if private_findings:
        for finding in private_findings:
            print(finding.render(), file=sys.stderr)
        return 1
    for script, script_args in (
        ("check_release_checklist", [source / "docs" / "release-checklist.md"]),
        ("check_migration_matrix", [source / "docs" / "migration-matrix.md"]),
        ("check_provenance", [source / "docs" / "provenance.md", source / "pyproject.toml"]),
    ):
        try:
            globals()[script](*script_args)
        except FileNotFoundError as exc:
            raise ReleaseGateError(f"required document missing: {exc.filename}") from exc

    # Use the project-pinned scanner for reproducible fixture annotations. Keep
    # source, wheel and sdist scans offline; detected strings are never submitted
    # to a service for credential verification.
    rc = _detect_secrets_scan(source, evidence / "detect-secrets-worktree.json")
    if rc != 0:
        return rc

    shutil.rmtree(root / "dist", ignore_errors=True)
    _run_checked([sys.executable, "-m", "build", "--outdir", str(root / "dist")], cwd=source)
    _run_checked([sys.executable, "-m", "twine", "check", *[str(path) for path in sorted((root / "dist").glob("*"))]], cwd=source)
    findings = check_artifacts(
        sorted((root / "dist").glob("*.whl")) + sorted((root / "dist").glob("*.tar.gz")),
        source / "docs" / "source-denylist.md",
        ["config.local.toml", ".claude", ".mcp.json", ".omx", "photos_to_print", ".fch"],
    )
    if findings:
        for finding in findings:
            print(finding.render(), file=sys.stderr)
        return 1

    wheel = _first_artifact(root, ".whl")
    sdist = _first_artifact(root, ".tar.gz")
    unpack_root = evidence / "unpacked"
    shutil.rmtree(unpack_root, ignore_errors=True)
    wheel_out = unpack_root / "wheel"
    sdist_out = unpack_root / "sdist"
    unpack_artifact(wheel, wheel_out)
    unpack_artifact(sdist, sdist_out)
    for scan_root, output_name in ((wheel_out, "detect-secrets-unpacked-wheel.json"), (sdist_out, "detect-secrets-unpacked-sdist.json")):
        rc = _detect_secrets_scan(scan_root, evidence / output_name)
        if rc != 0:
            return rc

    smoke_venv = evidence / "clean-install-venv"
    shutil.rmtree(smoke_venv, ignore_errors=True)
    venv.EnvBuilder(with_pip=True).create(smoke_venv)
    python = _venv_python(smoke_venv)
    _run_checked([str(python), "-I", "-m", "pip", "install", "--upgrade", "pip"], cwd=smoke_venv)
    wheel_spec = f"{wheel}[windows]" if sys.platform == "win32" else str(wheel)
    _run_checked([str(python), "-I", "-m", "pip", "install", "--force-reinstall", wheel_spec], cwd=smoke_venv)
    _run_checked([str(python), "-I", "-m", "pip", "check"], cwd=smoke_venv)
    _run_checked([str(_venv_script(smoke_venv, "winact-mcp")), "--help"], cwd=smoke_venv)
    _run_checked([str(python), "-I", "-c", "import pathlib, sysconfig, winact_mcp; assert pathlib.Path(winact_mcp.__file__).resolve().is_relative_to(pathlib.Path(sysconfig.get_paths()['purelib']).resolve())"], cwd=smoke_venv)

    inventory = _capture_checked([str(python), "-I", "-m", "pip", "inspect", "--local"], cwd=smoke_venv)
    (evidence / "installed-dependencies.json").write_text(inventory, encoding="utf-8")
    installed = json.loads(inventory)["installed"]
    requirements = sorted(
        f"{item['metadata']['name']}=={item['metadata']['version']}"
        for item in installed
        if item["metadata"]["name"].lower().replace("_", "-") != "winact-mcp"
    )
    resolution = evidence / "runtime-requirements.txt"
    resolution.write_text("\n".join(requirements) + "\n", encoding="utf-8")
    _run_checked([
        sys.executable, "-m", "pip_audit", "--progress-spinner", "off", "--strict",
        "--requirement", str(resolution), "--no-deps", "--disable-pip",
        "--format", "cyclonedx-json", "--output", str(evidence / "runtime-sbom.cdx.json"),
    ], cwd=smoke_venv)
    print("Source/package gates passed; native Windows desktop validation is a separate gate.", flush=True)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("hash-whitelisted-sources")
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--whitelist", required=True, type=Path)
    p.add_argument("--output", required=True, type=Path)
    p = sub.add_parser("check-source-boundary")
    p.add_argument("--source", required=True, type=Path)
    p.add_argument("--target", required=True, type=Path)
    p.add_argument("--denylist", required=True, type=Path)
    p.add_argument("--whitelist", required=True, type=Path)
    p = sub.add_parser("fail-on-detect-secrets-findings")
    p.add_argument("json_file", type=Path)
    p = sub.add_parser("check-no-private-markers")
    p.add_argument("roots", nargs="*", type=Path, default=[Path(".")])
    p.add_argument("--deny", action="append", default=None)
    p.add_argument("--allow-fixtures", action="append", type=Path, default=[])
    p.add_argument("--allow-doc-placeholders", action="append", type=Path, default=[])
    p.add_argument("--include-untracked", action="store_true")
    p = sub.add_parser("check-artifacts")
    p.add_argument("artifacts", nargs="+", type=Path)
    p.add_argument("--denylist", type=Path)
    p.add_argument("--must-not-contain", action="append", default=[])
    p = sub.add_parser("unpack-artifacts")
    p.add_argument("artifacts", nargs="+", type=Path)
    p.add_argument("--output", required=True, type=Path)
    p = sub.add_parser("check-package-metadata")
    p.add_argument("pyproject", nargs="?", type=Path, default=Path("pyproject.toml"))
    p = sub.add_parser("check-docs-public-safe")
    p.add_argument("paths", nargs="+", type=Path)
    p = sub.add_parser("check-release-checklist")
    p.add_argument("path", type=Path)
    p = sub.add_parser("check-migration-matrix")
    p.add_argument("path", type=Path)
    p = sub.add_parser("check-provenance")
    p.add_argument("path", type=Path)
    p.add_argument("pyproject", type=Path)
    sub.add_parser("check-http-policy")
    sub.add_parser("check-destructive-policy")
    p = sub.add_parser("check-compatibility-manifest")
    p.add_argument("--root", type=Path, default=Path("."))
    p = sub.add_parser("scan-secrets")
    p.add_argument("root", type=Path)
    p.add_argument("--mode", choices=("worktree", "history"), default="worktree")
    p.add_argument("--output", type=Path)
    p = sub.add_parser("run-release-gates")
    p.add_argument("--root", type=Path, default=Path("."))
    p.add_argument("--mode", choices=("snapshot", "history"), default="snapshot",
                   help="validate current source/packages; add Git history only when explicitly selected")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "hash-whitelisted-sources":
            hash_whitelisted_sources(args.source, args.whitelist, args.output)
        elif args.command == "check-source-boundary":
            findings = check_source_boundary(args.source, args.target, args.denylist, args.whitelist)
            if findings:
                for finding in findings:
                    print(finding.render(), file=sys.stderr)
                return 1
        elif args.command == "fail-on-detect-secrets-findings":
            findings = detect_secrets_findings(args.json_file)
            if findings:
                for finding in findings:
                    print(finding.render(), file=sys.stderr)
                return 1
        elif args.command == "check-no-private-markers":
            allow_dirs = [*args.allow_fixtures, *args.allow_doc_placeholders]
            findings = check_no_private_markers(args.roots, args.deny, allow_dirs, include_untracked=args.include_untracked)
            if findings:
                for finding in findings:
                    print(finding.render(), file=sys.stderr)
                return 1
        elif args.command == "check-artifacts":
            findings = check_artifacts(args.artifacts, args.denylist, args.must_not_contain)
            if findings:
                for finding in findings:
                    print(finding.render(), file=sys.stderr)
                return 1
        elif args.command == "unpack-artifacts":
            for artifact in args.artifacts:
                unpack_artifact(artifact, args.output / artifact.name.removesuffix(".gz").removesuffix(".tar").removesuffix(".whl").removesuffix(".zip"))
        elif args.command == "check-package-metadata":
            check_package_metadata(args.pyproject)
        elif args.command == "check-docs-public-safe":
            findings = check_docs_public_safe(args.paths)
            if findings:
                for finding in findings:
                    print(finding.render(), file=sys.stderr)
                return 1
        elif args.command == "check-release-checklist":
            check_release_checklist(args.path)
        elif args.command == "check-migration-matrix":
            check_migration_matrix(args.path)
        elif args.command == "check-provenance":
            check_provenance(args.path, args.pyproject)
        elif args.command == "check-http-policy":
            check_http_policy()
        elif args.command == "check-destructive-policy":
            check_destructive_policy()
        elif args.command == "check-compatibility-manifest":
            check_compatibility_manifest(args.root)
        elif args.command == "scan-secrets":
            return ensure_secret_scanner(args.root, args.output, mode=args.mode)
        elif args.command == "run-release-gates":
            return run_release_gates(args)
    except ReleaseGateError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
