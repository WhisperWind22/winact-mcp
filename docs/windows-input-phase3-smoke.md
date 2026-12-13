# Phase 3 Windows input smoke gate

This is a blocking verification gate for Phase 3. It is test-only: the loopback
fixture is not a production MCP tool, registry entry, extension, or runtime
configuration option.

## Preconditions

- Use a disposable Windows desktop fixture with an unlocked, interactive session.
- Keep every listener on loopback and use an operator-supplied opaque fixture token.
- Ensure the desktop contains no secrets, personal data, or production windows.
- Do not capture screenshots or commit desktop material, typed text, clipboard
  values, window titles, paths, handles, process identifiers, URLs, or tokens.
- Install the local project and use an isolated test interpreter; do not connect
  a live client profile.

The checked-in fixture uses the ordinary production `create_app` factory with
explicit input opt-in, but replaces desktop delivery with a deterministic
test-process backend. It is deliberately labelled `simulated`; the runner
rejects it as host evidence and writes `blocked`. The public server has no
fixture switch.

## Run the deterministic diagnostic

In one disposable Windows terminal, start the test-only fixture. Substitute a
fresh opaque value locally; do not place it in a shell history or artifact.

```powershell
python -m tests.fixtures.phase3_loopback_fixture `
  --fixture-host 127.0.0.1 --fixture-port 9875 --server-port 9876 `
  --fixture-token <opaque-token>
```

In a second terminal, run the gate:

```powershell
python scripts/verify_phase3_windows_smoke.py `
  --endpoint http://127.0.0.1:9876/mcp `
  --fixture http://127.0.0.1:9875 `
  --fixture-token <opaque-token> `
  --evidence artifacts/validation/phase-03-windows-input-smoke.json
```

The command uses the token only in loopback fixture request bodies. It never
serializes the token, either URL, or desktop material into evidence.

The current CLI has no real-desktop probe implementation, so this diagnostic
cannot produce `passed` evidence even if another fixture claims a real delivery
mode. It writes `real_desktop_evidence_unavailable` and exits nonzero.

## Portable scenarios

The simulated fixture exercises these scenarios for portable regression tests.
It is not evidence of a Windows endpoint, SendInput, UIPI, Unicode insertion,
or desktop drag.

| Scenario | Expected bounded evidence |
| --- | --- |
| `drag_left_60hz` | `COMPLETED`, four requested/inserted events, 60 Hz and one resolved step. |
| `unicode_bmp_utf16` | `COMPLETED`, two requested/inserted UTF-16 events; source vector remains private. |
| `unicode_supplementary_utf16` | `COMPLETED`, four requested/inserted UTF-16 events; source vector remains private. |
| `partial_delivery` | `INPUT_PARTIAL`, requested four and inserted two. |
| `zero_delivery_target_higher` | `UIPI_DENIED`, requested two and inserted zero, only with medium injector, high target, and `target_higher_proven`. |
| `cleanup_after_partial` | `INPUT_PARTIAL`, requested three and inserted two, followed by action-owner cleanup of one release with no remaining entries. |

Any other zero-delivery result is `INPUT_BLOCKED_OR_UIPI`; it must not be
reported as UIPI denial without the independent target-higher proof.

## Gate interpretation

`passed` is valid only when all six scenarios and their cleanup proof are
observed through a real Windows desktop backend at the declared MCP endpoint,
and a bounded proof confirms a completed production result, a disposable
target, and observed desktop delivery. The checked-in simulated fixture is
rejected with `real_desktop_evidence_unavailable`; it cannot replace host
evidence. A failed preflight, locked/non-interactive session, unavailable
fixture, invalid fixture protocol, missing real-desktop proof, or simulated
delivery writes a schema-valid `blocked` artifact and exits nonzero. `blocked`
is an unsatisfied Windows validation gate, not behavioral acceptance.

The committed artifact currently records the unavailable-host prerequisite.
Do not hand-edit it to `passed`. A real Windows desktop adapter, disposable
target verifier, and direct loopback MCP scenario runner are still required
before it can be replaced with bounded passing evidence.
