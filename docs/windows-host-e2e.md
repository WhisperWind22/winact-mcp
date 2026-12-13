# Windows Host E2E Procedure

Run this procedure only on one disposable, unlocked Windows interactive session.
It is a host-validation backstop for `BEHAVIOR-03`, not a portable test recipe.
Do not run scenarios in parallel, reuse an installed process between transports,
or substitute a simulated fixture, in-memory server, skipped non-Windows test,
or unmeasured desktop state for this procedure.

## Safety boundary

Use one fresh opaque fixture-control token for the run and bind every public
server, fixture-control, and optional oracle endpoint to loopback. Keep the
token only in the launch environment and never put it in a command history,
report, or committed artifact. Write reports only to a newly created external
temporary report directory. Reports may contain the runner's closed terminal
status/reason pair, declared scenario identifier, transport class, capability
class, and cleanup counts. They must never contain endpoints, tokens, user
names, desktop or window text, clipboard data, images, local paths, process
identifiers, handles, exception values, or raw fixture-control responses.

The sole normative terminal-outcome authority is
`tests.desktop_e2e.models.TERMINAL_OUTCOME_TAXONOMY_V1`. Before a host run,
render it from the runner rather than copying an outcome list into this guide:

```powershell
<PYTHON> scripts/desktop_e2e.py --print-terminal-taxonomy
```

Every matrix row must be the exact pair returned from that table: `passed`,
`unavailable`, `blocked`, or `failed`. A profile option selects the expected
profile row only; it cannot choose a result or repair a mismatch.

## Prepare one disposable host

1. Start a new unlocked Windows console or RDP session dedicated to this serial
   run. Confirm that the active input desktop is the measured one for the row.
   The ordinary personal desktop is not a disposable fixture by default. Do not
   send an action unless the runner preflight reports the synthetic fixture as
   foreground, disposable, unlocked, and at the expected integrity class.
2. Let the runner build the repository wheel, create the clean temporary venv,
   and read the installed distribution version itself. Do not provide a version
   from host-local configuration, use an active development environment, or
   import the repository server in process.

3. The runner launches the test-only fixture with a fresh opaque token and
   loopback-only control listener, then launches a fresh installed-wheel console
   script for every declared corpus row. `--public-url` supplies only the
   desired literal-loopback origin; the runner derives the exact `/mcp` or `/sse`
   route, sanitizes Python import overrides, and proves the bound listener belongs
   to its launched process tree before any SDK call. It is not evidence that an
   arbitrary pre-started process is the installed wheel. Retain fixture/control
   tokens only in memory.
4. Make one newly empty external temporary report directory for the complete run.
   The runner refuses a project directory, non-temporary root, or non-loopback
   endpoint. Do not save screenshots or raw server/fixture logs there.

## Serial public transport matrix

The public CLI is self-contained: it does not require a host-local runtime
factory. Start one command from a disposable host. The supplied `--transport`
and `--profile` must name a declared corpus scope, but they do not make a scoped
run terminal; the runner collects every required transport/profile scope in
memory and produces either one complete validated report or no report.

```powershell
<PYTHON> scripts/desktop_e2e.py --mode public --transport streamable_http --profile normal --public-url <LOOPBACK_MCP_ENDPOINT> --fixture-url <LOOPBACK_FIXTURE_ENDPOINT> --report-root <EXTERNAL_TEMP_REPORT_DIRECTORY>
```

The requested `--transport streamable_http` scope is followed internally by
the declared `--transport sse` scope before `--mode differential` is eligible.
The accepted selectors are `--profile normal`, `--profile elevated`,
`--profile locked`, `--profile rdp`, and `--profile unavailable`; each verifies
that the requested entry scope is declared, but none narrows the complete
runner-owned corpus.

For every corpus row preserve declaration order: fixture reset, a fresh clean-
venv installed-wheel child launch, process-tree-bound listener proof, fresh
host/profile probe, verified fixture foreground/target readiness, public
discovery/list/call, bounded fixture observation, owner-scoped cleanup audit,
child-tree disposal with an endpoint-unreachable proof, then taxonomy
resolution. The next row starts a new child. A successful response is never
`passed` without a
matching declared target, length/hash class, toggle, coordinate, structural
UIA/capture, or topology fact. Input, drag, Unicode, UIA, capture, clipboard,
native sidecar, mixed-DPI negative-origin, and topology cases all require that
post-case audit.

Do not manipulate display topology unless the disposable monitor layout is
operator-approved. Otherwise capability preflight resolves to the taxonomy's
unavailable result; it is not a normal-success test.

The CLI aggregates these scopes in memory, then mints its runner session
attestation only after every declared record has a matching runner-owned SDK
exchange and every per-row/final cleanup audit is zero. A scoped `passed` is
never a terminal CLI success. Do not replace this aggregation with a single
normal-profile process or hand-assembled JSON.

For a bounded live-host diagnostic, `--scope-only` runs only the requested
public transport/profile slice. It still builds and installs a fresh wheel,
uses the disposable fixture, launches one child per selected row, and performs
the same cleanup checks. It never writes a report, mints an attestation, or
promotes an artifact; `--artifact` is rejected, and legacy/differential scoped
execution is rejected. A successful scoped diagnostic is useful test evidence
for the current host state, but it is not publishable aggregate evidence:

```powershell
<PYTHON> scripts/desktop_e2e.py --mode public --scope-only --transport streamable_http --profile normal --public-url <LOOPBACK_MCP_ENDPOINT> --fixture-url <LOOPBACK_FIXTURE_ENDPOINT> --report-root <EMPTY_EXTERNAL_TEMP_REPORT_DIRECTORY>
```

The two declared failure rows use a runner-owned test bootstrap copied into the
external temporary directory. That bootstrap imports the clean installed wheel
and replaces only the input or capture backend for its row. Production package
factories expose no fault-injection flag. The partial-input row performs a real
button-down before raising the production delivery error so normal engine
cleanup must release it; the sidecar row raises the production timeout type.
Both fixture states are recovered before their postcondition is matched.

## Differential legacy/public matrix

Run this only after the host can satisfy the complete public matrix above.
Differential collection first holds public and legacy observations in memory;
it does not require an attestation merely to begin comparison and it does not
write a report on a missing, malformed, or mismatched pair. The external legacy
endpoint is an operator-supplied
loopback behavioral oracle: configure its endpoint, opaque credential, and any
request translation only in host-local ignored configuration. Never add those
values to the corpus, this document, a command history, a report, or an
artifact. Do not inspect a legacy registry, configuration, implementation, or
private diagnostics to make a row match.

```powershell
$env:WINACT_MCP_E2E_RUNTIME_FACTORY = '<HOST_LOCAL_MODULE:FACTORY>'
<PYTHON> scripts/desktop_e2e.py --mode differential --transport streamable_http --profile normal --public-url <LOOPBACK_MCP_ENDPOINT> --fixture-url <LOOPBACK_FIXTURE_ENDPOINT> --legacy-url <LOOPBACK_LEGACY_ENDPOINT> --report-root <EXTERNAL_TEMP_REPORT_DIRECTORY> --artifact artifacts/validation/phase-05-windows-host-e2e.json
```

`<HOST_LOCAL_MODULE:FACTORY>` is required only for differential mode. It is an
ignored, host-local source of legacy-oracle connection details, credentials,
request translation, and the differential normalizer. It cannot author the
Windows platform result, wheel version, fixture lifecycle, installed server
process, public adapter, or artifact eligibility: the runner replaces those
public-runtime fields with its own measured session before any row runs. The
checked-in runner fails before writing a report or artifact when the Windows
host, clean wheel, fixture, installed process, required endpoint, or
differential normalizer is absent.

The same validated v1 corpus runs on both sides. The only parity result is a
validated `matched` comparison of paired normalized observations and their
taxonomy-derived pairs. A missing or unreachable oracle, incompatible legacy
environment, malformed result, unknown field, unobserved-looking action,
mismatch, or cleanup failure remains `not_compared`, `blocked`, `unavailable`,
or `failed` as resolved by `TERMINAL_OUTCOME_TAXONOMY_V1`; it is never parity.
Differences contain only sorted scenario identifier, category, field, and
normalized scalar public/legacy values.

## Final evidence acceptance

Only after the complete aggregate has runner-owned SDK wire proof, every row,
matched differential observations when requested, and zero per-row/final
cleanup may the runner mint its attestation. It must then validate the complete
sanitized report before any artifact promotion. Every published report carries the exact
`installed_wheel_version` read from the clean installed-wheel venv, not an
installation category. It also retains every declared scenario record, the
allowlisted public-contract match boolean, session/capability classes,
comparison state, sorted normalized differences, and final zero-state cleanup
audit.

Use the report's built-in validation boundary before promotion; it re-resolves
each terminal pair against
`tests.desktop_e2e.models.TERMINAL_OUTCOME_TAXONOMY_V1` and rejects an
incomplete, malformed, or private report. Promote only that validated external
temporary result to `artifacts/validation/phase-05-windows-host-e2e.json`.
Do not hand-author, edit, or upgrade an artifact to `passed`. A committed
`passed` artifact additionally requires every declared row, exact installed
distribution version, contract match, a valid `matched` differential result,
and the final cleanup proof from an actual disposable Windows Host run.

## Host-state profile passes

The runner samples WTS/session class, input-desktop class, fixture foreground,
and, where a target exists, server-to-target integrity immediately before each
declared row. Its complete corpus includes normal, elevated, locked, RDP, and
unavailable profile declarations. The run may publish evidence only if the
host-local fixture/runtime arrangement measures each declared profile at its
row; a normal desktop cannot impersonate the other profiles to obtain a pass.

```powershell
<PYTHON> scripts/desktop_e2e.py --mode public --transport streamable_http --profile normal --public-url <LOOPBACK_MCP_ENDPOINT> --fixture-url <LOOPBACK_FIXTURE_ENDPOINT> --report-root <EXTERNAL_TEMP_REPORT_DIRECTORY>
```

- `normal` requires a measured active normal target, available input desktop,
  foreground fixture, and same-integrity relation.
- `elevated` requires a separately launched, operator-approved elevated fixture
  target. The observed relation must prove `server_lower_than_target`; do not
  bypass UAC or UIPI. A higher target resolves only as
  `unavailable/uipi_target_higher_integrity`.
- `locked` requires a measured locked input desktop. A locked desktop outside
  its own measured profile is not a pass.
- `rdp` requires a measured RDP session and a measured delivery result.
- `unavailable` requires measured noninteractive-session or unavailable-
  desktop facts.

Scoped `locked` and `unavailable` diagnostics are no-delivery rows and therefore
run without constructing a GUI fixture. On modern Windows, LockApp can leave
`OpenInputDesktop` reporting `Default`; the runner also samples the current WTS
session lock flag and gives a measured locked flag precedence. Session 0 is
always reduced to noninteractive, even when its WTS client protocol value is
zero like a console session.

Unknown or conflicting measured facts fail closed through the first applicable
taxonomy row. A profile mismatch writes only `blocked/host_profile_mismatch`;
never rerun it with a different profile value to change that outcome.

## Cleanup and acceptance

Use bounded timeouts for input/drag/Unicode, UIA/capture/clipboard,
native-sidecar, mixed-DPI/topology, and host-profile cases. After every case
and again after each transport process ends, prove zero held keys, zero held
buttons, zero active control leases, no live or quarantined sidecar, completed
fixture reset, and bounded process-tree teardown with the runner's endpoint no
longer reachable. The runner first reduces only public `input_status` counts
and `control_lease_status.active`. It may call `stop_all_input` once only when
those reduced held-input counts are nonzero, its exclusively launched child is
live, and the disposable fixture is still foreground; it then rechecks zero
counts before teardown. It must never perform a global input release or a
global operator-desktop recovery.
A
partial delivery, fixture fault, failed observation, sidecar timeout/quarantine,
or topology change must recover before recording its final table pair. If final
zero-state proof is absent, cleanup failure is terminal.

A missing Windows host, non-Windows skip, portable fake, simulated fixture,
in-memory server, unknown/conflicting facts, incomplete cleanup, or a locked
desktop outside its measured profile is never `passed`. This procedure does not
claim Windows delivery when run on another platform; that platform emits only
its frozen documented `blocked` or `unavailable` result.

The live-host prerequisite is an unlocked disposable Windows desktop with the
local `[windows]` wheel dependencies and a runner-owned SDK session to the
fresh installed-wheel endpoint. A measured host preflight can resolve to an
exact non-passed taxonomy result, but configuration or prerequisite failures
(including non-Windows execution, missing fixture/wheel/listener ownership, or
missing differential factory) abort with exit 1 and write no evidence artifact.
A host-local factory, portable test double, or manually created artifact cannot
satisfy the proof requirement.
