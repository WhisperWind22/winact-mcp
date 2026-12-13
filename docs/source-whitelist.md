# Sanitized source whitelist

Scope: reviewed source inputs from `SOURCE_REPO` that may inform migration. All entries are read-only source inputs; generated caches, history, credentials, logs, backups, saves, and unrelated projects remain denied.

| Canonical path | Disposition | Migration rationale | Sanitization notes |
| --- | --- | --- | --- |
| `SOURCE_REPO/desktop_security.py` | code | token/session/input-desktop diagnostics and fail-closed input preflight | Adapt into lazy packaged backend; no machine-local identities. |
| `SOURCE_REPO/uac_broker.py` | code | fixed prompt-bound consent broker and expiring single-use IDs | Adapt to packaged COM interfaces and Win32 process queries; no source-local configuration or new dependencies. |
| `SOURCE_REPO/windows_gui_mcp.py` | code | authoritative monolith containing all @mcp.tool() endpoints; migrate by splitting into public modules while preserving endpoint compatibility; sanitize embedded operational defaults during rewrite. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/action_engine.py` | code | batch/play_script validation and target-guard helpers; migrate into shared action orchestration module. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/capture_backends.py` | code | capture backend abstraction and monitor/window targeting logic; migrate into capture module plus native sidecar adapter. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/control_state.py` | code | control lease state machine; migrate into security/input guard module. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/diagnostics_util.py` | code | JSONL tailing, metrics, HTML trace, and bundle helpers; migrate into diagnostics module with path policy review. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/input_backends.py` | code | keyboard/mouse backend abstraction; migrate into input module and keep backend selection configurable. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/input_state.py` | code | held-input registry and cleanup helpers; migrate into input safety module. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/ocr_backend.py` | code | lazy OCR backend integration; migrate into vision/ocr optional extra. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/profiles.py` | code | named profile merge helpers; migrate as profile config support after sanitizing bundled defaults. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/sidecar.py` | code | native capture sidecar client/supervisor; migrate into native extension boundary. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/verify_util.py` | code | visual verification, template, color, and adaptive settle utilities; migrate into vision/verification module. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/winact_config.py` | code-sanitize | configuration, allowed-root, destructive-policy, and redaction helpers; use as code input but rewrite/sanitize any environment-specific defaults. | Sanitize/rewrite environment-specific host, account, path, key, token, password, and personal-default material before use. |
| `SOURCE_REPO/ufo_remote.py` | reference-only-sanitize | UFO bridge reference for the ufo extension; contains host/account/path assumptions and must be rewritten behind explicit config. | Reference-only; do not copy as implementation. Sanitize/rewrite environment-specific host, account, path, key, token, password, and personal-default material before use. |
| `SOURCE_REPO/winact-native/Cargo.toml` | reference-only | native sidecar crate manifest; use for native extension dependency/build inventory. | Reference-only; do not copy as implementation. No broad copy; preserve behavior only. |
| `SOURCE_REPO/winact-native/src/main.rs` | code | native Windows Graphics Capture sidecar implementation; migrate under native extension without target build artifacts. | No broad copy; preserve behavior only. |
| `SOURCE_REPO/pyproject.toml` | reference-only | package metadata, tool configuration, and dependency groups; use for packaging/test planning only. | Reference-only; do not copy as implementation. No broad copy; preserve behavior only. |
| `SOURCE_REPO/requirements_mcp_windows.txt` | reference-only-sanitize | dependency list and setup notes; use for dependency inventory but sanitize comments/local paths. | Reference-only; do not copy as implementation. Sanitize/rewrite environment-specific host, account, path, key, token, password, and personal-default material before use. |
| `SOURCE_REPO/config.toml.example` | reference-only-sanitize | configuration shape example; do not copy values directly, rewrite with neutral placeholders. | Reference-only; do not copy as implementation. Sanitize/rewrite environment-specific host, account, path, key, token, password, and personal-default material before use. |

## Explicit non-whitelist notes

- Agent instruction files, local connector metadata, README material, shell scripts, and config examples are not broadly whitelisted. Only `config.toml.example` is admitted as sanitize/rewrite reference for schema shape.
- Any personal/default host, account, path, credential, or operational tunnel detail found in an allowed file is treated as rewrite-only context, not copyable source.


## Decision legend

- `code`: reference/adapt behavior by rewriting into public modules; do not copy wholesale.
- `code-sanitize`: adapt only after replacing environment-specific defaults with explicit config.
- `reference-only`: use for planning and compatibility checks; do not migrate implementation text.
- `reference-only-sanitize`: use only for shape/intent; rewrite all environment-specific material.
