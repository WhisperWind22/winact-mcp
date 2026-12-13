# Sanitized source denylist

Denied by default unless a later story explicitly re-reviews and narrows scope. Do not migrate, copy, hash as source input, or use as generated target content.

| Pattern / class | Deny rationale |
| --- | --- |
| `.git/** and git history` | history, refs, objects, reflogs, hooks; not source material for migration |
| `credential and secret material` | identity material, tokens, cookies, passwords, API credentials, auth files, tunnel credentials |
| `agent/runtime workflow metadata and local connector configuration directories` | private workflow state and machine-local connector configuration are not source material |
| `.worktrees/**, worktrees/**` | alternate checkouts and transient branches outside authoritative source |
| `__pycache__/**, .pytest_cache/**, .mypy_cache/**, .ruff_cache/**, .playwright-mcp/**, build/**, dist/**, *.egg-info/**, target/**` | generated caches/build outputs including Rust target trees |
| `backup, temporary, extracted, artifact, output, and run directories` | backups, temporary/generated outputs, run artifacts, and staged outputs |
| `*.log, *.jsonl, transcripts, terminal captures, chat/session dumps` | logs and transcripts may contain sensitive operational data |
| `unreviewed personal media collections, PDFs, images, and screenshots` | personal media is not code input |
| `game/account save files and literal platform-path filenames` | save data and platform-profile paths are sensitive and user-specific |
| `README.md, AGENTS.md, local connector/tunnel scripts, and scripts directories` | documentation/scripts may contain personal defaults; reference only after separate sanitize/rewrite review, not broadly whitelisted |
| `profile directories and config files with personal defaults` | profile defaults must be rewritten from neutral requirements, not copied |
| `unrelated proxy spikes, local interview state, projects, and experiments` | unrelated projects and experimental spikes are outside migration scope |
| `hard-coded host/account/path material anywhere` | copying concrete hostnames, account names, local paths, remote paths, or network addresses is denied; replace with explicit config/placeholders |
| `generated archives/packages (*.zip, *.tar, *.whl, *.egg, *.pyc)` | generated outputs are not source inputs |


## Migration decisions

- Do not migrate denied classes.
- If a later story needs similar functionality, rewrite from public requirements and sanitized interfaces.
- Treat generated outputs, runtime state, local connector state, identities, logs, media, and unrelated experiments as out of scope.
