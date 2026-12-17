# Security model and threat boundary

## Intended deployment

`winact-mcp` is intended for a local operator using an unlocked Windows
desktop from a local MCP client over stdio or localhost HTTP/SSE. It is not a
remote-control service and does not provide an authentication or TLS perimeter
in `0.1.1`.

## Trust boundaries

| Boundary | Default | Required control |
| --- | --- | --- |
| Network | `127.0.0.1` only | Host validation, Origin validation, fail-closed non-loopback bind |
| MCP tool annotations | advisory only | Runtime policy and explicit gates enforce safety |
| Filesystem reads | denied without roots | Handle-anchored component walk, no symlink/reparse traversal, bounded regular-file reads, UNC denied |
| File outputs | denied without roots | Output roots for screenshots, templates, diagnostics, and bundles |
| Input control | disabled | `input_enabled`, control lease, foreground/app guard, cleanup release paths |
| UAC consent | disabled | Explicit broker opt-in, fixed signed SYSTEM task, inspected expiring single-use prompt, response force/policy gate |
| Destructive actions | `require_force` | Tool-specific force or policy mode; `deny` blocks, `allow` is explicit operator opt-in |
| Optional extensions | disabled/hidden | CLI `--extension` plus extension-specific config or injected adapters |
| Native sidecar | disabled | Absolute executable path, non-UNC canonical file, bounded probe/startup |
| Semantic UIA reads | disabled/hidden | Explicit `semantic` extension, stdio observe profile, bounded child process and generation-local references |

## Policy decisions

Destructive policy modes:

- `require_force`: refuse risky/destructive tools unless the call provides an explicit `force` argument where supported.
- `deny`: refuse risky/destructive tools.
- `allow`: allow through the runtime policy hook. Use only in a controlled local test profile.

Input action tools are denied unless input is enabled and policy permits the call. Cleanup operations must remain available so failed scripts can release held keys/buttons.

Persistent `key_down` and `play_script` calls over stateless HTTP require a valid
control lease, including when lease-free ordinary input was explicitly enabled.
Held input is assigned an opaque owner, distinct from the authorization token.
Lease expiry, release and forced replacement release only owners registered to
that lease. Failed releases retain state and prevent ownership transfer. An idle
monitor handles expiry without new requests; Python input waits cooperate in
50 ms slices so a long tap or script sleep does not postpone release. Native OS
calls must return before their Python operation can finish; this is not a
hard real-time guarantee. SSE disconnect recovery remains owner-scoped.

Normal single/dual server shutdown cancels lease monitoring, releases tracked
input and closes owned adapters. Missing or failed display enumeration provides
no synthetic geometry: verified actions fail with `TOPOLOGY_UNAVAILABLE`.
Release-only operations do not depend on display enumeration or target matching.

## Output schema and compatibility

The registry inventories 76 names: 52 historical migration rows, two guarded
UAC consent tools, three semantic reads and nineteen optional checked, inventory
and item tools. Default full exposure has 51 tools, with consent disabled until
configured; enabling `wow`, `ufo` and `native` gives 54. `checked` adds nine
general tools. `inventory` adds grid analysis, a verified move and offline planning and includes
`checked`. `poe2` includes `inventory` and adds clipboard-based item inspection
and offline comparisons, cursor checks, plan execution and a movement journal.
A plan defaults to a no-input preview. A continuation is not proof of a held
item. Revalidate it with the same active lease; never replay a pickup. Neither
extension enables `wow`. Frame-bound input always requires
a control lease. Direct PoE 2 inspection can read fresh clipboard text with
no owner by default. Another application could supply a matching item.
`owner_verified` reports origin, not whether a copy is usable. A matching
tooltip or a second identical fresh copy can corroborate a NULL-owner item
and release its full text. This does not authenticate the source. A known
foreign owner never qualifies. If the sequence number is unavailable before
copying, a fresh clipboard notification plus corroboration can also qualify
a copy with unavailable owner information. Set
`require_clipboard_owner=true` in `[poe2]` to require a matching process.
Semantic reads are exposed separately in the 12-tool stdio
observe profile. Stable tools use object-shaped `structuredContent` with declared
`outputSchema`; contract tests check conformance for every declared schema.

Input-security refusals stop a batch even with `stop_on_error=false`. Script
mutations retain security and point-target checks; their explicit assertions own
visual verification. Consent supports only inspected Yes/No prompts and never
credentials, lock-screen interaction or caller-selected SYSTEM commands. See
`elevation-and-uac.md` for provisioning and deployment limitations.

## File-read containment and limits

`get_file` and `get_files_zip` open every path relative to a retained allowed-root
descriptor/handle. Directory components and leaves are rejected when they are
symbolic links, junctions, or other reparse points. Reads use the authorized
file handle exactly once and stop at the configured limit plus one byte, so a
concurrent path replacement or file growth cannot escape the root decision or
force an unbounded read. ZIP members are populated from those already-opened,
bounded bytes; archive construction uses a bounded sink and checks predicted
Base64 length before encoding.

ZIP entry names preserve paths relative to the authorized root. When multiple
roots are configured, entries use neutral `root-1/`, `root-2/`, ... prefixes in
configured-root order. Duplicate names, compared without case, are rejected as
`archive_name_collision` rather than producing ambiguous archives. File count
and glob-candidate count are separate bounds: directories and rejected matches
consume only the candidate budget. Exceeding either bound returns
`too_many_files` or `too_many_candidates` without a partial archive; a successful
response never silently truncates enumeration at these bounds.

The configured allowed-root path is a bootstrap trust anchor. The server
canonicalizes and opens that path anew for each file-tool call; handle-anchored
containment starts after the root handle has been acquired. Operators must use
a physical directory whose root name, ancestor directories, drive mapping, and
mount configuration cannot be renamed or replaced by an untrusted user while
the server is running. Contents below the opened root may be adversarial and
remain subject to the no-follow, handle-relative checks above. Do not enable
file tools for a root whose ancestor chain cannot satisfy this precondition.

## Redaction

Public errors and diagnostics must not echo target paths, arguments, cwd, tokens, credentials, private account names, hostnames, or local paths. Errors should use stable codes and sanitized envelope data.

Semantic observations are deliberately different from diagnostics: names and
explicitly requested values reach the connected MCP client and may reach its
model provider. Password or unknown-password controls must not have their value
getter called. These checks do not make arbitrary non-password UI text safe to
share. COM interfaces remain in the child process; only copied data crosses IPC.
The [semantic contract](semantic-uia-contract.md) documents the limits and the
native privacy/identity checks still awaiting Windows acceptance.

## Out of scope for `0.1.1`

- non-loopback production hosting;
- unauthenticated tunnels or LAN listeners;
- live client switching during release validation;
- publishing to PyPI or the MCP Registry;
- storing real private operator config in the repository.
