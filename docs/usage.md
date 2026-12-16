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

`full` preserves the existing 51-tool default and flat arguments. Use it
with extensions when you need multiple games or a text-only client.
`desktop` contains 25 existing observation, window, input, control and batch
tools plus `tool_help`. `observe` exposes only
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

Choose one profile at startup. `--tool-profile poe2` selects the checked,
inventory and PoE 2 tools plus focus, lease, cleanup and tap controls (27 tools).
`--tool-profile wow` selects WoW and basic controls (20).
`--tool-profile diagnostics` exposes nine read-only status and diagnostic tools,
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
start a second instance manually. This exposes the nine observe tools plus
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
   overlapping content. Use the smallest useful region. Only the most recent
   frame per app is usable, for 30 seconds. No frame is written to disk.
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
their labelled place. A tooltip covering the guard or next point can stop the
scan. Include space above, below and on both sides of the pointer. A stable
dark card with a bright header and a distinct lower edge can be detected
even when translucent. This is visual evidence, not OCR.

For text, use `inspect_many` with `poe2` instead. Each point overwrites the
clipboard via Ctrl+C. The server checks revision, owner and format before
returning a summary. `no_update` does **not** prove an empty slot. Set
`capture_tooltips=true` for both observations; read `status` and `image_status`
separately. The scan timeout applies per observation; the original frame and
lease still expire. Use smaller groups on a slow interface.

Direct PoE 2 `inspect_item` and `inspect_many` calls return parsed English or
Russian items in `item`. Check `owner_verified` before trusting the source.
A fresh copy with a stable NULL owner is accepted within one second of Ctrl+C
if the game, cursor, guard and revision stay consistent. It has
`owner_verified=false`, `effect_verified=false` and `owner_unverified` in
`text_status` (single) or `status` (scan). It never yields a raw `text_ref`.
Another application could have supplied the text. Do not use an unverified
item as authorization to move or exchange items.

Require a matching PID with `allow_ownerless=false` for one call or
`require_clipboard_owner=true` in `[poe2]` for the server. A client cannot
relax server policy. `batch` always requires a matching PID. In strict mode,
or when owner lookup fails, the tools can return a tooltip instead of text
without repeating Ctrl+C. Check `clipboard_owner_unavailable` and
`image_status` separately. A known foreign owner stops the operation.

Use a small, stationary `guard` inside the observed window, not the whole
screen. A change in the guard or the target patch stops input with
`guard_changed` and a `TARGET_MISMATCH` receipt. Observe again before acting.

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
| `inspect_item` | `x`, `y` over an item in a supported Path of Exile client. Hover and send Ctrl+C once. The clipboard is overwritten, not saved or restored. Identical copies are valid with a new sequence number. Check `item` and `owner_verified`; strict mode requires a matching PID for text. |
| `move_verified` | `source`, `destination`, `empty_reference` and `mode`. Mark complete, same-sized, disjoint footprints and an independent known-empty reference, all outside the guard. The destination must match the reference exactly. `drag` sends one drag. `pick` clicks once and verifies both slots look empty. Independently check the held item before requesting `place` with the returned `continuation_id` as `frame_id`, unchanged rectangles and the same lease. Never place if uncertain. |

Use `grid_scan` on an unused `observe` frame to read a cell-aligned grid.
Supply `size` (12 or 24), the exact outer `region`, a known-empty cell as
`empty_reference` and an observed item border `outline_rgb`. It requires
complete inside borders (±4 per channel), not just similar icons. Check
`unknown_cells`; animated or irregular borders can remain unresolved. No
input is sent. Pass up to 20 returned `points` to a scan before the frame
expires. Observe again after changes; never act on an old grid.

The following tools analyze **caller-supplied evidence**. They do not sample
the screen, read the clipboard, move items or require a lease.

- `plan_inventory` (`inventory`): give `grid` with `size` 12 or 24 and
  `left`, `top`, `width`, `height` in frame pixels. Give `footprints` with
  distinct instance IDs (`id`), 1-based `column` and `row`, and cell `width`
  and `height`. Each gets one scan target even if it covers several cells.
  `empty_cells` lists confirmed free positions. Optional `requests` use new
  IDs and cell dimensions. Inspect `placements`, `unplaced` and `unknown_cells`.
  First fit is not an optimal layout. Discard the plan after any reflow.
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
