# Development roadmap: offline foundations to Windows acceptance

Updated 2026-12-31. The goal is a general-purpose local Windows MCP server with
simple startup, semantic control access and independently observed action
results. Optional application profiles must not change the default tool set.
Source availability and portable tests do not establish native Windows acceptance.

## Current preparation

| Work | Available in this checkout | Remaining acceptance or implementation |
| --- | --- | --- |
| Batch and click contracts | App-local dispatch with SDK argument validation, bounded metadata and retained partial receipts; recursion refusal and hard stop on policy/lease/target refusal; non-empty unsupported click selectors fail explicitly | Run the actual installed server against an interactive Windows fixture |
| Stdio | CLI startup, SDK subprocess handshake, normal shutdown path and controller reservation foundation | Two real Windows clients; ownership contention; EOF/input cleanup; frozen startup |
| Tool profiles | `full` keeps 52 tools; `desktop`, `poe2`, `wow` and `diagnostics` offer compact discovery with byte budgets; `observe` selects 10, or 13 with the separate stdio-only semantic extension | Measure actual client context cost |
| Doctor | Installation/config checks without GUI runtime creation or input | Validate reports on clean Windows, missing dependencies and inaccessible desktop; do not treat doctor as native success |
| Connection and recovery | Connection diagnostics, control leases and input cleanup | Check a fresh client session and recover a lost reply without replaying input |
| Checked actions | Opt-in `checked`: `observe` issues a single-use frame; `act_checked` distinguishes input delivery from a verified effect. Input, target checks and recovery share the existing action engine. | Confirm focus, layout, cursor, expiry and disconnect cases on the installed artifact |
| Results and batch | Diagnostics and batch interpret structured and image outcomes consistently. Batch stops on a checked failure or pending pickup before trimming metadata. | Verify partial results under response limits; never expose raw clipboard contents through batch |
| Optional extensions | The built-in catalog defines dependencies and tool ownership. `inventory` adds `move_verified` to `checked`; `poe2` adds `inspect_item` to `inventory`; `wow` is independent. | Verify isolated and combined installation, discovery and calls. Check the exact enabled names, not only the tool count. |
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

## Checked workflows: proposed milestones

The steps below are acceptance targets, not claims of Windows validation.
The [checked workflow guide](usage.md#checked-operations) describes the available
surface: `observe_regions`, `hover_scan`, `inspect_many`, `pan_checked`, scan
cancellation and results, and offline `plan_inventory`, `compare_items` and
`compare_loadouts`. `grid_scan` can measure a visible grid; footprint detection
still requires a known empty cell and outline color. These tools do not
automatically exchange equipment.
The connection report distinguishes SDK, implementation and protocol versions.
Keep W0–W3 as the baseline for native input. A previous installation is not evidence
for a new build: in particular, `checked` alone no longer selects inventory or
item tools. Test the chosen extensions explicitly. Client configuration,
installation, desktop testing and publication are separate decisions.

### P0 — Direct access, recovery and bounded observation

1. **Connect from a fresh client.** Use existing connection diagnostics, then
   initialize, list tools and inspect `server_info`. Distinguish SDK, server
   build and protocol versions. Check transport, profile and physical coordinate
   space. Obtain a window crop and, with the optional profile, read one synthetic
   item without a custom HTTP client. Reconnect automatically for observation only.
2. **Recover an interrupted operation.** Accept a client-known request ID before
   dispatch. Bind it to the caller and request; reject conflicting reuse.
   Provide bounded status, cancellation, history and paged results. Distinguish
   not sent, sending, sent but unverified, verified, failed, cancelled and
   unknown. A dropped reply must not cause a second click. Expired or missing
   history is not proof of non-delivery. Re-observe before any new decision.
3. **Scan explicit points.** Use one sequential, lease-bound scan with an
   initial limit of 20 points, not repeated external reuse of a consumed frame.
   Recheck window identity, geometry, hit target and panel guard at each step.
   Stop on a changed target or lost lease; retain confirmed results and the
   interrupted index. A continuation requires a fresh validated observation.
   In `poe2`, `inspect_many` should distinguish two identical fresh copies from
   a missing update by clipboard sequence and owner. Never return foreign text.
4. **Capture hover results.** One point is a one-element `hover_scan`.
   Image-only mode sends no keys, clicks or scrolls and leaves the clipboard
   untouched. Verify the tooltip independently of the animated background and
   any optional text. Check both sides of the pointer. A three-point contact
   sheet must preserve a labelled gap for an empty point and correctly crop a
   right-edge tooltip. Ambiguous evidence stays unverified.
5. **Observe related regions.** `observe_regions` should crop requested areas
   from one capture with shared time, origin, scale and frame identity. Mark
   different captures explicitly. Return only requested crops, never a whole
   desktop fallback. Scope image and validated text references to their owner,
   with expiry and byte limits; keep content out of diagnostic logs.

### P0 — Verify target state, not frame equality

Prioritize this work before adding more per-animation templates. A changing
border can hide a valid action, while an unchanged screenshot cannot prove
which window will receive a click.

1. **Separate visibility from input routing.** In a Windows fixture, compare
   desktop and window captures with Z-order, DWM cloaking, foreground identity
   and hit testing at the action point. Test transparent click-through overlays,
   opaque click-through panels, input interceptors and overlays that appear
   between observation and press. Rectangle overlap alone is inconclusive.
   Allow a read of an independently verified window surface without granting
   input. Before pressing, recheck the lease, window, visibility of required
   regions and actual input recipient. Block on hidden evidence, interception
   or uncertainty. No process allowlists or automatic overlay termination.
2. **Compare the objects involved in the action.** Prefer a fresh, validated
   semantic control reference where available. For rendered interfaces, locate
   controls relative to stable landmarks and compare structured observations:
   panel, row identity, slot index, open/locked state, occupancy, item identity
   and cursor state. Use pixels as evidence for those properties, not as the
   result. A glow, icon animation, tooltip or rank label may change only while
   all required properties remain independently verifiable. A covered source,
   changed neighbour, displaced row or ambiguous match must stop input.
3. **Verify the transition independently.** Record the source instance and
   return space before pickup. Require evidence of the held item and a vacant
   destination before placement. Verify the expected item at the destination,
   the empty source and the clear cursor afterwards. A changed region or a
   delivery receipt alone is not success. Retry observation only; an unknown
   delivery stays pending and must never trigger another click.
4. **Compare against the existing checks in read-only mode first.** Reserve
   unseen sessions, UI scales and animation phases for evaluation. Record
   false refusals, unsafe approvals, unknowns, capture count and latency by
   scenario. Report the failed stage and reason without logging screen content.
   Enable the new decision path only after fewer false refusals on benign
   changes and zero unsafe approvals or duplicate inputs in the negative
   cases, including real overlay transitions on the installed Windows build.

### P0 — Lower-friction checks for game profiles

Allow a higher risk of a missed action or a recoverable wrong placement in
explicitly selected game profiles. Keep desktop and other profiles unchanged.
Classify each action by its consequences, not just by the application name.

| Action | Proposed game-mode policy |
| --- | --- |
| Observe, hover, scroll, switch panels | Use a fresh window and local control landmarks. Skip full-panel equality and repeated stability checks. Reacquire the layout after scrolling. |
| Reversible moves within the same character | Accept one clear observation of the destination instead of matching every animation phase. Ignore decorative changes on adjacent controls when their contents and positions still match. Check the result before continuing. |
| Spend, sell, destroy, trade, use shared storage or replace an occupied item | Retain strict checks for ownership, exact item, destination, cost and explicit authorization. Never downgrade an unclassified action. |

For example, a flashing socket rim may no longer block insertion into a known
empty socket. A click intercepted by another window, an unknown item on the
cursor or uncertain delivery still stops input. Never infer click-through
from the overlay's name. Keep recovery available even in game mode.

Measure the trade-off separately: count completed moves, false stops, wrong
placements, manual recoveries and time per successful move. Compare both modes
on the same held-out sessions. Treat a recoverable in-game placement error
as a measured cost, not as permission to click outside the game, replay an
uncertain action or consume an unapproved resource.

### Game profiles — next work after the first state-based transfers

A deployed game profile completed two different support placements using
state checks. It still required a strict source inspection and separate input
and result checks. This is evidence for that workflow, not general availability
or proof that the movement detector identifies the item by itself.

| Priority | Failure observed | Required outcome |
| --- | --- | --- |
| P0 | A former storage point hit an equipment slot after the layout changed. | Invalidate points on panel changes. Resolve the visible label and recipient again immediately before pressing. A stale point must not generate input. |
| P0 | A tall tooltip covered the inventory header during inspection. | Use independent visible anchors, prove the source cell and fresh copy, then park and verify restoration. If the cell is obscured, give a precise relocation instruction before pickup. |
| P0 | A glowing rim changed while the socket stayed empty. | Separate the full target check from the interior effect region. Confirm the named support, source and cursor afterwards, including automatic insertion during crafting. |
| P0 | A currency click left the stack unchanged and the tool armed. | Track selection, delivery, stack delta and socket count separately. Report an armed tool even with no pending transport. Reconcile without replaying input. |
| P1 | A cursor probe intersected its own reference. | Validate geometry before pickup, select disjoint probes or explain missing space. Distinguish invalid arguments from an unknown cursor. |
| P1 | An abbreviated schema and an old watchdog result caused rollbacks. | Resolve the full tool schema and verify a newly started watchdog instance. Reuse verification of an unchanged signed artifact. |

For the next acceptance run, include a transparent overlay, an input interceptor,
a tooltip over the source and an equipment panel replacing storage. Report
time to confirmed placement, interventions and wrong recipients separately.
Do not count manual completion as an automatic success.

### P1 — Reliable actions and reusable inventory

6. **Harden existing actions.** Bound `tap(duration_ms)` and verify release on
   focus loss, disconnect and lease expiry. Distinguish no foreground from
   unavailable metadata. For `window_close`, report the close request, observed
   window and process state separately; never escalate on an ambiguous result.
   For map panning, measure displacement using two stable landmarks, not drag
   distance. A stationary view must not advance coordinates.
7. **Scan grids without moving items.** Build on point scans and region
   capture. Verify 12×12 and 24×24 layouts, origin, cell size and multi-cell
   footprints. Two identical rings and one 2×2 item must yield three records.
   Do not infer emptiness from a failed copy. Mark uncertain boundaries and
   invalidate stale positions after reflow. Keep placement planning read-only.
8. **Compare identities in the optional profile.** Keep the original validated
   text separate from stable properties. Allow only explicitly listed dynamic
   differences such as charges for a supported item class. Report differences;
   preserve location and movement history for otherwise identical items.
9. **Verify exchanges before continuing.** Reserve return space first. Recheck
   both slots and the cursor after each step. Stop on unknown state rather than
   automatically retrying or undoing a move. Compare the complete before/after
   loadout, including trade-offs, using only the necessary regions.

### P2 — Measurement and external comparison

Measure a fixed synthetic layout before and after changes: external MCP calls,
Windows actions, per-step latency, response bytes, fresh reads and unverified
outcomes. Include duplicates, empty cells, panel changes and lost replies.
Optimize capture area, array copies and image encoding only against this baseline.
Fewer calls alone do not establish a speedup. This is separate from W7.

Keep external build modelling outside the GUI server. Use
`python scripts/compare_pob.py BUILD.xml OBSERVED.json` for a read-only check
of supported English item headers and comparable integer statistics. See
`--help` for the JSON format. A matching header does not establish modifier
or instance identity. Compare a model against
observed slots and attributes first, flag stale inputs and distinguish computed
estimates from observed values. File changes require separate approval and a
backup; a comparison alone never writes a file.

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

## Semantic actions awaiting native acceptance

Verify `ui_invoke`, `ui_fill`, `ui_select`, `ui_toggle` and `ui_wait` on the
Windows fixture using the local stdio `semantic_actions` extension. Check
one-shot delivery and the final application state. Keep private observation values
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
