# Contributing

Thank you for helping with `winact-mcp`.

## Development setup

Windows / PowerShell:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev,windows]"
.\.venv\Scripts\python.exe -m pytest
```

Linux or macOS (portable checks only):

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e '.[dev]'
python -m pytest
```

Use the virtual environment's Python for all checks below. On PowerShell, replace
`python` with `.\.venv\Scripts\python.exe` if the environment is not activated.

```bash
python -m compileall -q src tests scripts
python -m ruff check src tests scripts
python -m mypy src/winact_mcp
python -m pytest
python scripts/run_release_gates.py --root . --mode snapshot
```

Install the development extra so its pinned Ruff version is used; do not
substitute an unrelated global Ruff installation. The repository declares its lint rules
explicitly so the CI command and local checks use the same scope.

Snapshot mode checks current source and package contents without reading or
rewriting Git history. It is the default for copying the source into a new
repository. `--mode history` is an explicit additional check only when publishing
an existing repository's history. Windows-only tests skipped on another platform
remain unverified; use [the Windows smoke runbook](docs/windows-smoke.md) to verify
an actual installed Windows build.

## Contribution rules

- Keep imports safe on non-Windows platforms.
- Do not add local machine paths, private identifiers, credentials, generated caches, runtime state, screenshots, logs, or client config.
- Keep optional Windows dependencies behind environment markers and runtime factories.
- Add tests for changed behavior, tool schemas, policy gates, and compatibility names.
- A contribution or pull request does not authorize package publication, MCP Registry registration, repository visibility changes, or switching live clients. Those actions need separate maintainer authorization.

## DCO and inbound license

Contributions use Developer Certificate of Origin (DCO) expectations. Add a sign-off line to each commit message when commits are created:

```text
Signed-off-by: Your Name <you@example.com>
```

By contributing, you represent that you have the right to submit the work and that the inbound contribution is provided under the same Apache-2.0 terms used for outbound distribution (`inbound = outbound`). Do not submit code copied from third-party sources unless the source, version, license, and notice requirements are documented and compatible.

## Public-safe examples

Use placeholders only in docs and tests. Real operator values belong in ignored or external local configuration, never in the repository.
