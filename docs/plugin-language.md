# Plugin language reference

This is the author-facing reference for `syntara.io/v1alpha1`. The JSON Schemas in [`../contracts/schemas/v1alpha1`](../contracts/schemas/v1alpha1) are normative and reject unknown fields.

## Common envelope

Every plugin inventory and target document starts with this envelope.

| Key | Meaning |
| --- | --- |
| `apiVersion` | Contract version. Use `syntara.io/v1alpha1`. |
| `kind` | Document type; determines the schema and required fields. |
| `metadata` | Human-facing identity. A plugin uses `namespace`, `name`, `version`, `displayName`, and `description`. Target documents omit `namespace` and `version`. |
| `metadata.namespace` | DNS-like publisher namespace. Plugin only. |
| `metadata.name` | Stable, lowercase document identity. |
| `metadata.version` | Semantic plugin release version. Plugin only. |
| `metadata.displayName` | Short UI label. |
| `metadata.description` | User-facing explanation of the plugin or target. |
| `metadata.tags` | Optional discovery labels: up to 32 unique strings of 1–64 lowercase characters, digits, and hyphens (lowercase kebab-case, no leading or trailing hyphen). Compilation preserves them verbatim in the compiled descriptor. |

## Terms and execution model

A **step type** is a concrete catalog capability such as **HTTP Request**,
**Create GitHub Issue**, or **Launch AAP Job Template**. Every step type has
one lowercase **category**: `action`, `control`, or `trigger`. `Action` category step
types cover domain integrations, API calls, scripts, and data manipulation;
`Control` maps to `control`; and `Trigger` maps to `trigger`. Category states
the capability's architectural role; it does not choose its execution owner.
A **Runner** is either Syntara's `platform-runner` or an author-owned
`custom-runner`. **Execution** is the invocation of the selected step type
through that runner or, for control and ingress step types, through the
platform control plane.

```text
Step type -> Category -> Runner -> Execution
Launch AAP Job Template -> action -> platform-runner -> launches the selected job template
HTTP Request -> action -> platform-runner -> sends the configured request
Create GitHub Issue -> action -> custom-runner -> the pinned runner invokes the typed implementation
Launch production inventory sync -> control -> platform-runner -> invokes the selected workflow in the control plane
Pull request webhook -> trigger -> platform-runner -> webhook ingress delivers the event in the control plane
```

Use a Control step type for orchestration behavior in the control plane, such
as invoking a workflow or composing execution flow. A Control step type is
not a generic label for every catalog capability.
`spec.invocation.kind: orchestration` identifies control-flow metadata; a
Control step type that invokes a named workflow uses
`spec.invocation.kind: workflow-invocation` and
`spec.invocation.workflow`. Category is unrelated to a terminal failure's
`error_code` classification.

## `kind: Plugin`

Schema: [`plugin.schema.json`](../contracts/schemas/v1alpha1/plugin.schema.json). This is the release inventory at `plugin.yaml`.

| Key | Meaning |
| --- | --- |
| `spec.targets` | Required list of contained YAML target paths. These are step types, integration types, and credential recipes included in the release. |
| `spec.documentation.path` | Required contained UTF-8 Markdown file published with the plugin. |
| `spec.workloads.<id>.image` | Logical image ID for a named workload. Required for custom-runner Step types; these IDs are not registry references. |
| `spec.providers` | Optional declarative form-provider image definitions. Each item has an `id` and a logical `image` ID. |

Declare a non-empty `spec.workloads` map when the plugin has a custom-runner
Step. A custom-runner Step selects a declared ID with `spec.runtime.workload`.
If there is exactly one workload, the Step can omit that field and selects it
implicitly. When there are multiple workloads, every custom-runner Step must
name one. Platform-runner Steps must not declare `spec.runtime.workload`;
platform-only plugins do not need a workload declaration.

For example, these excerpts declare two workloads in `plugin.yaml` and select
one in an Action manifest:

```yaml
# plugin.yaml
spec:
  workloads:
    issue-worker:
      image: issue-worker
    report-worker:
      image: report-worker
---
# Action manifest
spec:
  runtime:
    kind: custom-runner
    entryPoint: example.create_issue:CreateIssueStep
    workload: issue-worker
```

For new custom-runner releases, define the available image options and immutable
image digests in a separate `kind: RuntimeBinding` manifest. See the
[RuntimeBindings guide](runtime-bindings.md) and the source/resolved schemas in
the contracts bundle. A workload image can then be updated without changing
the plugin artifact when the step contract stays the same.

## `kind: Action`

Schema: [`action.schema.json`](../contracts/schemas/v1alpha1/action.schema.json). An `Action` step type (category `action`) performs a domain operation or integration.

| Key | Meaning |
| --- | --- |
| `spec.runtime.kind` | Required execution owner: `platform-runner` or `custom-runner`. |
| `spec.runtime.implementation` | Required for `platform-runner`; a registered step type reference in `<namespace>.<plugin>.<step>@version` form, with a SemVer 2.0.0 version (including optional prerelease and build metadata), such as `example.hello-world.hello@0.1.0`. Forbidden for `custom-runner`. |
| `spec.runtime.operation` | Optional HTTP operation metadata for the built-in `syntara.http.request@<version>` platform runner: an inert method, relative path, and optional mappings. Forbidden for `custom-runner` and all other implementations. |
| `spec.runtime.entryPoint` | Required for `custom-runner`; an opaque handler identifier for the step type implementation inside the digest-pinned workload image: 1 to 256 printable ASCII characters without whitespace. Syntara never parses it; the image's server dispatches by step revision ID and resolves the value by its own language's convention (`module:Class` for the Python adapter, such as `python_steps.create_issue:CreateIssueStep`). It is an implementation identity, not a placement decision: Syntara policy may run it in the selected host execution path or delegate it to the Execution Plane. |
| `spec.runtime.workload` | A workload ID declared in the plugin's `spec.workloads`. Required for `custom-runner` when more than one workload is declared; otherwise the sole workload is selected implicitly. Forbidden for `platform-runner`. |
| `spec.domain` | Optional qualified domain identifier that groups an Action step type independently of its runner. |
| `spec.integrationType` | Optional qualified integration type required by the step type. A workflow selects an instance of this type, not raw credentials. |
| `spec.input` | Required input JSON Schema source. |
| `spec.inputPresentation` | Optional versioned, declarative input-form presentation. The validation and data contract remains `spec.input`. |
| `spec.output` | Required JSON Schema source for the step type's business result. |
| `spec.error` | Optional JSON Schema source for failure details, separate from the successful business result schema in `spec.output`. |

Custom-runner step types implement `spec.runtime.entryPoint` in the language of
their workload image. The Python adapter uses the typed Python API; see
[Typed Python step types](runtime-and-oci.md#typed-python-step-types). Other
languages serve the container ABI themselves; see
[Workload servers in other languages](runtime-and-oci.md#workload-servers-in-other-languages)
and the [Go](../examples/go-steps) and
[TypeScript](../examples/typescript-steps) examples.

Platform-runner references identify a step type in any registered plugin. Compilation
preserves the reference; the AO Plugin Registry resolves its image, entry point,
and ABI during registration. Example references are placeholders and must name
an implementation available in the target installation.

### HTTP operation

Schema: [`http-operation.schema.json`](../contracts/schemas/v1alpha1/http-operation.schema.json).
An Action using `syntara.http.request@<version>` may declare this operation under
`spec.runtime.operation`. The separate
runtime-only HTTP context uses `driver: http.v1`; this is a context label, not
the Action's runner or implementation reference.

| Key | Meaning |
| --- | --- |
| `method` | HTTP method declared by the action. |
| `path` | Origin-less relative path template. It cannot select an endpoint. |
| `requestMap` | Optional mapping from action input fields to a JSON request body. |
| `responseMap` | Optional mapping from response fields to the action output. |

The plugin never declares an origin, authorization header, secret, command, or container image for a `platform-runner` action. Syntara resolves those pieces after installation.

## `kind: Control`

Schema: [`control.schema.json`](../contracts/schemas/v1alpha1/control.schema.json). A `Control` step type category represents orchestration behavior and uses the same runner declaration as every other executable step type.

`spec.invocation.kind: orchestration` identifies control-flow metadata. Use
`workflow-invocation` together with `spec.invocation.workflow` for a Control
step type that invokes a named workflow. `spec.runtime` selects the approved
`platform-runner` or `custom-runner`; `entryPoint` identifies a custom-runner
implementation and `implementation` identifies a platform runner. Control contracts
define public input and business-result output schemas and may optionally
declare a separate error schema. For a `workflow-invocation`, the parent
Control step type consumes the child workflow's declared result; the parent's
`spec.output` describes the result exposed by that invocation. Runtime wrapper
failure metadata is separate from both schemas.
`spec.integrationType` optionally declares the integration and its reachable
credential recipes for a Control step type.

### Subworkflow composition

A synchronous subworkflow call needs no new step type category. The parent side is
a Control with `spec.invocation.kind: workflow-invocation` and the
`syntara.workflow.invoke@1.0.0` platform-runner implementation; the child side
is a Trigger on the `subworkflow.v1` driver, which declares its platform driver
in `spec.driver` and its executor separately in `spec.runtime`. The child
Trigger carries the child workflow's parameter schema in `spec.configuration`
and passes its input through to the child run unchanged, so the parameters are
defined per workflow rather than fixed per step type.

These contracts express the composition seams, but they are **not yet a
confirmed fit** for AO's ANSTRAT-2347 implementation. Recorded gaps:

- `spec.invocation` has no trigger selector. AO's `sub_workflow` node requires
  a `trigger_node_id`, because a child workflow can have several Subworkflow
  Triggers.
- `spec.invocation.workflow` is a `qualifiedIdentifier`; AO references the
  child by a UUID `workflow_id`, which no qualified identifier matches.
- The parent's `spec.output` is the child's declared business result. AO's
  `sub_workflow` result is child execution metadata (`child_execution_id`,
  `child_workflow_version`, `child_status`, Step-keyed `outputs`).

`spec.invocation.workflow` is a qualified identifier with no version segment,
so a parent names a child workflow but cannot pin a published version of it;
version resolution is a control-plane concern. Nothing in these contracts binds
the parent's `spec.input` to the child Trigger's declared event payload, or the
child's terminal result to the parent's `spec.output`. Both agreements are
authoring obligations that an author verifies with their own tests.

See [`examples/subworkflow-composition`](../examples/subworkflow-composition)
for a worked parent-and-child workspace.

## `kind: IntegrationType`

Schema: [`integration.schema.json`](../contracts/schemas/v1alpha1/integration.schema.json). An integration type describes the reusable connection shape a user can create.

| Key | Meaning |
| --- | --- |
| `spec.id` | Qualified, stable integration identifier, for example `acme.github.connection`. |
| `spec.endpointKinds` | Allowed endpoint categories supplied by the integration form. |
| `spec.credentialTypes` | Credential recipe IDs accepted by the integration. |
| `spec.configuration` | JSON Schema source for non-secret integration configuration. |

## `kind: CredentialRecipe`

Schema: [`credential-recipe.schema.json`](../contracts/schemas/v1alpha1/credential-recipe.schema.json). It defines the secret shape; it does not contain a secret value.

| Key | Meaning |
| --- | --- |
| `spec.id` | Qualified, stable credential type identifier. |
| `spec.integrationType` | Integration type that can use this recipe. |
| `spec.credentialSchema` | JSON Schema source for credential fields. |
| `spec.secretFields` | Names of fields that Syntara stores and handles as secrets. |
| `spec.issuance.kind` | Credential acquisition mechanism: `static-bearer.v1`, `oauth2-authorization-code.v1`, or `jwt-token-exchange.v1`. |
| `spec.issuance.scopes` | Required OAuth scopes for `oauth2-authorization-code.v1`. |
| `spec.issuance.pkce` | Must be `true` for OAuth authorization-code issuance. |
| `spec.issuance.audience` | Required token-exchange audience for `jwt-token-exchange.v1`. |

## `kind: Trigger`

| Kind | Schema | Key fields |
| --- | --- | --- |
| `Trigger` | [`trigger.schema.json`](../contracts/schemas/v1alpha1/trigger.schema.json) | `spec.driver`, `spec.runtime`, `spec.configuration`, `spec.input`, `spec.output`, optional `spec.error` and `spec.integrationType` |
| `TriggerDriver` | [`trigger-driver.schema.json`](../contracts/schemas/v1alpha1/trigger-driver.schema.json) | `spec.id`, `spec.transport`, `spec.events` |
| `TriggerEventMapping` | [`trigger-event-mapping.schema.json`](../contracts/schemas/v1alpha1/trigger-event-mapping.schema.json) | `spec.driver`, `spec.event`, `spec.configuration`, `spec.output` |

`Trigger` refers to the step type category `trigger`. `Trigger.driver` chooses a versioned platform
ingress driver, while `spec.runtime` selects the runner that implements the
step type. `spec.configuration` is driver-owned setup and is not runtime
input. `spec.input` and `spec.output` are the public event and business-result
contracts. Optional `spec.error` describes the complete structured error result.
Optional `spec.integrationType` declares the integration and its reachable
credential recipes for a Trigger step type.
The runtime also enforces the SDK base fields; without `spec.error`, the SDK
base schema is used. Neither schema describes the runtime wrapper itself.
A declared `spec.error` must still admit the SDK's wrapper errors — every
wrapper error, `INVALID_INPUT` included, is validated against it — so the
compiler rejects an `error` schema that cannot carry the wrapper codes
(`INVALID_INPUT` and `BUSINESS_RULE_FAILED`).
The same category also represents a child-workflow entry in reference-mode
composition; its declared public output is the result consumed by the parent
`Control` step type, not the results of the child's internal step type.
`TriggerDriver.transport` is one of
`webhook`, `schedule`, `event-source`, or `poll`.

## Compiled `PluginDescriptor`

The compiler emits a strict
[`plugin-descriptor.schema.json`](../contracts/schemas/v1alpha1/plugin-descriptor.schema.json)
document. Each compiled executable target carries its canonical `kind`, plus
`schemaDigests` for every materialized schema.
The digest is the canonical JSON SHA-256 of that resolved schema. Consumers
must reject unknown fields, an unknown or unsupported `kind`, duplicate target
identities, or a schema
whose digest does not match its content.

### Revision identities

The compiler also emits `spec.plugin_revision_id`, `spec.sdkVersion`, and a
`step_revision_id` on each Action, Control, and Trigger target. Authors do not
write these fields. IDs are lowercase `sha256:` digests. `sdkVersion` is the
installed `syntara-plugin-sdk` version expressed as SemVer; for example, the
Python distribution version `0.1.0a1` compiles to `0.1.0-alpha.1`.

The versioned `syntara.compiled-contract/v1` projection is hashed using SHA-256
over canonical UTF-8 JSON: keys are sorted by Unicode code point, insignificant
whitespace is removed, non-ASCII characters are unescaped, and non-finite
numbers are rejected. Arrays retain order. The projection's `projection` and
`kind` fields domain-separate it, so a changed algorithm requires a new
projection version. Serialization follows `canonical_json_bytes`, including
Python JSON-number rendering (`1.0`, `-0.0`, and `1e-07` remain distinct
spellings); object keys and strings are not Unicode-normalized.

The plugin projection contains `projection`, `kind: "plugin"`, and the complete
compiled descriptor without generated IDs or `sdkVersion`. It excludes every
workload binding referenced by a custom-runner target because that image embeds the registration
manifest containing these IDs. Provider-only and unreferenced workload bindings
remain in the projection. The step type projection contains `projection`,
`kind: "step"`, the plugin's namespace/name/version, `contractBundleDigest`,
and the complete compiled target without its generated ID.

**Step type revision change rule:** The compiler creates a new `step_revision_id`
when any part of that projection changes. This includes the plugin
namespace/name/release version; the step type's category and input, output, or
error contracts; its runtime kind, ABI, and declared entry point or
implementation reference; and the contract-bundle
digest. A platform-runner implementation reference is part of the compiled
target and therefore participates in both revision projections.

A step type revision does not change for an SDK package version, workload image
repository, image digest, or registration-time image selection; for another
step type; or for plugin documentation. The latter two changes can create a new
`plugin_revision_id` without changing this step type's revision.

Recompiling unchanged author inputs with a different SDK version preserves both
revision IDs, provided the compiled contract and contract bundle are unchanged.
The version remains in the descriptor and registration manifest, so their bytes
and the plugin artifact digest can still change. A registration manifest must
match its particular descriptor, including `sdkVersion`.

Earlier prerelease builds incorrectly included `sdkVersion` in the v1
projection. This correction changes their revision IDs, and the current
validator rejects their old IDs. Recompile those descriptors and regenerate
registration manifests and custom-runner images, then update the corresponding
bindings and installed references before dispatching the corrected revisions.
Coordinate the corrected contracts implementation with every descriptor
validator, including the Execution Plane: validators using the old projection
reject corrected IDs, while corrected validators reject old IDs.
Future changes to the projection algorithm require a new projection version.

Revision IDs identify compiled contracts, not image bytes. The workload image
digest remains separately bound in `spec.workloads` and in the complete
descriptor and OCI artifact. Different images can therefore share contract IDs
and must be distinguished by their pinned image digests.

## Schema sources

`input`, `output`, `error`, `configuration`, and `credentialSchema` use a document source:

| Shape | Meaning |
| --- | --- |
| `kind: inline` with `value` | The JSON Schema or mapping is embedded in the YAML file. |
| `kind: asset` with `path` | The JSON Schema or mapping is a contained file bundled in the OCI artifact. |

Use `asset` for reusable or substantial schemas. Both forms are immutable parts of the compiled plugin artifact.

Every schema document — inline or asset — must declare
`$schema: https://json-schema.org/draft/2020-12/schema`; other drafts and
missing declarations are rejected. Only the `date-time` and `uri` formats are
asserted; every other `format` name is an annotation that never rejects a
value.

Compiled digests and revision IDs serialize documents with
[RFC 8785](https://www.rfc-editor.org/rfc/rfc8785), whose I-JSON input model
requires numbers an IEEE 754 double carries exactly. A document source
containing an integer outside ±2**53 that the double format cannot represent
exactly (for example a full int64 bound like `9223372036854775807`) is
rejected at compilation with a remediation diagnostic; use a bound within
±2**53 or express the limit as a string. YAML sexagesimal (base-60) numbers
like `1:30.0` follow the same rule: the exact base-60 value must be a number
the double format carries exactly.

### Deprecate an input field

Add `deprecated: true` to an input field when callers should migrate away
from it. Use it directly under the input schema's root `properties` for an
Action, Control, or Trigger. The same annotation works in `kind: inline`
schemas and schema assets. The standard boolean flag is enough to mark a
field. Add `x-syntara-deprecation` alongside it if callers need more guidance.

```yaml
$schema: https://json-schema.org/draft/2020-12/schema
type: object
properties:
  repositoryName:
    type: string
    deprecated: true
    x-syntara-deprecation:
      message: Use repository instead.
      replacement: /repository
      removalVersion: 2.0.0
  repository:
    type: string
```

All three extension fields are optional. `message` must contain text.
`replacement` is a JSON Pointer into the input payload, starting with `/`.
For example, `/repository/name` points to a nested value. `removalVersion`
uses the same syntax as the plugin's `metadata.version` and records a planned
release. See the [normative annotation rules](../contracts/README.md#step-input-deprecation-annotations).

Deprecation leaves input validation and execution behavior to the existing
schema and step implementation. Keep the old field in the schema while you
support it and decide how the step handles requests that supply both fields.
Publish a schema and implementation change when you remove the old field.
The SDK checks metadata on directly declared top-level input properties.
This check skips nested properties and does not follow `$ref` or schema
composition to discover deprecated fields.

Both annotations are preserved in the compiled input schema and packaged
descriptor. Adding or editing either changes the input schema digest and
the step and plugin revision IDs, even when the same payloads remain valid.

### Input presentation

An executable step type may add `spec.inputPresentation` when the form needs
layout or widget hints that JSON Schema does not express. `renderer` is
`rjsf.v1`, and `uiSchema` is an inline or asset-backed native RJSF uiSchema.
YAML and JSON assets are supported.

```yaml
inputPresentation:
  renderer: rjsf.v1
  uiSchema:
    kind: asset
    path: ui/create-issue.yaml
```

When this section is absent, Syntara derives controls from the input JSON
Schema. The uiSchema is presentation-only: it cannot relax validation or change
the submitted data shape. It is declarative data, not executable JavaScript,
and must not contain credentials. The UI validates renderer-specific options
and widgets when it renders the form.

Conditional fields remain part of the input contract. Define them with JSON
Schema `if`, `then`, and `else`; use the uiSchema only to choose their widgets
and placement. The `python-steps` `create-issue` example demonstrates text,
textarea, select, number, checkbox, date, and password controls, with different
fields shown for bug and feature requests. Its API token field is test-only and
does not demonstrate production credential delivery.

### Form and result descriptions

Every schema source is a JSON Schema 2020-12 document. Use its standard
`description` annotation on the root object and on every user-facing property.
Syntara preserves those annotations in inline schemas and bundled schema
assets, so a form can show field guidance and an inspector can explain output
and error fields without a separate UI-specific metadata format.

```yaml
type: object
description: Inputs needed to create the requested resource.
properties:
  name:
    type: string
    description: Human-readable name for the new resource.
```

Descriptions are documentation only: they do not change validation or expose
credentials. Apply the same pattern to step type `input`, `output`, and
optional `error`, as well as integration `configuration` and credential schemas.

## More contracts

The catalog index, runtime work items, provider protocol, and container ABI are platform-facing contracts rather than normal plugin authoring YAML. Read [runtime and OCI model](runtime-and-oci.md) and the relevant schema files when working on those boundaries.
