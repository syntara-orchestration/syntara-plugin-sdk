# Run a step type locally

This page explains the `syntara-plugin run` command: how to validate an
invocation's inputs and execute one custom-runner step type on your own machine,
either from your workspace source or against a running workload runtime,
without a cluster or a full end-to-end test suite.

## Objective

After this page you can:

- print the input contract of one step type and a schema-shaped template for it;
- validate inputs before anything executes;
- run the step type from source and read its result;
- run the same step type against an already-running workload runtime.

## Prerequisites

- A plugin workspace with a `plugin.yaml` that declares at least one
  custom-runner step type target. The
  [python-steps example](../examples/python-steps) is used throughout; clone
  this repository to follow along.
- The CLI installed: see [Installation](installation.md).

## Quickstart

From the repository root, run one of the example's targets without inputs
(the workspace declares two, so the target is named):

```sh
syntara-plugin run --manifest examples/python-steps/plugin.yaml create-issue
```

The command does not execute anything. It prints a template on stdout
(sensitive fields are omitted rather than filled with their declared
defaults):

```json
{
  "priority": "low",
  "title": ""
}
```

and a field summary plus guidance on stderr:

```text
Inputs for example.python-steps.create-issue (Action):
  api_token  string   optional, default ***, sensitive
                      Secret token; never echoed into outputs or errors.
  priority   string   optional, default "low", one of: low, medium, high
  title      string   required

The template is schema-shaped, not business-valid. Fill in real values.

Nothing was executed. Next:
  syntara-plugin run --manifest examples/python-steps/plugin.yaml create-issue --input-file input.json
```

Save the template, fill in real values, and run again:

```sh
syntara-plugin run --manifest examples/python-steps/plugin.yaml create-issue > input.json
$EDITOR input.json
syntara-plugin run --manifest examples/python-steps/plugin.yaml create-issue --input-file input.json
```

```text
Target:         example.python-steps.create-issue
Mode:           source
Input:          {"api_token": "***", "priority": "low", "title": "Broken build"}
Invocation:     run-e5f3a6bc796e40e28e2cc298d7863c1f
Status:         0
Status message: Completed

Output:
{
  "issue_url": "https://issues.example.test/broken-build"
}
```

Labels align into a column and are bold on an interactive terminal; output is
plain when piped or redirected, and `NO_COLOR` disables the bolding.

The exit status is `0` when the step type completes with status `0`.

## Selecting the target

The command resolves the target to run in this order:

1. the full step type identity, for example `example.python-steps.create-issue`;
2. the declared entry point string, for example `python_steps.create_issue:CreateIssueStep`;
3. a unique short name, for example `create-issue`.

When you omit the target, the command infers it only when the workspace
declares exactly one runnable target. Otherwise it lists the choices and exits
`2` without executing:

```text
error: this workspace declares more than one runnable target
  example.python-steps.create-issue    Action   python_steps.create_issue:CreateIssueStep
  example.python-steps.record-opened   Trigger  python_steps.record_opened:RecordOpenedStep

Next:
  syntara-plugin run example.python-steps.create-issue
```

Only custom-runner targets can run locally. A platform-runner target is a
declarative manifest executed by Syntara's managed runner; the command
explains this and suggests `syntara-plugin inspect` instead of executing it.

The workspace defaults to `./plugin.yaml` in the current directory. Pass
`--manifest PATH` (a file or its directory) to name another one, or set
`manifest` in `syntara-plugin.yaml`; see
[Build settings reference](build-settings.md). There is no upward search: the
command never selects a workspace you did not name.

## Supplying inputs

Inputs arrive in one of three ways:

| Path | Command | Notes |
| --- | --- | --- |
| Template | no `--input`/`--input-file` | Prints the template and exits `2`; nothing executes, so no `--credential` is read. |
| Inline JSON | `--input '{"title": "Broken build"}'` | Convenient for quick, non-sensitive values. |
| File or stdin | `--input-file input.json` / `--input-file -` | Preferred for larger payloads and secrets. |

Before anything executes, the parsed input is validated against the compiled
manifest's input schema (JSON Schema Draft 2020-12; format annotations are
checked for the formats the installed `jsonschema` build validates). Every
violation is reported with its RFC 6901 JSON Pointer, and no server is started:

```text
error: input does not satisfy the declared schema for example.python-steps.create-issue
  inputs/title: required property is missing
  inputs/priority: enum constraint is not satisfied

Nothing was executed. Next:
  fix --input and rerun
  or run without --input/--input-file to print a template
```

The input must be a JSON object, may not contain the JSON constants `NaN` or
`Infinity`, and must stay within the container ABI's 1 MiB bound.

### The template is a skeleton, not a payload

The template is deterministic: for each property it takes the first declared
value from `examples[0]`, `default`, `const`, `enum[0]`, a well-known format
hint (for example `date-time`), or a typed empty value (`""`, `0`, `false`,
`[]`, `{}`). Required properties always appear; optional properties appear
only when the schema declares a value for them; required nested objects are
expanded.

The template is schema-shaped, **not business-valid**. It does not satisfy
`pattern`, `minItems`, cross-field rules, external identifiers, or credential
requirements, and it is never executed automatically. The validator's messages
are the guide for completing it.

### Handling secrets

Fields marked `writeOnly`, declared with `format: password`, or named like
credentials (including hyphenated and header-style names such as
`X-Api-Key`, and inside `anyOf`/`oneOf`/`allOf`) are marked `sensitive` in
the summary, and their values are redacted everywhere they could surface:

- the input echo shows them masked (`"api_token": "***"`), in human output and
  in `--json`, including values nested in objects, arrays with sensitive
  `items`, maps whose `additionalProperties` or `patternProperties` schema
  declares every value secret, declarations reached through a local `$ref`,
  and undeclared keys with credential-like names;
- validation errors name the field and the constraint only, never the value,
  and a secret value pasted into a non-sensitive field is scrubbed from the
  error message;
- a step type that interpolates a sensitive value into an exception message, a
  deliberate failure message, its output (values and mapping keys), an
  object reference, a provider code, or a progress update gets that value
  scrubbed to `***` before anything is printed, including the
  `Error detail:` traceback. Registered error codes are public and are preserved;
- the template and field summary never print a declared default, example, or
  enum value of a sensitive field.

A credential supplied with `--credential` is scrubbed the same way: the value
you gave and every value in the delivered credential document are added
to the same set. Non-string credential values are matched in their original
types too, so a step that returns the integer, float, or boolean it was
handed gets it masked — not only its text form. See
[Supplying credentials](#supplying-credentials).

Scrubbing matches the value case-insensitively. Redaction is driven by the
declared schema and the values you supplied, so it cannot catch everything:
a secret hard-coded in step type source, transformed before it is echoed (for
example JSON-escaped or otherwise re-encoded), or placed in an undeclared
field with an innocent name may still appear. In image mode the scrub set
comes from the local workspace's schema, per the documented same-workspace
assumption. Name-based detection is deliberately conservative and may
over-mask a public field like `authorization_url`. Prefer `--input-file`
over `--input` so secret values stay out of your shell history and other
local users' view of `/proc/<pid>/cmdline` in the first place. When a
managed container dies before becoming healthy, its last log lines are
printed to explain why; those lines come from the image itself and are
secret-scrubbed, each full line before any length limit is applied, so a
credential the workload printed as it died is scrubbed from them. Scrubbing
reduces disclosure but can miss transformed values, and anything else the
image printed is carried through. This scrubbing is display-only.
The separate runtime credential scan, and what neither one catches when a
value is transformed, is described in the
[credential scan security boundary](credential-scan-boundary.md).

## Supplying credentials

A step type that declares an `integrationType` reaches the credential recipes that
integration type lists in `credentialTypes`. `--credential NAME=SOURCE`
supplies one of them for this run; repeat the option for several. `NAME` is
the recipe's full identifier, and the recipe must be declared in this
workspace, because a local run compiles nothing else.

| Source | Command | Notes |
| --- | --- | --- |
| Standard input | `--credential NAME=-` | The primary path: the value never reaches disk or your shell history. One credential per run can use it. |
| File | `--credential NAME=file:PATH` | Several per run. Refused when the path is inside the workspace; warns when other local users can read it. |
| Environment | `--credential NAME=env:VAR` | Convenient in a local shell or CI. The CLI reads the variable; the step type implementation never sees one. |
| Inline | — | Refused. A value on the command line is visible in your shell history and in `/proc/<pid>/cmdline`, the same reason `--input-file` exists. |

```sh
printf '%s' "$TOKEN" | syntara-plugin run --manifest plugin.yaml create-issue \
  --input-file input.json --credential example.tracker.api-token=-
```

Everything is checked before anything executes: `NAME` must resolve to a
reachable recipe, fit the callback ABI's 256-character bound, and the value
must satisfy that recipe's
`credentialSchema`. A value that parses as a JSON object is taken as the
complete credential document; any other text is a raw value, wrapped into the
recipe's only declared field, required or optional. A recipe that declares
several fields — however many of them are required — has no
unambiguous wrapping, so it requires the full document:

```text
error: the value supplied for example.tracker.api-token does not satisfy its credential schema
example.tracker.api-token/token: minLength constraint is not satisfied
```

Every field of a credential is secret, so a validation error names the field
and the violated constraint and never the value.

### How it is delivered

Both modes hold the supplied document in memory and deliver it through the
same invocation callback used in production. The step calls
`context.credential(name).read()`; no credential delivery file is written or
mounted. Source mode uses a private local socket; a CLI-managed image uses
mutually authenticated TLS. The response is separate from business events.
See [ADR 0011](../.sdlc/adrs/0011-credential-callback.md).

The report names what was supplied, never its value, and `--json` carries the
same list under `credentials`:

```text
Target:         example.tracker.create-issue
Mode:           source
Input:          {"title": "Broken build"}
Credentials:    example.tracker.api-token
```

The supplied value and every value in the delivered document join the set the
run masks — not only the recipe's declared `secretFields`, so a missing or
partial declaration cannot decide what leaks. Values are matched both as
text (case-insensitively, including their string form when a step
interpolates a number into a message) and, for non-string values, as exact
original-typed matches in step output, so a returned integer, float, or
boolean is masked too. They are scrubbed from the
report, `--json`, errors, hints, progress, step output, and tracebacks
exactly as a sensitive input is. Structured records submitted through
`context.toolbox.log` are also scrubbed when rendered as JSON lines to the
local diagnostic stderr stream. Rendering does not change the wire
`LogBatch`; before delivery, the runtime drops records that match credentials
read during the invocation or whose bounded scan cannot finish (see
[ADR 0016](../.sdlc/adrs/0016-credential-safe-toolbox-logs.md)). That screening
is best effort; never log credential values or other secrets.

`--credential` cannot be combined with `--address` or the `--tls-*` options:
the CLI only supplies credentials to a runtime it starts and authenticates.

## Execution modes

Both modes execute through the SDK's `ContainerClient` over real gRPC, call
`Health` first to check the ABI identifier and that the runtime advertises the
requested step type, and use a 60 second invocation timeout with an empty
runtime context; credentials are supplied only when the step requests them.
The client allows up to five additional seconds to receive the final result or
failure message. This does not extend the step's execution timeout; see
[Execution timeouts](runtime-and-oci.md#execution-timeouts).
The identifier alone cannot distinguish the earlier unary `v1alpha1` protocol;
the client and workload must both implement the current callback protocol.

### Source mode (default)

```sh
syntara-plugin run --manifest examples/python-steps/plugin.yaml create-issue --input-file input.json
```

Source mode compiles the workspace with the same compiler as `validate`,
makes the workspace importable, binds the implementation through the trusted
installed-manifest path (the same compile, install, and drift-check used by
the [testing harness](testing.md)), and serves an in-process gRPC runtime over a private Unix socket. The step type executes over the container ABI exactly as the platform
would invoke it, and the runtime stops when the result arrives.

Making the workspace importable means its root directory is inserted at the
front of the process's module search path for this invocation, exactly like
the generated test suites' `conftest.py` shim: your `module:Class` entry
point must resolve against the workspace, and a workspace file that shadows a
standard-library or SDK module name would take precedence during the run.

Action, Control, and Trigger targets with source manifests are supported.
Source mode runs Python step types only: a target whose entry point the
Python harness cannot resolve as a Python step type (the wrong shape, or a
module absent from the workspace), such as one implemented in
[Go or TypeScript](authoring-guide.md#implement-in-another-language),
stops with exit status 2 and asks you to build the workload image with
`syntara-plugin build`, then run it with `--mode image --release
dist/release.json --image-option <option>`; the shape of the entry point
never decides this, only the load attempt does. A module that exists but
fails to import is Python breakage and exits 1.

### Image mode

```sh
syntara-plugin run --mode image \
  --manifest examples/python-steps/plugin.yaml create-issue --input-file input.json
```

Image mode executes through `ContainerClient` against a workload runtime
serving the container ABI. **By default the CLI manages the container for
you**: it detects Podman (preferred) or Docker, resolves the selected workload
image, runs it, waits for its health endpoint, executes, and removes the
container afterwards. For the multi-image release flow, pass the built release
inventory and the stable option name; the SDK resolves that option to the exact
local image archive:

```sh
syntara-plugin run create-issue --mode image \
  --release dist/release.json --image-option python-pdf \
  --input-file input.json
```

The report shows the image and digest it used:

```text
Target:         example.python-steps.create-issue
Mode:           image
Image:          python-steps-workload
```

The managed container publishes an ephemeral loopback port secured with
mutual TLS generated for this invocation (one throwaway CA plus server and
client certificates, removed afterwards). The managed path requires a Linux
container engine (podman or docker) and openssl: there is deliberately no
cleartext fallback, because a fixed-port unauthenticated listener would let
any local process impersonate the runtime.
The generated private keys stay restricted: the CA and client keys are
owner-only on the host, and the server key is group-readable in your
primary group, which the managed run grants to the container as a
supplemental group (gid 0 under rootless engines, your group id under
rootful ones). No other local identity can read the server key through its
bind mount. That group mapping is only defined where the engine sees the
host's uid and gid semantics, so engines behind a VM boundary (Docker
Desktop, podman machine on macOS) present bind mounts with ownership the
grant cannot match, and a rootful docker remapped through user namespaces
(userns-remap) translates the granted group into a subordinate range.
Non-Linux hosts and remapped engines are refused up front instead of
shipping a key the runtime cannot read. A VM-boundary engine on a Linux
host, such as Docker Desktop for Linux, is not detected: the run starts
and the runtime reports that it cannot read its key. The restricted
delivery is verified on Linux rootless Podman; the rootful group id is
chosen by the same code path and covered by the managed run's tests. On
any other host, use the self-managed `--address` path below.
The managed path never builds or pulls images: a missing image is an error
with the fix, not a side effect, because building requires the author-owned
Containerfile and bindings factory the CLI cannot infer. Build the release
first with `syntara-plugin build`; for a RuntimeBinding release, use the
inventory and option shown above. The managed path uses the workload image ID
declared in the source plugin manifest. A
container whose process exits before its runtime becomes healthy is reported
immediately, with its exit status and the last lines of its log, instead of
waiting out the startup window. The
managed path executes the image your manifest names with the same trust as
running it by hand: only point it at workload images you built yourself. If
neither engine is usable, or the container cannot start, the command reports
one clear error with the next step instead of a traceback. If the CLI is
killed forcefully (`kill -9`) a managed container, its temporary TLS
directory (`syntara-run-tls-*`), or a source-mode runtime directory
(`syntara-run-runtime-*`) can be left behind; find and remove the container
with `podman ps --filter name=syntara-run-` and `podman rm -f <name>`, and
the directories from your temporary directory.

To manage the runtime yourself, pass `--address` and all three `--tls-*`
options for mutual TLS; then the CLI only connects and never starts anything. Two ways to
obtain such a runtime:

1. **The runtime server console script**, entirely on your machine. Write a
   runtime config naming a bindings factory for your steps:

   ```json
   {
     "abi": "syntara.container/v1alpha1",
     "adapter": {"bindingsFactory": "my_plugin.workload_runtime:create_bindings"}
   }
   ```

   ```sh
   SYNTARA_RUNTIME_CONFIG=runtime.json SYNTARA_RESOLVED_EXECUTION=resolved.json \
     SYNTARA_RUNTIME_GRPC_TLS_CERT=server.crt SYNTARA_RUNTIME_GRPC_TLS_KEY=server.key \
     SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA=ca.crt PYTHONPATH=. syntara-plugin-runtime-server
   ```

   The factory is a one-line delegation to `load_plugin_bindings`, which
   returns `StepBindings` that install your step types through
   `InstalledStepManifest.from_manifest`, deriving every step type identity as
   `namespace.plugin.step` from the packaged `plugin.yaml` and each target's
   `metadata.name`; identities are never hard-coded. For one complete,
   copy-pasteable factory, copy the [Existing step types](../examples/existing-step)
   example; the
   [runtime image integration test](../sdks/python/tests/integration/test_runtime_image.py)
   shows the same pattern in a full image build, and
   [the runtime and OCI model](runtime-and-oci.md) describes the adapter
   contract and the format of the trusted resolved execution file. Its revision
   and installed step type identity must match the local compiled target, and custom
   runners must match the image's packaged registration manifest. This bootstrap
   file identifies installed bindings only; the gRPC request supplies the
   invocation/run IDs, input, timeout, and runtime
   context. A runtime you start this way cannot be given `--credential`: the
   command does not own it and cannot mount a file into it. This is also the image pattern the managed path expects:
   install the `syntara-plugin-contracts` wheel on a Python base image, copy
   your plugin sources and runtime config, and set `SYNTARA_RUNTIME_CONFIG`
   and `PYTHONPATH`. Managed image mode supplies the selected local compiled
   revision as read-only execution data when starting the container.

2. **A Podman container with a published port and mutual TLS.** Every TCP
   runtime listener requires mTLS by design. Publish
   `127.0.0.1:<host-port>:50051`, configure the server's TLS material through
   `SYNTARA_RUNTIME_GRPC_TLS_CERT`, `SYNTARA_RUNTIME_GRPC_TLS_KEY`, and
   `SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA`, generate one local CA that signs both the
   server and client certificates, and connect with:

   ```sh
   syntara-plugin run --mode image --address 127.0.0.1:<host-port> \
     --tls-ca ca.crt --tls-cert client.crt --tls-key client.key \
     --manifest examples/python-steps/plugin.yaml create-issue --input-file input.json
   ```

   The three `--tls-*` options must be supplied together, mirroring the
   runtime server's own all-or-nothing TLS rule.

In both paths the local compiled manifest supplies the input schema and
target identity, and the documented assumption is that the runtime was built
from the same workspace. If it was not, the health check and the
advertised-identity check produce an actionable error instead of a confusing
failure.

`--address` and the `--tls-*` options are rejected in source mode: source mode
owns its private Unix socket transport.

## Reading the output

A successful run prints the target identity, mode, the input that executed
(with sensitive fields masked), the invocation identifier, status, and output
JSON. The `--json` document is pretty-printed and additionally carries the
input source (`inputSource`) for programmatic consumers. A deliberate failure
is a valid result, not a transport error: a step type signals it by raising
`StepFailure` from `run()`, and the run exits `1` with a nonzero status, the
status message, and the structured error's code, message, and retryability
preserved:

```text
Target:         example.python-steps.create-issue
Mode:           source
Input:          {"title": "Broken build"}
Invocation:     run-3527941430244a87b9f046a21ce4279f
Status:         1
Status message: The tracker rejected the request.
Error:          DEPENDENCY_FAILED (retryable: true)
Message:        The tracker rejected the request.
```

A step type can also signal a deliberate terminal failure by raising
`ContainerInvocationError` from `run()`: its code, message, retryability,
outcome, and provider code are preserved rather than degraded to
`OUTCOME_UNKNOWN`:

```text
Target:     example.python-steps.create-issue
Mode:       source
Input:      {"title": "Broken build"}
Invocation: run-6b1f0d3c9e2a48f5b7d0c1e3a5f7b9d2
Error:      REMOTE_REJECTED (retryable: true)
Message:    The tracker rejected the request.
Outcome:    not_completed
```

A step type that raises any other unexpected exception is caught and reported
as a safe terminal `OUTCOME_UNKNOWN` failure instead of a result: the
container ABI never carries exception text, because it may contain secrets or
internal details. In source mode the exception happened
in your own process, so the CLI captures the traceback locally and attaches
it:

```text
Target:     example.python-steps.create-issue
Mode:       source
Input:      {"title": "Broken build"}
Invocation: run-9a4f2e6b8d0c4a7f1e3b5d7c9a2f4e6b
Error:      OUTCOME_UNKNOWN (retryable: false)
Message:    The step did not complete.
Outcome:    unknown

Error detail:
  Traceback (most recent call last):
    ...
  RuntimeError: unexpected kaboom
```

In image mode the detail cannot be retrieved (the remote runtime discards
it); the CLI says so and suggests rerunning with `--mode source`. To debug a
failing step type programmatically, the [testing harness](testing.md) also
captures the raised exception in `StepOutcome.raised`.

| Exit status | Meaning |
| --- | --- |
| `0` | The step type completed with status `0`. |
| `1` | The workspace did not compile, the step type completed with a nonzero status or was reported as a terminal failure, or the transport failed. |
| `2` | Usage error: missing or invalid input, unknown or ambiguous target, unreadable input file, or an option used in the wrong mode. |

With `--json`, stdout carries exactly one pretty-printed JSON document on
every exit path; parse stdout only. Stderr keeps the human channels: the
template-mode field summary, anything a step type prints in source mode, progress
under `--verbose`, and warnings. The document has three shapes:

- **Completed invocation** (exit 0, or exit 1 when the step type completed with a
  failure): `ok`, `mode`, `target`, `image`, `inputSource`, `input` with
  sensitive fields masked, `invocationId`, `status`,
  `statusMessage`, `output`, `objectReference`, `outcome`, `errorDetail`,
  `credentials` (the names supplied, never their values), and `error` with
  `code`, `message`, and `retryable`. For a deliberate failure, `errorResult`
  contains its complete shared error object, including any custom fields. A
  terminal failure without a wrapper is reported as `containerFailure`.
- **Usage or setup failure** (exit 2: invalid input, missing manifest, bad
  flag combination): `ok: false` and `error` with `kind`, `message`,
  `detail` (the validation lines), and `nextSteps`, plus `errorResult`.
- **Compilation failure** (exit 1): `ok: false` with `diagnostics` (code,
  location, message, remediation per diagnostic), `errorResult`, and `next`.

Template mode is unchanged by `--json`: stdout stays the raw template so
redirection keeps working.

With `--verbose`, execution progress streams to stderr as
`==> <state> <percent>% <message>` lines. The `output.json` and `output.verbose`
settings are honored with the documented command-line-over-settings
precedence.

## Troubleshooting

Every failure prints the problem and the next command. The complete map:

| Situation | Message and next step | Exit |
| --- | --- | --- |
| No `plugin.yaml` in the current directory | Run from a plugin workspace or pass `--manifest`. | 2 |
| Workspace does not compile | Compiler diagnostics, then `syntara-plugin validate`. | 1 |
| No runnable target | Only custom-runner targets run locally; see `inspect`. | 2 |
| Multiple runnable targets | The target list and a concrete `run` command. | 2 |
| Unknown or ambiguous target | The matches and the full-identity form. | 2 |
| No input supplied | The field summary, the template, and the `--input-file` command. | 2 |
| Invalid input | Every JSON Pointer error, then fix-forward guidance. | 2 |
| Input not a JSON object, malformed, or oversized | The expectation and the limit. | 2 |
| Transport options in source mode | `--address` and `--tls-*` require `--mode image`. | 2 |
| Partial TLS material | The three options must be supplied together. | 2 |
| `--credential` with `--address`/`--tls-*` | The CLI supplies credentials only to runtimes it starts. | 2 |
| Inline credential value | The three sources, and why an inline value is refused. | 2 |
| Unknown credential name | The recipes reachable through the step type's integration type. | 2 |
| Credential fails its schema | Each violated field and constraint, never the value. | 2 |
| Credential file unreadable, empty, or inside the workspace | The path and what to do about it. | 2 |
| Two sources reading standard input | Which options collided, and the alternatives. | 2 |
| Target is platform-runner | Declarative targets cannot run locally; see `inspect`. | 2 |
| Step type module fails to import | The exception with its file and line, then `validate`. | 1 |
| openssl missing for the managed container | Install openssl, or pass `--address` to a runtime you started. | 1 |
| Workload container exits before health | Its exit status and last log lines, then `--mode source`. | 1 |
| Image address unreachable | The address, then start-the-image or `--address`. | 1 |
| ABI mismatch | The supported ABI, then rebuild the image. | 1 |
| Identity not advertised | The advertised list, then check the image's workspace. | 1 |
| Nonzero terminal status | Status, error code, message, retryability. | 1 |
| gRPC or protocol failure | The failure code and a short explanation. | 1 |

## Using the template with an AI assistant

The command is deterministic and AI-free, but it is designed to pair with one.
A productive loop:

1. `syntara-plugin run TARGET > input.json` to get the schema-shaped template.
2. `syntara-plugin inspect` to read the full manifest, including descriptions
   and the output contract.
3. Ask your assistant to fill the template using both, stating the business
   context (which repository, which environment, which identifiers).
4. Review the filled file yourself; supply secrets through the file, never the
   command line.
5. Rerun `run`; the validator reports anything the assistant got wrong.

The CLI never invents business values: JSON Schema can prove structural
validity, not business validity, so execution always requires your explicit,
reviewed input.
