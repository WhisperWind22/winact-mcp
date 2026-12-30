# Release checklist

This checklist separates publishing a pre-alpha source snapshot from releasing a
validated Windows build. It does not itself authorize external publication.

## Choose the publication scope

For copying current source files into a new repository, use the default snapshot
mode from a development environment:

```bash
python scripts/run_release_gates.py --root . --mode snapshot
```

Snapshot mode checks the current source and the built wheel/sdist. It does not
scan, rewrite or export Git history. Copy only the selected source files into
the new repository, excluding `.git`, local environments, caches, generated
evidence and private configuration. No history check is required for this scope.

When the publication scope explicitly includes existing Git history, the
optional `--mode history` adds its secret scan. Do not select that mode for a
source-only copy.

The gate builds from a temporary snapshot of the selected current files. In a
checkout it includes tracked and non-ignored new files; an exported directory
works without Git metadata. Generated caches, virtual environments and previous
release output are excluded. Private config files and source links/reparse
points are rejected. Secret scanning uses the development environment's pinned
`detect-secrets` with network credential verification disabled; reviewed
synthetic fixtures have line-specific annotations.

The gate records file hashes, the installed dependency inventory, exact runtime
requirements and a CycloneDX SBOM under the ignored `.release-evidence/`
directory. Dependency auditing uses the exact installed wheel resolution on the
current platform (including the Windows extra when run on Windows). Linux
evidence does not certify the Windows dependency set or desktop behavior.

Package publication, MCP Registry registration, repository visibility changes
and live client changes require separate maintainer authorization. Never include
private paths, identities, hosts, tokens, raw logs, screenshots or client config
in public files or release artifacts. The supported server boundary remains
localhost; publication does not authorize LAN listeners or remote bridges.

## Build a Windows candidate on GitHub

The [Windows build workflow](../.github/workflows/release-candidate.yml)
runs only on `workflow_dispatch`. Pushing to `main` or creating a `v*` tag
does **not** build or publish a release.

1. Open [Actions → Build Windows Release Candidate](https://github.com/WhisperWind22/winact-mcp/actions/workflows/release-candidate.yml),
   choose **Run workflow**, select the reviewed branch and start the run.
   Equivalent CLI command for `main`: `gh workflow run release-candidate.yml --ref main`.
2. Verify the run's full commit SHA against the intended revision. Download
   `winact-mcp-rc-x64-<full-commit-sha>` from the run's **Artifacts** section
   within 14 days. Extract this outer archive; the portable ZIP is inside.
3. Check the wheel, source distribution and portable ZIP against `SHA256SUMS.txt`.
   Keep `build-environment.txt` and `build-summary.md` for review. The job uses
   Python 3.12 x64 on `windows-latest` and checks packaging and artifact contents.
   It does not sign the executable or test interactive desktop behavior.
4. Follow the gates below. For an authorized GitHub preview, create a draft
   prerelease targeting the **same commit**, not a moving branch. Attach the
   original ZIP, wheel, source distribution and `SHA256SUMS.txt`. State that the
   ZIP is unsigned and identify any outstanding Windows checks. After publication,
   download the assets again and compare their hashes with the reviewed manifest.

The [v0.1.1-rc.1 prerelease](https://github.com/WhisperWind22/winact-mcp/releases/tag/v0.1.1-rc.1)
uses [build 50046308047](https://github.com/WhisperWind22/winact-mcp/actions/runs/50046308047).
Its package version is `0.1.1`; use the tag and checksum to distinguish builds.

## Gate order

Run gates in this order and stop on failure unless a downstream gate is needed to diagnose the same failure:

1. Repository hygiene and source-boundary checks.
2. Static metadata checks.
3. Unit tests.
4. Mocked/non-live integration tests.
5. Current source secret/private-marker scans (history only when explicitly selected).
6. Package build, unpacked artifact inspection, and artifact scans.
7. Rust native `--locked` checks/builds when shipping the optional sidecar.
8. Windows disposable unlocked-desktop smoke on the actual installed artifact.
9. Documentation and release checklist review.
10. Final verifier evidence summary.

A source pre-alpha may document a blocked Windows check and keep its experimental
status. It must not be presented as a validated Windows binary release. Portable
tests and a successful package build do not prove desktop behavior.

## Required rechecks for a distributed build

- MCP protocol baseline: verify the current official spec. The current documented baseline is `2025-11-25`.
- MCP Python SDK: verify the declared v1.x compatibility constraint against the version resolved for the build. Test an SDK major-version migration separately rather than assuming compatibility.
- Dependency constraint: retain supported source constraints and record the exact release build resolution, including `mcp[cli]>=1.27,<2`.
- MCP Registry: recheck current registry submission/package requirements before any registration attempt.
- `outputSchema`: prove every declared schema conforms to returned `structuredContent`.
- GitHub Actions: current official action baseline for release review is `actions/checkout@v7`, `actions/setup-python@v6`, and `dtolnay/rust-toolchain@stable`; revalidate every `uses:` action major version against official maintainer guidance at release time.
- Rust: re-run `cargo metadata`, license/audit checks, and `cargo build --release --locked` on the final `Cargo.lock`.
- Python: generate or inspect an exact release dependency resolution/SBOM, including transitive dependencies.
- Provenance: confirm the Apache-2.0 source and dependency notices, the maintainer's rights-holder representation and the intended publication scope.

## Blocked gate format

Use this format when a required gate cannot run:

```text
Gate: <gate name>
Status: BLOCKED
Date: YYYY-MM-DD
Reason: <concrete missing environment/tool/authority>
Commands run: <safe commands run, or "none">
Evidence: <public-safe evidence location, or "none">
Risk if skipped: <specific release risk>
Next action: <smallest unblock step>
```

A blocked gate is not a pass.

## Documentation readiness

Before release, verify:

- `README.md` uses placeholder-only examples and does not instruct live client switching.
- `SECURITY.md` and `docs/security-model.md` match actual Host/Origin, bind, input, filesystem, native, and extension behavior.
- `docs/configuration.md` matches `RuntimeConfig`, environment variables, and TOML keys.
- `docs/migration-matrix.md` has 52 tool rows and the 15 required columns.
- `docs/provenance.md` states the bounded authority path without private identities, paths, hashes, or internal evidence references.
- `THIRD_PARTY_NOTICES.md` matches direct Python dependencies and the exact Rust `Cargo.lock` package list.
