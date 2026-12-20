# WinAct — Windows desktop automation for MCP

WinAct connects an MCP client to an unlocked Windows desktop. Start with
read-only tools to list windows, inspect the accessibility tree and capture
screenshots. When you enable input, WinAct can click, type and check whether
the target window changed. A successful input receipt alone does not prove
that the application responded.

[Install](#install-from-source-on-windows) · [Connect](#start-and-connect) ·
[Enable input](#enable-input-when-needed) · [Documentation](docs/README.md)

**Pre-alpha, version 0.1.1 · Python 3.11+ · Apache-2.0.** This is a source project
for supervised desktop automation. Portable tests cover its contracts and safety
logic; they do not establish reliability across real Windows applications. See
[known limitations](docs/troubleshooting.md) and the
[publication review](docs/publication-review.md).

## What it offers

| Capability | Current behavior |
| --- | --- |
| Observe | Screenshots, window discovery, structural UI Automation snapshots, optional Tesseract OCR, image/template checks. |
| Semantic reads | Opt-in `ui_snapshot`, `ui_find` and `ui_read` through a supervised Windows COM process; local stdio observation only. |
| Control | Coordinate clicks and drags, Unicode text, hotkeys, scrolling and window operations. |
| Check actions | Separate delivery receipts from observed results; bounded observation of delayed changes without blindly repeating input. |
| Coordinate ownership | Control leases, foreground/target checks, tracked held keys/buttons, expiry and shutdown cleanup. |
| Files and diagnostics | Explicit file/output roots, bounded reads and ZIP exports, redacted action diagnostics. |
| Optional integrations | Scripted/game input, an injected UFO adapter and a separately built Rust sidecar. |

UIA snapshots help locate elements, but ordinary `click` is **coordinate based**.
Non-empty legacy `element_name`/`control_type` selectors return
`unsupported_selector`; they do not invoke controls by accessibility name.
Use a fresh screenshot or UIA bounds, then supply coordinates and a window handle.

The default `full` profile exposes 52 tools, or 55 with the `wow`, `ufo` and
`native` extensions enabled. [Compact profiles](docs/usage.md#compact-profiles)
use `structuredContent` and load advanced help on demand: `--tool-profile desktop`
exposes 27 tools, `poe2` 43, `wow` 21 and `diagnostics` 10.
`--tool-profile observe` exposes 10 observation/status tools, or 13 with the
separate `semantic` extension. Semantic reads require both `stdio` and `observe`
and cannot be added to the full profile. Input and file access need explicit
configuration. The server itself does not require an LLM API key; your MCP
client supplies the agent/model.

## Install from source on Windows

Download or clone this repository, open PowerShell in its directory, and run:

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install ".[windows]"
.\.venv\Scripts\winact-mcp.exe --version
```

Replace `-3.12` with your installed supported Python version. Calling executables
directly avoids changing PowerShell execution policy. Desktop automation needs
the `windows` extra; the base install supports portable development/import checks.
No PyPI download or prebuilt executable is assumed by these instructions.

## Start and connect

For a first session, set your MCP client's command to the absolute path of
`.venv\Scripts\winact-mcp.exe` and use these arguments:

```text
--serve --transport stdio --tool-profile observe
```

The client owns the process and protocol pipes. Logs use stderr. See the
[example command/args configuration](examples/mcp-stdio.example.json) and
[usage guide](docs/usage.md). To send input, switch to `--tool-profile desktop`
and pass `--config` with an external TOML path.

For a client that connects over HTTP instead, start the server in PowerShell:

```powershell
.\.venv\Scripts\winact-mcp.exe --serve --host 127.0.0.1 --port 8767
```

Add a **Streamable HTTP** server in a local MCP client with this URL:

```text
http://127.0.0.1:8767/mcp
```

Keep the server process running and the Windows desktop unlocked. First call
`server_info`, `window_list` and `screenshot`. Client configuration keys differ;
the [usage guide](docs/usage.md) includes a direct Python MCP connection example.

| Startup option | Endpoint |
| --- | --- |
| `--serve --transport stdio` | Client-managed stdin/stdout; no listener |
| `--serve` (default: Streamable HTTP) | `http://127.0.0.1:8767/mcp` |
| `--serve --transport sse` | `http://127.0.0.1:8767/sse` |
| `--serve-dual` | HTTP on `8767/mcp`, SSE on `8766/sse` |

The CLI reserves desktop control for a `full` or `desktop` server, even with
input disabled; a second controlling server must wait for it to stop. An
`observe` server does not reserve control. Native ownership and desktop behavior
still require the [Windows acceptance plan](docs/windows-validation-plan.md).

A client running on another computer cannot reach
this machine through its own `localhost`. Non-loopback binds are rejected; this
server has no remote authentication/TLS perimeter.

Run `winact-mcp --check-connection --json` on the client machine to probe
the loopback HTTP endpoint without capturing the screen or sending input.
`initialize_implementation_version` is the MCP wrapper's advertised version,
not proof of the WinAct build. Compare `winact_version` and `build_identity`
separately from `mcp_sdk_version` and `negotiated_protocol_version`.
`tool_profile` matches the advertised core tools. `extension_tools` groups
actual names by the current catalog, not by launch flags or permissions.
Older servers could bundle `move_verified` and `inspect_item` under `checked`;
`inventory_item_layout` distinguishes `legacy_checked_bundle` from `split`
using advertised gate metadata, not version numbers. `unavailable` means
the evidence was missing or inconclusive.

Use `--extension checked` for [frame-bound observations and clicks](docs/usage.md#checked-operations).
Game-specific tools stay hidden unless requested. Enable `--extension wow` or
`--extension poe2` independently, or pass both. `poe2` includes the shared
[grid inventory tools](docs/usage.md#gaming-inventory-tools) and `checked`.

Use `winact-mcp --doctor --json` to check installed prerequisites and
configuration. Doctor does not capture the desktop, send input or certify
native operation.

## Opt in to semantic UIA reads

For an experimental observation-only client, use the installed executable with:

```text
--serve --transport stdio --tool-profile observe --extension semantic
```

Call `window_list` to obtain a current window handle, then `ui_snapshot` or
`ui_find` for opaque element references and `ui_read` for an explicit value read.
This extension uses a native COM adapter in a separate process. Its portable
tests cover contracts and failure handling; native Windows acceptance is still
outstanding. It does not add semantic click, fill, select or toggle actions.
See [the read workflow](docs/usage.md#semantic-uia-observation) and
[the reference/privacy contract](docs/semantic-uia-contract.md).

## Enable input when needed

Create a private `config.local.toml` outside the checkout:

```toml
[input]
enabled = true
require_control_lease = true

[security]
destructive_policy = "require_force"
```

Start with that file (replace the example path):

```powershell
.\.venv\Scripts\winact-mcp.exe --serve --config "C:\winact-local\config.local.toml"
```

Acquire a control lease before input and pass its token as `control_lease_token`
to input calls. Observe the target, activate the intended window, and use the
tool's `force` argument when the configured policy requires it. Finish with
`stop_all_input` and release the lease. The
[usage guide](docs/usage.md) explains the sequence and result statuses.

Screenshots, UIA text, clipboard reads and allowed files can be sent to your MCP
client and its model provider. Localhost and input guards do not make those
contents private from the client. See the [security model](docs/security-model.md).

## Documentation

| Start here | Details |
| --- | --- |
| [Usage](docs/usage.md) | Connect, inspect, control and interpret responses. |
| [Configuration](docs/configuration.md) | TOML, environment variables and policy settings. |
| [Troubleshooting](docs/troubleshooting.md) | Common refusals, limitations and native checks still needed. |
| [Architecture](docs/architecture.md) | Runtime, handlers, backends and maintenance boundaries. |
| [Alternatives](docs/alternatives.md) | Comparison with other Windows MCP and agent projects. |
| [Development roadmap](docs/development-roadmap.md) | Implemented preparation and remaining Windows/debugging work. |
| [Documentation index](docs/README.md) | Extensions, Windows deployment, validation and release guides. |
| [Contributing](CONTRIBUTING.md) | Development setup and checks. |

## Development and release checks

From a development environment with `.[dev]` installed:

```bash
python -m pytest
python scripts/run_release_gates.py --root . --mode snapshot
```

Snapshot mode checks current source and built wheel/sdist contents without
reading or rewriting Git history. Keep local configuration, environments,
agent state, logs and build outputs outside the source snapshot.
See the [release checklist](docs/release-checklist.md).

The project retains the [Apache-2.0 license](LICENSE) and
[third-party notices](THIRD_PARTY_NOTICES.md).

This checkout does not imply a published PyPI package or a verified portable
Windows release. The [Windows acceptance plan](docs/windows-validation-plan.md)
separates installed-artifact checks, native debugging and semantic actions that
remain to be implemented.
