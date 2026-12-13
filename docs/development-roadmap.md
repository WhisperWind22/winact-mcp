# Development roadmap: offline foundations to Windows acceptance

Updated 2026-12-11. The goal is a practical local Windows MCP server with simple
startup, semantic control access and independently observed action results.
The preparation in this checkout was developed on Linux. Native Windows
operation, a portable executable release and competitor parity are not claimed.

## Current preparation

| Work | Available in this checkout | Remaining acceptance or implementation |
| --- | --- | --- |
| Batch and click contracts | App-local dispatch with SDK argument validation, bounded metadata and retained partial receipts; recursion refusal and hard stop on policy/lease/target refusal; non-empty unsupported click selectors fail explicitly | Run the actual installed server against an interactive Windows fixture |
| Stdio | CLI startup, SDK subprocess handshake, normal shutdown path and controller reservation foundation | Two real Windows clients; ownership contention; EOF/input cleanup; frozen startup |
| Tool profiles | `full` keeps 51 tools; `desktop` selects 25; `observe` selects 9, or 12 with the separate stdio-only semantic extension. Registry, MCP list, batch and compatibility manifest agree | Check selected workflows and measure actual client schema/context cost |
| Doctor | Installation/config checks without GUI runtime creation or input | Validate reports on clean Windows, missing dependencies and inaccessible desktop; do not treat doctor as native success |
| Semantic UIA | Windows COM adapter and supervised read process with bounded observations, optional values, stale references and password handling. Read tools are opt-in for local stdio. | Verify original-element identity across window recreation and recover from a hung native provider before enabling semantic actions |
| Packaging | Existing one-folder PyInstaller path prepared for portable logging; release-candidate preparation | Build and smoke exact ZIP on clean Windows; signing/distribution decisions follow measured results |
| Windows test infrastructure | Existing fixture, host runner and focused transport/ownership tests | Execute them on a real unlocked desktop; skipped tests remain unverified |

The full profile preserves the old tool names, argument types and defaults. The
`unsupported_selector` behavior is an intentional bug fix: a request that names
a control must not be turned into an unrelated coordinate/cursor click.
Semantic read tools are absent by default and exposed only by
`--serve --transport stdio --tool-profile observe --extension semantic`.

## Next work, in order

| Stage | Deliverable | Acceptance |
| --- | --- | --- |
| W0–W1 | Clean installed artifact and real stdio client connections | Initialization/list/call work outside checkout; protocol stdout is clean; configuration is understood |
| W2 | Desktop ownership and ordinary input lifecycle | One controller, explicit lease checks, correct target and observed cleanup on normal shutdown |
| W3 | Existing native capture/UIA/input baseline | Fixture state, not the tool's success message, proves the expected result |
| W4 | Windows acceptance of the existing native semantic adapter and supervised worker | Original element identity retained, no stale retargeting, protected values never fetched, bounded recovery after hung provider |
| W5 | Semantic mutation tools and postconditions | Invoke/fill/select/toggle execute once under existing policy/lease/target checks; unknown outcome never becomes automatic replay |
| W6 | Portable Windows x64 release candidate | Downloaded ZIP works without Python/admin; actual artifact hash and test conditions recorded |
| W7 | Small comparative benchmark | Same tasks, client/model and limits for WinAct and selected competitors; results and failures published together |

The [Windows validation and debugging plan](windows-validation-plan.md) contains
commands, failure triage and implementation gates for these stages. Start at W0;
do not continue adding action features while installation or the current input
path still fails.

## Semantic reads: implemented boundary and remaining acceptance

The [semantic contract](semantic-uia-contract.md) defines the COM-owning MTA
worker. Verify window recreation and original-element validation on the native
fixture. COM pointers stay inside the owner. A generation reset invalidates
every old ref.

`ui_snapshot`, `ui_find` and `ui_read` are available in the opt-in stdio observe
profile. The structural `uia_snapshot` contract is unchanged. UI contents can
reach the client or model provider. Diagnostic regex redaction cannot make
arbitrary application text safe to log.

The portable tests use fake adapters, mocked password properties and disposable
Python child processes. They do not validate a real COM provider. W4 must cover
same-process window/control replacement, nested providers with a different PID,
native hangs and process reaping, as well as normal successful reads.

## Semantic actions still to implement

Add mutation tools incrementally: `ui_invoke`, `ui_fill`, `ui_select`, `ui_toggle`,
then `ui_wait`. Extend the existing policy and action engine. Set
`idempotent=False` and `max_retries=0` explicitly. Keep private observation values
separate from allowlisted public evidence. A timeout after dispatch means the
effect is unknown, even if the worker is killed and restarted.

## Scope and effort

Estimate the remaining native work after W0–W3 reveal actual provider and
desktop behavior. One Windows x64 host and a small declared set of applications
are the first target. The implementation work above and an unexecuted test plan
are not evidence of release reliability or a delivery-date estimate.

Delta snapshots, table extraction, ARM64, remote OAuth/TLS, automatic updates,
additional game integrations and a separate autonomous agent are deferred.
First measure whether a repeated snapshot is a material context cost. Use the
existing Python/runtime architecture before considering a rewrite or a second
language backend.

The source can remain public pre-alpha while these stages are open. A release
description must name which artifacts and Windows conditions were actually
checked. Package creation, a successful handshake or a green mock test cannot
be described as successful native automation.
