from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from typing import Any

import grpc
import pytest
from syntara_plugin.contracts import canonical_json_bytes
from syntara_plugin.runtime import (
    CONTAINER_ABI,
    ContainerClient,
    ContainerInvocation,
    ContainerLogBatch,
    ContainerRemoteError,
    ContainerResult,
    FailureCode,
    StepRegistry,
    add_container_runtime_service,
)
from syntara_plugin.runtime.protocol import container_pb2, container_pb2_grpc

OUTPUT_SCHEMA_DIGEST = "sha256:" + "a" * 64
ERROR_SCHEMA_DIGEST = "sha256:" + "b" * 64
ERROR_RESULT = {"category": "dependency", "code": "DEPENDENCY_FAILED", "message": "Rejected", "retryable": True, "details": {"attempts": [1, 2]}}


def test_generated_protocol_package_matches_container_abi() -> None:
    assert CONTAINER_ABI == "syntara.container/v1alpha2"
    # Keep the RPC route stable so v1alpha1 clients can call Health and reject
    # the v1alpha2 runtime ABI before attempting an Execute call.
    assert container_pb2.DESCRIPTOR.package == "syntara.container.v1alpha1"
    execute = container_pb2.DESCRIPTOR.services_by_name["ContainerService"].methods_by_name["Execute"]
    assert execute.client_streaming
    assert execute.server_streaming
    assert execute.input_type.name == "ExecuteClientMessage"
    assert execute.output_type.name == "ExecuteServerMessage"


def test_health_rejects_older_runtime_abi_before_execute() -> None:
    class OlderRuntimeStub:
        def Health(self, *_args: Any, **_kwargs: Any) -> Any:
            return container_pb2.HealthResponse(
                ready=True,
                runtime_abi="syntara.container/v1alpha1",
                step_revision_ids=["github.create-issue.v1"],
            )

    client = ContainerClient.__new__(ContainerClient)
    client._stub = OlderRuntimeStub()

    with pytest.raises(ContainerRemoteError) as raised:
        client.health()

    assert raised.value.source == "protocol"
    assert raised.value.code is FailureCode.ABI_VIOLATION


def test_progress_partial_result_requires_bounded_canonical_data() -> None:
    from syntara_plugin.runtime.container import (
        MAX_PARTIAL_RESULT_BYTES,
        _progress_from_event,
    )

    valid = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        progress=container_pb2.Progress(
            sequence=1,
            state="progress",
            partial_result=container_pb2.PartialResult(
                is_last=False,
                data_json=b'{"job_id":"123"}',
            ),
        ),
    )
    progress = _progress_from_event(valid)
    assert progress.partial_result is not None
    assert progress.partial_result.is_last is False
    assert progress.partial_result.data == {"job_id": "123"}
    empty_final = _progress_from_event(
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(
                sequence=2,
                state="progress",
                partial_result=container_pb2.PartialResult(is_last=True, data_json=b"{}"),
            ),
        )
    )
    assert empty_final.partial_result is not None
    assert empty_final.partial_result.is_last is True
    assert empty_final.partial_result.data == {}
    status_only = _progress_from_event(
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(sequence=3, state="progress"),
        )
    )
    assert status_only.partial_result is None
    too_many_properties = canonical_json_bytes(
        {f"key-{index}": index for index in range(33)}
    )

    invalid_events = (
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(sequence=1, state="early_result"),
        ),
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(
                sequence=1,
                state="heartbeat",
                partial_result=container_pb2.PartialResult(data_json=b'{"job_id":"123"}'),
            ),
        ),
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(
                sequence=1,
                state="progress",
                partial_result=container_pb2.PartialResult(data_json=b'{"job_id": "123"}'),
            ),
        ),
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(
                sequence=1, state="progress", partial_result=container_pb2.PartialResult()
            ),
        ),
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(
                sequence=1,
                state="progress",
                partial_result=container_pb2.PartialResult(
                    data_json=b'{"value":"' + b"x" * MAX_PARTIAL_RESULT_BYTES + b'"}'
                ),
            ),
        ),
        container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            progress=container_pb2.Progress(
                sequence=1,
                state="progress",
                partial_result=container_pb2.PartialResult(data_json=too_many_properties),
            ),
        ),
    )
    for event in invalid_events:
        with pytest.raises(ContainerRemoteError) as raised:
            _progress_from_event(event)
        assert raised.value.source == "protocol"


@pytest.fixture
def runtime() -> tuple[ContainerClient, container_pb2_grpc.ContainerServiceStub, dict[str, Any]]:
    calls: dict[str, Any] = {}

    def create_issue(invocation: ContainerInvocation) -> ContainerResult:
        calls["create"] = invocation
        return ContainerResult(OUTPUT_SCHEMA_DIGEST, output={"issue": 42})

    def close_issue(invocation: ContainerInvocation) -> ContainerResult:
        calls["close"] = invocation
        return ContainerResult(OUTPUT_SCHEMA_DIGEST, output={"closed": True})

    def unsafe_failure(invocation: ContainerInvocation) -> ContainerResult:
        raise RuntimeError("github-token=plaintext-value")

    server = grpc.server(ThreadPoolExecutor(max_workers=4))
    add_container_runtime_service(
        server,
        StepRegistry(
            {
                "github.create-issue.v1": create_issue,
                "github.close-issue.v1": close_issue,
                "github.unsafe-failure.v1": unsafe_failure,
            }
        ),
    )
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    try:
        yield ContainerClient(channel), container_pb2_grpc.ContainerServiceStub(channel), calls
    finally:
        channel.close()
        server.stop(grace=0).wait()


def _invocation(step_revision_id: str) -> ContainerInvocation:
    return ContainerInvocation(
        invocation_id="invocation-1",
        step_revision_id=step_revision_id,
        inputs={"repository": "syntara-orchestration/syntara"},
        timeout_seconds=30,
        runtime_context={"execution_id": "workflow-run-1", **({
            "driver": "http.v1",
            "operation": {"method": "POST", "path": "/issues"},
            "outputSchemaDigest": OUTPUT_SCHEMA_DIGEST,
        })},
    )


def test_one_image_dispatches_the_selected_step_revision(
    runtime: tuple[ContainerClient, container_pb2_grpc.ContainerServiceStub, dict[str, Any]],
) -> None:
    client, _stub, calls = runtime

    assert client.health() == (
        "github.close-issue.v1",
        "github.create-issue.v1",
        "github.unsafe-failure.v1",
    )
    result = client.execute(_invocation("github.create-issue.v1"))

    assert result.output == {"issue": 42}
    assert set(calls) == {"create"}
    invocation = calls["create"]
    assert invocation.runtime_context.get("execution_id", "") == "workflow-run-1"
    assert invocation.inputs == {"repository": "syntara-orchestration/syntara"}
    assert invocation.runtime_context == {
        "execution_id": "workflow-run-1",
        "driver": "http.v1",
        "operation": {"method": "POST", "path": "/issues"},
        "outputSchemaDigest": OUTPUT_SCHEMA_DIGEST,
    }


def test_nonstandard_json_numbers_are_rejected_at_the_container_boundary(
    runtime: tuple[ContainerClient, container_pb2_grpc.ContainerServiceStub, dict[str, Any]],
) -> None:
    _client, stub, calls = runtime
    request = container_pb2.ExecuteRequest(
        invocation_id="invocation-1",
        step_revision_id="github.create-issue.v1",
        runtime_abi=CONTAINER_ABI,
        inputs_json=b'{"value": NaN}',
        timeout_seconds=30,
        runtime_context_json=b"{}",
    )

    events = tuple(message.event for message in stub.Execute(iter([container_pb2.ExecuteClientMessage(start=request)])))

    assert len(events) == 1
    assert events[0].failure.code == FailureCode.INVALID_INPUT.value
    assert calls == {}


def test_unsupported_step_is_a_safe_not_found_failure(
    runtime: tuple[ContainerClient, container_pb2_grpc.ContainerServiceStub, dict[str, Any]],
) -> None:
    client, _stub, calls = runtime

    with pytest.raises(ContainerRemoteError) as raised:
        client.execute(_invocation("github.delete-organization.v1"))

    assert raised.value.code is FailureCode.NOT_FOUND
    assert "delete-organization" not in str(raised.value)
    assert calls == {}

    wrapped_invocation = _invocation("github.delete-organization.v1")
    with pytest.raises(ContainerRemoteError) as wrapped_error:
        client.execute_wrapped(
            wrapped_invocation, output_schema={"type": "object"}
        )
    assert wrapped_error.value.code is FailureCode.NOT_FOUND
    assert wrapped_error.value.source == "workload"


def test_runner_advertises_and_dispatches_only_the_selected_step() -> None:
    calls: list[ContainerInvocation] = []

    def runner(invocation: ContainerInvocation) -> ContainerResult:
        calls.append(invocation)
        return ContainerResult(OUTPUT_SCHEMA_DIGEST, output={"handled": True})

    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    revision = "syntara.github.create-issue:" + "b" * 64
    add_container_runtime_service(server, StepRegistry({revision: runner}))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    client = ContainerClient(channel)
    try:
        assert client.health() == (revision,)
        result = client.execute(_invocation(revision))
        unknown_invocation = _invocation("unknown")
        with pytest.raises(ContainerRemoteError) as raised:
            client.execute(unknown_invocation)
        assert raised.value.code is FailureCode.NOT_FOUND
    finally:
        channel.close()
        server.stop(grace=0).wait()

    assert result.output == {"handled": True}
    assert calls[0].step_revision_id == revision


def test_unhandled_step_exception_never_exposes_its_message(
    runtime: tuple[ContainerClient, container_pb2_grpc.ContainerServiceStub, dict[str, Any]],
) -> None:
    client, _stub, _calls = runtime
    log_batches: list[ContainerLogBatch] = []

    with pytest.raises(ContainerRemoteError) as raised:
        for event in client.stream(_invocation("github.unsafe-failure.v1")):
            if isinstance(event, ContainerLogBatch):
                log_batches.append(event)

    assert raised.value.code is FailureCode.OUTCOME_UNKNOWN
    assert "plaintext-value" not in str(raised.value)
    records = [record for batch in log_batches for record in batch.records]
    diagnostic = next(record for record in records if record.event_name == "runtime.unexpected_failure")
    assert diagnostic.attributes["exception_type"] == "RuntimeError"
    assert "unsafe_failure" in diagnostic.attributes["traceback_frames"]
    assert "plaintext-value" not in str(diagnostic.attributes)


def test_client_rejects_non_increasing_progress_sequences() -> None:
    class FakeCall:
        def __iter__(self) -> Any:
            return iter(
                [
                    container_pb2.ExecuteServerMessage(
                        event=container_pb2.ExecutionEvent(
                            invocation_id="invocation-1",
                            progress=container_pb2.Progress(sequence=3, state="progress"),
                        )
                    ),
                    container_pb2.ExecuteServerMessage(
                        event=container_pb2.ExecutionEvent(
                            invocation_id="invocation-1",
                            progress=container_pb2.Progress(sequence=2, state="heartbeat"),
                        )
                    ),
                    container_pb2.ExecuteServerMessage(
                        event=container_pb2.ExecutionEvent(
                            invocation_id="invocation-1",
                            result=container_pb2.Result(
                                output_schema_digest=OUTPUT_SCHEMA_DIGEST,
                                output_json=b"{}",
                            ),
                        )
                    ),
                ]
            )

        def cancel(self) -> None:
            return None

    class FakeStub:
        def Execute(self, *_args: Any, **_kwargs: Any) -> FakeCall:
            return FakeCall()

    client = ContainerClient.__new__(ContainerClient)
    client._stub = FakeStub()
    observed_sequences: list[int] = []

    with pytest.raises(ContainerRemoteError) as raised:
        for event in client.stream(_invocation("github.create-issue.v1")):
            if hasattr(event, "sequence"):
                observed_sequences.append(event.sequence)

    assert observed_sequences == [3]
    assert raised.value.source == "protocol"
    assert raised.value.code is FailureCode.ABI_VIOLATION


def test_partial_progress_mailbox_coalesces_for_a_slow_consumer() -> None:
    from queue import Queue

    from syntara_plugin.runtime.container import (
        _PARTIAL_PROGRESS_WAKEUP,
        _PartialProgressMailbox,
    )

    outgoing: Queue[Any] = Queue()
    mailbox = _PartialProgressMailbox(lambda: outgoing.put(_PARTIAL_PROGRESS_WAKEUP))
    for sequence in range(1, 1001):
        mailbox.publish(
            container_pb2.ExecutionEvent(
                invocation_id="invocation-1",
                progress=container_pb2.Progress(sequence=sequence, state="progress"),
            )
        )

    credential = container_pb2.ExecuteServerMessage(
        credential_request=container_pb2.CredentialRequest(
            invocation_id="invocation-1", request_id="request-1", name="token"
        )
    )
    terminal = container_pb2.ExecuteServerMessage(
        event=container_pb2.ExecutionEvent(
            invocation_id="invocation-1",
            result=container_pb2.Result(output_schema_digest=OUTPUT_SCHEMA_DIGEST),
        )
    )
    outgoing.put(credential)
    outgoing.put(terminal)

    assert outgoing.qsize() == 3
    assert outgoing.get_nowait() is _PARTIAL_PROGRESS_WAKEUP
    latest = mailbox.take()
    assert latest is not None
    assert latest.progress.sequence == 1000
    assert outgoing.get_nowait() is credential
    assert outgoing.get_nowait() is terminal


def test_normalized_transport_error_does_not_retain_the_rpc_exception() -> None:
    sentinel = "transport-backend-secret-sentinel"

    class SentinelRpcError(grpc.RpcError):
        def code(self) -> grpc.StatusCode:
            return grpc.StatusCode.UNAVAILABLE

        def details(self) -> str:
            return sentinel

    class FailingStub:
        def Execute(self, *_args: Any, **_kwargs: Any) -> Any:
            raise SentinelRpcError()

    client = ContainerClient.__new__(ContainerClient)
    client._stub = FailingStub()
    invocation = _invocation("github.create-issue.v1")

    with pytest.raises(ContainerRemoteError) as raised:
        client.execute(invocation)

    assert raised.value.source == "transport"
    assert raised.value.code is FailureCode.UPSTREAM_TRANSIENT
    assert sentinel not in str(raised.value)
    assert raised.value.__cause__ is None


def test_invalid_abi_is_returned_as_a_terminal_failure(
    runtime: tuple[ContainerClient, container_pb2_grpc.ContainerServiceStub, dict[str, Any]],
) -> None:
    _client, stub, _calls = runtime
    request = container_pb2.ExecuteRequest(
        invocation_id="invocation-1",
        step_revision_id="github.create-issue.v1",
        runtime_abi="syntara.provider/v1alpha1",
        inputs_json=b"{}",
        timeout_seconds=30,
    )

    events = [message.event for message in stub.Execute(iter([container_pb2.ExecuteClientMessage(start=request)]))]

    assert len(events) == 1
    assert events[0].failure.code == FailureCode.ABI_VIOLATION.value
    assert "v1alpha1" not in events[0].failure.message


def test_execution_needs_no_workflow_or_caller_context(
    runtime: tuple[ContainerClient, container_pb2_grpc.ContainerServiceStub, dict[str, Any]],
) -> None:
    _client, stub, calls = runtime
    request = container_pb2.ExecuteRequest(
        invocation_id="invocation-1",
        step_revision_id="github.create-issue.v1",
        runtime_abi="syntara.container/v1alpha2",
        inputs_json=b"{}",
        timeout_seconds=30,
    )

    events = [message.event for message in stub.Execute(iter([container_pb2.ExecuteClientMessage(start=request)]))]

    assert len(events) == 1
    assert events[0].HasField("result")
    assert calls["create"].runtime_context == {}


def _ok(_invocation: ContainerInvocation) -> ContainerResult:
    return ContainerResult(OUTPUT_SCHEMA_DIGEST, output={"issue": 42})


def test_cancellation_reaches_the_selected_step() -> None:
    started = Event()

    def waiting_handler(invocation: ContainerInvocation) -> ContainerResult:
        started.set()
        invocation.cancellation.wait(timeout=1)
        if invocation.cancelled:
            return ContainerResult(OUTPUT_SCHEMA_DIGEST, output={"ignored": True})
        raise RuntimeError("test step was not cancelled")

    server = grpc.server(ThreadPoolExecutor(max_workers=4))
    add_container_runtime_service(server, StepRegistry({"github.wait.v1": waiting_handler}))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    client = ContainerClient(channel)
    try:
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(client.execute, _invocation("github.wait.v1"))
            assert started.wait(timeout=1)
            assert client.cancel("invocation-1") is True
            with pytest.raises(ContainerRemoteError) as raised:
                pending.result(timeout=1)
    finally:
        channel.close()
        server.stop(grace=0).wait()

    assert raised.value.code is FailureCode.CANCELLED


def test_invocation_timeout_sets_the_step_cancellation_signal() -> None:
    """The runtime reports timeout before the default gRPC deadline expires."""
    started = Event()
    cancelled = Event()

    def waiting_handler(invocation: ContainerInvocation) -> ContainerResult:
        started.set()
        invocation.cancellation.wait(timeout=2)
        if invocation.cancelled:
            cancelled.set()
        return ContainerResult(OUTPUT_SCHEMA_DIGEST, output={"ignored": True})

    server = grpc.server(ThreadPoolExecutor(max_workers=2))
    add_container_runtime_service(server, StepRegistry({"github.wait.v1": waiting_handler}))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    client = ContainerClient(channel)
    invocation = _invocation("github.wait.v1")
    invocation = ContainerInvocation(
        invocation_id=invocation.invocation_id,
        step_revision_id=invocation.step_revision_id,
        inputs=invocation.inputs,
        timeout_seconds=1,
        runtime_context={"execution_id": invocation.runtime_context.get("execution_id", ""), **(invocation.runtime_context)},
    )
    try:
        with pytest.raises(ContainerRemoteError) as raised:
            client.execute(invocation)
        assert cancelled.wait(timeout=1)
    finally:
        channel.close()
        server.stop(grace=0).wait()

    assert started.is_set()
    assert raised.value.code is FailureCode.TIMEOUT
    assert raised.value.source == "workload"
    assert raised.value.outcome == "not_completed"


def test_container_result_enforces_terminal_invariants() -> None:
    with pytest.raises(ValueError, match="mutually exclusive"):
        ContainerResult(
            OUTPUT_SCHEMA_DIGEST,
            output={"issue": 1},
            object_reference="object-store:result-1",
        )

    with pytest.raises(ValueError, match="successful result requires"):
        ContainerResult(OUTPUT_SCHEMA_DIGEST)

    failure = ContainerResult(
        OUTPUT_SCHEMA_DIGEST,
        status_code=1,
        status_message="The upstream service rejected the request.",
        error_result=ERROR_RESULT,
        error_schema_digest=ERROR_SCHEMA_DIGEST,
    )
    assert failure.output is None
    assert failure.object_reference is None

    with pytest.raises(ValueError, match="SDK base schema"):
        ContainerResult(
            OUTPUT_SCHEMA_DIGEST,
            status_code=1,
            error_result={**ERROR_RESULT, "code": "not-a-code"},
            error_schema_digest=ERROR_SCHEMA_DIGEST,
        )

    with pytest.raises(ValueError, match="successful result must not carry error metadata"):
        ContainerResult(OUTPUT_SCHEMA_DIGEST, output={"issue": 1}, error_result=ERROR_RESULT)

    with pytest.raises(ValueError, match="uint32"):
        ContainerResult(
            OUTPUT_SCHEMA_DIGEST,
            status_code=4_294_967_296,
        )

    with pytest.raises(ValueError, match="failed result requires an error"):
        ContainerResult(OUTPUT_SCHEMA_DIGEST, status_code=7)

    with pytest.raises(ValueError, match="failed result requires an error"):
        ContainerResult(OUTPUT_SCHEMA_DIGEST, status_code=7, error_result=ERROR_RESULT)

    invalid_error_result = {
        key: value for key, value in ERROR_RESULT.items() if key != "category"
    }
    with pytest.raises(ValueError, match="SDK base schema"):
        ContainerResult(
            OUTPUT_SCHEMA_DIGEST,
            status_code=7,
            error_result=invalid_error_result,
            error_schema_digest=ERROR_SCHEMA_DIGEST,
        )

    with pytest.raises(ValueError, match="SDK base schema"):
        ContainerResult(
            OUTPUT_SCHEMA_DIGEST,
            status_code=7,
            error_result={**ERROR_RESULT, "category": "unknown"},
            error_schema_digest=ERROR_SCHEMA_DIGEST,
        )


def test_deliberate_step_failure_round_trips_as_a_result_event() -> None:
    from syntara_plugin.runtime.container import _result_event, _result_from_event

    failure = ContainerResult(
        OUTPUT_SCHEMA_DIGEST,
        output={"rejected": True},
        status_code=1,
        status_message="The upstream service rejected the request.",
        error_result=ERROR_RESULT,
        error_schema_digest=ERROR_SCHEMA_DIGEST,
    )
    event = _result_event("invocation-1", failure)
    decoded = _result_from_event(event)

    assert decoded.status_code == 1
    assert decoded.status_message == "The upstream service rejected the request."
    assert decoded.output == {"rejected": True}
    assert decoded.object_reference is None
    assert decoded.error_result == ERROR_RESULT
    assert decoded.error_schema_digest == ERROR_SCHEMA_DIGEST


def test_object_reference_result_round_trips() -> None:
    from syntara_plugin.runtime.container import _result_event, _result_from_event

    result = ContainerResult(OUTPUT_SCHEMA_DIGEST, object_reference="object-store:large-1")
    decoded = _result_from_event(_result_event("invocation-1", result))

    assert decoded.status_code == 0
    assert decoded.output is None
    assert decoded.object_reference == "object-store:large-1"


def test_legacy_result_without_status_fields_decodes_as_success() -> None:
    from syntara_plugin.runtime.container import _result_from_event

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        result=container_pb2.Result(
            output_schema_digest=OUTPUT_SCHEMA_DIGEST,
            output_json=b'{"legacy": true}',
        ),
    )
    decoded = _result_from_event(event)

    assert decoded.status_code == 0
    assert decoded.output == {"legacy": True}


def test_failed_result_without_error_metadata_is_a_protocol_error() -> None:
    from syntara_plugin.runtime.container import _result_from_event

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        result=container_pb2.Result(
            output_schema_digest=OUTPUT_SCHEMA_DIGEST,
            status_code=7,
        ),
    )
    with pytest.raises(ContainerRemoteError) as raised:
        _result_from_event(event)

    assert raised.value.code is FailureCode.ABI_VIOLATION
    assert raised.value.source == "protocol"


def test_success_result_with_error_metadata_is_a_protocol_error() -> None:
    from syntara_plugin.runtime.container import _result_from_event

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        result=container_pb2.Result(
            output_schema_digest=OUTPUT_SCHEMA_DIGEST,
            output_json=b'{"issue": 42}',
            error_result_json=b'{}',
        ),
    )
    with pytest.raises(ContainerRemoteError) as raised:
        _result_from_event(event)

    assert raised.value.source == "protocol"


def test_failure_event_message_surfaces_on_the_remote_error() -> None:
    """The client keeps the workload's safe failure message for display."""

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        failure=container_pb2.Failure(
            code="INVALID_INPUT",
            message="The tracker rejected the request.",
            retryable=False,
            outcome="not_started",
        ),
    )
    from syntara_plugin.runtime.container import _remote_failure

    error = _remote_failure(event)

    assert error.code is FailureCode.INVALID_INPUT
    assert error.source == "workload"
    assert error.retryable is False
    assert error.message == "The tracker rejected the request."


def test_oversized_failure_message_is_a_protocol_error() -> None:
    """The failure message is bounded like every other remote string."""

    from syntara_plugin.runtime.container import _remote_failure

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        failure=container_pb2.Failure(
            code="REMOTE_REJECTED",
            message="x" * 5_000,
            outcome="not_completed",
        ),
    )
    with pytest.raises(ContainerRemoteError) as raised:
        _remote_failure(event)

    assert raised.value.source == "protocol"


def test_empty_failure_message_is_a_protocol_error() -> None:
    """A terminal failure must carry a bounded, nonempty message."""

    from syntara_plugin.runtime.container import _remote_failure

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        failure=container_pb2.Failure(
            code="REMOTE_REJECTED",
            outcome="not_completed",
        ),
    )

    with pytest.raises(ContainerRemoteError) as raised:
        _remote_failure(event)

    assert raised.value.source == "protocol"


def test_failure_event_provider_code_surfaces_on_the_remote_error() -> None:
    """The client keeps the workload's provider correlation code."""

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        failure=container_pb2.Failure(
            code="REMOTE_REJECTED",
            message="The tracker rejected the request.",
            retryable=True,
            outcome="not_completed",
            provider_code="tracker",
        ),
    )
    from syntara_plugin.runtime.container import _remote_failure

    error = _remote_failure(event)

    assert error.source == "workload"
    assert error.provider_code == "tracker"


def test_malformed_failure_provider_code_is_a_protocol_error() -> None:
    """A provider code is shape-checked like every other remote string."""

    from syntara_plugin.runtime.container import _remote_failure

    event = container_pb2.ExecutionEvent(
        invocation_id="invocation-1",
        failure=container_pb2.Failure(
            code="REMOTE_REJECTED",
            message="The tracker rejected the request.",
            outcome="not_completed",
            provider_code="Not A Code!",
        ),
    )

    with pytest.raises(ContainerRemoteError) as raised:
        _remote_failure(event)

    assert raised.value.source == "protocol"
