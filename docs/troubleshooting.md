# Troubleshooting and known limitations

Version 0.1.1 is a pre-alpha source release. Portable unit/SDK tests and package
checks do not establish native Windows acceptance. Run the
[Windows smoke procedure](windows-smoke.md) on the actual installed artifact
before relying on a workflow.

## Common problems

| Symptom | What to check |
| --- | --- |
| Connection refused | Keep the server process running; check port `8767` and `/mcp`. SSE uses `/sse`; dual mode defaults to SSE port `8766`. |
| Client wants an executable plus arguments | Use the installed executable with `--serve --transport stdio --tool-profile desktop`; see the example configuration. |
| Another desktop controller is active | Stop the existing full/desktop CLI server, or use `--tool-profile observe` for observation. Per-action leases remain separate. |
| `unsupported_selector` | `click` does not implement non-empty `element_name`/`control_type`; use fresh coordinates and an explicit target window. |
| No capture/UIA/input backend | Install `.[windows]` using the same Python as the server, then inspect `server_info`. Desktop operation requires Windows and an interactive session. |
| `semantic_requires_stdio_observe` | Use `--serve --transport stdio --tool-profile observe --extension semantic`. HTTP, SSE and full/desktop profiles cannot expose these experimental read tools. |
| `stale_uia_ref` | Take a new semantic snapshot/find result. References expire, can be evicted, and cannot survive worker replacement or target invalidation. |
| `uia_unavailable` | Check Windows prerequisites, the current target and competing requests. A timeout or framing/JSON failure retires the worker generation, so discard its references after recovery. A well-formed provider-unavailable response can leave the process reusable. |
| Input returns `policy_denied` | Enable `[input].enabled`; check destructive policy and the tool's `force` argument. |
| `control_lease_required` | Acquire control, pass the returned token as `control_lease_token`, and check expiry. `force=true` does not bypass this check; persistent holds still require a lease in stateless HTTP. |
| `TARGET_MISMATCH` | Refresh the window handle, foreground window and coordinates. A popup or tooltip may change the actual hit target. |
| `launch_allowlist_required` | Configure an exact executable path in `[launch_app].allowed_targets`; launching is denied by default. |
| A click happened but verification failed | Input delivery and result verification are separate. Observe the UI before retrying. |
| `UNVERIFIED` | The server lacks enough evidence to confirm the operation. Do not reinterpret it as either a successful application task or proof that no input was sent. |
| File/output refused | Configure the relevant file/output root; use regular files and physical directories. Symlinks, junctions, UNC paths and oversized reads remain restricted. |
| OCR unavailable | Install the OCR extra and Tesseract. The base Windows extra alone does not provide OCR. |
| Elevated/secure desktop refused | Normal input cannot cross every integrity/session boundary. The optional signed UAC broker supports a narrow prompt-bound consent operation, not arbitrary secure-desktop control. |

Malformed or unreadable TOML falls back to restrictive defaults. If a setting seems
ignored, check the file path/format and configuration precedence rather than
loosening unrelated policies. UTF-8 files with a BOM are accepted.

## Compatibility parameters are not all implemented behavior

`click` rejects non-empty legacy `element_name`/`control_type` with
`unsupported_selector` before input. It still ignores `app_name`, `window_title`,
`activate`, `foreground` and the legacy per-action `profile`. These remain in
the schema for compatibility. Use explicit coordinates, an observed `hwnd`,
`expected_app`/`expected_window` checks where appropriate, and a separate
`window_activate` call. There is no general UIA `InvokePattern`/`ValuePattern`
action interface for ordinary form controls.

Other legacy parameters can also be compatibility-only: consult the handler and
advertised behavior before treating a selector or profile as an authorization
boundary. The server does not automatically activate a handle-bound input target.
A window handle identifies a current window, not a persistent browser profile.

## Current platform boundaries

The supported listener is loopback HTTP/SSE; stdio uses a local subprocess.
Remote authentication and TLS hosting are not implemented. Input guards and
Host/Origin checks do not isolate mutually untrusted local clients. The default
full profile exposes 52 tools, or 55 with `wow`, `ufo` and `native` enabled;
desktop and observe profiles expose 27 and 10 respectively. Use `full` if the
client reads only text blocks instead of `structuredContent`. The `semantic`
extension adds three read tools to local stdio observe mode, for 13 total.

Semantic reads use a native COM adapter and supervised process, but their live
Windows acceptance is unfinished. The adapter currently requires a control's
PID to match the selected window's PID; nested providers from another process
are outside this supported model. Existing `uia_snapshot` remains structural.
See the [semantic contract](semantic-uia-contract.md) and
[development roadmap](development-roadmap.md).

UIA coverage varies by application; custom-rendered controls may require screenshots
and coordinates. Mixed DPI, negative monitor origins, focus changes, application
latency, elevated processes, locked desktops and RDP require native validation.
An unchanged crop near a click cannot establish that a remote area of the UI did
or did not change.

No comparative speed/reliability benchmark was run during publication preparation.
The source includes build/install scripts, but their presence is not evidence of a
verified release executable. For runtime identity use `server_info`; for a frozen
signed build use its bundle manifest. Do not attribute a separately installed
legacy executable's behavior to this package.

## Reporting a problem

Include the package version, transport, Windows build, relevant backend status,
a minimal harmless reproduction and sanitized result/error codes. Describe what
was observed separately from what was expected. Keep tokens, personal paths,
window titles, typed text, screenshots and raw logs out of public issues; use the
[security policy](../SECURITY.md) for sensitive reports.
