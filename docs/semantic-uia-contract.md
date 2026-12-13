# Semantic UI Automation observations

`SemanticUia` in `src/winact_mcp/core/semantic_uia.py` implements three read
operations. The private Windows worker runs them through `ComSemanticAdapter`
on one MTA thread. `SemanticProcess` sends bounded JSON over local pipes and
retires the worker generation after a timeout or a framing/JSON failure. Native COM
integration is implemented; its live Windows acceptance remains outstanding.

Start a dedicated local MCP client with `winact-mcp --serve --transport stdio --tool-profile observe --extension semantic` to enable `ui_snapshot`, `ui_find` and `ui_read`. The extension is read-only and unavailable over HTTP or SSE. UI text can be returned to the connected client. Request values explicitly with `include_values` or `ui_read`.

| Public tool / service operation | Result |
| --- | --- |
| `ui_snapshot` / `snapshot(hwnd, parent_ref=None, depth=3, max_nodes=200, include_values=False)` | A preorder list starting at the window or referenced subtree root. Depth zero identifies that root. Nodes carry opaque refs, role, name, automation ID, screen bounds, enabled/focus/offscreen/password state, available patterns and a value status. |
| `ui_find` / `find(hwnd, name=None, automation_id=None, control_type=None, parent_ref=None, limit=20)` | All supplied filters must match exactly and case-sensitively. Control types use the returned role spelling, such as `edit` or `button`. The root is eligible. Duplicate names produce separate refs. An empty filter selects every visited node. |
| `ui_read` / `read(ref, max_chars=4000)` | Revalidate the stored original and copy the metadata and permitted value of that single element. |

`SemanticResult` contains `nodes`, the number of elements `visited`, `complete` and bounded reason codes. Limits, stale descendants, property failures and provider read failures can produce partial observations. Only a complete search can establish absence or uniqueness within the traversed view at observation time. The tree can change between provider calls. A failed metadata query leaves a partial node with unknown properties so the snapshot preserves the parent/child structure. A ref whose original element or window can no longer be validated raises `StaleReference`. A new observation with an unavailable root raises `UiaUnavailable`.

The hard ceilings are depth 10 and 500 visited elements, including filtered-out elements. The service probes one child at the depth boundary and requests siblings lazily. It checks a six-second monotonic deadline between traversal steps. Names and automation IDs are capped at 256 characters, roles at 64, patterns at 32 names of 64 characters, and explicit values at 4,000 characters per control. The copied JSON result fits 256 KiB using the standard Python encoder, including space reserved for the result envelope.

Metadata reads must never fetch a value. The service issues value requests only for explicit reads of controls positively identified as non-password. A password control reports `protected`. An unknown password state reports `unavailable` on an explicit read and makes the result incomplete. The adapter reports unsupported patterns with `None` and marks truncated text with `TextChunk.complete=False`. The native adapter revalidates the element and password state before the getter. TextPattern requests a bounded range of text. ValuePattern can still allocate its full BSTR inside the child before the copied result is clipped. Response limits bound copied data, not the provider's own allocation.

Parent requests are capped at 8 KiB and wait at most ten seconds for a worker
reply, followed by bounded teardown waits. The service's six-second traversal
deadline is checked between native calls; it cannot interrupt a blocked COM
call. Process retirement provides the recovery boundary. A failed generation
must not receive another request, and a replacement must not start until the
old child is reaped. A termination/reaping failure is unavailable, not successful
cancellation. Inspect native timing and cleanup through the Windows plan before
claiming a service deadline on a particular host.

A well-formed `uia_unavailable` response from a provider does not itself retire
the process. It reports a failed observation while leaving the current worker
available for another request.

## Reference lifetime and ownership

Create one `UiaRefs` and `SemanticUia` on the owning thread for each worker generation in each runtime. The store holds at most 2,000 original owner-local elements. Each ref expires 60 seconds after issuance. Reads preserve its expiry. At capacity, issuing a ref evicts the oldest issued entry. Expired entries are removed on the next issue or lookup, and `restart()` releases all retained entries on the owner and rotates the generation. Construct a fresh store when starting a new worker. References from other stores, processes or generations fail lookup.

Bind each ref to the exact window handle, PID and process creation FILETIME.
The adapter verifies the original element and its live window ancestry without
searching for a replacement. A RuntimeId, name, ordinal or matching locator
alone cannot establish identity after control replacement or window reuse.
The current adapter additionally requires the element PID to match the window
PID; it refuses descendants exposed by a different process. Same-process HWND
reuse and control replacement, and the practical coverage of this PID limit,
must be exercised on a native fixture.

An opaque ref identifies a candidate observation target, not authorization to
perform an action. These tools are local stdio reads only; no HTTP semantic
endpoint or general mutation path exists. Any future mutation or new transport
must introduce its own policy, lease and target checks before exposure.

## Implementation and validation boundary

`backends/semantic_uia.py` owns native property/pattern reads and exact-window
checks. `backends/semantic_process.py` owns process startup, bounded JSON exchange
and teardown. The child creates its own MTA owner even if frozen bootstrap code
initialized the main thread as STA. No COM pointer crosses IPC. The original
structural `uia_snapshot` worker remains a separate contract.

Portable tests cover traversal budgets, reference lifetime, mocked password
checks and synthetic child-process timeout/restart behavior. They do not prove
successful COM calls, same-process identity handling or native provider recovery.
Complete [W4 of the Windows validation plan](windows-validation-plan.md#w4--validate-native-semantic-observations-and-worker-recovery)
on the exact installed artifact: ordinary reads, duplicate names, replacement
controls, HWND reuse, password and unsupported patterns, detached elements,
a hung provider, failed termination and normal client exit.

General semantic actions remain future work. Integrate them with the existing
action engine, policy, target and lease checks; validate the original ref and
available pattern immediately before delivery. Use explicit
`idempotent=False` and `max_retries=0`. A timeout after dispatch can leave the
effect unknown, even after worker replacement. Preserve private observation
contents separately from allowlisted action evidence and observe the target
before deciding on any subsequent action.
