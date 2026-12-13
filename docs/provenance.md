# Provenance

This document is public-safe release-readiness documentation. It summarizes the bounded provenance path without exposing private source paths, identities, hashes, or internal planning records.

## Project license

The target project metadata declares Apache-2.0, and the repository includes the Apache-2.0 license text.

## Source migration boundary

The project was extracted and adapted from selected source inputs under a whitelist/denylist process. The public source snapshot excludes old Git history, credentials, local host/account/path data, runtime state, generated artifacts, private logs, transcripts, screenshots, media, and unrelated projects. Public-safe diagnostic summaries may document known issues without embedding private raw evidence.

The project reuses and adapts selected source expression. It does not make a
clean-room claim. The publication preparation retains the existing license and
dependency notices.

## Authority representation

The current repository declares Apache-2.0. The current-tree review does not
inspect Git history or independently establish authorship of earlier source.
No historical author identities or private authority records are reproduced
in this public snapshot.

The packaged UI Automation declarations under `src/winact_mcp/_generated/` are generated from Windows
type libraries by the declared `comtypes` dependency and are documented in
`THIRD_PARTY_NOTICES.md`.

The maintainer remains responsible for the rights-holder representation and the
chosen publication destination. This document records provenance and does not authorize
package publication, registry registration, repository
visibility changes or switching live clients.

## Dependency provenance

Direct declared Python dependencies and the locked Rust sidecar dependencies are permissive / Apache-compatible based on the recorded audit inputs. Python dependency ranges are not a full transitive lock; a distributed Windows build needs exact dependency resolution or SBOM evidence for that build. This does not prevent publishing the source as a pre-alpha with its declared dependency constraints.

The native sidecar has an exact `Cargo.lock`; `THIRD_PARTY_NOTICES.md` records the locked Rust package names, versions, and license expressions that must be rechecked for final release artifacts.

## Release conditions

For a public source snapshot, run the snapshot release gates and keep the
pre-alpha status and outstanding platform checks visible. The default
`--mode snapshot` checks the current source, wheel and sdist without reading or
rewriting Git history. It supports copying the selected current files into a new
repository; no assertion is made about the old history. Only an explicit
`--mode history` adds a history check for a different publication scope.

Before distributing a validated Windows build, also capture exact Python
transitive dependency evidence, rerun applicable Rust locked dependency
license/audit checks, and complete Windows smoke and input cleanup on the exact
installed artifact. No private values may appear in public files or artifacts.
