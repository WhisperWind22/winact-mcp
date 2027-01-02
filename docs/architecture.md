# Architecture

The package exposes tools to an MCP client. The client owns the model and task
planning. The server owns Windows observations, policy enforcement, input
lifecycle and structured results. It does not run an autonomous LLM loop.

## Source map

| Location | Responsibility |
| --- | --- |
| `src/winact_mcp/cli.py` | Import-safe CLI; stdio/single/dual HTTP startup, doctor and privileged dispatch. |
| `server.py` | FastMCP application, Host/Origin guards, HTTP middleware and tool registration. |
| `desktop_dispatch.py` | Desktop call scheduling, lease checks and cleanup on client disconnect. |
| `runtime.py` | Compose the configured runtime and lazily initialize available backends. |
| `registry.py`, `data/` | Tool metadata, exposure rules and compatibility inventory. |
| `doctor.py` | Prerequisite/configuration report without desktop execution. |
| `tools/` | MCP-facing handlers, context injection and response construction. |
| `core/` | Action orchestration, display coordinates, verification and bounded file access. |
| `state/` | Control leases, held-input ownership and recovery bookkeeping. |
| `diagnostics/` | Bounded action-event logging, safe projection, metrics and exports. |
| `config/`, `policy.py` | Configuration precedence, explicit permission gates and safe output projection. |
| `backends/` | Win32, UIA, capture, input, clipboard, desktop-security and consent boundaries. |
| `extensions/`, `ocr/` | Opt-in integrations and optional OCR support. |
| `native/winact-native/` | Separately built Rust sidecar with its own locked dependencies. |
| `scripts/`, `packaging/` | Validation, source/package review and Windows build/install tooling. |
| `tests/` | Portable contracts, mocked backends, SDK integration and Windows-only checks. |

Paths in the table are relative to `src/winact_mcp/` unless they explicitly
name a repository-level directory.

## Tool execution

`registry.py` selects visible tool specifications. `tools/` loads the relevant
handler modules and binds a `ToolContext` without exposing that context as an MCP
argument. FastMCP derives the public input schema from the resulting signature,
including parameter help. The compatibility manifest records the exposed
contracts so changes to names, signatures and descriptions can be reviewed.

Profiles filter registration. Compact profiles add app-local `tool_help` and
validate advanced options against the original typed arguments. Production batch
dispatch receives an immutable app-local map of the same bound handlers, so two
apps sharing a runtime do not overwrite each other's exposure rules. Child tools
still enforce policy. Recursive batches are refused.

The optional `semantic` extension registers `ui_snapshot`, `ui_find` and
`ui_read` only for an `observe` app over stdio. `SemanticProcess` sends bounded
data-only requests to a child process; its MTA thread owns `ComSemanticAdapter`,
the reference store and every COM interface. Results are copied back to the
parent. References belong to one worker generation. The original structural
`uia_snapshot` contract remains intact. See the
[semantic contract](semantic-uia-contract.md) for limits and remaining native
acceptance; portable adapter/process tests do not establish Windows reliability.

The context carries the runtime policy hook, configuration and composed backends.
Desktop actions check their configured permissions and current target. The action
engine coordinates delivery, bounded observation, result verification and cleanup.
Input handlers additionally preserve the control-lease operation boundary.

An action result distinguishes delivery from observation. A returned backend call
does not prove that an application accepted the input or completed its work.
`UNVERIFIED` and failed explicit postconditions remain visible to the caller.
Cleanup paths remain available when normal input is refused.

## Shared game services

- `core/capture.py` selects the capture path and constructs frame targets. `core/vision.py`
  checks observation leases and maps window-relative regions to a single bounded crop.
- `core/navigation.py` works on positions and headings, not game state. GW2 owns route
  semantics and MumbleLink decoding; `backends/win32_probe.py` owns native resources.
- `extensions/game_profiles.py` declares desktop capabilities and executable names.
  PoE 2 requires an ASCII basename; GW2 also accepts Windows paths. Neither replaces
  foreground, PID, policy or lease checks.
- `extensions/game_projections.py` shapes brief discovery and successful game replies.
  The MCP layer keeps lease tokens, receipt retention and error handling.

## Maintenance boundaries

Pure imports must work on Linux/macOS without initializing Windows GUI libraries.
Desktop dependencies are loaded at runtime; portable tests use injected adapters.
Only a real unlocked Windows session can validate the installed package's native
behavior. The same distinction applies to the separately built Rust sidecar and
signed consent broker.

The 52-row migration inventory remains an input to the public registry. It is
combined with consent tools and optional extensions. The compatibility manifest
records each exposure mode; use `tools/list` for the running application.
The inventory is an active compatibility contract, not a collection of removable dead declarations. Public
import shims and extension hooks are retained where callers may depend on them.
Optional does not mean unused.

Avoid adding local configuration or runtime evidence to the source tree. Follow
[Contributing](../CONTRIBUTING.md) for checks and
[Troubleshooting](troubleshooting.md) for behavior that must not be overstated.
