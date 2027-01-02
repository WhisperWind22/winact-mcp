# Live Windows validation, debugging and completion plan

Status: **NOT RUN in the offline preparation/review environment.** No complete
native acceptance report accompanies the current source. This is the remaining
work plan, not a report of passing native tests. Use Windows 11 x64, an ordinary
user and a disposable unlocked desktop with synthetic content. Run GUI scenarios
serially. Other OS versions, ARM64, RDP and elevation are additional matrix rows,
not implied support.

## Evidence to retain

For each stage, record the exact source revision, installed artifact SHA-256,
Windows/build and application versions, transport/profile, case identifier,
expected/observed result, cleanup result and `PASS`, `FAIL`, `BLOCKED` or
`NOT RUN`. Keep raw screenshots, user paths, credentials, window text and full
logs outside the repository. A short synthetic reproduction and a stable error
code are usually enough for a public issue.

The existing host runner has its own validated outcome taxonomy; use its actual
results unchanged. A scoped host run is diagnostic evidence, not an aggregate
release attestation. Do not edit evidence to turn missing/skipped cases into
success. Commit history is outside this task; inspect current files/artifacts.

## W0 — Install exactly the artifact under test

- [ ] On Windows, prepare a clean build environment and build the current wheel.
- [ ] Install that wheel into a separate environment, outside checkout. Check the
  import path and SHA-256; do not use `pip install -e` for release acceptance.
- [ ] Run `--version`, `--help`, `--doctor --json`. Confirm that doctor reports
  native execution as unverified and does not open windows or send input.
- [ ] Repeat with a missing Windows dependency and a missing/malformed explicit
  TOML file; expect a bounded diagnostic and nonzero result rather than a false
  healthy state.

Example preparation from the repository root in PowerShell:

```powershell
$ErrorActionPreference = 'Stop'
$SourceRoot = (Resolve-Path '.').Path
$ValidationRoot = Join-Path $env:TEMP ('winact-validation-' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $ValidationRoot | Out-Null
py -3.12 -m venv (Join-Path $ValidationRoot 'build')
if ($LASTEXITCODE -ne 0) { throw 'Build environment failed' }
$BuildPython = Join-Path $ValidationRoot 'build\Scripts\python.exe'
& $BuildPython -m pip install '.[dev,windows]'
if ($LASTEXITCODE -ne 0) { throw 'Build dependencies failed' }
& $BuildPython -m build --wheel --outdir (Join-Path $ValidationRoot 'dist') .
if ($LASTEXITCODE -ne 0) { throw 'Wheel build failed' }
$Wheels = @(Get-ChildItem (Join-Path $ValidationRoot 'dist') -Filter '*.whl')
if ($Wheels.Count -ne 1) { throw 'Expected one wheel' }
$Wheel = $Wheels[0]
Get-FileHash $Wheel.FullName -Algorithm SHA256
py -3.12 -m venv (Join-Path $ValidationRoot 'installed')
if ($LASTEXITCODE -ne 0) { throw 'Installed environment failed' }
$InstalledPython = Join-Path $ValidationRoot 'installed\Scripts\python.exe'
$Server = Join-Path $ValidationRoot 'installed\Scripts\winact-mcp.exe'
& $InstalledPython -m pip install "$($Wheel.FullName)[windows]"
if ($LASTEXITCODE -ne 0) { throw 'Artifact installation failed' }
Remove-Item Env:PYTHONPATH -ErrorAction SilentlyContinue
Set-Location $ValidationRoot
& $InstalledPython -I -c 'import winact_mcp; print(winact_mcp.__file__)'
if ($LASTEXITCODE -ne 0) { throw 'Installed import failed' }
& $Server --doctor --json
if ($LASTEXITCODE -ne 0) { throw 'Resolve doctor prerequisites before proceeding' }
```

Inspect the import path locally; it must point into `installed`, not the checkout.
Keep this directory for the later stages. Restore the source working directory
when running repository test scripts.

## W1 — Real stdio client lifecycle

- [ ] Configure two selected Windows MCP clients one at a time using the installed
  `$Server` and `--serve --transport stdio --tool-profile observe`. Record actual
  client versions and their required configuration shape.
- [ ] Initialize, list tools, call `server_info`, `window_list` and `screenshot`.
  Require 10 listed observe tools and a real useful image, not just a backend flag.
- [ ] Verify no log/banners appear on stdout. Logs belong to stderr and must not
  contain typed data or lease tokens.
- [ ] Close the client normally, then test EOF and ordinary server exit. Verify
  no orphan child remains. Test restart with the same executable/config.
- [ ] Repeat with `--tool-profile desktop` (27 tools) and `full` (52 by default).
  Validate that omitted tools fail both direct calls and batch dispatch.
- [ ] Repeat discovery with `--tool-profile observe --extension semantic` over
  stdio: require 13 tools and clear parameter descriptions. Verify that enabling
  semantic with HTTP/SSE, dual serving or a different profile is rejected.

If initialization fails, first compare the exact executable, arguments,
environment and config path. Reproduce with the SDK stdio client before changing
GUI code. If only a GUI client fails, capture its bounded protocol error and
verify its own configuration format. Do not switch transport silently.

## W2 — Ownership, leases and cleanup

- [ ] Start a full/desktop CLI server. A second full/desktop server in the same
  user/session/desktop must refuse with the documented ownership error. Test
  stdio+stdio and HTTP+stdio; an observe server may coexist.
- [ ] Stop the owner normally and confirm the slot can be reacquired. Run the
  focused native contention test and check handle cleanup on startup failure.
- [ ] On a synthetic target, verify missing/wrong/expired lease refuses input,
  including `force=true`; a valid token permits the intended action.
- [ ] Move focus or replace the target window before delivery. The action must
  stop instead of applying to the new target.
- [ ] Hold and release one harmless key under test control. Confirm zero held
  keys/buttons after explicit stop, normal EOF and ordinary shutdown.
- [ ] Test abrupt termination separately, then recover the test desktop. A
  released OS reservation after process death is not evidence that input was
  released. If crash cleanup is required, implement and test a surviving
  supervisor before claiming that guarantee.

Ownership coordinates cooperating CLI processes. Arbitrary embedding via
`create_app`/`build_tool_context` must arrange its own lifetime reservation;
the factory does not constitute an OS isolation boundary. Do not replace the
per-action lease with a process mutex or turn off guards to make a test pass.

## W3 — Current native capture/input/UIA baseline

Use the existing [host E2E procedure](windows-host-e2e.md). Start with a normal
scoped diagnostic; it builds/installs its own artifact, launches a disposable
fixture and cleans up each case. Existing runner transports are HTTP and SSE;
the stdio checks above are separate until stdio is explicitly added to this
runner. Do not label an HTTP run as stdio evidence.

```powershell
Set-Location $SourceRoot
$ReportRoot = Join-Path $env:TEMP ('winact-host-' + [guid]::NewGuid().ToString('N'))
& $BuildPython scripts/desktop_e2e.py --mode public --scope-only `
  --transport streamable_http --profile normal `
  --public-url http://127.0.0.1:18767/mcp `
  --fixture-url http://127.0.0.1:18768 `
  --report-root $ReportRoot
if ($LASTEXITCODE -ne 0) { throw 'Inspect the scoped host result before continuing' }
```

- [ ] Inspect pixel dimensions/origins, structural UIA, coordinate clicks, drag,
  Unicode BMP/supplementary input, clipboard and cleanup against fixture state.
- [ ] Test non-empty `element_name`/`control_type`: `unsupported_selector` and no
  input. Test valid explicit coordinates separately.
- [ ] Test batch through the public transport: real allowed children execute,
  recursive/hidden children do not, and refused control stops further actions.
- [ ] Repeat SSE in a fresh run with a new report directory. Include focus
  changes, a confirmation dialog and delayed application effects.
- [ ] Test 100%, 150% and 200% DPI as available; include a secondary monitor with
  a negative origin. Missing hardware is BLOCKED, not PASS.
- [ ] Only after the normal baseline is understood, run elevated/locked/RDP
  rows that can actually be observed. A requested profile is not measured state.

When a case fails, reduce it to one fixture operation. Distinguish configuration,
target refusal, backend delivery, observation and cleanup failures. Add a
portable regression for the discovered contract when possible, fix the native
boundary, rebuild, then repeat the same case on the new installed artifact.
Keep successful delivery separate from application completion.

## W4 — Validate native semantic observations and worker recovery

`ComSemanticAdapter`, the MTA owner and `SemanticProcess` are implemented.
`ui_snapshot`, `ui_find` and `ui_read` are available as experimental local stdio
observe tools. Current portable tests cover fake adapters, mocked password
checks and subprocess recovery. They do not constitute a successful Windows
fixture run. Record the revision, artifact hash and case results before claiming
native tree/read acceptance on Windows 10, Windows 11 or another platform.

- [ ] Run `ui_snapshot` → `ui_find` → `ui_read` on a deterministic WinForms/WPF
  fixture through the exact installed wheel. Verify the returned values against
  fixture state and keep every COM interface on the worker's MTA owner.
- [ ] Validate HWND/PID/process-creation identity and the original UIA element
  across same-process window/control replacement. `AutomationId` or a display
  name alone cannot establish object identity.
- [ ] Confirm metadata/value reads are bounded and lazy. Respect requested window,
  subtree and scan limits. Return incomplete observations honestly; do not claim
  a missing/unique match when traversal stopped early.
- [ ] Prove that password value getters are never invoked. Test readonly and
  unsupported properties, arbitrary text and controls replaced during traversal.
- [ ] Confirm duplicate names have distinct refs; expired, evicted, reused-HWND
  and previous-generation refs fail without locating a similar replacement.
- [ ] Exercise the existing supervised process with copied data only across IPC.
  Quarantine a stuck worker, invalidate refs on replacement and cap worker/queue
  growth. If termination/reaping fails, require an unavailable result and no
  reuse or parallel replacement of the retired generation. Test Windows spawn
  and frozen-executable dispatch.
- [ ] Inject a hung provider. A caller deadline must return promptly, and the next
  observation must work after worker replacement. A thread timeout alone is not
  hard cancellation of COM.
- [ ] Test a tree with a nested provider from a different process. The current
  adapter requires matching PIDs; document its actual application coverage and
  keep refusal explicit rather than weakening target validation without proof.
- [ ] Verify the three semantic reads are discoverable only with the stdio
  `semantic` or `semantic_actions` opt-in. Preserve structural `uia_snapshot`, assert usable
  descriptions and record compatibility-manifest results for the installed wheel.
- [ ] Close the stdio client normally and interrupt it during a read. Verify
  child-process cleanup and that the next session cannot use earlier references.

First validate a deterministic WinForms/WPF fixture, then a small declared set
of real apps. If comtypes/provider behavior makes the boundary impractical,
time-box a .NET/FlaUI adapter experiment before changing the whole architecture.

## W5 — Complete semantic actions and verification

- [ ] Use `--transport stdio --tool-profile desktop --extension semantic_actions`
  to verify `ui_invoke`, `ui_fill`, `ui_select`, `ui_toggle` and `ui_wait`.
- [ ] Verify integration with policy, target checks, control leases and operation
  locking. Repeat identity/state/pattern validation immediately before dispatch.
- [ ] Explicitly use `ActionPlan(idempotent=False, max_retries=0)`. Set desired
  checkbox/selection state; do not toggle an already-correct value blindly.
- [ ] Test UIA ValuePattern and explicit keyboard filling separately, especially
  for Chromium/Electron input event behavior. No automatic second delivery after
  a timeout or failed readback.
- [ ] Keep actual Name/Value contents in the private observation value. Public
  evidence must be allowlisted separately, using the existing
  `CaptureObservation.value/evidence` boundary. Verify arbitrary text cannot
  appear in action logs or before/after evidence.
- [ ] Test provider failure before and after mutation, stale refs, disabled fields,
  readonly fields and dropped responses. After possible dispatch, report unknown
  outcome and observe state; killing the worker does not roll back application
  side effects.
- [ ] Exercise batch with the registered handlers and semantic waits. Prove
  hidden tools and lease failures cannot be bypassed by aggregation.

Acceptance requires independently observed fixture state. `COMPLETED` from a
backend call is not enough. Add a second real application only after the fixture
cases are stable, then document the actual supported patterns and limits.

## W6 — Verify portable distribution

- [ ] Run the manually triggered release-candidate workflow for the wheel, ZIP
  and checksums. The existing Windows build script is an alternative for the
  unpacked EXE bundle only; package the wheel, ZIP and checksums separately when
  using that path. Retain the exact artifacts; do not rebuild a
  different executable after acceptance and call it the tested artifact.
- [ ] On a clean Windows x64 machine without Python, extract the one-folder ZIP
  to an ordinary user-writable location. Test paths with spaces and Unicode.
- [ ] Check `--doctor`, stdio, HTTP, ownership, screenshot, input and normal
  cleanup. Stdio must not depend on a protected ProgramData logging directory.
- [ ] Repeat with the supervised UIA worker after W4 passes. Validate its
  frozen child dispatch and generation recovery.
- [ ] Exercise update/uninstall without leaving controller reservations or orphan
  workers. Treat signing/SmartScreen behavior as observed distribution work,
  not a promise that one certificate eliminates warnings.
- [ ] Only then configure a package/release publishing destination. The prepared
  build workflow does not itself authorize or prove a public binary release.

## W7 — Measure usefulness against alternatives

Use 6 tasks × 3 attempts × 4 servers: WinAct, CursorTouch/Windows-MCP,
sbroenne/mcp-windows and FlaUI-MCP. Terminator and wincrust are useful additional
comparators when workflow recording or a Rust binary is the specific claim.
First run one debugging round. Fix task
definitions before collecting the three-attempt comparison.

Tasks: Unicode document/save in Notepad; calculation; WinForms fields/dropdown/
checkbox; WPF dialog with duplicate labels; delayed local Edge form submission;
Paint/canvas coordinate operation and saved result. An independent evaluator
checks the saved bytes, numeric value, fixture state or image tolerance.

Pin model/client/server/app versions, language, DPI, resolution, prompts, allowed
tools and limits. Reset state and shuffle server order. Prevent shell/file tools
from bypassing the GUI task. Count failures, human interventions, wrong targets,
cleanup issues, total time, calls and provider-reported usage. Missing usage
remains unavailable; JSON length is not actual billed tokens.

Passing all 18 chosen task runs without a wrong target or leftover input permits
the narrow claim "works on this tested corpus". A small sample does not establish
general superiority. If failures cluster around one provider or action, fix that
path before expanding tool count, platforms or snapshot-diff complexity.
