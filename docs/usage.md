# Using WinAct

Install the Windows extra and start the server as described in the
[README](../README.md). Keep the process running in an unlocked Windows session.
The Python example below uses the default Streamable HTTP endpoint. Stdio is
also available; the server does not include an LLM agent.

## Stdio connection and profiles

Use the installed `winact-mcp.exe` as the client's command and
`["--serve", "--transport", "stdio", "--tool-profile", "observe"]` as arguments.
For input, replace `observe` with `desktop` and supply `--config` with an
external TOML path. The
[example configuration](../examples/mcp-stdio.example.json) uses placeholder
paths; adapt it to the client and installed executable. Actual Windows client
acceptance remains in the [validation plan](windows-validation-plan.md).

`full` uses flat arguments. Use it with extensions when you need multiple games.
Text-only clients should explicitly request `response_mode: "full"`.
`desktop` contains observation, window, input, control and batch tools plus
`tool_help`. All profiles expose `session_metrics`. `observe` otherwise exposes only
`server_info`, `screen_info`, `screenshot`, `uia_snapshot`, `window_list`,
`active_window`, `hit_test`, `input_status` and `control_lease_status`.
Tool selection also restricts batch dispatch. Profiles do not grant permissions
or make a read/screenshot private from the client.

The production CLI's `full`, `desktop`, `wow`, `gw2` and `poe2` processes reserve desktop
ownership for their lifetime; stop an existing controlling server before starting
another. `observe` and `diagnostics` do not reserve control. This gate coordinates cooperating
CLI servers; it does not prevent manual input, unrelated software or arbitrary
embedded runtimes from acting. Per-action control leases are still required.

`--doctor` prints a bounded prerequisite report; `--doctor --json` produces JSON.
It checks installation/configuration without composing GUI backends or proving
that capture, UIA, input, ownership or cleanup works on the current desktop.

## Compact profiles

### Reply detail and session costs

`response_mode` is a top-level option on every direct tool call. `compact`
(default) omits duplicate success text and successful checked receipts;
`minimal` also omits selected geometry and progress details. Use `full` for
complete results. Do not confuse this with `options.compact`, which can
suppress evidence images or item text at capture time. Errors, uncertain
delivery and incomplete cleanup still require inspection. Never repeat an
action to recover a missing response.

`session_metrics` shows runtime totals and per-tool JSON bytes, elapsed
microseconds, images, pixels, errors, unverified inputs and repeated
observation requests since the previous observation. HTTP and SSE share the runtime; sample
before and after a workflow to isolate its cost. Estimates use UTF-8 bytes
divided by four, excluding Base64 image data, not provider billing.
`capture_us`, `ocr_us` and `input_us` accumulate time spent in instrumented
frame grabs, region recognition and counted input delivery respectively,
including failed attempts. These are not end-to-end application latency;
zero can also mean the tool uses a different backend path.
`session_metrics(operation_id, control_lease_token)` retrieves omitted
action diagnostics under the original active lease for up to five minutes
(last 64). For totals without a breakdown by tool, request
`session_metrics(response_mode="minimal")`. For scan rows use `operation_results`.

`server_info` includes the profile, schema version and digest under
`data.manifest`. Send `known_schemas: {}` once for descriptions, then the
previous name-to-hash map to receive only changes and removals.
`winact_mcp.help_cache.HelpCache().refresh(session)` handles this for Python
MCP clients. Reuse one cache per endpoint. Use `tool_help` for nested models
and advanced options not expanded in compact discovery.

For repeatable offline comparisons run
`PYTHONPATH=src:. python scripts/benchmark_session.py` from the checkout
with development dependencies. Compare the same script against another
checkout by pointing both path entries at that checkout. Synthetic glyph
templates measure region transport and data handling, not Windows OCR
accuracy. `individual`, `paged` and `paged_crop` compare identical points,
including duplicate items and a missing copy. Compare `copies`, `confirmed`,
`no_update`, `capture_pixels` and per-tool microseconds separately from MCP
call counts. Only crop when the complete panel evidence, guards and targets
fit inside the region. Run native acceptance separately with permission.

### Recover window focus

Use `window_activate` with `recovery` only on an explicit operator request.
Discover the intended window with `window_list`, verify HWND, PID, executable
basename and exact title, and acquire a [window-bound lease](#share-control-between-two-clients).
Do not run this automatically after target loss. If delivery of the interrupted
action is uncertain (including `post_input` target mismatch), use
`prior_input:"possibly_sent"`; the response flags `verify_prior_result:true`.
Check what actually happened before deciding on another action. WinAct never
repeats the original input.

```json
{"hwnd":1001,"control_lease_token":"<lease>","recovery":{"step":"start","pid":2001,"process":"PathOfExileSteam.exe","title":"Path of Exile 2","prior_input":"possibly_sent"}}
```

`already_active` sends nothing. Otherwise WinAct tries the ordinary Windows
activation once. `activated` requires observed foreground; a native refusal
returns `preview_required` with a ticket valid for 45 seconds under the same lease.

Call again with the same identity and `prior_input`, `step:"preview"` and the returned `ticket`. WinAct creates its own confirmation window. If the
Windows taskbar exposes its uniquely named button, WinAct invokes that button.
Otherwise it opens Windows Task View and selects the uniquely named window.
Neither route injects shortcuts or clicks the target application. An uncertain
selection is not retried through the other route.
On `verify_preview`, call `observe` with `hwnd` set to the returned `preview_hwnd`,
the exact returned `region`, and `capture_mode:"overview"`. Inspect the DWM
thumbnail, which is bound to the requested application HWND, not a desktop crop
of Task View. Confirm only if it is the intended window. Then select once:

```json
{"hwnd":1001,"control_lease_token":"<lease>","recovery":{"step":"select","pid":2001,"process":"PathOfExileSteam.exe","title":"Path of Exile 2","prior_input":"possibly_sent","ticket":"<ticket>","image_ref":"<image_ref from Task View observe>","visual_confirmed":true}}
```

Selection requires 15 seconds without physical input, no held input or pending
pickup recovery, an unobscured confirmation window, and a live lease, ticket
and preview. Its exact thumbnail always sends a new image even when it matches
another overview. Cancellation, stop, and accepted release are checked through
the last pre-delivery checkpoint; a native call past that checkpoint may still
complete. There is no retry or reversal after uncertain delivery.
This fallback requires DWM thumbnails and the supported Explorer Task View.
If Task View does not open (for example, a hidden overlay has foreground),
check `active_window` first. If the intended window is already active, take a
fresh `observe`; otherwise use Windows to select the verified window without
repeating the original input. Do not retry `focus_selection_uncertain`, `selection_uncertain` or
`focus_lost_again`; check `active_window`. After `restored`, `activated` or
`already_active`, take a fresh ordinary `observe` of the target. No previous
action frame is valid for the recovered target.

### Capture and visual conditions

Use `observe(capture_mode="id_only")` for an untransmitted, guarded frame.
For `delta`, provide the baseline frame ID, padding and region limit in
`options`. Ignore regions affect comparison, not input guards.
`observe(capture_mode="overview")` returns an `image_ref` but no `frame_id`.
To retrieve the native PNG, call `observe` with the same `hwnd` and
`options.original_ref` set to that `image_ref` (`original_ref` at the top
level in `full`). This lookup does not capture again or refresh
authorization. For input, take a fresh ordinary `observe` of the intended
foreground window and use that call's `frame_id` and native coordinates.

On a checked action request `return_frame: true`, optional window-relative
`return_regions` with unique IDs, and `settle_ms`. Set `id_only: true` when
pixels are unnecessary. Use the new `frame_id` once; check `input_sent`,
`effect_verified` and `result_frame_status` separately. For `act_checked`,
`keypress_checked` or `action_sequence`, add top-level `compare_regions: true`
with `return_regions` to request a side-by-side before/after PNG. For example,
include these fields in the checked call:

```json
{
  "compare_regions": true,
  "return_regions": [{"id": "counter", "left": 24, "top": 8, "width": 40, "height": 16}]
}
```

Choose named regions inside the original observation for a pair. Match
`evidence_pair.operation_id` to the action receipt, and use each phase's
`sheet` rectangle to locate pixels in the PNG. `evidence_pair.status` is
`unavailable` if the images cannot be compared. The sheet is not an input
frame and does not verify the task; any fresh result `frame_id` is separate.

`read_regions` requires a foreground `hwnd`, lease token and `regions`.
Supply a named region such as `poe2.inventory.gold`, or a rectangle with an
`id` and `kind` (`text`, `number`, `fraction`, `percent`). Unknown values
are not zero. OCR confidence measures repeatability, not a probability.
For custom IDs pass `calibrations` with native `width`, `height`, optional
`dpi`, independent `landmarks` (each with `region` and `samples`), and
`regions` (each with `id`, `left`, `top`, `width`, `height`, `kind`). Request
those IDs as strings. Use distinct profiles for different window sizes or
scales. Ambiguous or absent matches do not authorize reading old coordinates.
Built-in PoE 2 IDs keep their own dynamic calibration. GW2 HUD layouts also
accept `dpi` in addition to their UI size and two landmarks.
`wait_for_state` checks text, number, visual samples or stability without input.
For `action_sequence`, use `check_state` to verify the panel first, then
`when` for the expected starting state and `verify_state` for the desired
result. Both require `guard_mode: "strict"`. With both predicates,
`skip_if_satisfied: true` prevents toggling an already correct control.
Use at least two distinct positive samples per visual state.
Keep purchases, currency spending and irreversible confirmations separate.

### Scan recovery and character analysis

`hover_scan` and `inspect_many` support top-level `retry_only: true` with a
fresh `observe`, the returned `resume_id`, and the same points, layout and
guards. `retry_only` only visits pending retry indices; inspect the previous
results first. Do not use it to replay an uncertain mutation.
`auto_lease: true` allows an active scan to extend and then release its
lease; fetch any required live-only details before relinquishing control
by using manual lease management instead.

History is disabled by default. Under `[scan_results]` set `directory` to
a private absolute path below LocalAppData, `retention_seconds` to 1–2592000
and `regions` to a map from executable basename to a list of window-relative
rectangles. Permit only inspection areas, never chat or account fields.
Use `operation_results(operation_id=...)` for retained data; `export_json`
adds a checksummed JSON export. Export requires `operation_id` and cannot
be combined with pagination or reference selection. Historical observations
do not authorize input.

For tracked grids, compact replies use `all_cells_changed: true` instead
of listing every changed cell. `minimal` returns change points without
the complete occupancy matrix; request `full` for planning evidence.

`inventory_diff` compares a current grid and stable `tab_guard` with a
`previous_id`. Pass its `inspect_points` to `inspect_many`, then attach
the live result with `snapshot_id`, `inspection_operation_id` and the lease.
Unchanged pixels do not verify hidden properties or unique identity.

#### Compact inventory snapshots

Use `inventory_diff` with top-level `summary: true` for both the baseline
and later comparisons. Example for a measured 12×5 backpack; replace the
coordinates and outline color with evidence from the actual observation:

```json
{
  "summary": true,
  "frame_id": "<fresh observe frame_id>",
  "region": {"left": 0, "top": 10, "width": 120, "height": 50},
  "size": 12,
  "rows": 5,
  "empty_reference": {"left": 110, "top": 50, "width": 10, "height": 10},
  "outline_rgb": [222, 65, 161],
  "tab_guard": {"left": 0, "top": 0, "width": 20, "height": 8}
}
```

The baseline uses `changes: null`. On a fresh observation of the same
panel, include `previous_id` from the previous summary. Use a selected-tab
witness outside the grid that distinguishes the actual tabs. The comparison
rejects different witness pixels or window/grid geometry; identical witnesses
cannot identify different tabs. An expired or evicted ID is not a baseline.
The initial empty reference must be a whole known-empty cell. If it fills up,
the server uses a current exact match to the original template; without a
match it does not infer empty cells. Do not mix summary IDs with regular
`inventory_diff` IDs or transfer evidence. A delta must use an observation
captured strictly after its baseline, not an earlier unspent frame. This
does not prevent attaching copies from the snapshot's original frame.

- `outlined_instances` counts complete visual footprints, not cells or stack
  units. `wide_footprints` maps multi-cell anchors to `[width, height]`. The
  visual `instance_count` is `null` while any cell is unresolved; without
  complete outlines even repeated successful reads at neighboring cells
  do not establish separate instances. `unknown_cells` lists `c<column>r<row>`
  positions, one-based.
- `changes` groups anchor IDs by visual evidence: `appeared` and `disappeared`
  require known empty space on the opposite observation; `visual_changed`
  and `visually_unchanged` are position comparisons. `prior_coverage_unknown`
  and `current_coverage_unknown` flag insufficient coverage. A moved-looking
  sprite is not matched across positions, even if it resembles a unique item.
  `copy_changed` is separate from visual equality; `stack_changes` requires
  accepted copies at the same footprint on both observations. A stack counts
  as one outlined instance regardless of its quantity.
- `inspect_points` can be passed as-is to `inspect_many`; `inspect_reasons`
  groups the IDs separately. Empty position and inspection groups are omitted.
  Inspect on the same unused observation with
  `guard_mode: "strict"` and the actual `tab_guard`. In the `poe2` profile,
  set `options: {"compact": true}` to avoid full item texts and images.
  Follow `next_index`, `resume_id` and `retry_indices`; an unchanged unknown
  cell is not automatically reread or claimed empty. Record each page's
  outcome before starting another. For multiple attached pages, capture a new
  summary of the panel on each fresh frame; attachments still require the
  corresponding observation and are not transferable between frame IDs.
- Attach a finished page using `inventory_diff(summary=true, snapshot_id=...,
  inspection_operation_id=..., control_lease_token=...)`. Copy coverage counts
  are reported only when copies have been attached, and are separate from
  footprint counts. `inspection.text_refs` only lists
  copies accepted from that live operation. A strict scan can return usable
  text even if the full footprint or tab is obscured or changed; in that case
  the copy is not attached to the old snapshot. Read full text using the usual
  `operation_results(operation_id=..., control_lease_token=..., refs=[...])`
  while the scan and lease are available. If it is replaced or expires, the
  summary does not preserve the text or confer access. A visually unchanged
  footprint is not a substitute for a fresh copy when contents matter.

To reconcile a transfer, capture the two panels on the same fresh frame
before the action, then on another fresh frame afterward. Set top-level
`bind_transfer: true` and pass `control_lease_token` for each panel capture.
Use a distinct stable `tab_guard` for each panel; pass both guards when
inspecting copies for reconciliation. Link each after snapshot with its
panel's `previous_id` and attach the relevant inspection results as above.
In a separate `inventory_diff` call, send the same lease token and top-level
`transfer` with `source_before`, `source_after`, `destination_before`,
`destination_after` (the four snapshot IDs), and `source_id` (the source
footprint ID). Add `destination_id` if you know the destination footprint.
Do not include capture or attachment fields in that call. Read `task_result`
and cursor evidence. It sends no input and cannot authorize a retry or move.
`panel_evidence` separates source coverage, changed destination footprints,
unresolved cells and other matches by description or artwork alone.
`fresh_description_matches_source: null` means no fresh destination copy,
not a mismatch. A verified move describes changes across panels, not a
unique item instance. Ambiguous duplicate placements remain `unknown`.

To check a listing, use `compare_items` with a top-level `listing_check`
instead of the offline `before` and `after` item copies. Neither phase sends
input:

- `phase: "before"` takes `control_lease_token`, `hwnd`, `source`
  (`operation_id` and `text_ref` from the latest usable strict inspection),
  `expected` (`amount` as a string and `currency`: `exalted`, `divine` or
  `chaos`), `dialog` (`heading` with `region` and `text`, plus `item`,
  `amount` and `currency` rectangles), and `shop` (`frame_id` from a fresh
  whole-window observation before the dialog, `heading` with `region` and
  `text`, `destination` and `empty_reference`). Use window-relative rectangles.
  The check needs distinguishable dialog boundaries and readable price and
  currency labels. Check the observed fields and `differences`;
  `price_matched` and a `check_id` still do not establish item identity or
  authorize confirmation.
- `phase: "after"` takes `control_lease_token`, `check_id` and, to verify
  the new lot, `lot` with its fresh strict inspection `operation_id` and
  `text_ref`. Check `listing_verified` and `price_note`. The shop outside
  the destination must still match the saved observation. If the confirmation
  reply was lost, inspect the shop and check the existing lot instead of
  confirming again. A verified listing is not a sale.

The PoE 2 extension also provides `poe2_character_snapshot`,
`poe2_skills_snapshot`, `poe2_passive_snapshot` and `poe2_try_equipment`.
Supply layouts calibrated to a fresh frame and a stable guard. Inspect
the full layout schema before use. To request `check_weapon_sets`, supply both
`layout.weapon_set_controls.i` and `.ii`. Each has a `region` and `samples`
with `on` and `off` example rectangles outside both controls. A text
`active_weapon_set` value is only reported, not proof of activation.
Omit `check_weapon_sets` for a character read without switching sets.
Skill pages may scroll and passive inspection may hover. A planned node
is not evidence of allocation. Equipment trials require explicit
`confirm_try_on`; a successful trial can leave the new item equipped.
Reserve an empty return slot for the original item. If the untouched slot,
item identity or cursor cannot be verified, the trial stops rather than
attempting an inverse move. Inspect the last verified step and the current
slots before deciding what to do. Compare signed stat changes for each weapon
set separately; an improvement in one set can hide a loss in the other.

### Profile selection

Choose one profile at startup. `--tool-profile poe2` selects the checked,
inventory and PoE 2 tools plus focus, lease, cleanup and tap controls.
`server_info` lists `available_tools` and `input_capabilities` for the current profile.
`--tool-profile wow` selects WoW and basic controls. For generic checked
vision and grids alongside WoW, use `full --extension wow --extension inventory`.
`--tool-profile diagnostics` exposes read-only status and diagnostic tools,
not bundle export or input. These profiles and `desktop` include `tool_help`.
Game profiles opt into that game only. Additional extension flags cannot widen
a compact profile. They do not enable input or change policy.

Use a client that reads `structuredContent`: results keep `tool`, `status`,
`data` and applicable `error` or `image` metadata without a duplicate text
block. Image blocks are still returned for observations and requested or
necessary evidence. A non-error protocol response need not mean an action
succeeded. Check delivery, verification, owner and cleanup before proceeding.

After changing profiles, reconnect and refresh `tools/list`. Use the advertised
arguments for routine calls. When you need extra settings, call `tool_help`
with `{"name":"inspect_many"}` (or another listed name). Read
`data.inputSchema.properties.options.properties` for types and defaults.
The tool only describes the current profile; it does not execute the named tool.

Pass advanced fields inside `options`, including in desktop batch steps.
Keep targets, guards and lease tokens at the top level. In `full`, pass the
same advanced fields directly, **not** inside `options`. See
[configuration](configuration.md#toml-sections-read-by-runtimeconfig) for persistent defaults.

### Inspect items in compact PoE 2

If the server is already running, connect to it instead of launching another
controller. For a new client-managed process, use these arguments:

```text
--serve --transport stdio --tool-profile poe2 --config C:\winact-placeholder\config.local.toml
```

Inspection moves the pointer and overwrites the clipboard with Ctrl+C
up to twice per point. Use an authorized, unlocked desktop with input enabled. For visual
inspection without copying, use `hover_scan` instead.

1. Check `active_window` and confirm the intended game and inventory are visible.
   Acquire `control_lease_acquire` with `{"owner":"inventory-reader","ttl_ms":60000}`.
   Continue only if `data.status` is `acquired`. Keep `data.lease.token` private.
2. Call `observe` with the current `hwnd`. Save `data.frame_id`. Choose points
   in the **original image**, not a resized preview. Pick a small `guard` on a
   stationary panel heading that tooltips will not cover.
3. Call `inspect_many` once with the arguments below. Replace both placeholders
   and all coordinates with current values. For one detailed item, use
   `inspect_item` with `x` and `y` instead of `points`.

```json
{
  "frame_id": "<observed-frame-id>",
  "control_lease_token": "<active-lease-token>",
  "guard": {"left": 40, "top": 20, "width": 24, "height": 12},
  "points": [{"id": "a", "x": 120, "y": 180}, {"id": "b", "x": 220, "y": 180}]
}
```

| Need | What to read or request |
| --- | --- |
| Quick comparison | Read `structuredContent.data.results` by point `id`. Check `usable`, `confirmation` and `text_ref`. Use `response_mode: "full"` for inline item text and fingerprints. |
| Properties or receipt | Call `operation_results` with the original `frame_id` and `control_lease_token`. Follow `next_offset` using `offset` for pages of five. `inspect_item` already includes properties. |
| Images with text | Include `"options":{"capture_tooltips":true,"columns":2}` in the initial scan. Check `image_status` separately. Pass a returned `image_ref` as `ref` to `operation_results` for one crop. |
| Strict text source | Include `"options":{"allow_ownerless":false}` to require PID verification instead of accepting corroborated NULL-owner text. |

Fetch details **before** another inspection or scan replaces the result, on
the same transport and active lease, within 60 seconds of completion. The
lookup does not send Ctrl+C again. After an interruption, check `next_index`
and [recovery instructions](#checked-operations); never replay a consumed frame.
Check `structuredContent.lease_remaining_ms` before starting another step.
Call `control_lease_acquire` with `renew_token` and `ttl_ms` before expiry;
on `renewed` keep using the original token. Renewal cannot revive an expired
lease. If it expires, acquire a new lease and observe the target again
before acting. Never use `force` to renew.
Release control in a `finally` block with `control_lease_release` using
`{"token":"<active-lease-token>"}`, including on errors. Check
`data.status`: `not_released` is not success.

## Semantic UIA observation

Install `.[windows]`, then configure a dedicated stdio client's executable and
arguments as follows:

```json
{
  "command": "C:\\winact-local\\.venv\\Scripts\\winact-mcp.exe",
  "args": [
    "--serve", "--transport", "stdio", "--tool-profile", "observe",
    "--extension", "semantic"
  ]
}
```

Replace the executable path with the actual installation path and adapt the
configuration wrapper to your MCP client. The client starts the process; do not
start a second instance manually. This exposes the observe tools plus
`ui_snapshot`, `ui_find` and `ui_read`. HTTP/SSE, dual serving and other profiles
reject the extension. No input or file permission needs to be enabled for these
read operations.

Use a harmless test window. Obtain its current `hwnd` from `window_list`, then
use these MCP calls with that observed handle:

| Tool | Arguments and interpretation |
| --- | --- |
| `ui_snapshot` | `{"hwnd": 12345, "depth": 3, "max_nodes": 200}` inspects metadata within that window. Replace `12345` with the observed handle. Values are omitted by default. |
| `ui_find` | `{"hwnd": 12345, "control_type": "edit", "limit": 20}` finds controls by exact, case-sensitive filters. Use the role spelling returned by the snapshot. Supplied filters are combined with AND; duplicate matches remain distinct. |
| `ui_read` | Supply `{"ref": "<ref returned by this process>", "max_chars": 4000}` to request the current value and metadata of that original control. Password and unknown-password values are refused. |

Inspect `data.complete` and `data.reasons`, not only the outer status. A partial
search does not prove absence or uniqueness. An empty filter selects every
visited node. References last at most 60 seconds, may be evicted, and become
invalid when the original target is stale or the worker is replaced. On
`stale_uia_ref`, observe again; do not reconstruct a reference or silently reuse
a similarly named control.

The native COM adapter runs in a separate process, with bounded requests,
results and waits. Portable tests exercise the contracts; the
[Windows acceptance cases](windows-validation-plan.md#w4--validate-native-semantic-observations-and-worker-recovery)
are still required. For multi-node `ui_find` and `ui_snapshot`, request
`response_mode: "minimal"` for `node_columns` and `node_rows` instead of
repeating keys. Read `complete` and `reasons` in either format. Ordinary
`click` remains coordinate based, and semantic references cannot be passed to
it. Requested names and values are visible to your client/model provider;
see the [reference and privacy contract](semantic-uia-contract.md).

## Semantic UIA actions

Use `--serve --transport stdio --tool-profile desktop --extension semantic_actions`.
This includes the three reads above. It does not turn on input. For mutations
enable input separately, acquire a control lease, then supply its
`control_lease_token`, current foreground `hwnd`, `pid` and an original `ref`
from this worker. Do not submit secrets. Native provider acceptance is pending.

| Tool | Intent |
| --- | --- |
| `ui_fill` | Set plain text `value` using ValuePattern, then read back. No automatic keyboard fallback. |
| `ui_select` | Select the referenced SelectionItem. |
| `ui_toggle` | Set `value` to a boolean. Indeterminate is not off. |
| `ui_invoke` | Invoke once. Supply `postcondition` with a `ref`, `pattern` and matching `value` if needed. An already true condition cannot verify an invocation. |
| `ui_wait` | Read only, no lease token. Use `hwnd`, `pid`, `ref` and `pattern` (`fill`, `select`, `toggle`), with the corresponding `value` except for selection. Set `options.timeout_ms` for the wait budget. |

Read `verified` separately from `dispatched`. A satisfied state can require no
mutation. A timeout or lost reply can leave dispatch unknown: observe again,
never automatically repeat. Batch stops on an unverified action or failed wait
even with `stop_on_error=false`; mutation `repeat` greater than one is refused.

## Check the connection without a script

Register `http://127.0.0.1:8767/mcp` as a Streamable HTTP server in the
client. For a remote desktop, arrange a trusted loopback tunnel separately.
Run `winact-mcp --check-connection --json` on the client machine. This probes
TCP, MCP initialization, `server_info` and tool discovery, not the client's
registration. It does not capture a desktop. Use `--port` for another local
port. Check `initialize` for the negotiated protocol and server wrapper;
use `server_info.data.server_version` and `build_identity` for WinAct.
After restarting the client, check that it lists the tools and, only on an
authorized desktop, try `server_info` and the advertised observation tools.
For example, use `active_window` then `observe` in `poe2`, or `screenshot`
with an explicit region in `desktop`. A successful probe alone does not verify capture.

## Share control between two clients

Connect both clients to the same running server, using a profile that exposes
checked operations, such as `poe2` or `full` with the `checked` extension.
Clients can plan independently, but only one client may send physical input
at a time. Use `window_list` to get each target's current `hwnd` and
`process_id`. The numbers below are examples; replace them with observed values.

| Client | Direct MCP tool | Arguments |
| --- | --- | --- |
| A | `control_lease_acquire` | `{"owner":"client-a","enqueue":true,"target_hwnd":10001,"target_pid":20001,"queue_ttl_ms":30000,"ttl_ms":30000}` |
| B | `control_lease_acquire` | `{"owner":"client-b","enqueue":true,"target_hwnd":10002,"target_pid":20002,"queue_ttl_ms":30000,"ttl_ms":30000}` |
| A | `control_lease_acquire` | `{"claim_token":"<a-queue-ticket>"}` |
| A | `window_activate` | `{"hwnd":10001,"control_lease_token":"<a-lease-token>"}` |
| A | `observe` | `{"hwnd":10001}` |
| A | `control_lease_release` | `{"token":"<a-lease-token>"}` |
| B | `control_lease_acquire` | `{"claim_token":"<b-queue-ticket>"}` |
| B | `window_activate` | `{"hwnd":10002,"control_lease_token":"<b-lease-token>"}` |
| B | `observe` | `{"hwnd":10002}` |
| B | `control_lease_release` | `{"token":"<b-lease-token>"}` |
| B, instead of claiming | `control_lease_acquire` | `{"cancel_token":"<b-queue-ticket>"}` |

If an ordinary acquisition returns `busy`, read `data.guidance` and, when
available, `data.queue.depth`. The depth is a snapshot, not a reservation.
Do not force a takeover or enqueue the same request twice.

Enqueue returns `data.status: "queued"` and a private `data.queue.token`, even
when control is free. The queue is first in, first out: only its head can
claim a free lease. If a claim returns `busy`, poll with the same ticket
after a short delay. Do not enqueue another request just because control
is busy. Cancel when no longer needed; cancellation does not release an
already acquired lease. `queue_ttl_ms` sets the waiting lifetime (default
30,000 ms, allowed range 1–300,000 ms); polling does not extend it. If the
ticket expires, enqueue again only if the task is still needed.

Only `data.status: "acquired"` gives the client a `data.lease.token`.
`ttl_ms` is the separate input lease lifetime (default 30,000 ms, capped at
300,000 ms). If needed, renew before expiry with `renew_token` set to the
same lease token. A claim never activates a window. If the assigned window
is not foreground, activate it explicitly with the lease token and confirm
the foreground identity before observing. Use the fresh `observe` frame for
one checked action before releasing the lease. Reobserve after a handoff,
a switch, or a stale frame. If a reply or an effect is uncertain, observe
the current state and inspect the action receipt; do not replay the input.
Release in a `finally` block.

An unresolved server pickup blocks handoff even after release or expiry. If
a valid `move_verified` continuation is available, use it only for the
verified placement, never to pick up again. If that cannot safely complete,
resolve the item or cursor state manually before calling
`control_lease_release` with
`{"token":"<original-lease-token>","acknowledge_manual_recovery":true}`.
`manual_recovery_acknowledged` is only your acknowledgment, not proof that
the cursor is empty or that a lease was released. Do not combine it with
`force`. If you lose the original token, there is no remote bypass; manually
resolve the desktop state before restarting the server to reset the barrier.

Keep queue tickets and lease tokens only in client memory. Do not print,
persist, share, or pass them to batch, shell arguments, or logs. The queue
belongs to one server process; it does not persist across restarts, and
does not prevent manual focus changes.

## Guild Wars 2

On Windows use `--tool-profile gw2` for compact discovery, checked actions and
GW2 tools. Call `tool_help` for nested layouts and optional settings. Use
`--tool-profile full --extension gw2` for flat arguments, additional games
or desktop tools like `key_down` and `key_up`. These tools do not play
a route, teleport, fight, buy or confirm upgrades. Keep one operator, work in
open-world PvE, and check the game's third-party software rules. Only request
individual supervised gestures when authorized.

For repeated checks use `response_mode: "minimal"` with `gw2_state` or
`gw2_hud`. State keeps exact coordinates, headings and safety flags but skips
raw vectors and the duplicate tick timestamp. HUD fields share the frame's
`captured_at` and omit crop coordinates. Unknown values are not zero. Request
a screenshot only to inspect a visual change; use `full` for raw evidence.

**CrossOver on macOS (experimental readiness probe).** From the checkout
root in a Windows command prompt inside the same bottle as a running GW2
character, use Windows Python 3.11+ and the game's Windows PID, not the macOS PID:

```bat
set PYTHONPATH=src
python -S -m winact_mcp.extensions.gw2_state 1234
```

Add `--readiness` after the PID to report Wine detection, visible non-minimized
window, client dimensions, DPI awareness and foreground ownership separately
from telemetry. Geometry can be DPI-virtualized. For one identified foreground
client the probe tries a 1×1 GDI copy without reading or exporting pixels.
It checks for the SendInput export without sending input. Neither confirms game
content or input delivery. Unknown or skipped checks are null. Wine detection
cannot identify CrossOver. Exit status reflects MumbleLink alone.

This read-only probe needs no MCP installation, API key or network listener.
Success requires the existing named mapping and an advancing tick for that PID.
It does not establish that capture, focus, Steam launch or input work under Wine.
Do not use the Windows desktop installer in a bottle.
The probe reports `windows_python_required` for a host interpreter,
`mapping_not_found` if the Windows mapping is absent, and `access_denied`
if the process cannot read it. Check the bottle and user session first.
`target_mismatch` means the mapped PID differs; `stale` means no fresh tick
was confirmed. Do not infer a position or game readiness from either.

#### One supervised GW2 acceptance run

Use one session and one results sheet. Mark each row **pass**, **fail** or
**not exercised**, with the observed value or refusal reason. Split rows by
mode, profession or mount where applicable. Do not count missing calibrations,
locked mounts or unavailable panels as passes. Keep the character under manual
control. Start in a safe PvE area with room to turn and a known short path.

| Stage | Evidence required |
| --- | --- |
| Connection | Check `server_info`, build and tools. If already running, skip launch. Bind the foreground HWND/PID to two advancing `gw2_state` ticks on the expected map. |
| Ground | Check `gw2_hud` against visible health, target, skills and profession resource. At a dummy compare the target and cooldowns after a manual skill, then deselect. Wait for combat to end. |
| Steering | Use the three `gw2_turn_sample` phases below for each angle and camera mode. Record course error and drift separately. Stop before stepping if the turn fails. |
| Navigation | Record, export, plan and retrace the short route. Compare guidance, deviation, arrival and an exclusion zone. Compare `gw2_scene_probe` on forward travel and at rest. At a known door check both calibrated views and stalled guidance without forcing a collision. |
| Mounts | Repeat steering on Raptor and Skyscale. Compare flight and endurance with the HUD, signed rise on climb/descent, hover and touchdown with the visible scene. |
| Transition | At a known portal check loading and two destination-ready ticks. Rebind if the client changed. |
| Panels | Compare paired slot, preview, upgrade and Trading Post reviews below. Use reversible UI changes only; do not buy, apply upgrades or move valuables for this run. |
| Finish | Stop any recording, release the lease, check held inputs and record missing cases. Repeat only failed or missing rows with fresh evidence. |

Abort movement on lost focus, stale telemetry, unexpected combat or a changed
target. Recheck the connection before resuming. A pass on Windows does not
verify CrossOver; record platform and UI scale with the results.

#### GW2 measurement details

* `gw2_state(pid)` reads the existing [MumbleLink mapping](https://wiki.guildwars2.com/wiki/API:MumbleLink)
  alongside Blish HUD. Each read waits for a changed tick (default 500 ms).
  `unavailable`, `stale`, `loading` and `target_mismatch` are not positions.
  XYZ are map metres, Y up. Headings run from +Z toward +X; the shortest signed
  camera offset is not a movement direction. Monotonic timestamps are local.
  `text_focus` need not mean chat. No API key, server address or character name.
  On Skyscale (`mount_index=8`), two consecutive focused, noncombat PvE
  `gw2_state` observations on the same map within 3 seconds can also return
  `skyscale_motion` in minimal and full responses. `rise_m` is signed Y change,
  `horizontal_m` and `distance_m` are horizontal and 3D displacement, not path
  lengths. `course_deg` is null below 0.1 m horizontal movement. `elapsed_ms`
  includes time between calls. `motion` reports `moving` for horizontal travel
  of at least 0.1 m, otherwise `ascending` or `descending` for vertical change
  of at least 0.1 m. Below both thresholds a body turn of at least 1° reports
  `turning`, not `stationary`; missing body headings give `unknown`.
  `turn_deg` is signed body rotation, not camera movement. `course_offset_deg`
  measures the interval's travel direction relative to the final body heading
  (positive to the right, null without a course or heading). Compare with
  `camera_offset_deg` in the parent state. Neither a stationary
  sample nor a turn proves a collision. Missing evidence is not zero motion. Use the
  game view to distinguish flight from climbing terrain or resting on ground.
* `gw2_scene_probe(hwnd,pid)` needs no route or image template. While moving
  forward manually, keep the camera and zoom fixed. It compares two central
  foreground crops, returning apparent expansion in textured left, center
  and right sectors above the avatar. `rapid_expansion` flags at least 10%
  growth over `elapsed_ms`, not proximity in metres. Missing sectors are
  unknown. Animation, camera zoom or a moving object can mimic approach.
  A static scene, low texture or a turn does not prove a clear path or a
  collision. The probe sends no input, returns no pixels and is direct-only.
* For an optional launch, allowlist one absolute Steam.exe path under
  `[launch_app].allowed_targets` and call `gw2_launch(confirm=true)`. It requests
  only App 1284210. Recheck the new HWND and PID after the launcher. A running
  process or loading title does not prove readiness.
* To measure a turn, call `gw2_turn_sample` with `hwnd`, `pid`, a window-relative
  `region`, `camera_mode`, `method`, `requested_deg` and `phase=before`. Retain
  the returned crop. After one manual or checked turn, sample `turned` with the
  same arguments and `trial_id`. Read `measurement.motion` before stepping:
  `lateral_drift` indicates sideways displacement (`lateral_m` is positive
  to the initial right), not a key binding. `camera_only` and `no_rotation`
  do not confirm a turn. Check the input receipt separately. Stop on drift,
  stale telemetry or an unsafe context. After a safe short forward step,
  sample `stepped`. `target_error_deg` compares the step to the original
  requested course; the turn and step errors cannot add up to more than 5°
  of final deviation and still pass.
  Keep all three crops. Compare avatar, camera, drift and course error. Repeat
  separately for ±45°, ±90°, 180°, Action Camera, Raptor and Skyscale. A camera
  change alone never passes. Do not reuse a calibration across modes.
* Start `gw2_route_record` with e.g. `{"request":{"action":"start","pid":1234,"target_name":"Shadow Behemoth","target_type":"boss","waypoint":"Phinney Waypoint"}}`.
  Walk manually. Use `mark` with `kind=jump` or `transition`, then `stop` with
  the returned `route_id` and `reached_destination`. Loading breaks the trail.
  For paged `get`, `response_mode: "minimal"` replaces repeated point keys
  with `point_columns` and `point_rows`. Follow `next_offset` as usual.
  Use `gw2_route_plan` with name, type, known mounts and unlocked waypoints.
  Optional `avoid` takes up to eight spheres, e.g.
  `[{"map_id":28,"position":[10,5,30],"radius_m":3}]`. A section intersecting
  a zone on that map is unsuitable, including between samples. Check the
  zero-based `intersecting_zones` indices. A route above a zone may pass;
  this is 3D distance, not a terrain scan.
  `gw2_route_guidance(route_id, section_index, pid)` gives hints on that section
  only. Ordinary guidance uses one fresh position without a fixed delay. Motion
  compares successive calls 0.1–1.25 seconds apart on the same PID, map and mount;
  the first call or a broken sample history reports `unknown`. On trail,
  `response_mode: "minimal"` omits raw XYZ, section length, absolute progress
  and the redundant recorded mount. Off-trail recovery hints remain intact.
  On trail with the recorded mount, `next_leg` gives horizontal distance,
  signed `rise_m` and `bearing_deg` to the next recorded cue. `avatar_turn_deg`
  and `camera_turn_deg` are independent shortest corrections (positive right).
  Below 0.1 m horizontal separation all three angles are null. Skyscale turns
  include vertical bends, such as leveling off after a climb. These are
  straight-line measurements, not proof of clearance; `distance_to_next_m`
  follows the recorded trail. No movement is sent.
  Set `movement_expected=true` only while manually attempting to move for the
  entire check (three samples over about 0.7 s). `movement_check` distinguishes
  `moved`, `turning`, `unknown` and `possible_obstruction`. A suspected stall
  suppresses `next_leg`; inspect the scene, since stopping or hovering can
  look identical. `alternatives` lists up to three shortest single-section
  local recordings to the same attested target, with matching endpoints
  within 2 m and no segment within 2 m of the stop. Check required mounts
  and return to the recorded start by a known path. No shortcut is inferred.
  `obstacle_view` optionally checks a known door or obstruction: supply `hwnd`,
  a current `control_lease_token`, `map_id`, XYZ `position`, `camera_deg` and
  three native pixel signatures (`landmark`, `blocked`, `opened`). Calibrate
  the last two on the same crop, separately from the fixed scene landmark.
  Stand still within 1 m and 3° of the view. Only a positive open match retains
  the leg hint; `unknown` and `blocked` suppress it. `opened` does not prove
  the rest of the path is safe. No scene images are returned.
  Position, radius and height establish location, not an event or NPC;
  supply `screen_evidence` for the event or both vendor name and prompt.
  Use `gw2_route_export(format=blish)` and decode `data_base64` into the
  returned `.taco` file for Blish HUD Pathing. Export `route_json` before
  restarting; `request.action=import` treats restored trails as unverified.
* `gw2_hud(hwnd,pid,layouts)` uses one native frame. Calibrate `width`, `height`,
  `ui_size`, separate `hud` and `minimap` landmarks and the desired fields
  from visible samples, not a resized overview. Supply alternative layouts for
  other UI sizes. Crop only the current numeric meter value. `2,337` and
  `2 337` mean 2337 HP, not a decimal. Fractions and malformed groups are
  unknown. Missing or ambiguous evidence is unknown. The Mechanist panel
  is not the mount panel. `combat_readout.coverage` summarizes basic visibility:
  health, downed state, endurance, target presence (and name if selected),
  configured skill slots, profession resource, combat and focus/competitive flags.
  Defaults target Mechanist (`profession=3`, `spec=70`). Supply both IDs in
  the layout for another profession, e.g. `profession=8`, `spec=0` for core
  Necromancer. An exact match is required for on-foot readings. For
  `profession_resource`, keep the Mechanist state list, or supply
  `{kind: "life_force", meter}` for Necromancer or `{kind: "adrenaline", meter}`
  for Warrior (not Bladesworn). Calibrate the full bar, not one stage;
  the result is percent fill. Thief uses `{kind: "initiative", panel, states}`
  with separate panel evidence and exact count signatures (0–15 points).
  Zero needs positive evidence. Missing calibration means partial coverage.
  `partial` lists missing evidence and `missing_reasons`; `unavailable` explains why the on-foot
  layout cannot be used. Check warnings separately. `complete` can mean no
  target and every configured skill on cooldown. It does not establish range,
  hostility, line of sight or permission to act. Barrier, effects and defiance
  still require their own evidence. No combat sequence runs.
  For Skyscale (mount 8, any profession), set `layouts[].skyscale` to a
  signature over the native 180×100 crop above the health globe (apex at
  90,46; left 1190, top 1220 on a centered 2560×1440 normal HUD). Sample
  stable details like the black endurance divider and globe, not the fill.
  `fields.skyscale_flight_pct` (teal) and `fields.skyscale_endurance_pct`
  (yellow) estimate visible fill in 2% steps, not altitude or skill readiness.
  Other globe scales need separate calibration; do not resize the frame.
* `gw2_wait_transition` also needs `destination.ready`
  (a distinctive result signature), optionally `occluded` and `expected_map_id`.
  Set `include_frame=false` to omit the final overview without skipping
  verification. The default includes it. Read `capture_available` as capture
  status, not an attachment indicator. Require `outcome=ready` on two distinct
  ticks, not a stationary frame. Inspect elapsed time and last
  phase change; if loading persists, check `server_info` separately. Never send
  another portal click, close a window or restart the game on timeout.
* For a paired panel review, pass `hwnd`, `layout` (window pixels) and the
  intended values. Repeat with the baseline `review_id` as `compare_to` within
  60 seconds. Re-locate fields by label after a wrapped title changes height.
  `gw2_trading_post_review` checks quantity, copper limits and ordered price
  tiers after manual blur. `gw2_upgrade_review` needs an explicitly selected
  unused slot, parked cursor and cleared replacement warning. `gw2_slots_review`
  compares both slots, mode, filters and equipment template; a collapsed bag
  is not empty. With `require_tooltip_identity=true`, show the source name
  before and the destination name after a bank transfer; provide an empty-cell
  reference. For equipment, show both `Currently Equipped` tooltips before
  and after. Matching names do not establish unique instance or stack count.
  `gw2_preview_review` separates model change from window movement;
  confirm orientation visually against the manual reference. These English UI
  checks can block a recommendation, never authorize a click. A generic click
  is not bound to a review. After a purchase verify Success, delivery and balance;
  after an upgrade inspect both sigils. Never repeat an uncertain operation.

## Checked operations

Check structured status and error **before** reading window, frame, text or
images. On `desktop_busy` stop. On disconnect check lease and held inputs,
then `operation_status(frame_id, control_lease_token, include_steps=true)`.
Never log arguments or replay a sent or unknown action. `window_routing` uses
screen coordinates and separates foreground, keyboard focus, hit testing,
mouse capture and visible obstructions. Reobserve and rebind after an HWND
change, even with the same PID. Do not dismiss an overlay automatically.

For a portrait or menu keep the guard on the control, but use
`effect_space=window` and `return_regions` on the independent name or menu.
A changed pixel is not a confirmed character. Read the expected name before
Play. Set `guard_regions` at observation time and inspect guard diagnostics
rather than weakening checks on a moving map. For a supervised rotation only,
`drag_checked(motion=relative)` requires SendInput and a strict guard around
the start. Deltas are relative counts, not degrees. Check release and cleanup.
For a mouse-look turn in a moving scene use `drag_checked(motion="camera",
button="right", guard_mode="strict")` with a separate, unchanged HUD landmark
(at least 3×3 pixels) and no modifiers. Choose a clear point in the world.
The start patch tolerates small brightness changes; the end encodes relative
movement, not a drop target. Both points still need to belong to the window.
No Action Camera binding is needed. By default check the heading before walking.
On a clear path with a calibrated turn, `forward_ms=400` holds W for 400 ms
immediately after the last mouse movement, then releases W and the right button.
This single gesture has no intermediate heading check. The requested turn and
walk together cannot exceed 5000 ms. Verify heading and displacement afterward.


Use `full` with `--extension checked` and region capture (`mss`), or the
`poe2` profile, which already includes checked operations. In this section
timing, layout and clipboard settings are shown by name. In compact mode put
them inside `options`, for example `{"options":{"delay_ms":350,"timeout_ms":1500}}`.
Select additional capabilities
independently for [inventory and games](#gaming-inventory-tools).
Keep input disabled for observation.
For actions enable input, acquire a control lease and supply `control_lease_token`
even if ordinary input does not require one. Work on an unlocked, unobstructed
desktop. Do not automate a third-party application unless its rules permit it.

1. Use `active_window`, then `observe` with that exact `hwnd` and optionally
   a window-relative `region`. It captures **screen pixels**, including any
   overlapping content. Use the smallest useful region. Up to four unused
   frames (128 MiB total) of the same foreground window can coexist, including
   different crops. Each keeps its own cursor, guards, geometry and expiry.
   Observing a different window or layout retires earlier IDs. A pending pickup
   remains exclusive. Default lifetime is 30 seconds; set `ttl_seconds` to 1–120.
   Use `image_format="jpeg"` and `jpeg_quality` (1–100, default 85) to reduce
   transfer size, or `compact=true` for metadata only. These settings go in
   `options` in the PoE 2 profile. Guards always use original pixels.
   `overview`, `original_ref` and `observe_regions` do not provide an input ID.
2. Work in original image pixels, origin `(0,0)`. Rectangles are
   `{left, top, width, height}`. For a resized preview, map x to
   `floor((x + 0.5) * original_width / displayed_width)` and likewise for y.
   Do not add the returned screen origin for checked calls. When present,
   `action_point` and `effect_coordinates` distinguish frame-relative,
   window-relative and signed screen pixels. `source_expires_in_ms` reports
   the old frame's remaining lifetime, not permission to reuse it. Choose a
   `guard` covering the active tab or another stable, distinguishing marker.
3. Choose **one** operation. Pass `frame_id`, `guard` and the lease token.
   Obtain another observation before another action. Never repeat input after
   an uncertain receipt. Check `input_sent` (`null` means uncertain) and
   `effect_verified` separately. The server does not answer confirmation dialogs.

| Tool | Additional arguments and evidence |
| --- | --- |
| `act_checked` | `x`, `y`, `effect` and optionally `rgb: [r,g,b]`. Click once, then wait up to `timeout_ms` for a change in `effect` or the exact target color at its center. A matching color before input is refused. The image is the last checked effect crop, not the whole screen. A change alone does not identify a particular dialog. |

For a quick transfer in either direction between inventory and stash, pass
top-level `"ctrl": true` to `act_checked` with a fresh frame and a stable
guard. The default is a plain left click. Ctrl+left click requires an atomic
backend (SendInput); `atomic_click_unavailable` means no click was sent.
Choose `effect` in the source area and verify the destination separately.
A visual change alone does not identify the transferred item. Never repeat a
sent or uncertain click on timeout.
This documents ordinary stash tabs, not a shop or listing panel. Before
treating a quick transfer as complete, verify both panels and the cursor:
the full source footprint cleared, exactly one new destination footprint
has the same fresh item description and there were no unexplained changes.
`inventory_diff` reconciliation can refuse incomplete or ambiguous evidence;
it sends no input and cannot authorize a retry.

`act_checked` supports `button` (`left`, `right`, `middle`) and `shift`,
`ctrl`, `alt` flags. Modified clicks are a single native batch. The following
direct tools also require `frame_id` and `control_lease_token`; `guard` is
optional for them. Set `return_frame=true` to obtain a new `data.frame_id`
and a screenshot in the original region. `compact=true` omits the image.
A delivered gesture alone does not prove a change in the application.

For checked pointer actions on Windows, WinAct checks the root HWND and PID,
the process under the pointer and the foreground queue's mouse capture.
A different capture owner blocks the action even when the point still hits
the expected window. If capture ownership cannot be queried, expect
`ownership_unavailable`. On a recipient mismatch, inspect
`target_transition.recipient_issue` for `point_window_mismatch`,
`child_identity_mismatch` or `mouse_capture_mismatch`. The pointer may have
moved before a refused press. Reobserve the window before continuing.

Region visibility is checked separately. The Z-order check can ignore a
layered click-through overlay with explicit global alpha zero. Per-pixel
transparency alone cannot establish that a whole region is visible.
Keep strict pixel guards around the intended control and panel.

- `scroll_checked`: `x`, `y`, `direction` (`up`, `down`, `left`, `right`),
  `steps` (1–30), `interval_ms` (0–1000), optional `ctrl` and `shift`.
- `keypress_checked`: `key` uses the physical scan code, independent of layout.
  `modifiers` can include `ctrl`, `shift`, `alt`. `duration_ms` accepts integers
  from 0 through 5000 (default 60). An out-of-range duration returns
  `validation_failed` with `minimum`, `maximum` and `input_sent: false`.
  WinAct never splits a long press. Clients should omit raw arguments from
  validation diagnostics, including original and normalized copies.
- `type_text_checked`: focus a field first. `text` is one line. `clear_first`
  selects existing text. `method="unicode"` is the default. `"clipboard"`
  overwrites the clipboard and pastes without checking its owner; set `force`
  only if authorized by clipboard policy. Neither method submits the field.
- `drag_checked`: `start` and `end` are `{x,y}` objects, with optional `button`
  and `duration_ms` (default 400). Use `modifiers: ["alt"]` for Alt-drag, or
  supply distinct `ctrl`, `shift`, `alt` keys. With SendInput, the same call
  holds modifiers for `modifier_lead_ms` before mouse-down and
  `modifier_tail_ms` after mouse-up (each 0–500, default 100). These waits let
  applications that poll input observe a stable chord at both edges.
  `duration_ms` controls pointer motion only. Without modifiers both waits are
  ignored; do not send a separate key press.
  Use `move_verified` when you need to verify an inventory transfer.
- `action_sequence`: supply `actions` with 1–12 typed steps, for example
  `[{"type":"keypress","key":"g"},{"type":"wait","ms":250}]`. Types:
  `click`, `wait`, `scroll`, `keypress`, `type_text`, `drag`, `check_state`.
  Use original coordinates throughout. Delays and holds total at most 15
  seconds. `stop_on_error=false` permits continuing after an observed
  mismatch only for a pixel-only effect when `require_effect` is false.
  Unconfirmed task state, uncertain delivery or target loss stops the sequence.
  No combat.

`duration_ms` controls each keypress (default 60) and click (default 0,
atomic; positive holds use separate down/up events), from 0 to 5000.
For `act_checked` and each sequence input step, `effect_space="window"`
measures the result rectangle from the same window's top left, even outside
the observed crop. Input coordinates remain crop-relative. The default is
`"frame"`. If the effect is outside its selected coordinate space, correct
the rejected step before sending any input. Use `timeout_ms` (0–5000) on
individual steps to override the call's timeout.

Use `require_effect=true` to require a pixel effect or explicit state or
transition check on each input step before any input is sent.
For example, after observing a small crop, a step can be
`{"type":"keypress","key":"i","duration_ms":90,"effect_space":"window","effect":{"left":1800,"top":70,"width":120,"height":30},"timeout_ms":1800}`.
Choose coordinates for the actual layout. `input_sent` describes delivery.
`effect_verified` describes only the requested pixel change or color check;
animation can change pixels without completing the task. Use `verify_state`
to test the actual postcondition. Read each step's `task_result`: `verified`,
`mismatch`, `unknown` or `not_checked`. A pixel-only step does not verify
the task. A dependent step must not rely on `effect_verified` alone.

If an action is expected to change the foreground window or title, opt in
with `verify_transition`: pass it at the top level of `act_checked` or
`keypress_checked`, or in the relevant `action_sequence` step instead of
`verify_state`. Use `strict` or `relaxed` guards. Replace the example handle,
PID and pixel samples with independent evidence of the expected destination:

```json
{
  "verify_transition": {
    "hwnd": 12345,
    "pid": 23456,
    "condition": {
      "kind": "panel",
      "region": {"left": 10, "top": 20, "width": 40, "height": 24},
      "samples": [{"x": 2, "y": 4, "rgb": [80, 100, 120]}, {"x": 30, "y": 12, "rgb": [24, 26, 28]}]
    }
  }
}
```

The region is relative to the destination window; samples are relative to
that region. WinAct checks the expected destination without sending input
again. A title change alone is not proof. A verified destination
`task_result` does not erase the original refusal, verify the pixel effect
or let the sequence continue. Obtain a fresh ordinary `observe` before
acting on the new target.

Checked gestures, `inspect_item`, `inspect_many` and `hover_scan` accept
top-level `guard_mode`. Always use a fresh frame.

- `strict` (default): require the original guard and target pixels. A
  frame-relative `act_checked` effect is also checked against the original
  pixels before the click; a window-relative effect is sampled immediately
  before input. Use strict guards for irreversible actions.
- `relaxed`: report changed pixels in `warnings` instead of stopping,
  including automatic whole-frame `id_only` checks and result-frame crops.
  `hover_scan` still requires an unchanged explicit guard.
- `off`: skip action-local pixel checks and the automatic whole-frame
  `id_only` guard. A different control in the same window could receive
  the input. Use only when that risk is acceptable.

Explicit `guard_regions` supplied to `observe` remain mandatory at frame
consumption even with `off`. WinAct rechecks these landmarks before each
sequence step and again before pressing after pointer movement. A step's
`when` may refresh its target pixels but cannot replace the observed panel
landmarks. They also apply to the next returned action frame. Choose small,
stable landmarks that identify the intended panel.

For a tab switch, use a distinctive label on the source tab as a landmark
and `verify_state` with samples from the destination tab. End the sequence
there. Observe again before using coordinates on the new tab. If the switch
was verified and a later step stopped with `guard_changed`, the switch can
still have `task_result=verified` while the overall result is `unknown`.
Inspect the current tab before proceeding and do not replay the switch.
A refused click can report `pointer_moved=true` and `input_sent=false` when
hovering changed the panel before the button press.

On an animated screen, set `options.guard_regions` in the compact profile
instead of relying on the automatic whole-frame check. After `guard_changed`,
inspect the failed region on a fresh frame. A suggested subregion is only
a candidate: verify it still identifies the intended control before using it.

Neither weaker mode relocates coordinates. Both check the
foreground window, process, geometry, hit, cursor, bounds and lease. Clicks
still verify `effect` against the last pre-click capture. A changed image
does not prove which panel opened. Verified inventory moves remain strict.

For a **read-only comparison within one foreground window**, call `observe_regions`
with its exact `hwnd` and a list such as `regions: [{"id":"left","left":10,"top":40,"width":80,"height":60},{"id":"right","left":310,"top":40,"width":80,"height":60}]`.
Use 1–16 unique IDs and window-relative physical pixels. This mode captures the
bounding rectangle once and returns only the named crops. Overlapping windows
can appear in this legacy form.

To **repeat a checked visual observation without resending identical pixels**,
add top-level `landmarks` on the first call. Choose stable named crops that
identify the selected panel and tab, away from animations, tooltips and hover.
For a shop, name the heading/tab and divide the grid into row bands so a small
change need not send the whole grid. Example offsets are illustrative: replace
them and the handle with measurements from the intended foreground window.

```json
{"hwnd":1001,"landmarks":["tab"],"regions":[
  {"id":"tab","left":460,"top":140,"width":150,"height":24},
  {"id":"lots_top","left":460,"top":180,"width":480,"height":120},
  {"id":"lots_bottom","left":460,"top":300,"width":480,"height":120}
]}
```

Inspect the baseline PNG, then call `observe_regions` again using the returned
`capture_id` as `compare_to`. Omit `regions` to reuse the exact rectangles.

```json
{"hwnd":1001,"compare_to":"11111111111111111111111111111111"}
```

- `comparison:"unchanged"` means a fresh capture exactly matched every named crop.
  No image is sent. This does not prove item identity, quantity or anything
  outside the crops.
- `comparison:"changed"` returns only changed crops in one PNG. `changed`
  lists their IDs; `regions` maps pixels in the sheet back to the window.
  Each repeat compares to the original baseline, not the previous reply.
- `comparison:"unknown"` with `visual_required:true` means take and inspect a
  fresh visual observation; do not infer presence or absence. A changed
  landmark or a failed capture (including loss of foreground, occlusion, or
  changed window or display geometry) invalidates the baseline permanently.
  Recovering the original focus or geometry does not restore the reference.

Baseline references last 30 seconds from capture (up to four in memory); repeat
calls never extend that deadline. WinAct clears pixel fingerprints and window
metadata on expiry, even without client traffic, and on server shutdown. It
does not retain screenshots for comparison. Neither the comparison nor its
baseline issues a `frame_id`. After navigating, changing the UI or encountering
ambiguity, visually verify the intended surface with a fresh ordinary `observe`
before any input. Use `inventory_diff(summary=true)` on a suitable fresh frame
for inventory evidence. For paged `inspect_many`, `options.compact:true` with
`response_mode:"minimal"` omits confirmed item previews while retaining copy
evidence, failures, and `text_ref`. Read needed full rows/text through
`operation_results` under the same lease; never replace a visual or Ctrl+C
check with an unchanged comparison.

For **several windows without switching focus**, send `targets` instead of
top-level `hwnd` and `regions`. Replace the example handles and PIDs with the
exact `hwnd` and `process_id` from `window_list`; measure the crops for those windows.

```json
{
  "targets": [
    {
      "hwnd": 1001,
      "pid": 2001,
      "regions": [{"id": "status", "left": 48, "top": 48, "width": 80, "height": 24}]
    },
    {
      "hwnd": 1002,
      "pid": 2002,
      "regions": [{"id": "counter", "left": 48, "top": 48, "width": 80, "height": 24}]
    }
  ]
}
```

Use 2–4 distinct top-level HWNDs and at most 16 crops in total, with IDs unique
within each window. Offsets are nonnegative physical pixels from the window
rectangle; each crop must fit inside the visible window area and one monitor.
The vertical sheet is limited to 2,000,000 pixels and 16,384 pixels on either side.
The source surface for each target must also fit within 8,294,400 pixels and
16,384 pixels on either side, even if the requested crop is small.

Windows are captured one after another, not simultaneously. Each target's crops
come from one fresh Windows Graphics Capture frame bound to its HWND, with no
fallback to a desktop screenshot. Inspect each target's `status` and each crop's
`started_unix_ms` and `finished_unix_ms`. A target refused for a PID mismatch,
hidden or minimized window, detected overlap, or capture failure has
`status: "unavailable"`, a `reason`, and an empty `regions` list. For example,
`reason: "occluded"` means no pixels from that target were returned. Other
targets can still succeed; if all are unavailable, there is no PNG. The
[window capture helper](extensions/native.md#multi-window-observe_regions) must be
available; otherwise the target can report `window_sidecar_unavailable`.

In either mode, the PNG stacks successful crops vertically with black padding.
Each `sheet` rectangle locates the crop in the PNG; `origin` is its signed
virtual-screen position. Neither mode activates a window or sends input. The
`capture_id` cannot authorize input, and there is no input-authorizing frame ID
or lease token. Use a fresh ordinary `observe` and the required lease for
checked input.

**Lost reply:** save the `frame_id` before calling `act_checked`, `inspect_item`
or `move_verified`. Query `operation_status` with that ID and the same active
`control_lease_token` on the same server instance. For `place`, use the
submitted continuation ID. The two steps have separate receipts even when
they share an `operation_id`. `operation_history` lists finished attempts
for this lease, newest first. The in-memory history is limited to 64 attempts
per app and five minutes; it stores no images, clipboard data or lease tokens.
Lookups wait for the current step to finish. Check `state`, not just the envelope:
`sending`, `cancelled`, `verified`, `sent_unverified`, `not_sent` or `unknown`. Missing records,
including after restart, are unknown. Re-observe; do not resubmit input to
recover a reply. An expired lease cannot retrieve receipts.

### Point scans and verified panning

Call `hover_scan` directly with a fresh `frame_id`, `control_lease_token`, stable
`guard` and 1–20 ordered `points`, for example
`[{"id":"a","x":120,"y":180},{"id":"b","x":440,"y":180}]`. Use distinct
1–32 character identifiers (letters, digits, `_`, `-`, `.`). This moves the
pointer but does not click, scroll, press keys or access the clipboard.
Choose `delay_ms` for initial settling, a longer `timeout_ms` for two stable
samples and `columns` (1–5) for the contact sheet. Uncertain detections keep
their labelled place. Choose a small, noninteractive guard outside the tooltip
area. In strict mode, if the previous hover obscures the next point, the scan parks the pointer
at the guard center and waits for the original pixels to return. A changed
guard or persistent mismatch still stops input. Include space above, below and
on both sides of the pointer. A stable
dark card with a bright header and a distinct lower edge can be detected
even when translucent. This is visual evidence, not OCR.

For text, use `inspect_many` with `poe2` instead. Each point overwrites the
clipboard via Ctrl+C. The server checks revision, owner and format before
returning a summary. `no_update` does **not** prove an empty slot. Set
`capture_tooltips=true` for both observations; read `status` and `image_status`
separately. The scan timeout applies per observation; the original frame and
lease still expire.

For a whole tab, pass up to 576 unique point IDs in one ordered list.
`inspect_many` processes 20 by default; set `limit` to 1–50 (`options.limit`
in the compact profile). Local failures do not discard subsequent points.
Save each page (including any
`operation_results` details), obtain a fresh `observe`, verify the same tab,
origin, layout and point coordinates, then send the **same list** with the
returned `resume_id` and the same guards. Stop when `next_index` is null.

To save request tokens under the **same active lease** and `strict` guards,
send `points: []` and `reuse_points: true` with that `resume_id` instead of
resending the list. This also works with `retry_only`. WinAct checks the
fresh frame, guards and all saved point patches again. Never use an empty
list to start a scan. After a lease change, supply the full list.
If `invalid_scan_points` includes `reason: "missing_reuse_points"` despite
sending the flag, refresh `tools/list` by reconnecting the client. Check
`tool_help("inspect_many")` and observe again before continuing. The server
never infers consent to reuse coordinates from an empty list alone.

On successful multi-item pages, the default reply can return `text_ref`
instead of inline descriptions even when more pages follow. To keep even
single or mixed pages small, set `response_mode: "minimal"` and collect
each page's usable `text_ref` values by `index`. Failure evidence stays in
the reply. For the cumulative `confirmed_indices` and `confirmed_refs`,
call `operation_results` with the live frame and lease, without `refs`.
Use `response_mode: "full"` on the scan for inline descriptions.

With `strict`, a checkpoint survives lease replacement on this server for 60 seconds
unless replaced. Acquire a new lease and observe again; the window, guards,
owner policy and requested cell patches must match. Treat `resume_id` as
private. Use `confirmed_indices` and matching `confirmed_refs` after a
validated resume. This does not restore earlier receipts or screenshots.
Use `compact=true` (`options.compact` in the PoE 2 profile) to omit raw text
and images. Request up to twenty full copies together with `operation_results`
using the current page's frame ID, active token and `refs` array.

`processed`, `confirmed`, `unconfirmed` and `failed` count this page.
`read_summary` reports series-wide `requested`, `visited`, `usable`,
`unparsed`, `not_visited` and failure reasons. Use `retry_only=true` with
`resume_id` to revisit `retry_indices`, the pending absolute indices across
pages. Unsupported or malformed copies are not queued for retry.
`start_index` alone starts a separate scan without validating an earlier
layout. After a hard stop, check the receipt before continuing: the unfinished
point may already have received Ctrl+C. Never replay a lost call blindly.

With `relaxed` or `off`, resume only under the original lease: pixels no longer
prove identity across leases. `require_tooltip_match=false` (`options` in the
compact profile) accepts fresh parsed copies without a tooltip or repeat.
This is weaker evidence. It does not override a known foreign owner or strict
owner policy. `unparsed` contains `raw_text` for manual review only, never
a usable reference. With explicit `compact=true` fetch the original row
through `operation_results`. Clipboard text can contain private information.

Direct PoE 2 inspection returns parsed English or Russian items. A fresh copy
with a stable NULL owner is eligible within one second of Ctrl+C if the game,
cursor, guard and revision stay consistent. `owner_status` distinguishes
`pid_matched` from `null_owner`.
If the sequence number is unavailable before Ctrl+C, direct ownerless-enabled
PoE 2 calls can instead use a new Windows clipboard notification for each copy
(`freshness: "clipboard_update"` rather than `"sequence"`). Without a new
notification no cached text qualifies, even if it looks like an item. A
missing owner or lookup failure on this path still needs a matching tooltip
or a second independently fresh identical copy. Known foreign owners are
rejected. Strict owner policy does not use this fallback.
On `clipboard_owner_unavailable`, check for a strict policy rejecting
`null_owner`, an expired one-second window (`freshness_expired`), an API
failure (`owner_lookup_failed`), or an unresolved window (`pid_unavailable`).
An unspecified backend failure reports `unavailable`. Never relax policy on
a lookup error by changing server settings. Check `text_status` (single) or `status` (scan):

- `ok` and `usable=true`: read the full `text` directly or fetch `text_ref`
  using `operation_results`. `confirmation` records `pid_matched`,
  `repeat_copy_confirmed` (two fresh identical copies at the same point), or
  `tooltip_confirmed` (matching name and stats on a stable card).
  `owner_verified` reports PID evidence only.
- `unconfirmed`: one fresh copy for preview only. No raw text or reference.
- Different copies, contradictory tooltip values or position changes reject
  the item. On `tooltip_mismatch`, `tooltip_conflict` identifies the conflicting
  field without returning rejected text. Missing or unreadable OCR does not veto two matching copies.
  `no_update` never reuses earlier clipboard contents.

OCR runs locally with Windows PowerShell and the matching OCR language pack.
`capture_tooltips` controls returned images, not trust. Another application
could supply the same text twice. No read authorizes a transfer.

Require a matching PID with `allow_ownerless=false` for one call or
`require_clipboard_owner=true` in `[poe2]` for the server. A client cannot
relax server policy. `batch` always requires a matching PID. In strict mode,
or when owner lookup fails, the tools can return a tooltip instead of text
without repeating Ctrl+C. Check `clipboard_owner_unavailable` and
`image_status` separately. A known foreign owner stops the operation.

Use a small, stationary `guard` inside the observed window, not the whole
screen. For PoE 2 inspection add independent `guards` such as the active tab
and a noninteractive heading away from the grid. A new tooltip can temporarily
cover an anchor when other anchors remain stable. The original interface
must return after parking the pointer. On a persistent `guard_changed`, stop
and observe again.

Save the initial `frame_id`. Call `operation_cancel` with that ID and the same
active lease to stop before the next point. Check `results` and zero-based
`next_index` after interruption. Obtain a fresh frame before a new scan. For
the latest scan (or single inspection in compact PoE 2), `operation_results`
accepts the same ID and token plus
an optional `offset` (five rows per page) or `ref` from `text_ref` or
`image_ref`. Do not combine a nonzero `offset` with `ref` or `refs`.
Use up to 20 distinct references in `refs` instead of a single `ref`.
During a scan, `observe_regions` can still return a read-only snapshot of
one window. Wait for completion before tracking comparisons or multiple windows.
Results expire 60 seconds after completion or when replaced;
image crops share a 16 MiB limit. These four tools are direct calls, not
`batch` children. Results and validated item copies can be private.

For a map, `pan_checked` takes `start` and `end` as `[x,y]`, the same frame,
guard and token, and `landmarks`: two non-overlapping textured rectangles
outside the guard. Read `dx` and `dy` from the verified result, not the
requested gesture. Only use the new frame if the observed displacement is
unambiguous, nonzero and consistent across both landmarks.

### Gaming inventory tools

For a visible PoE 2 stash, use `poe2_stash_source` on a strict Ctrl-left
`act_checked` or `stash_binding` with `move_verified(mode=poe2)`. Supply grid
size, row and column, plus endpoint for a move. The stash title, panel and
cell must be freshly resolved. Never reuse pre-scroll coordinates. If a tall
tooltip hides the source, inspect `suggested_relocation` before pickup.

`cursor_state(gem_support_socket=...)` separates `socket_region` from its
scaled `socket_effect_region`. With `keep_socket_diagnostic=true`, retrieve
only the verified interior via `operation_results(frame_id, ref=diagnostic_ref)`
under the same lease for up to 60 seconds or until the next scan. No disk log.
The changed interior alone does not verify the installed gem.

Use `poe2_currency_status` under a targeted lease on an unused observation
of the known armed tool. Provide `layout` with the exact item and disjoint
title, numeric stack/socket counts, in-game indicator and known clear reference;
include an empty stack reference for a disappearing last orb. After a separate
authorized `act_checked`, call again with a fresh `frame_id` and the original
`click_frame_id`. Only one more socket, one fewer orb, clear mode and a completed
click receipt verify the transition. `verified=false` does not mean the orb
was not spent. Keep the original `click_frame_id` for later observations.
If numeric evidence is unavailable or a cursor
icon is not captured, inspect manually. Repeat observations, **not** the spend.

`scripts/poe2_support_roundtrip.py --help` describes the supervised native
workflow. Use `--mode install`, exact `--skill`, `--socket`, `--gem`, bag row
and column, and a new private `--checkpoint` outside the repo. `--execute`
authorizes the move. Use `--resume` only after checking the current UI;
`--recover` requests a verified return. An automatic insertion or stale
`--ggg-gem` is not a reason to click again. Compare fresh matched strict/state
runs with `scripts/measure_poe2_progress.py trials.json`; `--input-schema`
describes the nine scenarios and independent outcome labels.

Use `--extension inventory` for visual transfers in a compatible grid without
a game-specific parser. It includes `checked`. Use `--extension poe2` for
Path of Exile 2: this adds item inspection and comparison and includes `inventory`.
The same single-use frame and lease rules apply to input. `--extension wow` is independent.
To use both games, pass `--extension poe2 --extension wow`.

| Tool | Additional arguments and evidence |
| --- | --- |
| `inspect_item` | `x`, `y` over an item in a supported Path of Exile client. Ctrl+C overwrites the clipboard up to twice, without restoring it. Check `item`, `text_status` and `owner_verified`; strict mode requires a matching PID for text. |
| `move_verified` | Mark disjoint, same-sized source and destination footprints and an independent known-empty reference outside the guard. Empty comparisons exclude grid rulings. `drag` sends one drag. `pick` clicks once and verifies both slots look empty. Check the held item before requesting `place` with `continuation_id` as `frame_id`, unchanged rectangles and the same lease. Never place if uncertain. |

With the PoE 2 extension use direct `mode="poe2"` for a single checked
pickup and placement within one tab. WinAct only places after seeing the
source clear, the destination remain empty and the carried sprite follow
the pointer. Keep the probe clear of other items, allowing for a double-sized
sprite on a quad tab. Supply `cursor_probe` and preferably `expected_fingerprint`
from a confirmed scan. This overwrites the clipboard to verify the source
and destination descriptions. Require `source_confirmed`, `destination_confirmed`,
`cursor_verified`, `cursor_state="empty"` and `effect_verified`. On any failure
inspect the actual slots and cursor; a picked item may still be held.
Never repeat a move automatically. In PoE 2, `empty_reference` can be a
single empty cell; each tile must match. A red placement highlight vetoes
the placement click, even when the held sprite matches.

For a **new direct PoE 2 transfer** on nonuniform slot backgrounds, opt in
with `empty_positions`. It is not a cursor calibration or an authorization
to retry a prior move. Leave this field out to use the existing empty-cell
reference path.

1. While the exact source slot is still empty, take an ordinary `observe`
   under the intended active lease. The operator must see the complete empty
   source, destination and probe without overlays. Keep the same window,
   tab, geometry and capture rectangle. Put the pointer away from the
   footprints and their surroundings. All three footprints must be the
   same size; their centred double-size areas must fit and be disjoint.
   Use a distinctive `guard` that identifies the active panel/tab and a
   separate `empty_reference`, both outside the probe clearance.
2. After the source becomes occupied during ordinary work, independently
   confirm the exact item with a checked copy. Take a new `observe` under
   the same lease with a human-confirmed empty cursor centred on the
   still-empty probe. Do not move an item merely to manufacture an older
   empty frame. If the source was already occupied and no valid earlier
   empty frame exists, this path is unavailable.
3. Pass both frames to `move_verified(mode="poe2")`: the new `frame_id`,
   `expected_fingerprint` from the checked copy, and
   `empty_positions: {frame_id, operator_confirmed_empty: true,
   operator_confirmed_cursor_empty: true}` using the earlier frame inside
   `empty_positions`. The confirmations must come from a human, not
   from `cursor_state`, changing hover tint, a scan flag or an empty-looking
   icon. The earlier frame is consumed once accepted; neither frame may
   be expired or from another lease.
4. WinAct compares exact position-bound backing pixels, including the
   probe clearance and margins around both footprints. A copy binds the
   whole source, not just its centre; a visually similar replacement is
   refused. The margins and current pixels are rechecked immediately before
   each press. Before placement WinAct still requires a cleared source, an
   empty destination and the same held sprite. After placement it requires
   an exact foreground match against the two backings, fresh identical copied
   descriptions and an empty source and probe. A tooltip, hover tint or
   large held sprite that obscures a checked margin can stop this path.
   No tolerance is raised. Stop on any refusal; do not repeat a pickup.
   A valid `continuation_id` retains its original backing for placement
   only. Do not pass `empty_positions` on recovery.

If a PoE 2 move reports `guard_changed`, read `transfer_stage`,
`suspected_reason` and `input_sent` separately. A refusal during source
description or recheck can occur after the pointer moved or the clipboard
changed, even when no pickup click was sent. Verify the slots on a new
observation if there is no continuation; do not retry the old frame or
switch to `drag` as a fallback. Choose a stationary guard on the intended
panel that does not overlap any footprint, tooltip or hover highlight.
`destination_occupied` with `destination_state:"unknown"` means preflight
could not prove emptiness, not that it identified an item. With
`destination_evidence:"empty_reference_mismatch"`, every cell of the
destination must match a separate known-empty cell from the same observation
and grid. Use exact cell boundaries, including both cells for a 2×1 item, and
choose a reference clear of hover, tint, tooltips and the carried icon. A
visually empty cell can still differ in texture or grid alignment. With
`positioned_background_mismatch`, the exact registered destination backing
differs; a new single-cell reference cannot repair it. Start with a fresh
observation only after resolving any possibly held item.

For an equipment-to-backpack transfer (or the reverse), declare
`equipment_endpoint:"source"` (or `"destination"`) in `move_verified` with
`mode:"poe2"`. A backpack cell cannot prove an equipment silhouette is
empty. Without `empty_positions`, the tool refuses before hover, copy or click.
A `size_mismatch` also refuses before input and reports all three sizes. Use
whole item footprints at their native pixel size: do not crop, resize or
align an unequal slot by clipping the item. Not every equipment layout has
equal footprints and a separate double-size clearance for the cursor probe.

A first removal without a same-position empty observation is not supported
by `empty_positions`. After an operator has removed the item, capture the exact
empty equipment slot, empty backpack footprint intended as the future
source, and empty probe and clearance together in an ordinary `observe`
under the target lease. Keep the same panel, window, lease and geometry. The
empty equipment slot must be the actual one, not the adjacent slot or a
reference resized from the backpack. A later capture of the occupied backpack
source must still pass the position-bound proof above, including the exact
fingerprint, both footprints and their margins before pressing. The earlier
observation expires normally; do not move the item merely to manufacture
a valid baseline. If those conditions are not available, finish and verify manually;
`cursor_state`, placement tint and a matching sprite are not permission to
retry or press.

### Equipment motion proof

`move_verified(mode:"poe2")` accepts the separate `equipment_motion` options
with an `equipment_endpoint` and a previously verified `expected_fingerprint`.
Do not combine this with `empty_positions` or `cursor_probe`. Pass `source`
and `destination` as the complete slot footprints. Within `equipment_motion`,
specify `source_art` and `destination_art` for the complete item artwork; the
equipment slot, artwork and backpack footprint can have different pixel sizes.
Specify the 13 `columns` and six `rows` pixel edges of the visible backpack,
and two separately verified `probes` centred at distinct pointer positions.
Both probes must be clear, and at least one must be disjoint from the
destination. They may overlap each other if the sprite can be distinguished at
both positions. Optional `probe_art` defines the two native sprite crops
inside the probes with one shared pointer offset. No threshold is relaxed to
interpret placement colour as an item.

Use `empty_reference` and any `extra_empty_references` as separate grid cells.
WinAct recognizes known empty artwork independently in each reference and each
cell in the destination and probes; identical occupied cells cannot establish
emptiness. The artwork signatures cover the interior to the shared grid ruling
and recognize the supported native 70–71 pixel grid. At a different scale or
skin the tool refuses before pickup. It checks the exact live backgrounds
again before pressing. No operator confirmation flag is used.

Start with the default `equipment_motion.dry_run:true`. It does not move
the pointer, copy, or click. A successful dry run reports verified geometry,
backings and screen points; it does not yet verify the cursor, description or
future motion. Use a new observation and set `dry_run:false` plus
`verify_source_read:true` to check the source and return to a probe without
clicking. This moves the pointer and uses Ctrl+C; `input_sent` remains false
for inventory clicks. WinAct verifies the known hover tint and the complete
description, then requires the exact original footprint after leaving hover.
Use another fresh observation and omit `verify_source_read` to execute.
WinAct checks both probes before pickup and reads the original
description. It then requires independent fresh frames of the matching artwork
following the pointer, with the original artwork gone and the panel and slot
rim unchanged. `original_left_source:true` does **not** mean `source_cleared`
or certify an empty slot. An ambiguous phase fails closed, never replays a
click, and does not authorize the next move.

After verified placement, WinAct reads the full description again and checks
the empty cursor away from the destination. A completed removal can return
a lease-bound, short-lived `vacated_frame_id` for the exact same equipment
slot, only if it recognizes the exact empty silhouette. The evidence expires
after at most 30 seconds. Passing `vacated_frame_id` adds an exact match with
that earlier frame; omitting it still requires positive recognition of the
current empty silhouette in two fresh observations. The supported layout
recognizes both weapon set I silhouettes, the belt and a calibrated left ring
slot. In either direction the full right-ring companion must be visible and
unchanged through the last checks before pickup; an incompletely rendered
panel can otherwise show the same empty silhouette while a ring remains
equipped. Do not start a swap that needs an unproved destination
or return. Both weapon-set
selectors must visibly show I active and II inactive throughout every
`equipment_motion` operation, even for armour and dry runs. The default
`visual_policy:"strict"` preserves the exact guards. Opt in to
`visual_policy:"tolerant"` for animated equipment layouts. Bounded green
feedback may change the colour of the selectors, rim and already-proved-empty
equipment destination, but must preserve their layout and meaningful edges.
A tooltip may temporarily cover other slots. When reading a recognized helm,
belt or ring in tolerant mode, a darkened weapon selector can be obscured by
the tooltip. Both selectors must still match in the clean view before and
after the read. For pickup from one of these nonweapon slots, the same
verified hover must return pixel-for-pixel across the item, the covered
selectors and their surroundings, and the other watched regions. WinAct
checks them again immediately before the click. Weapon slots do not get
this exception. The expected full clipboard fingerprint is still required.
A copy without a verified owner must be repeated while the same item and
controls stay locked. If the source centre hits a rune or socket tooltip,
set `source_point:[x,y]` on the visible item art away from that control.
The same point is used for every source copy and for any authorized pickup.
Other slots are checked in the exact restored view,
not beneath the tooltip. For moves out of equipment, `return_preflight`
reports whether the exact slot has an empty reference, and how many planned
probes will still be free after storing the item. Missing references and
overlapping storage are blockers for the reverse plan, not proof of an
empty slot or an authorization to move. After storing, obtain a fresh
vacancy and recheck the new item's requirements and probe geometry.
A settled equipment slot can differ outside the
drawn item; the final copy and independent empty-cursor check still apply.

In tolerant mode `recognition_preflight` reports a synthetic render check
against each proved-empty probe, using clean and estimated highlighted
backings. If the check fails, dry-run reports the affected probes; execution
refuses with `equipment_recognition_forecast_unverified` before pickup.
The separate `destination_passed` field estimates recognizability inside
the destination artwork rectangle; it is advisory. Neither prediction
proves movement, placement, or cursor state, or replaces the live checks.

After a confirmed pickup, a transient rim redraw does not block pointer-only
movement to the two probes. WinAct still checks the window, weapon selectors,
independent sprite movement, and the destination artwork and rim before the
placement click. A still-covered or unrecognizable destination is refused.
WinAct can wait for a bounded number of fresh samples while the pointer stays
put. On refusal, `placement_reason` distinguishes art recognition, the
destination boundary, changed background and rejected placement tint.
`placement_input_sent` distinguishes a placement attempt from the already
sent pickup. WinAct never retries a click on visual uncertainty.

For a new native 1×1 backpack move, optionally pass
`inventory_recovery_identity: {"character": "...", "region": {...}}` and
`expected_fingerprint` with the ordinary `mode:"poe2"` arguments. Keep
Character and Inventory visible together at native 2560×1440. Use the
2554×1130 observation crop at window offset `(0,75)` and provide a tight
name rectangle in the Character header, below the title and above the portrait.
WinAct verifies both panels' landmarks, reads that label, and binds the
full source copy to the guarded slot before pickup. Recovery requires
WinAct's Windows SendInput/input witness and continuous foreground on
the same client. Do not touch the mouse or keyboard or switch windows
while a move is pending; missing or changed evidence blocks clicking.
If interrupted, save
`recovery_operation_id` and keep the lease token private. If the frame or
lease expires, reacquire with `recovery_token` as below, observe again,
and call `mode:"recover_pending"` with the original five rectangles
(including `cursor_probe`) and the operation ID. Omit the identity field,
fingerprint and equipment options on recovery. A possible previous
placement allows verification only, never another click. Optionally call
`cursor_state` with the new `frame_id`, current lease, and
`recovery_operation_id` (omit other cursor options): a single probe can
report a matching art candidate, never `holding_item=true` or permission to
click. Without the opt-in, ordinary inventory recovery remains
limited to its original short-lived continuation. This cannot retrofit an
already pending move or recover after a server restart.

### Recover an equipment move after a frame or lease expires

Before pickup, opt in with `equipment_motion.recovery_identity` containing the
exact character name and the frame-relative rectangle of its visible UI label.
Keep that label visible along with the inventory; it must be readable and
outside the source, destination and probes. A title such as “Inventory” is not
a character label. Older servers retain evidence only in memory. Do not
restart an older server to hand off a pending transfer.

1. Save `recovery_operation_id` and keep the lease token private. The operation
   ID alone cannot authorize recovery. If the lease expired or was released,
   call `control_lease_acquire` directly with `recovery_token` equal to the
   **last** lease token. The reply includes the current lease and pending
   `recovery_operation_id`. If the reply is lost, retry the same credential:
   it returns the same live lease without extending it, or rotates again if
   that lease expired. That previous token cannot send input. Both credentials
   stop authorizing recovery when the move resolves.
2. Observe the same HWND and original crop at native scale under that lease.
   Call `move_verified` with `mode:"recover_pending"`, the fresh `frame_id`,
   `recovery_operation_id`, the current token, and the original `source`,
   `destination`, `empty_reference`, and `guard`. Omit `equipment_motion` and
   fingerprint overrides. The server rechecks the original window identity,
   visible character, weapon set, and item evidence. It never picks up again.
3. If placement might already have been delivered, recovery only verifies the
   outcome, with a full copy and an empty cursor on two independent probes; it
   cannot click again. If the destination visibly refuses the item or WinAct
   refused its placement preview before any placement input,
   `recovery_action:"return_source"` can return the item once. It requires
   fresh proof that the item follows the cursor and that the original slot is
   empty. After a refused preview without red feedback, the input monitor
   must also corroborate the interval from parking to delivery. This does not
   identify a lookalike switched before that interval. If either outcome
   cannot be proved, the transaction remains pending.

**Verify destination without delivery:** for an opted-in equipment move with
possible placement, use `recovery_action:"confirm_destination"` with the same
original recovery arguments. This path moves the pointer and can send Ctrl+C,
but never sends a click. It independently checks positive source vacancy,
two separate clean parking positions, stable slots and guards, absence of a
copy at the source, and the full original fingerprint at the destination;
it checks the parked view again after reading. If any check is inconclusive,
leave the barrier in place. It is not a manual acknowledgment and is not
available for a return to source.

New opted-in Windows equipment moves write a pending barrier before pressing
pickup and arm confirmation before pressing placement. After a compatible
server replacement or restart under the same Windows user, recover using the
original operation ID, last lease credential, original layout and
`confirm_destination`. WinAct verifies the same live HWND/PID and process
creation time, capture geometry and character. Restored records never confer
placement, rollback or ordinary input rights. A record without armed
placement, expired evidence (30 minutes from arming pickup), or a mismatched
target cannot clear the barrier. The journal is sealed to the Windows user;
no raw lease token is stored. It is separate from installed files and backups.
The base Windows installation uses system DPAPI without Python Windows extras.
Persistent moves require two separate empty probes outside the destination and
its halo before pickup, and a positive vacancy reference for an equipment
source. An unavailable reference does not prove an occupied slot can later
be recognized as empty. If automated confirmation cannot complete after a
restart, the original owner must first actually resolve the desktop state
manually. Release any recovery lease, then call `control_lease_release` with
`acknowledge_manual_recovery:true`, the last private `token`, and the exact
`recovery_operation_id`. This works even if confirmation evidence expired or
cannot match the original window. If the reply rotating the token was lost and
the record expired, the immediately preceding credential can attest the
manual outcome with the same operation ID, but only if the replacement was
never used and no active or uncleared lease remains. It cannot send input.
The acknowledgment sends no input, grants no lease and does
not verify a slot or cursor; never use it merely to get past a refusal.
An unreadable journal prevents startup rather than silently removing the
barrier. Do not delete it, downgrade to an unaware build, or change Windows
accounts to recover. Normal deployment preflight still requires no pending
transfer; persistence protects against a compatible process replacement,
not permission to switch binaries mid-operation. Inventory moves and records
from builds without the journal are not migrated.

The same delivery rule applies to inventory and equipment: WinAct records
whether placement was sent, not sent, or uncertain before checking the
result. Sent or uncertain delivery makes recovery confirmation-only. Artwork
matching and placement tint do not prove an empty slot, exact item identity,
or a successful click. Each path keeps its own slot and full-copy checks.
A local replay can check recognition against recorded frames and exercise
recovery against a test backend; it does not verify live input, focus,
clipboard ownership, or the current position of any item.
Tolerant transfers can resample both probes once without clicking and measure
a local sprite offset (at most 12 native pixels, less for small artwork).
Both probes must agree; ambiguous or larger offsets fail closed. Prefer
separate proven-empty footprints if space allows. A pending move keeps its
original probes; recovery cannot replace them. For overlapping probes, after
both sprites match, tolerant mode allows faint redraw on the single row
immediately below the moving probe, with exact background everywhere else.
A similarly bounded right-side green grid line can be explained by the same
proof. The redraw must span most of its line, must not intersect the matched
sprite, and must clear before placement and when confirming the empty cursor.
Before pickup, including dry-run, WinAct rejects a guard or empty reference
intersecting any full footprint plus a one-pixel halo. If it reports
`alternative_empty_references`, recheck the chosen cell in a fresh frame and
during source inspection: the geometric check does not prove tooltip clearance.
Tolerant item reads may report `item_tooltip_covers_empty_reference` for a
dark overlay across nearly the entire reference and its surroundings. WinAct
locks that hovered view during Ctrl+C and requires the exact clean reference
after parking, not the tooltip pixels. Before pickup the same hover must
recur exactly; after pickup every reference must clear before WinAct accepts
motion evidence or sends the placement click. Explicit guards stay strict.
For a recognized non-weapon equipment slot, item reading can also recognize
one framed tooltip header covering both weapon-set selectors. The two
selectors must restore exactly on parking; a real set change or a change at
the repeated pickup hover still refuses the operation.
`motion_check` identifies a failed predicate
and, for background failures, the changed rectangle in frame coordinates
and the number of changed pixels. On a failed motion proof, `refusals`
counts the rejected probe pairs by predicate.
The placement point is still the verified slot centre, not the measured sprite.
Only after the landed sprite and the parked background are verified, tolerant
confirmation can try two inset points for Ctrl+C if the default hover redraws
the art (for example, around a rune). This never clicks, requires exact
restoration between hovers, and does not retry after a failed clipboard read.
`placement_evidence` reports which visual checks preceded a copy refusal;
`unchanged_departed_backing` is not a new empty-slot classification, and
clean probe samples alone do not finalize `cursor_state`.
An unknown layout, missing selector, or shifted grid origin
fails before pickup. Guard failures identify the differing region and pixel
counts without sending an image.
For an equipment destination, use `timeout_ms` of at least 750. WinAct checks
the absence of a destination copy between two successful, matching copies of
the known source. A delayed copy from the destination, a clipboard error,
or any loss of visual or target evidence stops before pickup. Absence of
Ctrl+C text alone never certifies an empty slot.

Tolerant equipment moves with `recovery_identity` also report `return_reserve`
before pickup, including in dry-run. A reserve is a pair of known-empty
backpack footprints clear of the source, destination, guards and each other.
WinAct prefers clearance around both original probes. If space is tight, a
reserve may border an original probe but cannot reuse its cells. In that
case the vacated probe's surrounding pixels must also return to baseline.
Availability is a forecast, not evidence of a held item. No reserve is
required for the normal transfer.

For placement and return, the held item must keep the same offset from
the pointer as in both motion probes (within two pixels per axis). The
last check before pressing also compares against the preview. Two views
that each pass the probe check can still disagree with each other.
On `art_offset_changed`, inspect the transfer stage and receipt before
attempting recovery. Do not repeat the pickup.

For an explicit `recovery_action:"return_source"` with a stored reserve, WinAct
uses those server-selected regions, not a new layout or the original empty
reference. It rechecks the shared guards and character, requires uninterrupted
input evidence from the source copy and pickup, and proves fresh motion and
source vacancy before any return. A failed witness or possible delivery cannot
authorize a second click. The result still needs an empty cursor and the complete
original item copy at the source. An old operation without a reserve cannot gain one.

If a refusal yields `continuation_id`, use the same untouched rectangles and
lease in `mode:"recover"`; omit `equipment_motion`, `equipment_endpoint`,
`empty_positions` and `cursor_probe`. Recovery obtains fresh proof from the
stored positions and never picks up again. No recovery click is offered once
placement may already have been delivered; inspect the screen and receipt.
If a saved landmark fails before recovery starts, restore the original view
and reuse the same continuation while it is still valid. The refusal does
not renew the original deadline. A successfully consumed continuation cannot
be used again.

For the ordinary `mode:"recover"` path, if a PoE pickup stops with
`continuation_id`, **do not observe again first**. The separate
`mode:"recover_pending"` path above always requires a new `observe`.
Call `cursor_state` with that ID as `frame_id` and the same active lease token.
This takes a fresh capture without moving or clicking. Unknown evidence is
null, not false. Dimensions require a measurable original grid. On an
ordinary observation supply `source` and `empty_reference` instead. To
verify an empty cursor with no pending pickup, center it over a known empty
block matching the source footprint, separate from `empty_reference`.
Use the original pixel grid: being over an empty-looking cell is not enough.
For `holding_item: null`, read `uncertainty_reason`. For example,
`probe_empty_reference_mismatch` means the block did not match the reference
in either view; `probe_changed_since_observation` means it matched in the
initial observation but not now. Neither identifies a highlight or proves an
item is held. `empty_reference_changed` means the reference itself is no
longer stable. A manual pickup does not create a continuation. If an item may
be held, inspect the cursor and both slots without sending input, then have the
operator resolve the item manually. Do not repeat the pickup, calibrate a held
cursor as empty, or use a visible sprite as permission to send placement.
If the item is held and the intended destination is still safe, pass the
continuation as `frame_id` with `mode="recover"`, unchanged rectangles and the same token
within 30 seconds. Omit `equipment_endpoint` and `empty_positions`; recovery
uses the stored background proof. Supplying either is rejected before the
continuation is spent. A valid recovery only attempts placement after
rechecking the sprite and original controls. Do not obtain a new observation
before using the continuation.

**Gem after an unverified drag.** Leave the Skills and inventory panels
open. With a window-bound lease, take two same-size fresh `observe` frames
with the pointer over two different, visually known-empty backpack cells.
Keep both frame IDs; use a separate observation if a pointer-only check
needs a fresh frame. Call `cursor_state` with the later `frame_id`, original
1×1 `source`, and `gem_motion` containing `first_frame_id`, both `probes`,
the recognized native-size `empty_row`, the exact original `source_copy`
and `expected_fingerprint`. For archive-only diagnostics supply
`source_art_rgb` (base64 of the original cell's central 48×48 RGB pixels).
`icon_centers` are optional frame-local
search hints, not substitutes for measured pointer motion. The original
copy and art can come from an archive after restart; their provenance is
caller-supplied, not authenticated by the server. Both observation IDs must
be newly captured under the current lease. For a same-lease source inspected
before pickup, also supply the original `source_observation_id` and
`source_inspection_id` from strict `inspect_item` at the exact centre of the
70–71 px native source cell. Omit `source_art_rgb`:
WinAct takes the central 48×48 pixels itself from the specified strict
single-item sample (up to four recent samples). A 70- or 71-pixel rounding
difference is allowed for the sample only when it leaves that exact centre
and the same 48×48 artwork unchanged. Source and probe emptiness are checked
separately on their complete native cells, not on the art crop. The sample
is separate from the input frame and applies only within the original
lease, target, capture region and foreground context.
It can survive frame expiry and scan turnover; it cannot authorize input or
extend the lifetime of any observation. If a caller also supplies artwork, it
must exactly match those pixels.
An ownerless inspection
needs the server's `tooltip_confirmed` or `repeat_copy_confirmed` result;
a single ownerless copy is not enough. Only bound evidence can return
`source_identity_verified: true`. The archived copy fingerprint alone is
reported as `archived_copy_fingerprint`, not as the held sprite's identity.
With `gem_motion.settle=true`, WinAct may resample at the same second
pointer position up to three times to confirm a delayed icon. This sends
no input and still requires the exact empty source and vacated probe.
For a main gem, a delayed icon is acceptable only on a positively empty
probe with unchanged search background, followed by two matching views.
A different item, a refilled source or a disappearing confirmed icon stops
the check; later matches cannot cancel these observations.
An empty main-gem row must match a known empty rendering, including in
the second observation. A dark socket or a later empty frame cannot
override an unrecognized row. Only calibrated glow variants are accepted.
Before pickup, call `cursor_state` with `gem_empty_row` instead of
`gem_motion` and `source`. Supply the 751×170 row rectangle in current
frame coordinates and a fresh targeted observation. WinAct checks the row
again live; it returns `target_empty: true` or `null`, and never authorizes
input. Scroll or move the panel first only if permitted, then observe again.

For one support socket in a populated row, use `cursor_state` with
`gem_support_socket: {row, socket, skill}` instead. Give the full native
751×170 row, the one-based support socket number (not counting the main
skill), and the exact displayed name of the installed skill. WinAct checks
an unchanged row, the skill name and positive unlocked-empty artwork of
that one socket; occupied siblings are allowed. Native artwork observed in
positions 1–4 is calibrated; position 5 is unverified. Locked, occupied or unknown
artwork and unreadable names do not count as empty. A peripheral redraw
outside the protected header, panel marks and socket band can trigger two
passive reads within the existing deadline. Both must match the original
row. This does not repeat a click or extend the lease. Before pickup, use
`cursor_state` with `gem_support_sockets: {row, sockets: [2, 1, 5], skill}`
to check distinct positions together. Results in `sockets` follow request
order and share the row and name checks. `keep_socket_diagnostic` requires
single-socket mode. Observe again after a scroll or layout change. Only
`target_empty: true` is a positive result; keep the socket number and skill
with the result. For a held cut support
gem, use `gem_motion.support_socket` in place of `gem_motion.empty_row`.
The two-pose and source checks still apply. For supports, `holding_item` and
`target_empty` are separate results. If the source, probes or held sprite
change during skill-name recognition, discard the earlier holding evidence
and inspect the current state before proceeding. A known compatibility glow can count
as empty only after proving motion, and only with matching row and skill.
The opening and rim must match a known empty style. For the second
socket on a two-support row, three measured phases use exact disk matches,
including the antialiased boundary. Other calibrated styles allow a
one-code-step RGB change at a single boundary sample. A changed
neighbour must still match the same positive empty style; an occupied,
closed or unknown neighbour is not allowed to change.
When a target cannot be verified, `target_reason` distinguishes an
unrecognized initial row, an incomplete row, an unverified initial socket
and a changed row on the fresh capture. OCR failures distinguish an
unavailable, unconfirmed or mismatched reading from a row change after OCR.
This does not check gem/skill
compatibility, place a gem, confirm an earlier placement or authorize a click.
Do not repeat a gesture whose delivery or result is uncertain.

**Moving cut gems on Windows**

Run `scripts/poe2_support_roundtrip.py` from a Windows checkout with WinAct
installed in the Python environment and its MCP server on localhost port
8767. The script reserves server control and runs the checkout's checked
input code locally. It does not install a new server. Use the Russian Steam
client at physical 2560×1440, window origin (0, 0). Keep Skills and Inventory
open with the whole target row visible. Leave backpack row 5 column 11
free for the cursor check and provide two free cells for motion probes.

Use the current decimal HWND and PID. The default moves the pointer to
inspect the initial state. Add `--execute` only for an intended transfer.
The following PowerShell example uses the current process and inspects
support 2 of a visible skill.

```powershell
$game = Get-Process -Name PathOfExileSteam
python scripts/poe2_support_roundtrip.py --hwnd $game.MainWindowHandle --pid $game.Id --skill "Извлечение тени" --socket 2 --bag-row 3 --column 11
```

- `--mode roundtrip` removes the gem and restores it. The defaults are
  Покров and socket 2. Specify the exact visible skill name and one-based
  support number to change the target. The driver locates the row afresh.
- `--mode remove` stops after verifying the deposit. If no row is supplied,
  it checks rows 3, 2, 4, 1 and 5 in the requested column, default 11.
- `--mode install` starts with a cut gem in an explicit `--bag-row` (1–5)
  and `--column` (1–12, default 11). For a support the driver requires a
  positive empty socket and the exact skill in the compatible list of
  the hovered gem. It does not infer compatibility from a glow.
- `--socket 0` selects the main skill. Removal requires a skill without
  attached supports. Installation requires a single verified empty row
  in view and the gem title matching `--skill`.
- Add `--checkpoint PATH` to a support removal or round trip to create a
  new local receipt after verifying the deposit. It records target details
  and image digests. To finish from that deposit, use the same game process,
  skill, socket and inventory cell with `--mode roundtrip --resume
  --checkpoint PATH --execute`. The script checks the current deposit,
  neighbors, tooltip and empty socket before pickup. It never resumes
  from an unknown cursor state.

The driver uses strict input, a fresh lease check per press and matching
tooltip glyphs including the rank. It checks held art at two locations,
the vacated source, the final socket and the cursor. A refusal can leave
the gem in the inventory or on the pointer. Inspect the live state before
further input. There is no automatic retry or rollback. Unknown artwork,
obscured evidence and ambiguous text can prevent a transfer. Tests of
socket contents do not establish that skill assignments or spirit
reservations are unchanged. Uncut gems, currency and replacement of
occupied sockets are outside this workflow.
A successful
confirmation of an already completed
equipment move reports `already_completed: true` and sends no placement click.

A stationary sprite, mismatched cursor offsets, a nonempty source, or an
unverified background leaves holding unknown. A recognized held gem does
not prove the destination is empty. For a skill gem, without the requested
known empty row `holding_item` stays null even if `sprite_following` is true.
Unrecognized layouts fail closed. Even with
both proofs, `transfer_authorized` is always false: do not use this
diagnostic as permission to click, place, or replay pickup.

For already-held 2×1 or 2×2 equipment with no pending transfer,
`cursor_state` accepts `equipment_cursor_motion` plus `source`. Take two
fresh `observe` frames under the same window-bound lease with Character
and Inventory visible, at the centers of two separate native backpack
footprints of the same size. The original footprint must be an empty
backpack area or a supported empty equipment slot (Belt or Helm).
Pass the first ID, the two probe rectangles in order, the native grid
edges, `identity` (visible character name and label rectangle), and
`source_art_rgb` (base64 of the complete archived source crop, in RGB
without image headers). The second probe is the proposed storage footprint;
its background is checked while uncovered in the first pose and its current
highlight is reported separately as `placement_preview`. This is not a
vacancy claim under obscured pixels. Even on success, archived art does not
verify the exact item and `transfer_authorized` is false. No old recovery
record is created or revived.

For a **separate read-only cursor check**, an operator can calibrate the same
position without using a sample from a different cell. Never use this with a
pending pickup or to recover or retry a move.

1. Under the same active lease, with the pointer **outside the panel**, take
   an ordinary `observe`. A human must confirm that the cursor holds nothing
   and that the probe and its surroundings are empty and unobscured. Do not
   infer this from matching snapshots or fill in the confirmation automatically.
2. Call `cursor_state` with that `frame_id`, the lease token and
   `calibrate_empty: {panel, probe, panel_guard, operator_confirmed_empty: true}`.
   Rectangles are in original frame pixels. `panel` must contain the full
   stable visible panel with identifying `panel_guard` (active tab or distinct
   fixed heading) and the empty area centred on `probe.center`, twice its
   width and height. That clearance must not overlap the guard. The server
   checks visibility and a second exact capture before issuing a calibration.
3. Manually move only the pointer to the exact centre of `probe`. No buttons,
   keys, scroll, window or panel switches between steps. Take another ordinary
   `observe` with the same capture rectangle. Within the original frame's
   lifetime and no more than 30 seconds, pass the new frame, same lease and
   `verify_empty: {calibration_id, operator_confirmed_pointer_only: true}`.
   Do not include `source` or `empty_reference` in either calibration call.
4. `holding_item: false` with `evidence: "operator_confirmed_same_position"`
   means the human-confirmed state and exact panel pixels remained consistent.
   This is conditional on the human confirmations: pixels alone do not
   establish an empty cursor. It returns no permission to transfer an item
   or bypass the old source, destination, cursor or continuation checks.
   Any error or `null` is a stop. Both frames must be captured under the
   same uninterrupted lease; renewing that lease is fine. The lease owner's
   first verification attempt spends the calibration even if the frame is
   stale or another check refuses it.

`execute_inventory_plan` defaults to `dry_run=true`. Supply a fresh `frame_id`,
token, grid, complete footprints and `sort_items` with verified fingerprints,
empty cells, a known-empty cell reference and a stable guard outside the grid.
Use `dry_run=false` only after reviewing the plan. This can replace the
clipboard and move items. Cancel with `operation_cancel` and the initial
frame ID. Inspect `inventory_move_journal` and resolve any held item first.
Resume with the original inputs, `resume_id` and a fresh frame. Changes by
another player are a reason to stop, not permission to replay a step.

For visual cursor verification add `cursor_probe`, a separate empty rectangle
matching the source size. Keep it identical for `pick`
and `place`. The pointer moves there to check the carried icon after pickup
and the empty background after placement or drag. Require `cursor_verified`
and `cursor_state` (`item` or `empty` respectively). Without this probe the
cursor contents are `unknown`. If the client does not render the icon in the
capture, do not infer that a pickup succeeded.

Use `grid_scan` on an unused `observe` frame to read a cell-aligned grid.
Pass just `frame_id` to detect a visible 12×12 or 24×24 lattice. Repeat on
each new frame after a resize, DPI, panel or UI scale change. No previous
fit is reused. `grid` feeds `plan_inventory`; `cell_width` and `cell_height`
are average pitches. Use `x_edges`, `y_edges` and row-major `cell_centers`
for actual frame pixels. Centers are not evidence of occupancy. Select only
the centers you intend to inspect; multiple cells can represent one item.
If detection fails or is ambiguous, observe one complete grid including
its rim, or supply exact outer `region` and `size` manually. With no
`region`, `size` checks the detected layout rather than forcing a fit.

For a 12×5 character inventory, supply its outer `region`, `size=12` and
`rows=5`. This rectangular map is for reading, not a square sort plan.
`empty_reference` enables a row-major `occupancy` map. On a 12×5 backpack
without `outline_rgb`, `occupancy_estimated=true` means interior contrast
is used to separate icons from textured backgrounds. Weak evidence stays
`unknown`. Estimates never add entries to `empty_cells` or authorize moves.

Set `track_changes=true` to start a snapshot. On a new frame pass the same
geometry and `since_id` from the previous `snapshot_id`. Keep the newest ID
(up to four snapshots, 120 seconds). `changed_cells` includes cleared cells;
send just `changed_points` to `inspect_many` if nonempty. These points omit
known empty cells but include unknown ones. Pixel changes can include hover
effects; identical icons do not establish item identity. Always recheck the
tab and item before moving. No scan or move replays automatically.

For footprint detection supply both a known-empty cell as
`empty_reference` and an observed item border `outline_rgb`. It requires
complete inside borders (±4 per channel), not just similar icons. Check
`unknown_cells`; animated or irregular borders can remain unresolved. No
input is sent. Pass the returned `points` to `inspect_many` before the frame
expires. Observe again after changes; never act on an old grid.

The following tools analyze **caller-supplied evidence**. They do not sample
the screen, read the clipboard, move items or require a lease.

- `plan_inventory` (`inventory`): give `grid` with `size` 12 or 24 and
  `left`, `top`, `width`, `height` in frame pixels. Give `footprints` with
  distinct instance IDs (`id`), 1-based `column` and `row`, and cell `width`
  and `height`. Each gets one scan target even if it covers several cells.
  `empty_cells` lists confirmed free positions. Optional `requests` use new
  IDs and cell dimensions. Inspect `placements`, `unplaced` and `unknown_cells`.
  For sorting, instead of `requests`, supply one `sort_items` entry per
  footprint, e.g. `{"id":"a","item_class":"Boots","required_level":32}`.
  Set `dry_run=true` (the only supported mode). Class order is case-insensitive,
  then required level ascending (missing or `null` first), never item level.
  Pass `fingerprint` per item to check duplicate counts in `sort.conservation`.
  Use distinct IDs even for identical copies. The check covers the projected
  layout in this one tab, not a second live observation.
  Read `sort.targets` and `sort.moves` in order, including temporary moves.
  The planner tries to reduce moves, not guarantee a global minimum. No
  rotation or automatic transfer. Discard the plan after unexpected reflow.
- `compare_items` (`poe2`): supply two complete supported item copies as
  `before` and `after`, not just their names. A match does not prove instance
  identity. Reported charge differences are distinct from stable properties.
- `compare_loadouts` (`poe2`): provide `before` and `after` observations of
  equipment, the backpack, return space, cursor and character statistics.
  Check exchange evidence separately from changes in each set. Unknown
  evidence does not authorize another move. Never include unrelated clipboard
  text, chat or credentials in arguments.

Move results show the source and destination crops side by side and report
`operation_id`, `last_confirmed_step`, expected and observed pixels. Final success
requires an empty source and an exact visual match at the destination. This
cannot distinguish visually identical items or prove what is held on a custom
cursor (`cursor_state: unknown`). Hover highlights, tooltips, nonuniform empty
slots and animations inside a checked area can cause conservative refusals.
After a disconnect, changed focus, mouse movement or timeout, inspect the
screen and cursor before deciding how to recover. There is no automatic resume.
A failed checked call stops `batch` even with `stop_on_error=false`; a successful
pickup also ends the batch. Release the lease when finished.

## Check the connection with the Python MCP SDK

Run this with the same virtual environment used for the install. The `mcp`
dependency is already present. It initializes a real MCP session, lists tools and
calls a diagnostic tool; it does not send desktop input.

```python
import asyncio

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client


async def main():
    async with streamable_http_client("http://127.0.0.1:8767/mcp") as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            print([tool.name for tool in tools.tools])
            result = await session.call_tool("server_info", {})
            print(result.structuredContent)


asyncio.run(main())
```

A raw HTTP request to `/mcp` is not a substitute for the MCP initialization
sequence. For a GUI client, choose its HTTP MCP connection option and provide the
URL. A client that spawns subprocesses can use the stdio configuration above.

## A first supervised desktop workflow

Use a harmless empty editor window for the first input test. The table shows MCP
tool arguments, not shell commands. Replace window handles and coordinates with
values from fresh observations; they are not portable between sessions.

| Step | Tool | What to provide or inspect |
| --- | --- | --- |
| Inspect capabilities | `server_info` | Read backend availability and source identity. |
| Find the target | `window_list` | Filter by application/title when useful; note the returned `hwnd`. |
| Inspect its UI | `uia_snapshot`, `screenshot` | Inspect accessibility bounds or a fresh image. |
| Obtain control | `control_lease_acquire` | For example `{"owner": "example-client", "ttl_ms": 60000}`; retain the returned token privately. |
| Focus | `window_activate` | The observed `hwnd`, then check `active_window`. |
| Act | `click` or `type_text` | Pass the acquired `control_lease_token` and bind to the observed `hwnd`; clicks require explicit `x`/`y` with a handle. Use `force=true` when policy requires it. |
| Observe the result | `screenshot`, `uia_snapshot`, `active_window` | Check the intended application outcome, not just a successful delivery receipt. |
| Clean up | `stop_all_input` | Inspect release errors if reported. |
| Release control | `control_lease_release` | Supply the acquired token. |

Input must be enabled in configuration before this workflow. The lease is a
coordination mechanism inside one server, not authentication of separate local
users. Obtain/refresh it before expiry; expired or refused control is not a reason
to disable the guard. The acquire response includes `data.lease.token`. Pass that value as
`control_lease_token` to `click`, `drag`, `type_text`, `hotkey`, `scroll`, `tap`,
`mouse_move_relative` and `key_down`. Cleanup calls retain their existing
release behavior. An owner label alone never authorizes input; `force=true`
does not bypass a required lease. A `batch` input step needs the same token
in that step's arguments.

Batch executes only the handlers registered in that app. Nested batch calls are
refused, and policy/lease/target refusals stop the batch even when ordinary errors
may continue. Each action retains its own policy and delivery checks. Batch
children use the same SDK argument validation as direct MCP calls. Invalid later
steps retain receipts for earlier completed actions. These receipts do not make
a partially completed batch safe to replay.

Batch responses retain bounded metadata, with a 4 KiB projection budget per
child and 64 KiB across all children. Images, file bodies, process output and
task text are omitted before aggregation; use direct calls for permitted full
results. `metadata_truncated` reports a projection limit. Compact mode preserves
failure codes and the same mandatory-stop behavior. A busy or unreleased control
lease is a failure, even if the original child envelope was otherwise successful.

For a handle-bound click, coordinates are signed physical pixels in the Windows
virtual desktop. Do not feed resized-image or logical-DPI coordinates directly to
`click`. Use the capture's origin, dimensions and display metadata; refresh the
observation after moving windows or changing monitor/DPI layout.

## What the response proves

| Result or field | Meaning and next action |
| --- | --- |
| `delivery_completed=true` | The delivery callback returned. It does not establish that the application accepted input or finished a task. |
| `COMPLETED` | The configured checks completed; assess what that particular check measures. Pixel change alone does not prove semantic success. |
| `UNVERIFIED` / `verification_inconclusive` | Available observation cannot establish the result. Observe before deciding whether to act again. |
| `verification_failed` | An explicit requested postcondition was not met. Input may already have been delivered. |
| `TARGET_MISMATCH` / `control_lease_required` | A target/control prerequisite failed. Refresh the target or acquire control before another attempt. |
| `released_with_errors` / `not_released` | Cleanup was incomplete. Inspect `input_status` and resolve it before handing off control. |

Read both the outer envelope and the operation's data. An outer `ok` is not a
universal guarantee that the application operation succeeded. The engine does
bounded observation after actions; it does not automatically repeat a mutation
because a visual check was inconclusive.

## Files, OCR and extensions

File reads and saved outputs need their respective allowed roots. Add only the
physical directories needed for the workflow; the [configuration reference](configuration.md)
explains containment and limits. Captured screen/UIA text and allowed data are
visible to the MCP client and potentially its model provider.

OCR needs `.[windows,ocr]` plus a separately installed Tesseract executable. The
native sidecar needs its own build and configured path. The UFO extension requires
an injected adapter; enabling it is not a ready-made remote agent connection.
See [extensions](extensions/index.md).

The signed installer and UAC broker are advanced deployment paths. They are not
prerequisites for ordinary non-elevated desktop use. See
[troubleshooting](troubleshooting.md) when an operation is refused.
