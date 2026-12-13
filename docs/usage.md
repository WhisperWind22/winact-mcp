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

`full` preserves the existing 51-tool default. `desktop` contains 25 existing
observation, window, input, control and batch tools. `observe` exposes only
`server_info`, `screen_info`, `screenshot`, `uia_snapshot`, `window_list`,
`active_window`, `hit_test`, `input_status` and `control_lease_status`.
Tool selection also restricts batch dispatch. Profiles do not grant permissions
or make a read/screenshot private from the client.

The production CLI's `full`/`desktop` processes reserve desktop ownership for
their lifetime; stop an existing controlling server before starting another.
`observe` does not acquire this reservation. This gate coordinates cooperating
CLI servers; it does not prevent manual input, unrelated software or arbitrary
embedded runtimes from acting. Per-action control leases are still required.

`--doctor` prints a bounded prerequisite report; `--doctor --json` produces JSON.
It checks installation/configuration without composing GUI backends or proving
that capture, UIA, input, ownership or cleanup works on the current desktop.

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
