"""Dispatcher validation and gRPC transport for host-operation callbacks."""

from __future__ import annotations

import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from typing import Any

import grpc
import pytest
from syntara_plugin.runtime import (
    ContainerClient,
    ContainerInvocation,
    ContainerRemoteError,
    ContainerResult,
    FailureCode,
    HostOperationError,
    HostOperationRequestContext,
    StepRegistry,
    add_container_runtime_service,
)
from syntara_plugin.runtime.adapter import _execution_context
from syntara_plugin.runtime.container import _CredentialRequestBridge
from syntara_plugin.runtime.protocol import container_pb2, container_pb2_grpc
from syntara_plugin.runtime.server import AsyncContainerRuntimeService

_DIGEST = "sha256:" + "a" * 64
_MAX_HOST_BYTES = 512 * 1024


def _invocation() -> ContainerInvocation:
    return ContainerInvocation(
        invocation_id="invocation-1",
        runtime_context={"execution_id": "workflow-1"},
        step_revision_id="example.step",
        inputs={},
        timeout_seconds=5,
    )


def _bridge(handler: Any = None) -> _CredentialRequestBridge:
    return _CredentialRequestBridge(
        "invocation-1",
        None,
        container_pb2.ExecuteRequest(invocation_id="invocation-1"),
        Event(),
        monotonic() + 5,
        handler,
    )


def _request(
    request_id: str = "request-1",
    *,
    operation: str = "agent.model.turn",
    payload_json: bytes = b'{"prompt":"hello"}',
    invocation_id: str = "invocation-1",
) -> container_pb2.HostRequest:
    return container_pb2.HostRequest(
        invocation_id=invocation_id,
        request_id=request_id,
        operation=operation,
        payload_json=payload_json,
    )


def _response(bridge: _CredentialRequestBridge) -> container_pb2.HostResponse:
    start = bridge._outgoing.get_nowait()
    assert start.WhichOneof("message") == "start"
    response = bridge._outgoing.get_nowait()
    assert response.WhichOneof("message") == "host_response"
    return response.host_response


def test_dispatcher_correlates_and_dispatches_only_supported_operations() -> None:
    contexts: list[HostOperationRequestContext] = []

    def handle(context: HostOperationRequestContext) -> dict[str, Any]:
        contexts.append(context)
        return {"accepted": context.payload["prompt"]}

    bridge = _bridge(handle)
    bridge.accept_host_request(_request(operation="agent.mcp.call", request_id="request-2"))
    response = _response(bridge)

    assert response.invocation_id == "invocation-1"
    assert response.request_id == "request-2"
    assert json.loads(response.result_json) == {"accepted": "hello"}
    assert contexts[0].operation == "agent.mcp.call"
    assert contexts[0].payload == {"prompt": "hello"}
    assert contexts[0].invocation_id == response.invocation_id
    assert contexts[0].request_id == response.request_id
    assert contexts[0].remaining_seconds <= 5


@pytest.mark.parametrize(
    "host_request",
    [
        _request(invocation_id="another-invocation"),
        _request(request_id="bad request id"),
        _request(operation="agent.admin.call"),
        _request(payload_json=b"x" * (_MAX_HOST_BYTES + 1)),
    ],
)
def test_dispatcher_rejects_wrong_correlation_allowlist_and_oversized_payload(
    host_request: container_pb2.HostRequest,
) -> None:
    called = False

    def handle(_context: HostOperationRequestContext) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"ok": True}

    bridge = _bridge(handle)
    with pytest.raises(ContainerRemoteError) as error:
        bridge.accept_host_request(host_request)
    assert error.value.code is FailureCode.ABI_VIOLATION
    assert called is False


def test_dispatcher_rejects_duplicate_request_ids() -> None:
    bridge = _bridge(lambda _context: {"ok": True})
    request = _request()
    bridge.accept_host_request(request)
    assert _response(bridge).request_id == request.request_id
    with pytest.raises(ContainerRemoteError) as error:
        bridge.accept_host_request(request)
    assert error.value.code is FailureCode.ABI_VIOLATION


@pytest.mark.parametrize("payload", [b"not-json", b"[]", b'{"x":1,"x":2}', b'{"x":NaN}'])
def test_invalid_host_request_payload_is_distinguished_from_handler_failure(
    payload: bytes,
) -> None:
    called = False

    def handle(_context: HostOperationRequestContext) -> dict[str, Any]:
        nonlocal called
        called = True
        return {"ok": True}

    bridge = _bridge(handle)
    bridge.accept_host_request(_request(payload_json=payload))
    error = _response(bridge).error

    assert error.code == "invalid_request"
    assert error.outcome_unknown is False
    assert called is False


def test_valid_request_without_host_handler_is_permission_denied() -> None:
    bridge = _bridge()
    bridge.accept_host_request(_request())

    error = _response(bridge).error
    assert error.code == "permission_denied"
    assert error.outcome_unknown is False


@pytest.mark.parametrize("failure", [TypeError, ValueError])
def test_handler_failures_are_upstream_errors_with_unknown_outcome(
    failure: type[Exception],
) -> None:
    def handle(_context: HostOperationRequestContext) -> dict[str, Any]:
        raise failure("handler detail must not cross the boundary")

    bridge = _bridge(handle)
    bridge.accept_host_request(_request())
    error = _response(bridge).error

    assert error.code == "upstream_failed"
    assert error.message == "Host operation failed."
    assert error.outcome_unknown is True


def test_response_encoding_failure_is_an_upstream_error_with_unknown_outcome() -> None:
    bridge = _bridge(lambda _context: {"not_json": float("nan")})
    bridge.accept_host_request(_request())

    error = _response(bridge).error
    assert error.code == "upstream_failed"
    assert error.outcome_unknown is True


def test_oversized_host_response_is_resource_exhausted_with_unknown_outcome() -> None:
    bridge = _bridge(lambda _context: {"value": "x" * _MAX_HOST_BYTES})
    bridge.accept_host_request(_request())

    error = _response(bridge).error
    assert error.code == "resource_exhausted"
    assert error.outcome_unknown is True


def test_explicit_host_operation_error_keeps_its_code_and_certainty() -> None:
    bridge = _bridge(
        lambda _context: (_ for _ in ()).throw(
            HostOperationError("rate_limited", "Try again later.", outcome_unknown=False)
        )
    )
    bridge.accept_host_request(_request())

    error = _response(bridge).error
    assert error.code == "rate_limited"
    assert error.message == "Try again later."
    assert error.outcome_unknown is False


def test_cancel_signals_an_in_flight_host_callback_and_discards_its_response() -> None:
    started = Event()
    finished = Event()

    def handle(invocation: ContainerInvocation) -> ContainerResult:
        context = _execution_context(invocation)
        try:
            context.toolbox.model_turn({"prompt": "wait"})
        except HostOperationError:
            pass
        return ContainerResult(_DIGEST, output={"ok": True})

    def host(context: HostOperationRequestContext) -> dict[str, Any]:
        started.set()
        assert context.cancellation.wait(5)
        assert context.cancelled is True
        finished.set()
        return {"late": True}

    server = grpc.server(ThreadPoolExecutor(max_workers=3))
    add_container_runtime_service(server, StepRegistry({"example.step": handle}))
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    channel = grpc.insecure_channel(f"127.0.0.1:{port}")
    client = ContainerClient(channel)
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(client.execute, _invocation(), host_handler=host)
            assert started.wait(1)
            assert client.cancel("invocation-1") is True
            with pytest.raises(ContainerRemoteError) as error:
                result.result(timeout=1)
            assert error.value.code is FailureCode.CANCELLED
            assert finished.wait(1)
    finally:
        channel.close()
        server.stop(0).wait()


@pytest.mark.parametrize("asynchronous", [False, True])
def test_real_grpc_host_callbacks_round_trip(asynchronous: bool) -> None:
    received: list[tuple[str, dict[str, Any]]] = []

    def handle(invocation: ContainerInvocation) -> ContainerResult:
        context = _execution_context(invocation)
        model = context.toolbox.model_turn({"prompt": "summarize"})
        mcp = context.toolbox.call_mcp_tool({"server": "tools", "tool": "echo"})
        return ContainerResult(_DIGEST, output={"model": model, "mcp": mcp})

    def host(context: HostOperationRequestContext) -> dict[str, Any]:
        payload = dict(context.payload)
        received.append((context.operation, payload))
        return {"operation": context.operation, "payload": payload}

    if asynchronous:

        async def run_async() -> None:
            server = grpc.aio.server()
            container_pb2_grpc.add_ContainerServiceServicer_to_server(
                AsyncContainerRuntimeService(StepRegistry({"example.step": handle})), server
            )
            port = server.add_insecure_port("127.0.0.1:0")
            await server.start()
            channel = grpc.insecure_channel(f"127.0.0.1:{port}")
            try:
                result = await asyncio.to_thread(
                    ContainerClient(channel).execute, _invocation(), host_handler=host
                )
                assert result.output == {
                    "model": {
                        "operation": "agent.model.turn",
                        "payload": {"prompt": "summarize"},
                    },
                    "mcp": {
                        "operation": "agent.mcp.call",
                        "payload": {"server": "tools", "tool": "echo"},
                    },
                }
            finally:
                channel.close()
                await server.stop(0)

        asyncio.run(run_async())
    else:
        server = grpc.server(ThreadPoolExecutor(max_workers=2))
        add_container_runtime_service(server, StepRegistry({"example.step": handle}))
        port = server.add_insecure_port("127.0.0.1:0")
        server.start()
        channel = grpc.insecure_channel(f"127.0.0.1:{port}")
        try:
            result = ContainerClient(channel).execute(_invocation(), host_handler=host)
            assert result.output == {
                "model": {
                    "operation": "agent.model.turn",
                    "payload": {"prompt": "summarize"},
                },
                "mcp": {
                    "operation": "agent.mcp.call",
                    "payload": {"server": "tools", "tool": "echo"},
                },
            }
        finally:
            channel.close()
            server.stop(0).wait()

    assert received == [
        ("agent.model.turn", {"prompt": "summarize"}),
        ("agent.mcp.call", {"server": "tools", "tool": "echo"}),
    ]
