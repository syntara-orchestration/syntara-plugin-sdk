# Syntara Plugin SDK documentation

Choose the guide that matches what you are doing.

| If you want to… | Read… |
| --- | --- |
| Install the CLI or prepare a source checkout | [Installation](installation.md) |
| Create and package a first plugin | [Getting started](getting-started.md) |
| Follow the whole authoring workflow, from planning a step type to composing workflows | [Step type authoring and composition guide](authoring-guide.md) |
| Configure a plugin, publish an artifact, or update a catalog | [User guide](user-guide.md) |
| Understand every YAML manifest field | [Plugin language reference](plugin-language.md) |
| Configure `syntara-plugin.yaml` | [Build settings reference](build-settings.md) |
| Build, publish, and transfer independent RuntimeBinding releases | [Runtime bindings and independent workload releases](runtime-bindings.md) |
| Test step type implementations locally | [Testing reference](testing.md) |
| Run one step type locally from source or a running image | [Running locally](running-locally.md) |
| Contribute to the SDK or change a contract | [Developer guide](developer-guide.md) |
| See what an SDK change does to the maintained step types | [Step type compatibility check](step-type-compatibility.md) |
| Prepare or approve a Python package release | [Release guide](releasing.md) |
| Understand the OCI artifact and container ABI boundaries | [Runtime and OCI model](runtime-and-oci.md) |
| Understand what the credential scan does and does not prevent | [Credential scan security boundary](credential-scan-boundary.md) |
| Understand the current SDK architecture and review boundaries | [Architecture overview](architecture/overview.md) |
| Understand the partial-result progress event design | [Partial-result progress events](partial-result-progress.md) |

## Normative sources

The human-readable reference explains the authoring language, but the versioned
JSON Schemas under [`../contracts/schemas/v1alpha1`](../contracts/schemas/v1alpha1)
are normative. Use them for an editor integration, another language SDK, or a
strict validator. The shared test inputs are under
[`../contracts/fixtures`](../contracts/fixtures), and the container ABI source
is [`../contracts/proto/syntara_plugin/runtime/protocol/container.proto`](../contracts/proto/syntara_plugin/runtime/protocol/container.proto).

## Design records

Design records live in [`../.sdlc/adrs`](../.sdlc/adrs):

- [SDK repository layout](../.sdlc/adrs/0001-language-sdk-layout.md)
- [Catalog index OCI artifact](../.sdlc/adrs/0002-catalog-index-oci-artifact.md)
- [Catalog publication boundaries](../.sdlc/adrs/0003-bounded-catalog-index-publication.md)
- [Plugin publication boundaries](../.sdlc/adrs/0004-bounded-plugin-artifact-publication.md)
- [Generic container request hash](../.sdlc/adrs/0005-generic-container-request-hash.md)
- [Custom-runner preview scope](../.sdlc/adrs/0006-deferred-custom-runner-build-ux.md)
- [SDK local test harness](../.sdlc/adrs/0007-sdk-testing-harness.md)
- [Testing harness inside the SDK distribution](../.sdlc/adrs/0008-testing-harness-inside-sdk.md)
- [Local credential delivery (superseded)](../.sdlc/adrs/0009-local-credential-delivery.md)
- [Separate runtime release lifecycle](../.sdlc/adrs/0010-separate-runtime-release-lifecycle.md)
- [Invocation-scoped credential callbacks](../.sdlc/adrs/0011-credential-callback.md)
- [Container Toolbox boundary](../.sdlc/adrs/0012-container-toolbox.md)
- [Caller-owned runtime context](../.sdlc/adrs/0013-caller-runtime-context.md)
- [Terminal structured Toolbox logs](../.sdlc/adrs/0013-toolbox-logging.md)
- [Credential-safe Toolbox log delivery](../.sdlc/adrs/0016-credential-safe-toolbox-logs.md)
- [Language-neutral custom-runner entry points](../.sdlc/adrs/0014-language-neutral-entry-points.md)
- [Partial-result progress data](../.sdlc/adrs/0015-partial-result-progress.md)

- [Credential authenticate and test extension proposal v1](../.sdlc/proposals/credential-authenticate-test-v1.md)
