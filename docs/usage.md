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

The production CLI's `full`, `desktop`, `wow` and `poe2` processes reserve desktop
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
`session_metrics(operation_id, control_lease_token)` retrieves omitted
action diagnostics under the original active lease for up to five minutes
(last 64). For scan rows use `operation_results`.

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
accuracy. Run native acceptance separately with permission.

### Capture and visual conditions

Use `observe(capture_mode="id_only")` for an untransmitted, guarded frame.
For `delta`, provide the baseline frame ID, padding and region limit in
`options`. Ignore regions affect comparison, not input guards. `overview`
is for inspection only: use the original pixel coordinates, not preview
coordinates. Request the original PNG with `options.original_ref` and the
same `hwnd`. Historical images never refresh authorization.

On a checked action request `return_frame: true`, optional window-relative
`return_regions` with unique IDs, and `settle_ms`. Set `id_only: true` when
pixels are unnecessary. Use the new `frame_id` once; check `input_sent`,
`effect_verified` and `result_frame_status` separately.

`read_regions` requires a foreground `hwnd`, lease token and `regions`.
Supply a named region such as `poe2.inventory.gold`, or a rectangle with an
`id` and `kind` (`text`, `number`, `fraction`, `percent`). Unknown values
are not zero. OCR confidence measures repeatability, not a probability.
`wait_for_state` checks text, number, visual samples or stability without input.
For `action_sequence`, use `check_state` to verify the panel first, then
`when` for the expected starting state and `verify_state` for the desired
result. `skip_if_satisfied: true` prevents toggling an already correct
control. Use at least two distinct positive samples per visual state.
Keep purchases, currency spending and irreversible confirmations separate.

### Scan recovery and character analysis

`hover_scan` supports selective `retry_only` with a fresh observation and
the returned `resume_id`. Inspect individual references before retrying.
`auto_lease: true` allows an active scan to extend and then release its
lease; fetch any required live-only details before relinquishing control
by using manual lease management instead.

History is disabled by default. Under `[scan_results]` set `directory` to
a private absolute path below LocalAppData, `retention_seconds` to 1–2592000
and `regions` to a map from executable basename to a list of window-relative
rectangles. Permit only inspection areas, never chat or account fields.
Use `operation_results(operation_id=...)` for retained data; `export_json`
adds a checksummed JSON export. Historical observations do not authorize input.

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

The PoE 2 extension also provides `poe2_character_snapshot`,
`poe2_skills_snapshot`, `poe2_passive_snapshot` and `poe2_try_equipment`.
Supply layouts calibrated to a fresh frame and a stable guard. Inspect
the full layout schema before use. Weapon-set checks can switch sets;
skill pages may scroll and passive inspection may hover. A planned node
is not evidence of allocation. Equipment trials require explicit
`confirm_try_on`; a successful trial can leave the new item equipped.
Never attempt a second move when cursor or item evidence is uncertain.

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

Call `tool_help` with `{"name":"inspect_many"}` for that tool's full schema,
defaults and option example. Normally send just `frame_id`, `points`, `guard`
and `control_lease_token`. To also request images, add
`"options":{"capture_tooltips":true,"columns":2}`. Optional settings listed
inside `options` are not accepted at the top level. Never put targets, guards
or lease tokens in `options`. The same rule applies inside desktop batch steps.
For persistent inspection defaults see [configuration](configuration.md).

In compact PoE 2, `inspect_many` returns summaries. Use `operation_results`
with the original `frame_id` and same active `control_lease_token` for full
parsed rows and the action receipt. Follow `next_offset` for pages of five.
`inspect_item` keeps properties in its initial result; the same lookup returns
its detailed receipt. Only the last inspection or scan is retained for up to
60 seconds on that server. No lookup resends Ctrl+C. An unverified item
never gains a raw text reference.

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
are still required. There are no general semantic mutation tools yet. Ordinary
`click` remains coordinate based, and semantic references cannot be passed to
it. Requested names and values are visible to your client/model provider;
see the [reference and privacy contract](semantic-uia-contract.md).

## Check the connection without a script

Register `http://127.0.0.1:8767/mcp` as a Streamable HTTP server in the
client. For a remote desktop, arrange a trusted loopback tunnel separately.
Run `winact-mcp --check-connection --json` on the client machine. This probes
TCP, MCP initialization, `server_info` and tool discovery, not the client's
registration. It does not capture a desktop. Use `--port` for another local
port. Check `initialize` for the negotiated protocol and server wrapper;
use `server_info.data.server_version` and `build_identity` for WinAct.
After restarting the client, check that it lists the tools and, only on an
authorized desktop, try `server_info`, `active_window`, then `screenshot`
with an explicit region. A successful probe alone does not verify capture.

## Checked operations

Start the `full` server with `--extension checked` and region capture (`mss`).
This adds general observation, checked input and recovery tools. Select additional capabilities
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
2. Work in original image pixels, origin `(0,0)`. Rectangles are
   `{left, top, width, height}`. For a resized preview, map x to
   `floor((x + 0.5) * original_width / displayed_width)` and likewise for y.
   Do not add the returned screen origin for checked calls. Choose a `guard`
   covering the active tab or another stable, distinguishing panel marker.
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

`act_checked` supports `button` (`left`, `right`, `middle`) and `shift`,
`ctrl`, `alt` flags. Modified clicks are a single native batch. The following
direct tools also require `frame_id` and `control_lease_token`; `guard` is
optional for them. Set `return_frame=true` to obtain a new `data.frame_id`
and a screenshot in the original region. `compact=true` omits the image.
A delivered gesture alone does not prove a change in the application.

- `scroll_checked`: `x`, `y`, `direction` (`up`, `down`, `left`, `right`),
  `steps` (1–30), `interval_ms` (0–1000), optional `ctrl` and `shift`.
- `keypress_checked`: `key` uses the physical scan code, independent of layout.
  `modifiers` can include `ctrl`, `shift`, `alt`. `duration_ms` defaults to 60.
- `type_text_checked`: focus a field first. `text` is one line. `clear_first`
  selects existing text. `method="unicode"` is the default. `"clipboard"`
  overwrites the clipboard and pastes without checking its owner; set `force`
  only if authorized by clipboard policy. Neither method submits the field.
- `drag_checked`: `start` and `end` are `{x,y}` objects, with optional `button`
  and `duration_ms` (default 400). Use `move_verified` for inventory items.
- `action_sequence`: supply `actions` with 1–12 typed steps, for example
  `[{"type":"keypress","key":"g"},{"type":"wait","ms":250}]`. Types:
  `click`, `wait`, `scroll`, `keypress`, `type_text`, `drag`. Use original
  coordinates throughout. Delays and holds total at most 15 seconds.
  `stop_on_error=false` permits continuing past an unmet `effect` only when
  `require_effect` is false. Never continue after target loss. No combat.

`duration_ms` controls each keypress (default 60) and click (default 0,
atomic; positive holds use separate down/up events), from 0 to 5000.
For `act_checked` and each sequence input step, `effect_space="window"`
measures the result rectangle from the same window's top left, even outside
the observed crop. Input coordinates remain crop-relative. The default is
`"frame"`. Use `timeout_ms` (0–5000) on individual steps to override the
call's timeout. A step waits for its own change before proceeding.

Use `require_effect=true` to reject a sequence with missing checks before
sending input, and to stop on the first timeout even with `stop_on_error=false`.
For example, after observing a small crop, a step can be
`{"type":"keypress","key":"i","duration_ms":90,"effect_space":"window","effect":{"left":1800,"top":70,"width":120,"height":30},"timeout_ms":1800}`.
Choose coordinates for the actual layout. A `COMPLETED` delivery receipt
alone never confirms the GUI outcome; check each step's `confirmation` and
`effect_verified`. An animated region can change for unrelated reasons.

Checked gestures, `inspect_item`, `inspect_many` and `hover_scan` accept
top-level `guard_mode`. Always use a fresh frame.

- `strict` (default): require the original guard and target pixels, plus
  the original effect region before clicking. Use for irreversible actions.
- `relaxed`: report changed pixels in `warnings` instead of stopping.
  `hover_scan` still requires an unchanged explicit guard.
- `off`: skip guard and target pixel checks. A different control in the same
  window could receive the input. Use only when that risk is acceptable.

Neither weaker mode relocates coordinates. Both check the
foreground window, process, geometry, hit, cursor, bounds and lease. Clicks
still verify `effect` against the last pre-click capture. A changed image
does not prove which panel opened. Verified inventory moves remain strict.

For a **read-only comparison**, call `observe_regions` with the exact foreground
`hwnd` and a list such as `regions: [{"id":"left","left":10,"top":40,"width":80,"height":60},{"id":"right","left":310,"top":40,"width":80,"height":60}]`.
Use 1–16 unique IDs and window-relative physical pixels. The server captures
the bounding rectangle once but returns only the named crops, stacked vertically
with black padding. Each `sheet` rectangle addresses the returned PNG; `origin`
is its signed screen position. The shared `capture_id` cannot be used for input
and does not replace an existing `observe` frame. Overlapping windows can appear
inside requested crops.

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
With `strict`, a checkpoint survives lease replacement on this server for 60 seconds
unless replaced. Acquire a new lease and observe again; the window, guards,
owner policy and requested cell patches must match. Treat `resume_id` as
private. Use `confirmed_indices` and matching `confirmed_refs` after a
validated resume. This does not restore earlier receipts or screenshots.
Use `compact=true` (`options.compact` in the PoE 2 profile) to omit raw text
and images. Request up to twenty full copies together with `operation_results`
using the current page's frame ID, active token and `refs` array.

`processed`, `confirmed`, `unconfirmed` and `failed` count this page.
`retry_indices` lists pending absolute indices across pages. To revisit just
these points use `retry_only=true` with `resume_id`. `start_index` alone
starts a separate scan without validating an earlier layout. After a hard
stop check the receipt before continuing: the unfinished point may already
have received Ctrl+C. Never replay a lost call blindly.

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
  the item. Missing or unreadable OCR does not veto two matching copies.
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
the latest scan only, `operation_results` accepts the same ID and token plus
an optional `offset` (five rows per page) or `ref` from `text_ref` or
`image_ref`. Results expire 60 seconds after completion or when replaced;
image crops share a 16 MiB limit. These four tools are direct calls, not
`batch` children. Results and validated item copies can be private.

For a map, `pan_checked` takes `start` and `end` as `[x,y]`, the same frame,
guard and token, and `landmarks`: two non-overlapping textured rectangles
outside the guard. Read `dx` and `dy` from the verified result, not the
requested gesture. Only use the new frame if the observed displacement is
unambiguous, nonzero and consistent across both landmarks.

### Gaming inventory tools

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

If a PoE 2 move reports `guard_changed`, read `transfer_stage`,
`suspected_reason` and `input_sent` separately. A refusal during source
description or recheck can occur after the pointer moved or the clipboard
changed, even when no pickup click was sent. Verify the slots on a new
observation if there is no continuation; do not retry the old frame or
switch to `drag` as a fallback. Choose a stationary guard on the intended
panel that does not overlap any footprint, tooltip or hover highlight.

If a PoE pickup stops with `continuation_id`, **do not observe again first**.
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
longer stable. Do not move an item while the cursor state is unknown.
If the item is held and the intended destination is still safe, pass the
continuation as `frame_id` with `mode="recover"`, unchanged rectangles and the same token
within 30 seconds. This only attempts placement after rechecking the sprite
and original controls. A new observation invalidates the continuation.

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
