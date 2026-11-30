# Credential scan security boundary

This page states precisely what the SDK's credential scan detects, so it cannot
be mistaken for containment of malicious plugin code. It covers the scan the
runtime applies to step outcomes, failures, and structured logs after
credential delivery, and the separate display scrubbing `syntara-plugin run`
applies locally. The operational rules (which bindings a step may request, key
visibility, exact numeric limits) are in
[Credential access](runtime-and-oci.md#credential-access); this page is about
the security boundary those rules establish.

## The boundary in one paragraph

The credential scan reduces accidental disclosure of delivered credential
values. It compares step outputs, failure fields, and structured log records
against fingerprints of the values delivered during the same invocation, and
fails closed when it cannot complete. It is not containment of malicious
plugin code: plugin code runs in-process with access to every delivered value,
can transform, re-encode, split, or hash a value before returning it, and the
scan will not detect the result. A clean scan does not establish that an
output is free of sensitive information. The controls that contain malicious
plugin code (workload image approval, least-privilege credential delivery,
network controls, and output access policy) are owned by the platform, not by
the SDK.

## What the scan detects

The scan compares values, not names. After a credential document is read, the
runtime retains fingerprints of its secret content and checks subsequent
wrapper data against them:

- **Strings** are matched as exact, case-sensitive substrings over Unicode
  code points. An output string containing a delivered value in full is
  rejected; a fragment of the value is not. There is no normalization, case
  folding, or encoding detection.
- **Numbers and booleans** are matched by canonical JSON value, so `8080` and
  `8080.0` are the same value, and their string forms (`"8080"`, `"true"`,
  `"True"`) are matched as substrings of output text. A short numeric secret
  can therefore be over-matched in unrelated output text; that is the safe
  direction.
- **Other leaf values** (`null`, bytes, and anything that is not a string,
  number, or boolean) are not tracked and cannot be detected.
- **Output structure** is traversed: mapping keys and values, and array and
  tuple items, are all checked. A secret used as an output mapping key is
  caught like any other value.
- **Recipe-declared names are public.** Explicit property names in the
  installed recipe schema are not fingerprinted at their declared locations;
  unknown document keys are treated as sensitive. The schema rules
  (`$ref`, `allOf`, `anyOf`/`oneOf` intersection, `patternProperties`) are
  listed in
  [Credential access](runtime-and-oci.md#credential-access).

On the success path the result and status message are scanned. On failure the
nonzero status code and error result are scanned too; the fixed success status
code `0` is not. A leaking output or status message fails the invocation with
"The step returned an invalid response.". A leaking failure message is
replaced with "The step did not complete.", a leaking detail is dropped, and a
leaking terminal-failure field degrades to a safe execution error. Structured Toolbox
records are screened separately before delivery, as described in
[ADR 0016](../.sdlc/adrs/0016-credential-safe-toolbox-logs.md): records whose
severity, message, event name, or attribute keys or values match are dropped
whole, not sanitized.

## What the scan does not prevent

None of the following transformations are detected, because matching is
exact and value-based:

- changing the case of a value;
- encoding it, for example base64 or hex;
- splitting it across fields, or returning only a fragment;
- hashing it;
- any other reversible or irreversible transformation.

The SDK implements no common-encoding heuristics, and such heuristics would
not be a complete solution: an adversarial step can always pick a
transformation the heuristic does not cover. Preventing exfiltration by code
the platform has not approved is the job of the platform controls below, not
of output matching.

The scan also does not see what plugin code does with delivered values before
the invocation returns: values sent to a network peer, written to a file the
image controls, or retained in process memory are outside its reach.

## Bounded traversal and fail-closed limits

Every scan is bounded, and uncertainty fails closed:

| Bound | Value |
| --- | --- |
| Credential document size | 1 MiB per read |
| Credential document traversal | 10,000 nodes |
| Tracked fingerprints | 256 distinct values |
| Recipe schema traversal | 10,000-unit work budget |
| Output scan | 10,000 nodes and 4,000,000 scan-work units |
| Structured log scan | one invocation-wide budget of the same size |

If a credential document overflows the fingerprint or node limits, the
fingerprint set is incomplete and every later scan in that invocation
reports the limit. When a limit is reported, the surface decides the
consequence: an output scan that cannot verify fails the invocation with
`CREDENTIAL_SCAN_LIMIT` ("Credential safety scan exceeded its configured
limits; reduce credential document size or step output complexity.")
instead of delivering output the SDK could not verify, and a log scan drops
the affected records instead of delivering them. Log screening stays best
effort and never replaces the prepared result. A limit report is distinct
from a detected leak: it means "could not verify", not "found something".

## A runnable demonstration

The following script demonstrates both sides of the boundary with synthetic
values only. Its three code blocks form one file: save them in order as
`scan_boundary.py` in an SDK checkout and run it with
`uv run --no-sync python scan_boundary.py`.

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
TOKEN = "demo-fake-token-4f9c2b7e"  # synthetic value; never a real credential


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

A local workspace authorizes the integration and the two recipes. The second
recipe exists to exceed the 256-fingerprint limit on purpose:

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
- `upper`, `base64`, `hex`, `split`, and `sha256` are accepted: every
  transformation of the value evades the scan. The split halves are fragments
  of the token, and fragments are not tracked.
- `count` is rejected with `CREDENTIAL_SCAN_LIMIT`: the 300 distinct values in
  the bulk document overflow the 256-fingerprint bound, the fingerprint set is
  incomplete, and the invocation fails closed even though its own output
  contains no secret.

## Where the scan runs

Result scanning, failure sanitization, and structured-log screening run
inside the SDK runtime on both the direct and the container invocation path;
their operational rules are in
[Credential access](runtime-and-oci.md#credential-access) and
[ADR 0016](../.sdlc/adrs/0016-credential-safe-toolbox-logs.md).

Local display scrubbing is separate and stronger in one narrow sense: when
`syntara-plugin run` prints input echoes, failures, output, and captured
container logs, it scrubs the values you supplied case-insensitively and also
masks fields whose names look credential-like. That scrubbing is display-only,
applies only to what this CLI prints, and has its own documented misses (a
secret hard-coded in step source or transformed before it is echoed can still
appear). See [Handling secrets](running-locally.md#handling-secrets). It is a
local convenience, not an additional security boundary: the process running
the step already holds the values.

## In-process execution

Plugin code runs in-process with access to every credential delivered to its
invocation. The scan observes only what crosses the invocation boundary on
the way back; it does not constrain what the code does meanwhile. A Python
step is not sandboxed by the credential accessor or by the scan; the host must
authorize each invocation and enforce process isolation. The scan reduces
accidental disclosure, and a passing scan is not a statement that an output is
free of sensitive information.

## Platform-owned controls

Containment of malicious plugin code is a platform responsibility, composed
of separate controls the SDK does not provide:

- **Workload image approval.** Which images may run at all: digest-pinned
  workload images, registry allow-lists, and signature or attestation policy.
  The SDK publishes and verifies artifacts; admitting them is the platform's
  decision.
- **Least-privilege credential delivery.** The SDK delivers only bindings a
  step's integration declares and revokes them when the invocation ends, but
  which credentials an integration receives for an attempt is resolved by the
  host's credential authority.
- **Network controls.** Plugin code runs with the network access of its
  process or container. Egress and peer policy around the workload are the
  deployment's.
- **Output access policy.** Who may read invocation results, and what the
  platform does with captured records before persisting or exporting them.
  The Execution Plane and Automation Orchestrator must screen captured
  records themselves; SDK-side filtering does not replace those controls.

## What authors must do

The scan is a safety net, not a license. Keep returned credentials out of
outputs, wrapper fields, exception text, and log messages on both invocation
paths, and prefer returning opaque references to external resources over any
value derived from a credential. The authoring rules are in the
[authoring guide](authoring-guide.md), and the testing harness's
`assert_no_secrets` checks the same exact-value boundary in tests; see
[Testing credentials](testing.md#testing-credentials).
