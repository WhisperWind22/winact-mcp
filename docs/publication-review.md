# Public source review — 2026-12-11

This report predates the WinAct rename. Its test counts and build results
apply to the reviewed snapshots, not to a new WinAct installation.

## Scope

The repeat review inspected all **259 files** in the baseline snapshot,
checking their contents against Git blob hashes. It covered code, tests,
configuration examples, documentation,
workflows, build scripts, the Rust lockfile and generated COM declarations.
Git history was not fetched, inspected, scanned or rewritten. The intended
publication is a copy of reviewed current files into a new repository.

The repeat-validation section describes that exact baseline. The separate
publication-fix verification section records the subsequent changes. Re-run the
documented gates for later revisions; earlier results do not certify new code.

## Privacy and source boundary

The generic private-marker and documentation checks reported zero findings.
Offline secret scans of source, the unpacked wheel and the unpacked sdist also
reported zero findings. Additional credential/IP pattern matches were reviewed
as deliberately synthetic security-test inputs, not personal configuration.
No credential verification requests were sent to external services.

Earlier preparation replaced owner-specific scanner literals with generic
privacy rules, removed internal plans and superseded reports, and consolidated
current limitations in maintained guides. Current checks cover all extensions
and complete file contents, including constant Python string concatenations,
PowerShell and generated declarations. Narrow synthetic-fixture exceptions do
not exclude those files from secret scanning.

This is a bounded review, not proof that every possible private identifier can
be recognized. Future files and the old repository history are outside the
conclusion. Exclude local configuration, environments, caches, agent state,
private evidence and generated build output when exporting a new public source
snapshot. Preserve the Apache-2.0 license and third-party notices.

## Repeat validation

The portable suite ran on Linux with Python 3.12 and MCP Python SDK 1.29.0.
The separate clean-wheel package gate resolved MCP 1.30.0. Neither environment
executed Windows desktop APIs.

| Check | Observed result |
| --- | --- |
| Full portable `pytest -ra --tb=short` | 1,498 passed, 13 failed, 19 skipped, 14 subtests passed. The failures occurred during HTTP client construction because the review environment's SOCKS proxy support lacked `socksio`. |
| Targeted repeat after environment repair | Installed `socksio==1.0.0` in the review environment only; all 13 failed cases passed. Code and proxy settings were unchanged. Together the full run and repeat cover 1,511 passing test cases; this was not one wholly green full run. |
| Ruff over source/tests/scripts | Passed. |
| mypy over runtime | Passed, 75 source files. |
| `compileall` | Passed. |
| Compatibility manifest and source/package gates | Passed for the reviewed baseline. |
| Source, wheel and sdist privacy/secret scans | Zero findings. |
| Wheel/sdist build and Twine checks | Passed. |
| Clean installed wheel | Imports, CLI and dependency consistency passed; exact installed Linux dependency audit found no known vulnerabilities. |

The 19 skips require Windows APIs, reparse points, PowerShell or Windows Script
Host. They are not passes. Linux dependency results do not certify Windows-only
optional dependencies. Rust compilation, the portable Windows ZIP and native
Windows desktop behavior were not exercised in this repeat review.

Reproduce the relevant gates from a development environment:

```bash
python -m pytest -ra --tb=short
python scripts/run_release_gates.py --root . --mode snapshot
```

Snapshot mode builds from selected current files, inspects source and unpacked
artifacts offline, installs the wheel into a fresh environment and records the
exact dependency inventory and audit. Raw reports remain outside public source.

## Publication-fix verification

The first publication fixes were checked on 2026-12-11 on Linux with Python 3.12.
The source snapshot contains 261 files, including the new tool documentation
module and its MCP integration tests. The implementation was verified before
these results were recorded; source/package checks also cover the recorded
report. These local checks did not compile Rust or execute Windows desktop
actions; the subsequent hosted CI results are recorded separately below.

| Check | Observed result |
| --- | --- |
| Full portable suite after fixes | **1,519 passed, 19 skipped, 14 subtests passed**, in one run with no failures. |
| Ruff, `compileall`, whitespace checks | Passed. |
| mypy over runtime | Passed, 76 source files. |
| Compatibility against the review baseline | All nine exposure modes preserve tool order, types, defaults, required fields, annotations and output schemas after removing only descriptive metadata. |
| MCP discovery | All 57 registry tools have substantive descriptions and every public input property has help. The manifest now records tool descriptions. |
| Exact installed wheel | 19 documentation/profile/semantic-process/password regressions passed outside the checkout under MCP 1.30.0; imports were verified to come from installed site-packages. |
| Snapshot release gates | Wheel/sdist build, Twine, clean installation, dependency consistency and the exact installed Linux dependency audit passed. |
| Privacy and secrets | Source, unpacked wheel and unpacked sdist scans reported zero findings. |

The Windows workflow now includes the new portable contracts both from source
and from the detached installed wheel. The source-only tests keep their checkout
dependencies out of the detached stage. These checks still do not substitute for
the interactive acceptance cases in the [Windows plan](windows-validation-plan.md).

## First executed CI after the publication fixes

The first publication fixes started hosted jobs on 2026-12-11.
This is different from the earlier baseline, whose
jobs failed before any step ran. The results below belong only to this first
publication-fix revision, not to follow-up corrections.

| Workflow | Observed result |
| --- | --- |
| Rust Native | All three Linux, macOS and Windows jobs passed the locked Rust checks/builds. This does not exercise native desktop capture on an interactive Windows session. |
| General CI | The release-gates job passed. All six Python matrix jobs failed during static checks because NumPy was missing from the dev-only installation; a previously populated local environment had not exposed that dependency gap. |
| Windows Gates | The new semantic/process/discovery step passed on Python 3.11 and 3.12. Both source jobs later failed in their final security/test group, and both detached-wheel jobs failed. The detached-wheel failures include Windows path-redaction expectations that require correction. |

### Follow-up corrections and clean-environment verification

The `dev` extra now explicitly installs NumPy and Pillow, which the static checks
and portable tests require. Six test files now distinguish actual artifact
locations from privacy-redacted public paths. The scanner fixture uses a
relative execution canary, and diagnostics fixtures use valid JSON with real
attachment and size-limit assertions. Runtime redaction remains unchanged.

A new isolated Python 3.12 virtual environment, installed only with `.[dev]`
and without system site packages, passed **1,519 tests, with 19 skipped and
14 subtests passed**, in one 99.87-second run under MCP 1.30.0. Ruff, mypy over
76 source files and `pip check` also passed. Host-specific HTTP proxy variables
were removed for the local loopback tests. Reproducing the Windows home-path
condition with synthetic `/home/` test directories gave 122 passing unit cases
and 65 passing release/security cases after the corrections.

The hosted results above describe the first publication-fix attempt.
The local checks and the earlier successful Rust jobs are not evidence of a
passing Python/Windows rerun. Interactive Windows acceptance remains a separate
gate in the [Windows validation plan](windows-validation-plan.md).

## Source and release readiness findings

The reviewed code already includes stdio, full/desktop/observe profiles, desktop
ownership, doctor, app-scoped batch dispatch and explicit refusal of unsupported
click selectors. Semantic `ui_snapshot`, `ui_find` and `ui_read` are implemented
through a native COM adapter and supervised process, gated to stdio observe.
General semantic mutation tools remain unfinished.

The repeat review identified stale documentation describing that semantic
integration as absent, overly terse MCP tool descriptions, and an unnormalized
worker teardown timeout. Publication fixes address documentation/discovery and
process failure handling; their verification is recorded separately from
the baseline above. Windows CI coverage now includes semantic and profile
contracts, without describing portable tests as native fixture acceptance.

At the baseline review, the three GitHub Actions runs all had
failure status, but their 14 jobs had no executed steps and no assigned runner.
That earlier state did not establish a test or compilation failure, and its
precise admission cause was not available. Hosted execution is now confirmed
for the publication-fix revision above, with the actual failures distinguished
from missing runner execution. No GitHub Releases were published at the baseline
review; recheck release availability at publication time.

The tracked Windows input smoke summary is blocked with no executed scenarios.
A plan or a statement that a fixture exists is not a passing report. The
[Windows acceptance plan](windows-validation-plan.md) records the remaining
installed-artifact, ownership/input, native semantic, recovery and distribution
checks. Do not infer that Windows has never been used; the specific gap is a
complete reproducible acceptance result for this package.

## Publication decision

An experimental/pre-alpha source release under the existing Apache-2.0 license
is appropriate once current-source checks pass and documentation matches the
implemented behavior. A source release does not require competitor parity, a
Rust rewrite or a validated binary download. It must state known limitations
and native validation gaps clearly.

Use the [snapshot release procedure](release-checklist.md), update repository
identity URLs for the intended destination and keep Git metadata and private
runtime state out of the export. A public source snapshot does not imply a
published PyPI package, MCP Registry listing or validated Windows executable.
The [alternatives review](alternatives.md) compares documented upstream features
without a speed or reliability claim.
