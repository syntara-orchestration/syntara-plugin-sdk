# ADR 0015: Partial-result progress data

- Status: Accepted
- Date: 2026-11-24

## Decision

A container step may attach a structured partial-result snapshot to a progress
event while it continues running. The event retains `state: progress` and adds
an optional `partialResult` object containing a boolean `isLast` and JSON
object `data`. Each update is a fresh partial view that replaces the previous
one and is ordered by the invocation's progress sequence. Fields omitted from
a later update are not carried forward. Setting `isLast: true` marks the final
partial-result update. The Python step API is
`ExecutionContext.report_partial_result(data, is_last=False)`; the client model
exposes the flag and data as a `ContainerPartialResult`.

Each `data` value is a JSON object with at most 32 top-level members and a
canonical encoding limited to 16384 bytes. Shared partial-schema conformance
fixtures define the cross-language validation rules: object completeness
constraints are relaxed, supplied properties retain their schemas, local
pointer and anchor references are resolved, conditional branch fields require
their discriminator, dependent-schema fields require their trigger, and
supplied arrays retain all constraints. Incomplete
object-valued `oneOf` branches are treated as `anyOf` for partial validation,
so a partial may match multiple branches; terminal output still uses the
unmodified schema. An empty object with `isLast: true` is a no-data signal and
bypasses output-schema validation. An empty non-final update is schema checked.
The runtime coalesces pending snapshots when a host is slow and retains only
the newest waiting update; progress sequence gaps are expected.
After the final marker,
the SDK step API rejects another partial-result report. Partial data does not
end an invocation or replace the step's declared output. The terminal output
is validated against the unmodified schema. Reporting does not wait for host
acknowledgement. The SDK client rejects
partial-result progress after its final marker and all progress after a terminal
event. Execution Plane callback delivery is best-effort; downstream consumers
must tolerate missing, duplicate, or late delivery. The Execution Plane owns
correlation and forwarding to Syntara; this ABI does not define a Syntara
callback envelope. Before a partial snapshot is emitted, the container runtime
screens the bounded JSON snapshot against credentials read during the
invocation. A detected credential or incomplete scan prevents publication and
fails the invocation.

The container ABI advances to `syntara.container/v1alpha2`. The partial-result
structure requires host support to expose its contents and final-update marker,
so the ABI version makes support explicit and requires the host and workload
to upgrade together. Keep the protobuf service package path at
`syntara.container.v1alpha1` so older clients can call `Health` and reject the
new ABI before `Execute`; `runtime_abi` is the authoritative compatibility
check. Local SDK progress callbacks recursively scrub known input and
credential values from the structured data.

## Consequences

Step authors can expose useful output snapshots while long-running work
continues. Consumers cannot assume they will receive every snapshot, receive
each once, or receive them before terminal completion. Partial-result payloads
are not credential delivery and must not contain secrets. Workloads and
Execution Plane clients must both implement the `v1alpha2` ABI before using the
feature.
