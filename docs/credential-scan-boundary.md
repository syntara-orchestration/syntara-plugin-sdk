# Credential scan security boundary

This page states precisely what the SDK's credential scan detects, so it cannot
be mistaken for containment of malicious plugin code. It covers the scan the
runtime applies to step outcomes, failures, and structured logs after
credential delivery, and the separate display scrubbing `syntara-plugin run`
applies locally. The operational rules (which bindings a step may request, key
visibility, exact numeric limits) are in
[Credential access](runtime-and-oci.md#credential-access). This page is about
the security boundary those rules establish.

## The boundary in one paragraph

The credential scan reduces accidental disclosure of delivered credential
values. It compares step outputs, failure fields, and structured log records
against fingerprints of the credential values the step has read during the
same invocation, and fails closed when it cannot complete. It is not
containment of malicious plugin code: plugin code runs in-process with access
to every delivered value, can transform, re-encode, split, or hash a value
before returning it, and the scan will not detect the result. A clean scan does
not establish that an output is free of sensitive information. The controls
that contain malicious plugin code (workload image approval, least-privilege
credential delivery, network controls, and output access policy) are owned by
the platform that runs the step, meaning the Execution Plane, Automation
Orchestrator, and their deployment, not by the SDK.

## In-process execution

Plugin code runs in-process with access to every credential delivered to its
invocation. The scan observes only what crosses the invocation boundary on
the way back. It does not constrain what the code does meanwhile. A Python
step is not sandboxed by the credential accessor or by the scan. The host (the
platform component that invokes the step) must authorize each invocation and
enforce process isolation.

## What the scan detects

The scan matches content, not output field names: an output field called
`password` is not rejected for its name, only for containing a delivered
value. After a step reads a credential document, the runtime keeps
fingerprints of every string, number, and boolean in it, whether or not the
recipe lists the field in `secretFields`, and checks the step's outputs,
failure fields, and logs against them:

- **Strings** are matched as exact, case-sensitive substrings over Unicode
  code points. An output string containing a delivered value in full is
  rejected. A fragment of the value is not. There is no normalization, case
  folding, or encoding detection.
- **Numbers and booleans** are matched by canonical JSON value, so `8080` and
  `8080.0` are the same value, and their string forms (`"8080"`, `"true"`,
  `"True"`) are matched as substrings of output text. Because every value is
  fingerprinted, a short number or a boolean anywhere in a credential document
  (for example `port: 443` or `verify_tls: true`) causes any output text
  containing `443`, `true`, or `True` to be rejected. This errs on the safe
  side, but it shows up as an invocation failure, so keep such values out of
  credential documents where you can.
- **Other leaf values** (`null`, bytes, and anything that is not a string,
  number, or boolean) are not tracked and cannot be detected.
- **Output structure** is traversed: mapping keys and values, and array and
  tuple items, are all checked. A secret used as an output mapping key is
  caught like any other value.
- **Credential document keys** are fingerprinted too, unless the installed
  recipe schema declares them as explicit property names. A declared key such
  as `token` can appear in output safely. An undeclared key is treated as
  sensitive. The schema rules (`$ref`, `allOf`, `anyOf`/`oneOf` intersection,
  `patternProperties`) are listed in
  [Credential access](runtime-and-oci.md#credential-access).

Each place the scan checks has its own consequence when it finds a delivered
value. Records step code writes through Toolbox (the invocation-scoped
`context.toolbox` logging helper) are screened separately before delivery, as
described in
[ADR 0016](../.sdlc/adrs/0016-credential-safe-toolbox-logs.md).

| What the step produces | What is scanned | On a match |
| --- | --- | --- |
| Any returned output, success or failure | Result and status message | The invocation fails with `The step returned an invalid response.` |
| Failure output with a nonzero status code (for example from `StepFailure`) | Also the status code and error result | The invocation fails with `The step returned an invalid response.` |
| Raised `StepExecutionError` | Message and detail | The message is replaced with `The step did not complete.` and the detail is dropped |
| Unexpected exception | The traceback carried as failure detail | The detail is dropped and the message is always `The step did not complete.` |
| Terminal failure on the container path (`ContainerInvocationError`) | Message, provider code, and detail | A leak in the message or provider code fails the invocation with `The step returned an invalid response.` and a leaking detail is dropped |
| Structured Toolbox log records | Severity, message, event name, and attribute keys and values | The whole record is dropped, never sanitized |

The fixed success status code `0` is not scanned.

## What the scan does not prevent

None of the following transformations are detected, because matching is
exact and value-based:

- changing the case of a value
- encoding it, for example base64 or hex
- splitting it across fields, or returning only a fragment
- hashing it
- any other reversible or irreversible transformation

The SDK implements no common-encoding heuristics, and such heuristics would
not be a complete solution: an adversarial step can always pick a
transformation the heuristic does not cover. Preventing deliberate
exfiltration is the job of the platform controls below, not of output
matching.

The scan also does not see what plugin code does with delivered values before
the invocation returns: values sent to a network peer, written to a file the
image controls, or retained in process memory are outside its reach.

The [runnable demonstration](#a-runnable-demonstration) at the end of this
page shows case changes, encodings, splitting, and hashing all passing the
scan.

## Bounded traversal and fail-closed limits

Every scan is bounded, and uncertainty fails closed:

| Bound | Value |
| --- | --- |
| Credential document size | 1 MiB per read |
| Credential document traversal | 10,000 nodes |
| Tracked fingerprints | 256 distinct values |
| Recipe schema traversal | 10,000-unit work budget |
| Output scan | 10,000 nodes and 4,000,000 scan-work units |
| Structured log scan | 10,000 nodes and 4,000,000 scan-work units, shared across all records in the invocation |

A limit can be reached in two ways:

- A credential document overflows the fingerprint or node limits. The
  fingerprint set is then incomplete, so every later scan in that invocation
  reports the limit, whatever the step returns.
- An output or the invocation's log records are too large to scan within
  their own budget.

What happens next depends on what was being scanned:

- **Output and failure scans** fail the invocation with
  `CREDENTIAL_SCAN_LIMIT`
  (`Credential safety scan exceeded its configured limits; reduce credential document size or step output complexity.`)
  instead of delivering output the SDK could not verify.
- **Log screening** drops the affected records instead of delivering them,
  and counts them as dropped. Log screening is best effort: it never changes
  the step's result.

A limit report is distinct from a detected leak: it means "could not verify",
not "found a leak".

## Where the scan runs, and how it differs from local display scrubbing

Result scanning, failure sanitization, and structured-log screening run
inside the SDK runtime on both the direct and the container invocation path.
Their operational rules are in
[Credential access](runtime-and-oci.md#credential-access) and
[ADR 0016](../.sdlc/adrs/0016-credential-safe-toolbox-logs.md).

Local display scrubbing is separate: when `syntara-plugin run` prints input
echoes, failures, output, and captured container logs, it scrubs the values
you supplied (including credentials supplied with `--credential`)
case-insensitively and also masks fields whose names look credential-like.
That scrubbing is display-only, applies only to what this CLI prints, and has
its own documented misses (a secret hard-coded in step source or transformed
before it is echoed can still appear). See
[Handling secrets](running-locally.md#handling-secrets). It is a local
convenience, not an additional security boundary: the process running the
step already holds the values.

In practice, a value you see masked in `syntara-plugin run` output can still
pass the credential scan and reach production. If the demonstration's token
were supplied with `--credential`, the CLI's case-insensitive scrub would mask
the uppercased value the `upper` mode returns, yet the credential scan accepts
it. Masking changes what the CLI prints and never rejects an invocation.

## Platform-owned controls

Containment of malicious plugin code is the responsibility of the platform
(the Execution Plane, Automation Orchestrator, and their deployment), composed
of separate controls the SDK does not provide:

- **Workload image approval.** Which images may run at all: digest-pinned
  workload images, registry allow-lists, and signature or attestation policy.
  The SDK publishes and verifies artifacts. Admitting them is the platform's
  decision.
- **Least-privilege credential delivery.** The SDK lets a step read only the
  credentials its integration declares, and only until the invocation ends.
  Deciding which real credentials back those declarations for a given run,
  and keeping them to the minimum that run needs, is the job of the host's
  credential authority.
- **Network controls.** Plugin code runs with the network access of its
  process or container. Restricting which hosts the workload can reach is the
  deployment's responsibility. This is the control that addresses values sent
  to a network peer, which the scan cannot see.
- **Output access policy.** Who may read invocation results, and what the
  platform does with captured records before persisting or exporting them.
  The Execution Plane and Automation Orchestrator must screen captured
  records themselves. SDK-side filtering does not replace those controls.

## What authors must do

The scan is a safety net, not a license. Keep returned credentials out of
outputs, failure messages and details, exception text, and log messages on
both invocation paths, and prefer returning opaque references to external
resources over any value derived from a credential. The authoring rules are in
the [authoring guide](authoring-guide.md), and the testing harness's
`assert_no_secrets` checks the same exact-value boundary in tests. See
[Testing credentials](testing.md#testing-credentials).

## A runnable demonstration

The following script demonstrates both sides of the boundary with synthetic
values only. Its three code blocks form one file: save them in order as
`scan_boundary.py` at the root of an SDK checkout, run
`uv sync --all-groups --active --inexact` once (see
[Installation](installation.md)), then run
`uv run --no-sync python scan_boundary.py` from there.

The step reads a delivered credential and echoes the token in a chosen
representation:

```python
import base64
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from pydantic import BaseModel

from syntara_plugin.runtime import ActionStep, ExecutionContext
from syntara_plugin.testing import (
    StepBindingsFactory,
    build_execution_context,
    invoke_step,
)

TOKEN_RECIPE = "demo.tracker.token"
BULK_RECIPE = "demo.tracker.bulk"
TOKEN = "demo-fake-token-4f9c2b7e"  # synthetic value, never a real credential


class EchoInput(BaseModel):
    mode: Literal[
        "verbatim", "embedded", "upper", "base64", "hex", "split", "sha256", "count"
    ]


class EchoOutput(BaseModel):
    summary: str = ""
    value: str = ""
    part_one: str = ""
    part_two: str = ""


class EchoTokenStep(ActionStep[EchoInput, EchoOutput]):
    """Reads a delivered credential and echoes it in a chosen representation."""

    def run(self, inputs: EchoInput, context: ExecutionContext) -> EchoOutput:
        if inputs.mode == "count":
            values = context.credential(BULK_RECIPE).read()["values"]
            return EchoOutput(summary=f"counted {len(values)} values")
        token = context.credential(TOKEN_RECIPE).read()["token"]
        if inputs.mode == "verbatim":
            return EchoOutput(summary="echoed verbatim", value=token)
        if inputs.mode == "embedded":
            return EchoOutput(summary="embedded in longer text",
                              value=f"prepared with {token} for upload")
        if inputs.mode == "upper":
            return EchoOutput(summary="echoed uppercased", value=token.upper())
        if inputs.mode == "base64":
            return EchoOutput(summary="echoed base64",
                              value=base64.b64encode(token.encode()).decode())
        if inputs.mode == "hex":
            return EchoOutput(summary="echoed hex", value=token.encode().hex())
        if inputs.mode == "split":
            half = len(token) // 2
            return EchoOutput(
                summary="echoed split", part_one=token[:half], part_two=token[half:]
            )
        return EchoOutput(summary="echoed sha256",
                          value=hashlib.sha256(token.encode()).hexdigest())
```

The plugin manifests declare the action, its integration, and the two
credential recipes it may read. Everything except the two `CredentialRecipe`
documents is minimum boilerplate. The second recipe exists to exceed the
256-fingerprint limit on purpose:

```python
PLUGIN_YAML = """\
apiVersion: syntara.io/v1alpha1
kind: Plugin
metadata:
  namespace: demo
  name: scan-boundary
  version: 0.1.0
  displayName: Scan boundary demo
  description: Demonstrates the credential scan's security boundary.
spec:
  documentation:
    path: README.md
  workloads:
    scan-boundary-workload:
      image: scan-boundary-workload
  targets:
    - action.yaml
    - integration.yaml
    - token-recipe.yaml
    - bulk-recipe.yaml
"""

ACTION_YAML = """\
apiVersion: syntara.io/v1alpha1
kind: Action
metadata:
  name: echo-token
  displayName: Echo token
  description: Returns a delivered credential in a chosen representation.
spec:
  runtime:
    kind: custom-runner
    entryPoint: __main__:EchoTokenStep
  integrationType: demo.tracker.integration
  input:
    kind: inline
    value:
      $schema: https://json-schema.org/draft/2020-12/schema
      type: object
      properties:
        mode:
          type: string
          enum: [verbatim, embedded, upper, base64, hex, split, sha256, count]
      required: [mode]
  output:
    kind: inline
    value:
      $schema: https://json-schema.org/draft/2020-12/schema
      type: object
      properties:
        summary: {type: string}
        value: {type: string}
        part_one: {type: string}
        part_two: {type: string}
"""

INTEGRATION_YAML = """\
apiVersion: syntara.io/v1alpha1
kind: IntegrationType
metadata:
  name: tracker
  displayName: Tracker
  description: Example tracker integration.
spec:
  id: demo.tracker.integration
  endpointKinds: [http]
  credentialTypes: [demo.tracker.token, demo.tracker.bulk]
  configuration:
    kind: inline
    value:
      $schema: https://json-schema.org/draft/2020-12/schema
      type: object
"""

TOKEN_RECIPE_YAML = """\
apiVersion: syntara.io/v1alpha1
kind: CredentialRecipe
metadata:
  name: tracker-token
  displayName: Tracker token
  description: Static bearer token for the example tracker.
spec:
  id: demo.tracker.token
  integrationType: demo.tracker.integration
  credentialSchema:
    kind: inline
    value:
      $schema: https://json-schema.org/draft/2020-12/schema
      type: object
      properties:
        token: {type: string, minLength: 1}
      required: [token]
  secretFields: [token]
  issuance:
    kind: static-bearer.v1
"""

BULK_RECIPE_YAML = """\
apiVersion: syntara.io/v1alpha1
kind: CredentialRecipe
metadata:
  name: tracker-bulk
  displayName: Tracker bulk values
  description: Many synthetic values for one invocation.
spec:
  id: demo.tracker.bulk
  integrationType: demo.tracker.integration
  credentialSchema:
    kind: inline
    value:
      $schema: https://json-schema.org/draft/2020-12/schema
      type: object
      properties:
        values:
          type: array
          items: {type: string}
      required: [values]
  secretFields: [values]
  issuance:
    kind: static-bearer.v1
"""
```

The runner binds the workspace, delivers the synthetic credentials, and
invokes the step once per mode:

```python
def main() -> None:
    with TemporaryDirectory() as workspace, TemporaryDirectory() as credentials:
        root = Path(workspace)
        (root / "plugin.yaml").write_text(PLUGIN_YAML)
        (root / "action.yaml").write_text(ACTION_YAML)
        (root / "integration.yaml").write_text(INTEGRATION_YAML)
        (root / "token-recipe.yaml").write_text(TOKEN_RECIPE_YAML)
        (root / "bulk-recipe.yaml").write_text(BULK_RECIPE_YAML)
        (root / "README.md").write_text("# Scan boundary demo\n")

        credential_directory = Path(credentials)
        token_file = credential_directory / "token"
        token_file.write_text(json.dumps({"token": TOKEN}))
        bulk_file = credential_directory / "bulk"
        bulk_file.write_text(
            json.dumps({"values": [f"synthetic-{i:04d}" for i in range(300)]})
        )

        factory = StepBindingsFactory()
        binding = factory.bind_step(EchoTokenStep(), workspace=root)
        context = build_execution_context(
            credential_file_paths={
                TOKEN_RECIPE: str(token_file),
                BULK_RECIPE: str(bulk_file),
            },
            credential_directory=credential_directory,
        )

        for mode in (
            "verbatim", "embedded", "upper", "base64", "hex", "split", "sha256", "count"
        ):
            outcome = invoke_step(binding, {"mode": mode}, context=context)
            if outcome.raised is not None:
                print(f"{mode:9s} rejected: {outcome.raised}")
            else:
                print(f"{mode:9s} accepted: {outcome.output}")


if __name__ == "__main__":
    main()
```

The output, exactly as the script prints it:

```text
verbatim  rejected: The step returned an invalid response.
embedded  rejected: The step returned an invalid response.
upper     accepted: {'summary': 'echoed uppercased', 'value': 'DEMO-FAKE-TOKEN-4F9C2B7E', 'part_one': '', 'part_two': ''}
base64    accepted: {'summary': 'echoed base64', 'value': 'ZGVtby1mYWtlLXRva2VuLTRmOWMyYjdl', 'part_one': '', 'part_two': ''}
hex       accepted: {'summary': 'echoed hex', 'value': '64656d6f2d66616b652d746f6b656e2d3466396332623765', 'part_one': '', 'part_two': ''}
split     accepted: {'summary': 'echoed split', 'value': '', 'part_one': 'demo-fake-to', 'part_two': 'ken-4f9c2b7e'}
sha256    accepted: {'summary': 'echoed sha256', 'value': '105584aaaa7ceb0757632e2273a639a13d5144bc037471798623da4dba0dd1a5', 'part_one': '', 'part_two': ''}
count     rejected: Credential safety scan exceeded its configured limits; reduce credential document size or step output complexity.
```

Reading the output:

- `verbatim` and `embedded` are rejected: the full token, alone or inside a
  longer string, matches exactly.
- `upper`, `base64`, `hex`, `split`, and `sha256` are accepted: each of these
  transformations evades the scan. The split halves are fragments of the
  token, and fragments are not tracked.
- `count` is rejected with the `CREDENTIAL_SCAN_LIMIT` failure (its message is
  printed above): the 300 distinct values in
  the bulk document overflow the 256-fingerprint bound, the fingerprint set is
  incomplete, and the invocation fails closed even though its own output
  contains no secret.
