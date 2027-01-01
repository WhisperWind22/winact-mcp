# WinAct configuration reference

This file documents the runtime configuration that the current code reads. All examples are placeholders. Put real operator values in environment variables or an external config file outside the repository.

## Precedence

`RuntimeConfig.from_sources()` resolves values in this order where an environment override exists:

1. CLI arguments for `--host`, `--port`, and `--config`.
2. Documented environment variables.
3. TOML values from the selected config file.
4. Runtime defaults.

Omitted CLI bind flags do not override environment or TOML settings. The CLI
resolves configuration once and uses those same values for its listeners.
Single-transport serving defaults to port `8767` for either transport;
`--serve-dual` defaults to HTTP `8767` and SSE `8766`. An explicit
`[runtime].sse_port` selects the SSE listener port. For single-transport serving,
an explicit `--port` overrides the selected transport's port; in dual mode,
`--port` overrides HTTP and `--sse-port` overrides SSE.

The default config filename is `config.local.toml` in the current working directory. For private values, prefer `--config /path/outside/repo/config.local.toml` so the file is outside Git.

## Action failure journal

On Windows the same configured journal records `foreground_transition` only
when a known Path of Exile 2 process was the previous or current foreground,
including when the other window cannot be resolved. Records contain the hook's
receipt time in UTC, its Windows event tick, PID, executable basename and
visibility (sampled when resolved), not window titles, command lines or pixels.
A `null` side is unknown. `lost_events` counts a gap in the bounded queue when
subsequent evidence can establish a transition involving the game. The previous
window is unknown across a gap. `winact_verified_focus` is present only as a
non-null value when the hook matched a single callback during a successful
WinAct activation attempt; other transitions do not identify a cause.

When `[diagnostics].dir` is configured, registered tool handlers on Streamable
HTTP and SSE record refusals, exceptions and uncertain outcomes. A response
with `status: ok` can still be logged as a failure, for example when a cursor
observation is inconclusive or input was sent but its effect was not verified.
An ultimately successful equipment move or cursor observation that settles
after extra captures records one success with `visual_settled` and
`visual_settle_reads`; ordinary successes do not write to disk. The journal is
not an HTTP access log: it does not capture malformed protocol traffic or
requests rejected before the registered handler runs.

The existing directory contains `winact-mcp.jsonl` and, after rotation,
`winact-mcp.jsonl.1` (up to 1 MiB each). The writer does not create the
directory. Events carry UTC time, version, packaged source SHA-256 when
available, tool name, outer status, a fixed error code and any allowlisted
stage, delivery, verification or recovery evidence. Equipment placement
refusals are grouped by an allowlisted `placement_reason` when known;
`placement_input_sent` is separate from the original pickup. Delivery accounting is
not proof of native input acceptance or of a verified effect. A log entry is
not permission to retry input. No tool arguments, typed or clipboard text,
credentials, names, paths, images or arbitrary error details are retained.

`diagnostics_log_status.writer` reports disabled, not checked, ready or
unavailable. “Not checked” includes enabled configurations with no recorded
outcomes yet. A logging failure does not change the tool result.
`diagnostics_metrics` counts retained log records, not all calls.

### Compare failures before and after a fix

On an installed Windows desktop, the configuration file is
`%ProgramData%\WinAct\config\config.local.toml`. The log path is the configured
`[diagnostics].dir` joined with `winact-mcp.jsonl`; it is not the service's
`server.log`. In PowerShell, using Python 3.11+ in a checkout with WinAct
installed, resolve the directory without dumping the configuration:

```powershell
$cfg = Join-Path $env:ProgramData 'WinAct\config\config.local.toml'
$journal = python -c "import sys,tomllib; print(tomllib.load(open(sys.argv[1], 'rb'))['diagnostics']['dir'])" $cfg
Join-Path $journal 'winact-mcp.jsonl'
```

Run from the checkout root. Use the actual UTC cutover and the **source**
SHA-256 from each build's `server_info.data.build_identity.source_sha256` (not
the executable or bundle hash). The example uses non-overlapping equal
windows and abbreviated source digests:

```powershell
python scripts/summarize_action_failures.py --directory "$journal" --since 2026-12-28T00:00:00Z --until 2026-12-29T00:00:00Z --build aaaaaaaa --json > before.json
python scripts/summarize_action_failures.py --directory "$journal" --since 2026-12-29T00:00:00Z --until 2026-12-30T00:00:00Z --build bbbbbbbb --json > after.json
```

For offline analysis, copy both files into a protected local directory and
pass that directory instead. Omit `--json` for a terminal summary. `--version`
filters by exact product version; use `--build` to distinguish builds with the
same version. Compare the same tool/code/stage/reason signature, its count
and `partial_delivery`, and check `settled_successes` separately.

The report reads only the current file and one backup, and deduplicates action
IDs if they appear in both. Check `sources` and `coverage` before comparing:
older rows may have no timestamp/build, unreadable files and malformed rows
are reported, and rows without the requested time or build cannot match those
filters. Counts are not failure rates; total calls are not in this log.
Records older than the retained files are not recoverable. The reader retries
if it detects a rotation during collection. If it cannot confirm the file
pair, it marks `snapshot` as `incomplete` and exits nonzero. Do not compare
that report as a complete window. For an exact retained snapshot, copy the
file pair when the journal is idle.

## Input targets and verification

With the default `require_control_lease=true`, acquire a lease and pass its
`data.lease.token` as `control_lease_token` to each ordinary input mutation.
The optional token argument is supported by `click`, `drag`, `type_text`,
`hotkey`, `scroll`, `tap`, `mouse_move_relative` and the existing `key_down`
interface. Missing, incorrect or expired tokens refuse delivery, including
when `force=true`. Tokens are not included in action diagnostics.

Use a recently observed window handle for `click(hwnd=...)` and
`type_text(hwnd=...)` when multiple windows of the same application are open.
The handle must be a positive integer and match the observed child or root
window. The tools recheck this binding before each backend action in a compound
operation, including each repeated click and each `clear_first` step. Missing or
mismatched observations refuse further input even if `force=true`;
process or title matching cannot substitute for an explicit handle. `click`
with a handle requires both physical `x` and `y` coordinates. Without a handle,
the existing coordinate-less click behavior remains available. The tools do not
activate a different window implicitly; observe/activate it separately and then
check the target again. A handle identifies a current window, not a persistent
browser-profile identity across window destruction/recreation.

`verification_failed` reports a failed postcondition and can follow successful
input delivery. Check the current UI before deciding what to do next. The
engine reports `delivery_attempted` and `delivery_completed` as backend-boundary
evidence, and optional reported input counts separately; neither guarantees
application success. `UNVERIFIED` means the available observation cannot prove
the result. Input mutations are not automatically repeated after failed or
unknown verification. For a semantic visual expectation, supply an appropriate
verification region and color/template condition; a small local pixel change
only establishes that pixels changed.

For `launch_app`, `delivery_completed=true` means the backend call returned;
it does not prove that the application or a requested browser profile is ready.
The current runtime returns `UNVERIFIED` with `launched=null` when it cannot
observe that postcondition. Inspect the application before considering another
launch; process creation may hand off to an already running browser.

Window-state observation uses pywin32's `GetWindowPlacement` for the current
maximized state. After `window_close`, the verified path observes the target for
up to 500 ms at intervals of at most 50 ms, because a posted `WM_CLOSE` may be
processed later. It stops as soon as disappearance is observed and sends the
close command only once. An observed surviving window is a verification failure;
unavailable final evidence remains `UNVERIFIED`. Inspect the UI before deciding
whether another action is needed, including when a close confirmation dialog appears.

Config files are decoded as UTF-8. A UTF-8 BOM, including the form commonly
written by Windows PowerShell, is accepted. Missing, unreadable, or malformed
files resolve to an empty configuration, so runtime defaults and file/output
gates remain fail-closed.

## CLI

```bash
winact-mcp --serve \
  --transport streamable-http \
  --host 127.0.0.1 \
  --port 8767 \
  --config /path/outside/repo/config.local.toml \
  --extension wow
```

| Flag | Values | Notes |
| --- | --- | --- |
| `--serve` | boolean | Starts the MCP server. Without it the CLI exits after parsing metadata flags. |
| `--transport` | `streamable-http`, `sse`, `stdio` | HTTP remains the default; stdio is a client-owned subprocess. |
| `--tool-profile` | `full`, `desktop`, `observe`, `poe2`, `wow`, `diagnostics` | Default `full`; [compact profiles](usage.md#compact-profiles) use structured replies, `tool_help` and `options`. |
| `--doctor` | boolean | Check prerequisites/config without starting a desktop runtime. |
| `--json` | boolean | Machine-readable doctor output; valid only with `--doctor`. |
| `--host` | host string | Defaults to `127.0.0.1`. Non-loopback binds fail closed. |
| `--port` | TCP port | Defaults to `8767`. Used for Streamable HTTP and default SSE port. |
| `--config` | path | Optional TOML path. Use an external private path for real values. |
| `--extension` | `wow`, `ufo`, `native`, `semantic`, `checked`, `inventory`, `poe2`, `gw2`, `game` | May be repeated. `game` aliases to `wow` only. `semantic` requires `--transport stdio --tool-profile observe`. In `full`, `poe2` includes `inventory`; both `inventory` and [gw2](usage.md#guild-wars-2) include [checked operations](usage.md#checked-operations). |

`full`, `desktop`, `poe2` and `wow` CLI servers reserve one controller slot for the Windows
user/session/desktop even when input is disabled. `observe` and `diagnostics` do not reserve it.
This prevents two cooperating CLI runtimes from independently owning input;
it does not replace the token lease or authorize any tool. Normal shutdown closes
the runtime and reservation. Forced process termination is not proof that held
input was released. Standalone `create_app()` embedding has to own its lifecycle.

Transport and tool profile are explicit CLI choices; they are not silently read
from an undocumented TOML section. Doctor validates an explicitly selected file
and reports missing/malformed configuration, while the serving runtime retains
its documented restrictive fallback for an unreadable file.

`--extension semantic` exposes `ui_snapshot`, `ui_find` and `ui_read` in the
13-tool stdio observe profile. It requires the Windows extra, does not enable
input, and is rejected with HTTP/SSE, dual serving or a different tool profile.
It does not grant additional isolation from the connected client: requested UI
text is returned to that client. See the [semantic read workflow](usage.md#semantic-uia-observation).

Windows wheels bundle UI Automation declarations generated with `comtypes
1.4.16`. The Windows dependency is pinned to that version so the first UIA
request loads deterministic packaged bindings instead of generating type-library
wrappers at runtime.

The same Windows extra provides the pywin32 clipboard adapter. Unicode text
reads are available automatically in the interactive session; clipboard writes
remain guarded by the configured destructive-action policy.

## Environment variables

| Environment variable | TOML equivalent | Default | Notes |
| --- | --- | --- | --- |
| `WINACT_MCP_HOST` | `[runtime].host` or `[runtime].bind_host` | `127.0.0.1` | Overridden by CLI `--host`. Must be loopback in `0.1.1`. |
| `WINACT_MCP_PORT` | `[runtime].streamable_http_port` or `[runtime].port` | `8767` | Overridden by CLI `--port`. |
| `WINACT_MCP_CAPTURE_BACKEND` | `[capture].backend` | `mss` | Selects capture backend by name; optional imports stay lazy. |
| `WINACT_MCP_WINDOW_BACKEND` | `[windows].backend` | `pywin32` | Selects window backend by name. |
| `WINACT_MCP_INPUT_ENABLED` | `[input].enabled` | `false` | Enables input policy gate when truthy: `1`, `true`, `yes`, `on`. |
| `WINACT_MCP_REQUIRE_CONTROL_LEASE` | `[input].require_control_lease` | `true` | Keeps input behind a control lease unless explicitly disabled for a trusted local workflow. |
| `WINACT_MCP_ENABLE_UAC_BROKER` | `[security].enable_uac_broker` | `false` | Opt-in for the separately provisioned signed consent broker; does not install it. |
| `WINACT_MCP_INPUT_BACKEND` | `[input].backend` | `sendinput` | Selects input backend by name. |
| `WINACT_MCP_DESTRUCTIVE_POLICY` | `[security].destructive_policy` | `require_force` | Valid modes: `require_force`, `deny`, `allow`. |
| `WINACT_MCP_NATIVE_ENABLED` | native sidecar env helper | `false` | Read by `NativeSidecarConfig.from_env()`, not by `RuntimeConfig.from_sources()`. |
| `WINACT_MCP_NATIVE_EXECUTABLE` | native sidecar env helper | unset | Absolute non-UNC executable path for the native sidecar helper. |
| `WINACT_MCP_NATIVE_PROBE_TIMEOUT` | native sidecar env helper | `1.0` | Must be greater than 0 and at most 30 seconds. |
| `WINACT_MCP_NATIVE_STARTUP_TIMEOUT` | native sidecar env helper | `2.0` | Must be greater than 0 and at most 30 seconds. |

## TOML sections read by `RuntimeConfig`

```toml
[runtime]
host = "127.0.0.1"
port = 8767
streamable_http_port = 8767
sse_port = 8767
platform_name = "Windows"
allowed_file_roots = []
output_roots = []

[capture]
backend = "mss"

[windows]
backend = "pywin32"

[launch_app]
allowed_targets = []

[input]
enabled = false
backend = "sendinput"
require_control_lease = true

[security]
enable_uac_broker = false
destructive_policy = "require_force"

[diagnostics]
dir = ""
output_dir = ""

[files]
allowed_roots = []

[observe]
output_roots = []

[poe2]
require_clipboard_owner = false

[compact.inspect_many]
timeout_ms = 800
delay_ms = 250
columns = 3
capture_tooltips = false

[native]
enabled = false
executable = ""
probe_timeout = 1.0
startup_timeout = 2.0
```

Notes:

- `[files].allowed_roots` and `[runtime].allowed_file_roots` are accepted. File tools deny access when no allowed roots are configured. Configure physical directories, not operator-mutable aliases. The configured root path and its ancestor/drive/mount chain are bootstrap trust anchors and must not be replaceable by untrusted users while the server runs. After the root handle is acquired for a call, reads are handle-anchored below it and reject symlink/junction/reparse components rather than following them.
- `[launch_app].allowed_targets` is a list of exact absolute paths to existing executable files. The default empty list denies launching; the destructive-action policy still applies (`force=true` is required under `require_force`). Shell targets remain denied. An allowed executable's arguments are not restricted to a particular browser profile; authorize the executable accordingly. Omit `cwd`: an exact target alone does not authorize a working directory, and runtime configuration does not currently expose launch roots.
- `[observe].output_roots` and `[runtime].output_roots` are accepted. File-backed capture/template outputs must stay under these roots.
- `[native]` is stored in `RuntimeConfig.native`; sidecar helpers accept `enabled`, `executable`, `probe_timeout`, and `startup_timeout`.
- `[poe2].require_clipboard_owner = true` requires a matching clipboard owner PID for item text, even if a client requests `allow_ownerless=true`. The default `false` permits [fresh ownerless item copies](usage.md#checked-operations) on direct calls only.
- Compact PoE 2 defaults: `timeout_ms` (0–5000) for `inspect_item`, `inspect_many` and `hover_scan`; `delay_ms` (0–1500) and `columns` (1–5) for both scans; `capture_tooltips` and `limit` (1–50) for `inspect_many`; `allow_ownerless` for both inspection tools. Put them under `[compact.<tool>]`. Per-call `options` override these defaults, never server policy. Unknown settings and incorrect types are rejected.
- CLI `--tool-profile` and `--extension` control exposure, not TOML. `poe2` and `wow` profiles opt into their respective extensions.
- `auth_enabled` and `tls_enabled` are validation placeholders only; remote HTTP mode is still unsupported in `0.1.1`.

## Placeholder example

See `examples/config.local.example.toml`. Copy it to an external private path, replace placeholders locally, and pass it with `--config`.
