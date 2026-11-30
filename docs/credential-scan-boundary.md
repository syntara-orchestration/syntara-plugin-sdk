# Credential scan security boundary

This page states what the SDK's credential scan does and does not prevent,
and how to keep credentials out of your step type's outputs, failures, and
logs. The operational rules (which bindings a step may request, key
visibility, exact limits) are in
[Credential access](runtime-and-oci.md#credential-access).

## The boundary in one paragraph

The credential scan reduces accidental disclosure of delivered credential
values. It compares step outputs, failure fields, and structured log records
against fingerprints of the credential values the step has read during the
same invocation, and fails closed when it cannot complete. It is not a
defense against malicious plugin code: plugin code runs in-process with
access to every delivered value, and a value that is transformed before it
is returned, for example encoded, split, hashed, or case-changed, is not
detected. A clean scan does not establish that an output is free of
sensitive information. Reducing the risk from malicious plugin code relies
on platform-side mitigations: workload image approval, least-privilege
credential delivery, network controls, and output access policy.

## What the scan detects

After a step reads a credential document, the runtime fingerprints every
string, number, and boolean in it, whether or not the recipe lists the field
in `secretFields`, and checks the step's outputs, failure fields, and logs
against them:

- Values are matched exactly and case-sensitively. A delivered value
  appearing in full in an output string is rejected. A fragment of the
  value, and any transformed form of it, is not detected.
- Output structure is traversed: mapping keys and values, and array items,
  are all checked.
- Property names the installed recipe schema declares are public and can
  appear in outputs and failures. Unknown document keys are treated as
  sensitive.

  ```python
  return {"field": "token"}            # ✓ the declared name is public
  ```

  ```python
  return {"field": document["token"]}  # ✗ the delivered value is not
  ```
- A match in output or failure fields fails the invocation with a generic
  error, and a match in structured Toolbox records drops the whole record
  before delivery. If a scan cannot complete within its bounds, the
  invocation fails with `CREDENTIAL_SCAN_LIMIT` instead of delivering
  output the SDK could not verify.

Because every value in the credential document is fingerprinted, a short
number or boolean (for example `port: 443`) is matched wherever it appears
in output text. Keep non-secret configuration out of credential documents.

## Keeping credentials out of outputs and logs

Do not rely on the scan. Apply these patterns when you write a step type:

- **Declare only the output fields consumers need.** Select the specific
  fields a workflow can act on. Do not echo raw provider responses or whole
  request payloads.
- **Return opaque references.** Prefer a resource ID or a handle over any
  value derived from a credential or a provider response.
- **Write safe failure messages.** Name the field and the violated
  constraint, never the value, and never a raw provider response. The
  failure message rules are in the [authoring guide](authoring-guide.md).
- **Never log credential values.** The SDK screens structured Toolbox
  records before delivery, but it cannot intercept arbitrary console output
  or independently configured loggers.
- **Test for leaks.** Pass a `secret_sentinel()` value through your step
  type and assert `assert_no_secrets` on the outcome. See
  [Testing credentials](testing.md#testing-credentials).

Applied to a step's return value, the difference is one line:

```python
return {"issue_id": issue.id}        # ✓ opaque reference, nothing to leak
```

```python
return {"token": document["token"]}  # ✗ echoes a delivered credential
```

## Local display scrubbing

`syntara-plugin run` masks what it prints: the values of input fields your
schema marks sensitive or that have credential-like names, and every value
in the credential documents delivered with `--credential`, are scrubbed
case-insensitively from the input echo, failures, output, and captured
container logs. See [Handling secrets](running-locally.md#handling-secrets).
That scrubbing is display-only and reduces disclosure, but it can miss
transformed values, and it never rejects an invocation.

## Platform-side mitigations

The scan is not what reduces the risk from malicious plugin code. These
platform-side mitigations are, and each reduces risk without guaranteeing
containment:

- **Workload image approval.** Which images may run: digest pinning,
  registry allow-lists, and signature policy.
- **Least-privilege credential delivery.** A step reads only the credentials
  its integration declares, and only until the invocation ends. Which real
  credentials back those declarations is the host's decision.
- **Network controls.** Restricting which hosts the workload can reach is
  the deployment's responsibility.
- **Output access policy.** Who may read invocation results, and what the
  platform does with captured records before persisting or exporting them.
  Treat results as potentially containing credential data: the Execution
  Plane and Automation Orchestrator screen captured records themselves, and
  SDK-side filtering does not replace those controls.
