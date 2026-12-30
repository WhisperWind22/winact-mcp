# Changelog

## WinAct — unreleased

- Guild Wars 2 hover scans can recover translucent item cards by matching
  their thumbnail before and after hovering. PoE 2 accepts complete
  Reliquary Key descriptions even when they contain no numeric properties.

- A failed pixel guard reports where the image changed. Inspect any suggested
  landmark before using it on a fresh frame; strict checks remain exact.
- Empty continuation requests missing `reuse_points` now explain how to
  refresh stale client schemas without sending input.

- Explicit `observe` landmarks remain mandatory even when action-local
  pixel guards are off. Automatic `id_only` guards still respect `off`.

- Equipment trials recheck return space, the untouched slot and cursor
  between moves, and report stat changes by weapon set. Grid updates reject
  stale foreground evidence and keep distinct item footprints separate.
- Strict PoE 2 scans can resume under the same lease without sending the
  point list again. Paged replies use references for verified descriptions;
  `minimal` avoids cumulative lists and per-tool session totals.
- A contradictory PoE 2 tooltip identifies the conflicting field without
  revealing rejected text. A clipped requirement heading alone is not a title.
- Hover contact sheets retain labelled gaps. Busy clients receive queue
  guidance instead of needing a separate status call to discover how to wait.

- Invalid tool arguments and control queue requests now include guidance
  without echoing submitted values. Concurrent `operation_results` reads
  by `frame_id` can wait briefly for another live page instead of failing
  immediately. History and export requests still fail fast when busy.

- Added per-call reply modes, session costs, cached help, delta captures,
  local region reading, conditional actions and scan history. Use
  `response_mode: "full"` for inline diagnostics and item descriptions.
- `observe` in overview mode no longer returns an action `frame_id`.
  Retrieve the original PNG by `image_ref`, or take a fresh ordinary
  observation for input. Checked calls can return named before/after crops.
- Checked sequences report task outcomes separately from delivery and pixel
  effects. An explicit expected transition can check the new target without
  repeating input or continuing on the old frame.
- Added incremental inventory comparison and opt-in PoE 2 character,
  skills, passive and equipment inspections. Review live layouts and
  explicit trial permissions before authorizing any equipment change.
  Switching weapon sets now requires visual evidence from both controls.
  Transfer reconciliation and listing checks report evidence without
  authorizing input.

- Added compact `poe2`, `wow` and `diagnostics` profiles. `desktop` now uses
  the same structured-only replies and nested advanced `options`. Refresh
  `tools/list` after switching profiles. Use `tool_help` for settings or
  `full` for the previous flat arguments and text compatibility.
- PoE 2 inspections return full text for corroborated NULL-owner items.
  Check `usable` separately from `owner_verified`. Strict PID policy remains
  available. Scans support extra guards, checkpoints and selective retries.
- Preview single-tab sorting with missing required levels first. Direct
  `move_verified` mode `poe2` checks descriptions, both slots and the cursor.

- Install from source and use `winact-mcp` for the CLI and `winact_mcp` for
  Python imports. Update client commands and use the `WINACT_MCP_` prefix
  for runtime environment settings. Review input and file permissions before
  starting a new server.
- Windows bundles use `WinAct.exe` and the optional sidecar is `winact-native`.
  Stop earlier desktop servers before switching installations.

## Unreleased - 2026-12-11

- Reconciled README, usage, architecture, extension and validation guides with
  the implemented semantic read interface. Documented the separate 12-tool
  stdio observe mode and the remaining native Windows acceptance cases.
- Added useful MCP tool/parameter descriptions while retaining callable
  argument types, defaults, exposure and policy behavior.
- Normalized semantic worker teardown failures to unavailable results. Retired
  generations cannot receive more requests or be replaced before reaping.
- Added semantic/process/discovery contracts to Windows source and detached-wheel
  checks. This is CI coverage preparation, not an interactive Windows result.
- Repeated current-source/package privacy and publication review and refreshed
  the comparison with direct Windows MCP alternatives. Exact review baseline
  and verification limits are recorded in `docs/publication-review.md`.

## Previous unreleased preparation - 2026-11-22

- Added stdio startup, a non-mutating doctor command, and full/desktop/observe
  exposure profiles. CLI desktop ownership and native lifecycle still require
  live Windows acceptance; portable tests are not that evidence.
- Fixed production batch dispatch using app-scoped registered handlers; kept
  SDK argument validation and child policy checks, prevented nested batches,
  bounded metadata without media/file/process payloads, preserved earlier
  receipts after malformed steps, and stopped on lease/policy/target refusals
  in both compact and full output. Non-empty unsupported click selectors now fail explicitly
  instead of being silently ignored; valid coordinate calls retain their schema.
- Added semantic UIA observation/reference contracts with an injected adapter.
  The subsequent native integration provides a COM-owning MTA process and
  opt-in `ui_snapshot`, `ui_find` and `ui_read` tools for local stdio observe
  mode. General semantic mutation tools and live Windows acceptance remain open.
- Prepared portable logging/release-candidate scaffolding and published an
  executable Windows validation/debugging/completion plan. No PyPI or verified
  Windows binary release is implied by these changes.
- Removed internal agent plans and superseded diagnostic reports from the public
  source tree; retained current limitations in maintained documentation.
- Reworked the README and added usage, troubleshooting, architecture and
  alternatives guides, including explicit coordinate-only click limitations.
- Consolidated handler binding/collection and removed unreferenced private
  helpers while preserving existing arguments and input guards.
- Fixed the default input workflow: ordinary input mutations now accept an
  optional `control_lease_token` and validate it through the existing lease
  guard. Previously these tools could not present a token when leases were
  required. Existing calls and defaults remain valid; missing/wrong/expired
  tokens still refuse input. The compatibility manifest records the additive
  argument without changing tool names or output schemas.
- Replaced personal scanner literals with generic privacy rules and excluded
  internal planning/runtime state from source snapshots and package artifacts.

## Previous unreleased fixes - 2026-11-16

- Observe delayed input and window-state results for up to 500 ms using 50 ms
  polling, without repeating the mutation. Keep the latest unavailable state
  and invalidate captures when the display topology changes.
- Report unchanged automatic click/drag crops as `UNVERIFIED` with
  `verification_inconclusive` and `observe_before_retry`. Explicit requested
  postconditions still fail when unmet; delivery receipts remain independent.
- Treat missing capture data as missing evidence instead of passing metadata
  dictionaries into the pixel verifier.
- Preserve UIA target selection and bounded window lists when native last-error
  state makes pywin32 callback early termination raise. Genuine enumeration
  errors and missing targets still fail.

See [usage](docs/usage.md) for result semantics and
[troubleshooting](docs/troubleshooting.md) for remaining Windows checks.

- Prepared the current source for a public pre-alpha: restored the complete
  Apache-2.0 license and bundled the third-party notice in both package formats.
- Documented Windows/PowerShell installation with the required Windows extra,
  safe defaults, supported transports and remaining native validation limits.
- Added default snapshot release gates that work from exported source without
  reading Git history, exclude generated state, reject private config and links,
  and scan source plus unpacked artifacts without sending possible credentials
  to external verification services. History scanning remains explicit opt-in.
- Recorded and audited the exact dependency resolution of a clean installed
  wheel, including a CycloneDX inventory for the current validation platform.
- Pinned Ruff and the secret scanner, made the lint rule set explicit, and
  annotated only reviewed synthetic scanner fixtures. Removed local environment
  references from current planning documents.
- Made Windows and Rust workflow steps fail on intermediate command errors and
  added the native hidden-window regression to installed-wheel validation.

- Replaced the unexported pywin32 `IsZoomed` call with `GetWindowPlacement`
  for window-state verification and metadata. Updated portable fixtures to
  reflect the real API and added a native hidden-window regression to Windows gates.
- Waited up to 500 ms for asynchronous window-close observations, without
  resending `WM_CLOSE`; timeouts and unavailable evidence retain distinct outcomes.
- Added extended left/right Win key aliases and complete key/button validation
  before input delivery or held-state bookkeeping, including PyAutoGUI parity.
- Kept direct-path transient input associated with its action owner so failed
  releases remain recoverable and prevent premature control-lease handoff.
- Implemented target-aware `window_state` postconditions and retained delivery
  evidence when a later capture or verification fails. Unknown observations do
  not trigger another input action.
- Evaluated color/template predicates against the actual post-action image and
  rejected missing evidence for unchanged/template-absence checks.
- Enforced the existing `hwnd` argument on `click` and `type_text`, including a
  target check before every backend call in repeated-click and `clear_first`
  sequences. Bound clicks require coordinates; target changes stop further input.
- Propagated all failed window-action engine statuses as outer failures, including
  security refusals, expired control leases, unavailable topology and unknown statuses.
- Added UTC timestamps and allowlisted semantic outcomes to bounded action logs,
  their metrics, tails, rotation backups, HTML exports, and diagnostic bundles.

The current [Windows smoke runbook](docs/windows-smoke.md) describes installed
package acceptance; historical portable test results are not native evidence.

## 0.1.1 - 2026-10-22

- Consolidated the pending capture, UI Automation, clipboard, input and Windows
  E2E work into the same package version.
- Bundled deterministic COM declarations, normalized real Windows RECT edges,
  and stopped reporting provider traversal failures as complete empty trees.
- Shared packed RGB conversion across OCR/WoW and attached the Unicode clipboard
  backend with safe startup capability diagnostics.
- Kept script mutations on the common target/security lifecycle, preserved
  release operations, and stopped batches unconditionally after input-security
  refusals.
- Added installed-wheel HTTP/SSE fixture orchestration and tightened expected
  failure evidence; unsupported native lifecycle and mixed-DPI checks remain
  explicitly unavailable rather than passing on synthetic evidence.

- Ported elevated-input preflight, token/desktop diagnostics and prompt-bound UAC
  consent into the repository-owned package, preserving input cleanup.
- Added two guarded consent tools and regenerated the full compatibility
  manifest while retaining the historical 52-tool migration inventory.
- Added repository/source identity to `server_info` and documented the distinction
  between this package and separately installed legacy builds.

This is a locally verified source release. The full Windows host/differential
matrix and a signed package deployment remain unverified. See
[Architecture](docs/architecture.md) for the integration boundary.

## 0.1.0 - 2026-07-14

- Created public-safe repository skeleton with Apache-2.0 metadata, `src` package layout, CLI metadata commands, packaging metadata, and smoke tests.
- Added import-safe backend boundaries, runtime policy docs, extension docs, provenance docs, third-party notice inventory, Windows smoke runbook, and release checklist.
- Documented the 52-row migration matrix with the PRD-required 15 public columns and updated stale G007/G008 wording.
- Hardened handle-relative output publication, bounded capture/listing behavior, and Windows installed-wheel security gates.
- Fixed structured `list_dir` denial responses and accepted UTF-8 BOM configuration files commonly produced by Windows PowerShell.
- Hardened `get_file` and `get_files_zip` with handle-anchored, no-reparse bounded reads and bounded ZIP construction so path replacement and post-check growth fail closed.
- Classified Windows directory matches from the opened no-follow handle so `get_files_zip` skips directories without conflating them with access failures.
- Documented the configured-root ancestor trust boundary and strengthened the Windows smoke contract to preserve protected listeners by identity, not count alone.
