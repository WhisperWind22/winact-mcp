# WinAct documentation

Choose the [portable Windows x64 ZIP](../README.md#portable-windows-x64) or
[install from source](../README.md#install-from-source-on-windows). Then
[connect over stdio](../README.md#start-and-connect) using `observe`. For desktop input,
read the [security model](security-model.md) before enabling control.

## Use the server

| Guide | Purpose |
| --- | --- |
| [Usage](usage.md) | Connect an MCP client and perform a supervised desktop workflow. |
| [Configuration](configuration.md) | Actual CLI, environment and TOML settings. |
| [Troubleshooting](troubleshooting.md) | Diagnose refusals and understand unsupported behavior. |
| [Security model](security-model.md) | Network, input, filesystem and client trust boundaries. |
| [Extensions](extensions/index.md) | Optional semantic reads, WoW/script, UFO and native integrations. |
| [Alternatives](alternatives.md) | Documented trade-offs against related projects. |

## Develop and validate

| Guide | Purpose |
| --- | --- |
| [Architecture](architecture.md) | Source layout, responsibilities and compatibility rules. |
| [Development roadmap](development-roadmap.md) | Completed offline foundations and remaining work. |
| [Windows validation plan](windows-validation-plan.md) | Exact-artifact checks, debugging order and native completion tasks. |
| [Semantic UIA contract](semantic-uia-contract.md) | Opt-in COM observation process, reference lifetime, privacy and remaining Windows acceptance. |
| [Contributing](../CONTRIBUTING.md) | Development setup, tests, lint and typing. |
| [Windows smoke](windows-smoke.md) | Short check on a disposable unlocked desktop. |
| [Windows input checks](windows-input-phase3-smoke.md) | Input, cleanup and target-specific validation. |
| [Windows host E2E](windows-host-e2e.md) | Installed-wheel transport and desktop fixture matrix. |
| [Desktop deployment](windows-desktop-deployment.md) | Maintainer-built signed bundles and installer lifecycle. |
| [Elevation and UAC](elevation-and-uac.md) | Optional signed consent broker and its limitations. |

## Publish source or packages

| Guide | Purpose |
| --- | --- |
| [Publication review](publication-review.md) | Current-tree privacy review, cleanup and validation scope. |
| [Release checklist](release-checklist.md) | Manual GitHub Actions build, artifact checks, Windows acceptance and publication. |
| [Provenance](provenance.md) | Source and dependency provenance, existing Apache-2.0 license. |
| [Third-party notices](../THIRD_PARTY_NOTICES.md) | Dependency and generated-binding notices. |
| [Compatibility inventory](migration-matrix.md) | Historical tool names retained by the current registry. |

Internal agent planning, transcripts and superseded incident reports are not part
of the public documentation. Current behavior belongs in the maintained guides;
user-visible changes belong in the [changelog](../CHANGELOG.md).
