# Alternatives and project scope

Checked **2026-12-11** against the linked upstream documentation, release pages
and the current WinAct interfaces. This is a comparison of documented features
and installation options. The projects were not run against the same Windows
tasks; no comparative speed or reliability result is claimed.

## Where WinAct fits

WinAct, distributed as `winact-mcp`, is a local backend for supervised
Windows automation. It combines observations, coordinate input and window
operations with explicit permissions, control leases, target checks, bounded
postcondition observation and held-input cleanup. Input starts disabled and file
access starts without allowed roots. These mechanisms are implementation choices,
not evidence of greater safety or reliability than another project. See the
[security model](security-model.md) and [action engine](../src/winact_mcp/core/action_engine.py).

The project now supports stdio, Streamable HTTP and SSE, as well as an opt-in
native semantic read process. Its main gaps are verified Windows behavior,
semantic actions, straightforward distribution and measured task completion.
The useful publication scope is an experimental source project that developers
can inspect and adapt. It does not need feature parity to be worth publishing.

## Direct alternatives

| Project | Documented strengths | Setup and practical limitations |
| --- | --- | --- |
| [CursorTouch/Windows-MCP](https://github.com/CursorTouch/Windows-MCP), [MIT](https://github.com/CursorTouch/Windows-MCP/blob/main/LICENSE.md) | UIA and screenshot observations, desktop/system tools, `WaitFor`, desktop ownership and user takeover, tool selection, UIA timeouts and process exclusions. | Packaged `uvx windows-mcp serve` entry point; stdio, SSE and Streamable HTTP, with authentication/TLS/IP controls. UIA providers and synthetic input still have application-specific limits; takeover does not cancel every external side effect. See [releases](https://github.com/CursorTouch/Windows-MCP/releases). |
| [sbroenne/mcp-windows](https://github.com/sbroenne/mcp-windows), [MIT](https://github.com/sbroenne/mcp-windows/blob/main/LICENSE) | Acts on observed element IDs, reads values and tables, waits for controls, supports batch and change-only snapshots. Its [feature reference](https://github.com/sbroenne/mcp-windows/blob/main/FEATURES.md) describes selectors, refusal conditions and fallback behavior. | [Standalone Windows x64/ARM64 packages](https://github.com/sbroenne/mcp-windows/releases) include their runtime. CLI and VS Code integration also exist; check the exact release instructions for their packaging/runtime requirements. File-dialog helpers depend on English labels, and multiple clients share the same desktop. |
| [shanselman/FlaUI-MCP](https://github.com/shanselman/FlaUI-MCP), [MIT](https://github.com/shanselman/FlaUI-MCP/blob/main/LICENSE) | A focused `snapshot → ref → click/fill/read` interface using FlaUI/UI Automation, with screenshots, window operations and batch. | Stdio and [self-contained or .NET 10 framework-dependent x64/ARM64 packages](https://github.com/shanselman/FlaUI-MCP/releases). Keyboard input depends on focus; Electron support is partial. A request timeout does not guarantee that a hung UIA provider stopped. |
| [mediar-ai/terminator](https://github.com/mediar-ai/terminator), [MIT](https://github.com/mediar-ai/terminator/blob/main/LICENSE) | Rust automation core, element selectors and actions, browser extension/DOM support, workflow recording and SDK/MCP integration. | npm/npx setup and [Windows binary packages](https://github.com/mediar-ai/terminator/releases). The broader workflow stack has more components to configure and maintain; Python support is partial and some areas are experimental. Author performance claims are not a benchmark against WinAct. |
| [nhatvu148/wincrust](https://github.com/nhatvu148/wincrust), MIT OR Apache-2.0 | Rust MCP server with window-scoped UIA actions, waits, OCR fallback, emergency stop and allowlisted launch. No general shell or filesystem tool surface. | A [standalone Windows EXE](https://github.com/nhatvu148/wincrust/releases) or `cargo install`; stdio and HTTP. Windows setup centers on an elevated interactive session. OCR fallback has different targeting guarantees from a control pattern. The README distinguishes tested host conditions from unverified ones; those are author reports, not independent verification here. |

Broader agent frameworks such as [Microsoft UFO](https://github.com/microsoft/UFO)
are useful implementation references, but their model/task orchestration is a
different scope from providing tools to an existing MCP client. Matching that
scope is not a prerequisite for publishing WinAct.

## Current WinAct gaps

**Installation:** the documented route installs from source with Python 3.11+
and the Windows extra. OCR additionally needs Tesseract. The optional Rust
capture sidecar has a separate build/path configuration. A manual
[release-candidate workflow](../.github/workflows/release-candidate.yml) prepares
an unsigned Windows x64 bundle; the existence of that workflow is not a tested
public download. Validate the exact package on a clean Windows host before
claiming a portable release.

**Semantic actions:** `ui_snapshot`, `ui_find` and `ui_read` use a native COM
adapter and supervised process, but only in the opt-in stdio observe profile.
They expose read operations, not a general click/fill/select/toggle API.
Ordinary [`click`](../src/winact_mcp/tools/input.py) uses coordinates and
rejects non-empty legacy `element_name`/`control_type` selectors. The
[semantic contract](semantic-uia-contract.md) records original-element checks,
reference lifetimes, password handling and outstanding native acceptance.

**Tool discovery:** the default full profile exposes 52 tools, or 55 with
`wow`, `ufo` and `native`. Desktop exposes 27; observe exposes 10, or 13 with
`semantic`. In full mode, `checked` adds fourteen tools; `poe2` includes `checked`
and `inventory` independently of `wow`. The 81-name registry is a metadata inventory, not one simultaneously
exposed surface. Tool count does not measure task usefulness. Describe units,
preconditions, unsupported arguments and result limitations in discovery, then
measure actual client context cost rather than assuming a smaller profile always
saves a particular number of tokens.

**Windows evidence:** portable and mocked tests cover contracts, policy and
process supervision. They cannot establish actual capture, COM behavior, focus,
input cleanup or frozen-executable operation. The
[Windows validation plan](windows-validation-plan.md) requires exact-artifact
results, including ordinary successful reads, same-process control/window
replacement, password checks, hung-provider recovery and client shutdown.

## Development priorities

Prioritize an understandable first-run workflow, real Windows acceptance,
semantic actions and a verified package. Existing competitors already offer
stdio, tool filtering, guarded control and Rust binaries; those features alone
do not distinguish a new project. WinAct's potential value is precise action and
failure semantics that are demonstrated on reproducible tasks.

Measure cold/warm startup, observation latency, memory, response size and task
success on the same applications and limits before choosing a full Rust port.
The existing Rust code is a capture sidecar; it does not make the Python server
a Rust implementation. A language rewrite cannot by itself establish provider
reliability, good tool descriptions or successful end-to-end automation.

Use [W7](windows-validation-plan.md#w7--measure-usefulness-against-alternatives)
for a small comparison with published failures as well as successes. Retain the
same app/model/client versions, window content, DPI, permissions and stopping
criteria. Publish source as pre-alpha while this work remains open, without
claiming performance or reliability parity.
