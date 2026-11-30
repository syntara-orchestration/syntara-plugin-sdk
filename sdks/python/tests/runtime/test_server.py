"""Tests for the in-container runtime server bootstrap."""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import shutil
import socket
import stat
import subprocess
import sys
import threading
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import grpc
import pytest
from pydantic import BaseModel
from syntara_plugin.contracts import canonical_json_digest
from syntara_plugin.runtime import (
    ActionStep,
    BaseStep,
    ContainerClient,
    ContainerInvocation,
    ContainerInvocationError,
    ContainerRemoteError,
    ContainerResult,
    ContainerToolbox,
    ExecutionContext,
    FailureCode,
    InstalledStepManifest,
    StepBindings,
    StepDescriptor,
    StepRegistry,
)
from syntara_plugin.runtime.adapter import step_registry_from_bindings
from syntara_plugin.runtime.protocol import container_pb2, container_pb2_grpc
from syntara_plugin.runtime.server import (
    AsyncContainerRuntimeService,
    RuntimeServerConfig,
    RuntimeServerError,
    _DaemonStepWorkerPool,
    check_private_key_access,
    create_runtime_server,
    load_runtime_bindings,
    load_runtime_server_config,
    resolved_step_registry,
)
from syntara_plugin.runtime.toolbox import _toolbox_active, _toolbox_state

REVISION = "sha256:" + "a" * 64


class EchoInput(BaseModel):
    message: str


class EchoOutput(BaseModel):
    message: str


class EchoStep(ActionStep[EchoInput, EchoOutput]):
    def run(self, inputs: EchoInput, context: ExecutionContext) -> EchoOutput:
        return EchoOutput(message=inputs.message)


EchoAlias = EchoStep


class BarrierStep(ActionStep[EchoInput, EchoOutput]):
    barrier = threading.Barrier(2, timeout=2)

    def run(self, inputs: EchoInput, context: ExecutionContext) -> EchoOutput:
        self.barrier.wait()
        return EchoOutput(message=inputs.message)


class CancellationStep(ActionStep[EchoInput, EchoOutput]):
    started = threading.Event()
    cancelled = threading.Event()
    toolbox: ContainerToolbox | None = None

    def run(self, inputs: EchoInput, context: ExecutionContext) -> EchoOutput:
        type(self).toolbox = context.toolbox
        self.started.set()
        if context.cancellation.wait(timeout=5):
            self.cancelled.set()
        return EchoOutput(message=inputs.message)


class CooperativeTimeoutStep(ActionStep[EchoInput, EchoOutput]):
    def run(self, inputs: EchoInput, context: ExecutionContext) -> EchoOutput:
        context.cancellation.wait(timeout=5)
        return EchoOutput(message=inputs.message)


class UncancellableTimeoutStep(ActionStep[EchoInput, EchoOutput]):
    release = threading.Event()
    finished = threading.Event()

    def run(self, inputs: EchoInput, context: ExecutionContext) -> EchoOutput:
        del context
        self.release.wait(timeout=5)
        self.finished.set()
        return EchoOutput(message=inputs.message)


class FakeServicerContext:
    def add_done_callback(self, callback: object) -> None:
        del callback


class FailingServicerContext(FakeServicerContext):
    def add_done_callback(self, callback: object) -> None:
        del callback
        raise RuntimeError("callback registration failed")


def installed_action_bindings(
    step_identity: str,
    step: BaseStep[EchoInput, EchoOutput],
    *,
    input_schema: Mapping[str, Any] | None = None,
) -> StepBindings:
    step_class = type(step)
    installed_step = InstalledStepManifest.from_manifest(
        step_identity,
        {
            "apiVersion": "syntara.io/v1alpha1",
            "kind": "Action",
            "metadata": {
                "name": "echo",
                "displayName": "Echo",
                "description": "Echoes one message.",
            },
            "spec": {
                "runtime": {
                    "kind": "custom-runner",
                    "entryPoint": f"{step_class.__module__}:{step_class.__qualname__}",
                },
                "input": {
                    "kind": "inline",
                    "value": input_schema if input_schema is not None else {"$schema": "https://json-schema.org/draft/2020-12/schema", **EchoInput.model_json_schema()},
                },
                "output": {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", **EchoOutput.model_json_schema()}},
            },
        },
        {},
    )
    bindings = StepBindings()
    bindings.bind(StepDescriptor.for_installed_step(step, installed_step), step)
    return bindings


def create_bindings() -> StepBindings:
    return installed_action_bindings("smoke.echo.v1", EchoStep())


def create_barrier_bindings() -> StepBindings:
    return installed_action_bindings("smoke.barrier.v1", BarrierStep())


def create_cancellation_bindings() -> StepBindings:
    CancellationStep.started = threading.Event()
    CancellationStep.cancelled = threading.Event()
    CancellationStep.toolbox = None
    return installed_action_bindings("smoke.cancellation.v1", CancellationStep())


def create_cooperative_timeout_bindings() -> StepBindings:
    return installed_action_bindings("smoke.cooperative-timeout.v1", CooperativeTimeoutStep())


def create_uncancellable_timeout_bindings() -> StepBindings:
    return installed_action_bindings("smoke.uncancellable-timeout.v1", UncancellableTimeoutStep())


def _schema_digests(input_schema: Mapping[str, Any] | None = None) -> dict[str, str]:
    return {
        "input": canonical_json_digest(input_schema or {"$schema": "https://json-schema.org/draft/2020-12/schema", **EchoInput.model_json_schema()}),
        "output": canonical_json_digest({"$schema": "https://json-schema.org/draft/2020-12/schema", **EchoOutput.model_json_schema()}),
    }


def write_runtime_config(
    tmp_path: Path,
    *,
    abi: str = "syntara.container/v1alpha1",
    adapter: object | None = None,
) -> Path:
    document = {
        "abi": abi,
        "adapter": adapter if adapter is not None else {"bindingsFactory": "example:create"},
    }
    path = tmp_path / "runtime.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return path


def not_bindings() -> object:
    return object()


def empty_bindings() -> StepBindings:
    return StepBindings()


def failing_bindings() -> StepBindings:
    raise RuntimeError("factory exploded")


def resolved_file(tmp_path: Path, step_class: type[BaseStep[EchoInput, EchoOutput]]) -> Path:
    identities = {
        EchoStep: "smoke.echo.v1",
        BarrierStep: "smoke.barrier.v1",
        CancellationStep: "smoke.cancellation.v1",
    }
    path = tmp_path / "resolved.json"
    path.write_text(json.dumps({"bindings": [{
        "stepRevisionId": REVISION,
        "stepIdentity": identities[step_class],
        "runtimeKind": "platform-runner",
        "entryPoint": f"{step_class.__module__}:{step_class.__qualname__}",
        "abi": "syntara.container/v1alpha1",
        "schemaDigests": _schema_digests(),
    }]}), encoding="utf-8")
    return path


def _invocation() -> ContainerInvocation:
    return ContainerInvocation(
        invocation_id="invocation-1",
        step_revision_id=REVISION,
        inputs={"message": "hello"},
        timeout_seconds=30,
        runtime_context={"execution_id": "workflow-run-1"},
    )


def _barrier_invocation(invocation_id: str) -> ContainerInvocation:
    return ContainerInvocation(
        invocation_id=invocation_id,
        step_revision_id=REVISION,
        inputs={"message": invocation_id},
        timeout_seconds=30,
        runtime_context={"execution_id": "workflow-run-1"},
    )


def _cancellation_invocation() -> ContainerInvocation:
    return ContainerInvocation(
        invocation_id="invocation-1",
        step_revision_id=REVISION,
        inputs={"message": "cancelled"},
        timeout_seconds=30,
        runtime_context={"execution_id": "workflow-run-1"},
    )


def _timeout_invocation(step_revision_id: str) -> ContainerInvocation:
    return ContainerInvocation(
        invocation_id="invocation-1",
        step_revision_id=step_revision_id,
        inputs={"message": "timeout"},
        timeout_seconds=1,
        runtime_context={"execution_id": "workflow-run-1"},
    )


async def _service_events(
    service: AsyncContainerRuntimeService,
    invocation: ContainerInvocation,
    *,
    release: threading.Event | None = None,
) -> list[container_pb2.ExecutionEvent]:
    request = container_pb2.ExecuteRequest(
        invocation_id=invocation.invocation_id,
        step_revision_id=invocation.step_revision_id,
        runtime_abi="syntara.container/v1alpha1",
        inputs_json=json.dumps({"message": invocation.inputs["message"]}).encode(),
        timeout_seconds=invocation.timeout_seconds,
    )
    async def requests():
        yield container_pb2.ExecuteClientMessage(start=request)
        await asyncio.Event().wait()

    events = [message.event async for message in service.Execute(requests(), FakeServicerContext())]
    if release is not None:
        release.set()
    return events


def _run_openssl(*arguments: str) -> None:
    subprocess.run(("openssl", *arguments), check=True, capture_output=True)


def _generate_tls_material(
    directory: Path,
) -> tuple[Path, Path, Path, Path, Path]:
    ca_key = directory / "ca.key"
    ca_certificate = directory / "ca.crt"
    _run_openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(ca_key),
        "-out",
        str(ca_certificate),
        "-days",
        "1",
        "-subj",
        "/CN=runtime-test-ca",
    )

    certificates: dict[str, Path] = {}
    keys: dict[str, Path] = {}
    for role in ("server", "client"):
        key = directory / f"{role}.key"
        request = directory / f"{role}.csr"
        certificate = directory / f"{role}.crt"
        _run_openssl(
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-keyout",
            str(key),
            "-out",
            str(request),
            "-subj",
            f"/CN=runtime-test-{role}",
        )
        command = [
            "x509",
            "-req",
            "-in",
            str(request),
            "-CA",
            str(ca_certificate),
            "-CAkey",
            str(ca_key),
            "-CAcreateserial",
            "-out",
            str(certificate),
            "-days",
            "1",
            "-sha256",
        ]
        if role == "server":
            extensions = directory / "server.ext"
            extensions.write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n", encoding="utf-8")
            command.extend(("-extfile", str(extensions)))
        _run_openssl(*command)
        certificates[role] = certificate
        keys[role] = key

    return (
        certificates["server"],
        keys["server"],
        ca_certificate,
        certificates["client"],
        keys["client"],
    )


def _generate_untrusted_client_material(directory: Path) -> tuple[Path, Path]:
    """A valid client certificate signed by a CA the server does not trust."""

    ca_key = directory / "untrusted-ca.key"
    ca_certificate = directory / "untrusted-ca.crt"
    _run_openssl(
        "req",
        "-x509",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(ca_key),
        "-out",
        str(ca_certificate),
        "-days",
        "1",
        "-subj",
        "/CN=runtime-test-untrusted-ca",
    )
    key = directory / "untrusted-client.key"
    request = directory / "untrusted-client.csr"
    certificate = directory / "untrusted-client.crt"
    _run_openssl(
        "req",
        "-new",
        "-newkey",
        "rsa:2048",
        "-nodes",
        "-keyout",
        str(key),
        "-out",
        str(request),
        "-subj",
        "/CN=runtime-test-untrusted-client",
    )
    _run_openssl(
        "x509",
        "-req",
        "-in",
        str(request),
        "-CA",
        str(ca_certificate),
        "-CAkey",
        str(ca_key),
        "-CAcreateserial",
        "-out",
        str(certificate),
        "-days",
        "1",
        "-sha256",
    )
    return certificate, key


def test_runtime_server_serves_health_and_executes_a_bound_step(tmp_path: Path) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    certificate, key, client_ca, client_certificate, client_key = _generate_tls_material(tmp_path)

    async def scenario() -> None:
        server = create_runtime_server(
            replace(
                _resolved_config(tmp_path, [_resolved_record()]), address=f"localhost:{port}",
                tls_certificate=certificate, tls_key=key, tls_client_ca=client_ca,
            )
        )
        await server.start()
        channel = grpc.secure_channel(
            f"localhost:{port}", grpc.ssl_channel_credentials(
                root_certificates=client_ca.read_bytes(),
                private_key=client_key.read_bytes(), certificate_chain=client_certificate.read_bytes(),
            )
        )
        try:
            client = ContainerClient(channel)
            health = await asyncio.to_thread(client.health)
            result = await asyncio.to_thread(client.execute, _invocation())

            assert health == (REVISION,)
            assert result.output == {"message": "hello"}
            unknown_invocation = replace(
                _invocation(), step_revision_id="sha256:" + "c" * 64
            )
            with pytest.raises(ContainerRemoteError) as raised:
                await asyncio.to_thread(client.execute, unknown_invocation)
            assert raised.value.code is FailureCode.NOT_FOUND
        finally:
            channel.close()
            await server.stop(grace=0)

    asyncio.run(scenario())


def test_runtime_server_executes_steps_concurrently(tmp_path: Path) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    certificate, key, client_ca, client_certificate, client_key = _generate_tls_material(tmp_path)

    async def scenario() -> None:
        server = create_runtime_server(
            RuntimeServerConfig(
                bindings_factory=f"{__name__}:create_barrier_bindings",
                resolved_execution_path=resolved_file(tmp_path, BarrierStep),
                address=f"localhost:{port}",
                tls_certificate=certificate, tls_key=key, tls_client_ca=client_ca,
            )
        )
        await server.start()
        channel = grpc.secure_channel(
            f"localhost:{port}", grpc.ssl_channel_credentials(
                root_certificates=client_ca.read_bytes(),
                private_key=client_key.read_bytes(), certificate_chain=client_certificate.read_bytes(),
            )
        )
        try:
            client = ContainerClient(channel)
            results = await asyncio.gather(
                asyncio.to_thread(client.execute, _barrier_invocation("invocation-1")),
                asyncio.to_thread(client.execute, _barrier_invocation("invocation-2")),
            )

            assert [result.output for result in results] == [
                {"message": "invocation-1"},
                {"message": "invocation-2"},
            ]
        finally:
            channel.close()
            await server.stop(grace=0)

    asyncio.run(scenario())


def test_runtime_server_cancels_an_active_step(tmp_path: Path) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    certificate, key, client_ca, client_certificate, client_key = _generate_tls_material(tmp_path)

    async def scenario() -> None:
        server = create_runtime_server(
            RuntimeServerConfig(
                bindings_factory=f"{__name__}:create_cancellation_bindings",
                resolved_execution_path=resolved_file(tmp_path, CancellationStep),
                address=f"localhost:{port}",
                tls_certificate=certificate, tls_key=key, tls_client_ca=client_ca,
            )
        )
        await server.start()
        channel = grpc.secure_channel(
            f"localhost:{port}", grpc.ssl_channel_credentials(
                root_certificates=client_ca.read_bytes(),
                private_key=client_key.read_bytes(), certificate_chain=client_certificate.read_bytes(),
            )
        )
        try:
            client = ContainerClient(channel)
            execution = asyncio.create_task(
                asyncio.to_thread(client.execute, _cancellation_invocation())
            )
            assert await asyncio.to_thread(CancellationStep.started.wait, 5)
            assert await asyncio.to_thread(client.cancel, "invocation-1", timeout_seconds=5)
            assert CancellationStep.toolbox is not None
            assert await asyncio.to_thread(_toolbox_state(CancellationStep.toolbox).closed.wait, 5)
            assert not _toolbox_active(CancellationStep.toolbox)
            with pytest.raises(ContainerRemoteError) as raised:
                await execution
        finally:
            channel.close()
            await server.stop(grace=0)

        assert raised.value.code is FailureCode.CANCELLED
        assert raised.value.outcome == "not_completed"

    asyncio.run(scenario())


def test_runtime_server_cancels_step_when_client_disconnects(tmp_path: Path) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]

    certificate, key, client_ca, client_certificate, client_key = _generate_tls_material(tmp_path)

    async def scenario() -> None:
        server = create_runtime_server(
            RuntimeServerConfig(
                bindings_factory=f"{__name__}:create_cancellation_bindings",
                resolved_execution_path=resolved_file(tmp_path, CancellationStep),
                address=f"localhost:{port}",
                tls_certificate=certificate, tls_key=key, tls_client_ca=client_ca,
            )
        )
        await server.start()
        channel = grpc.secure_channel(
            f"localhost:{port}", grpc.ssl_channel_credentials(
                root_certificates=client_ca.read_bytes(),
                private_key=client_key.read_bytes(), certificate_chain=client_certificate.read_bytes(),
            )
        )
        try:
            stub = container_pb2_grpc.ContainerServiceStub(channel)
            invocation = _cancellation_invocation()
            request = container_pb2.ExecuteRequest(
                invocation_id=invocation.invocation_id,
                step_revision_id=invocation.step_revision_id,
                runtime_abi="syntara.container/v1alpha1",
                inputs_json=json.dumps({"message": "disconnect"}).encode(),
                timeout_seconds=30,
            )
            def requests():
                yield container_pb2.ExecuteClientMessage(start=request)
                CancellationStep.cancelled.wait(10)

            call = stub.Execute(requests())
            execution = asyncio.create_task(asyncio.to_thread(list, call))
            assert await asyncio.to_thread(CancellationStep.started.wait, 5)

            call.cancel()
            with pytest.raises(grpc.RpcError) as raised:
                await execution

            assert raised.value.code() is grpc.StatusCode.CANCELLED
            assert await asyncio.to_thread(CancellationStep.cancelled.wait, 5)
            assert CancellationStep.toolbox is not None
            assert await asyncio.to_thread(_toolbox_state(CancellationStep.toolbox).closed.wait, 5)
            assert not _toolbox_active(CancellationStep.toolbox)
        finally:
            channel.close()
            await server.stop(grace=0)

    asyncio.run(scenario())


def test_runtime_server_times_out_a_cooperative_step() -> None:
    service = AsyncContainerRuntimeService(
        step_registry_from_bindings(create_cooperative_timeout_bindings())
    )

    events = asyncio.run(
        _service_events(service, _timeout_invocation("smoke.cooperative-timeout.v1"))
    )

    assert len(events) == 1
    assert events[0].WhichOneof("event") == "failure"
    assert events[0].failure.code == FailureCode.TIMEOUT
    assert events[0].failure.retryable is True
    assert events[0].failure.outcome == "not_completed"
    cancellation_response = asyncio.run(
        service.Cancel(
            container_pb2.CancelRequest(invocation_id="invocation-1"),
            FakeServicerContext(),
        )
    )
    assert cancellation_response.accepted is False


def test_async_execute_propagates_unexpected_setup_errors() -> None:
    service = AsyncContainerRuntimeService(
        StepRegistry({REVISION: lambda _invocation: ContainerResult(REVISION, output={})})
    )
    invocation = _invocation()
    request = container_pb2.ExecuteRequest(
        invocation_id=invocation.invocation_id,
        step_revision_id=invocation.step_revision_id,
        runtime_abi="syntara.container/v1alpha1",
        inputs_json=json.dumps(invocation.inputs).encode(),
        timeout_seconds=invocation.timeout_seconds,
    )

    async def requests():
        yield container_pb2.ExecuteClientMessage(start=request)

    async def scenario() -> None:
        messages = service.Execute(requests(), FailingServicerContext())
        with pytest.raises(RuntimeError, match="callback registration failed"):
            _ = [message async for message in messages]
        assert service._active == {}
        service.shutdown()

    asyncio.run(scenario())


def test_runtime_server_times_out_an_uncancellable_step() -> None:
    service = AsyncContainerRuntimeService(
        step_registry_from_bindings(create_uncancellable_timeout_bindings())
    )

    events = asyncio.run(
        _service_events(
            service,
            _timeout_invocation("smoke.uncancellable-timeout.v1"),
            release=UncancellableTimeoutStep.release,
        )
    )

    assert len(events) == 1
    assert events[0].WhichOneof("event") == "failure"
    assert events[0].failure.code == FailureCode.TIMEOUT
    assert events[0].failure.outcome == "not_completed"

    assert UncancellableTimeoutStep.finished.wait(timeout=5)
    cancellation_response = asyncio.run(
        service.Cancel(
            container_pb2.CancelRequest(invocation_id="invocation-1"),
            FakeServicerContext(),
        )
    )
    assert cancellation_response.accepted is False


@pytest.mark.parametrize(
    ("worker_limit", "failed_start_attempt"),
    ((2, 1), (3, 2)),
)
def test_daemon_worker_pool_retries_after_thread_start_failure(
    monkeypatch: pytest.MonkeyPatch,
    worker_limit: int,
    failed_start_attempt: int,
) -> None:
    pool = _DaemonStepWorkerPool(worker_limit)
    start_attempts = 0
    original_start = threading.Thread.start

    def start_with_one_failure(thread: threading.Thread) -> None:
        nonlocal start_attempts
        if thread.name.startswith("syntara-step_"):
            start_attempts += 1
            if start_attempts == failed_start_attempt:
                raise RuntimeError("simulated thread start failure")
        original_start(thread)

    def handler(invocation: ContainerInvocation) -> ContainerResult:
        return ContainerResult(invocation.step_revision_id, output={"ok": True})

    monkeypatch.setattr(threading.Thread, "start", start_with_one_failure)
    try:
        invocation = _invocation()
        with pytest.raises(RuntimeError, match="simulated thread start failure"):
            pool.submit(handler, invocation)

        result = pool.submit(handler, invocation).result(timeout=2)

        assert result.output == {"ok": True}
        assert start_attempts == worker_limit + 1
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
        for thread in pool._threads:
            if thread.ident is not None:
                thread.join(timeout=2)
                assert not thread.is_alive()


def test_daemon_worker_pool_shutdown_wait_after_partial_thread_start_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = _DaemonStepWorkerPool(3)
    start_attempts = 0
    joined_threads: list[str] = []
    original_start = threading.Thread.start
    original_join = threading.Thread.join

    def start_with_one_failure(thread: threading.Thread) -> None:
        nonlocal start_attempts
        if thread.name.startswith("syntara-step_"):
            start_attempts += 1
            if start_attempts == 2:
                raise RuntimeError("simulated thread start failure")
        original_start(thread)

    def join_only_started_threads(
        thread: threading.Thread,
        timeout: float | None = None,
    ) -> None:
        if thread.name.startswith("syntara-step_"):
            assert thread.ident is not None, "shutdown attempted to join an unstarted worker"
            joined_threads.append(thread.name)
        original_join(thread, timeout=timeout)

    def handler(invocation: ContainerInvocation) -> ContainerResult:
        return ContainerResult(invocation.step_revision_id, output={"ok": True})

    monkeypatch.setattr(threading.Thread, "start", start_with_one_failure)
    monkeypatch.setattr(threading.Thread, "join", join_only_started_threads)

    invocation = _invocation()
    with pytest.raises(RuntimeError, match="simulated thread start failure"):
        pool.submit(handler, invocation)

    assert start_attempts == 2
    started_threads = [thread.name for thread in pool._threads if thread.ident is not None]
    assert started_threads == ["syntara-step_0"]

    pool.shutdown(wait=True)

    assert joined_threads == started_threads
    assert all(thread.ident is None for thread in pool._threads if thread.name not in started_threads)
    assert all(not thread.is_alive() for thread in pool._threads if thread.name in started_threads)


def test_async_runtime_bounds_workers_after_repeated_timeouts() -> None:
    worker_limit = 8
    started_count = 0
    started_lock = threading.Lock()
    workers_started = threading.Event()
    workers_finished = threading.Event()
    release = threading.Event()
    finished_count = 0

    def handler(invocation: ContainerInvocation) -> ContainerResult:
        nonlocal finished_count, started_count
        del invocation
        with started_lock:
            started_count += 1
            if started_count == worker_limit:
                workers_started.set()
        release.wait()
        with started_lock:
            finished_count += 1
            if finished_count == worker_limit:
                workers_finished.set()
        return ContainerResult(REVISION, output={"ok": True})

    service = AsyncContainerRuntimeService(StepRegistry({"example.step": handler}))
    invocation = replace(_invocation(), step_revision_id="example.step", timeout_seconds=0.5)

    async def scenario() -> None:
        tasks = [
            asyncio.create_task(
                service._execute_step(handler, replace(invocation, invocation_id=f"invocation-{index}"))
            )
            for index in range(worker_limit)
        ]
        try:
            assert await asyncio.to_thread(workers_started.wait, 2)
            timed_out = await asyncio.gather(*tasks, return_exceptions=True)
            assert all(
                isinstance(outcome, ContainerInvocationError)
                and outcome.code is FailureCode.TIMEOUT
                for outcome in timed_out
            )
            assert started_count == worker_limit
            assert finished_count == 0

            rejected = await asyncio.gather(*[
                service._execute_step(
                    handler,
                    replace(invocation, invocation_id=f"rejected-{index}", timeout_seconds=2),
                )
                for index in range(worker_limit)
            ], return_exceptions=True)
            assert all(
                isinstance(outcome, ContainerInvocationError)
                and outcome.code is FailureCode.RATE_LIMITED
                for outcome in rejected
            )
            assert started_count == worker_limit
            assert finished_count == 0

            release.set()
            assert await asyncio.to_thread(workers_finished.wait, 2)
            deadline = asyncio.get_running_loop().time() + 2
            while True:
                try:
                    result = await service._execute_step(
                        handler,
                        replace(invocation, invocation_id="after-release", timeout_seconds=2),
                    )
                    break
                except ContainerInvocationError as error:
                    if error.code is not FailureCode.RATE_LIMITED:
                        raise
                    if asyncio.get_running_loop().time() >= deadline:
                        raise AssertionError("worker capacity did not recover after handlers returned") from error
                    await asyncio.sleep(0.01)
            assert result.output == {"ok": True}
            assert started_count == worker_limit + 1
        finally:
            release.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            service.shutdown()

    asyncio.run(scenario())


def test_async_runtime_shutdown_does_not_wait_for_blocked_handlers() -> None:
    repository_root = Path(__file__).resolve().parents[4]
    source_paths = (
        repository_root / "sdks/python/packages/contracts/src",
        repository_root / "sdks/python/packages/sdk/src",
    )
    environment = os.environ.copy()
    environment["PYTHONPATH"] = os.pathsep.join((
        *(str(path) for path in source_paths),
        environment.get("PYTHONPATH", ""),
    ))
    script = """\
import asyncio
import threading

from syntara_plugin.runtime import ContainerInvocation, ContainerInvocationError, ContainerResult, FailureCode, StepRegistry
from syntara_plugin.runtime.server import AsyncContainerRuntimeService

handler_started = threading.Event()
release_handler = threading.Event()

def blocked_handler(invocation):
    handler_started.set()
    release_handler.wait()
    return ContainerResult(invocation.step_revision_id, output={})

service = AsyncContainerRuntimeService(StepRegistry({"blocked": blocked_handler}))
invocation = ContainerInvocation(
    invocation_id="shutdown-test",
    step_revision_id="blocked",
    inputs={},
    timeout_seconds=1,
    runtime_context={},
)

async def run_step():
    task = asyncio.create_task(service._execute_step(blocked_handler, invocation))
    if not await asyncio.to_thread(handler_started.wait, 2):
        raise AssertionError("blocked handler did not start")
    try:
        await task
    except ContainerInvocationError as error:
        if error.code is not FailureCode.TIMEOUT:
            raise
    else:
        raise AssertionError("blocked handler did not time out")
    if release_handler.is_set():
        raise AssertionError("handler was released before shutdown")
    service.shutdown()
    release_handler.set()

asyncio.run(run_step())
print("shutdown complete", flush=True)
"""
    completed = subprocess.run(
        [sys.executable, "-c", script],
        cwd=repository_root,
        env=environment,
        capture_output=True,
        check=True,
        text=True,
        timeout=3,
    )

    assert "shutdown complete" in completed.stdout


def test_runtime_server_serves_health_and_steps_over_mutual_tls(
    tmp_path: Path,
) -> None:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    certificate, key, client_ca, client_certificate, client_key = _generate_tls_material(tmp_path)

    async def scenario() -> None:
        server = create_runtime_server(
            RuntimeServerConfig(
                bindings_factory=f"{__name__}:create_bindings",
                resolved_execution_path=resolved_file(tmp_path, EchoStep),
                address=f"localhost:{port}",
                tls_certificate=certificate,
                tls_key=key,
                tls_client_ca=client_ca,
            )
        )
        await server.start()
        credentials = grpc.ssl_channel_credentials(
            root_certificates=client_ca.read_bytes(),
            private_key=client_key.read_bytes(),
            certificate_chain=client_certificate.read_bytes(),
        )
        channel = grpc.secure_channel(f"localhost:{port}", credentials)
        try:
            client = ContainerClient(channel)
            health = await asyncio.to_thread(client.health, timeout_seconds=5)
            result = await asyncio.to_thread(client.execute, _invocation(), timeout_seconds=5)

            assert health == (REVISION,)
            assert result.output == {"message": "hello"}
        finally:
            channel.close()
            await server.stop(grace=0)

    asyncio.run(scenario())


def test_runtime_server_configuration_accepts_an_uppercase_loopback_host(
    tmp_path: Path,
) -> None:
    config_path = write_runtime_config(tmp_path)
    config = load_runtime_server_config(
        {
            "SYNTARA_RUNTIME_CONFIG": str(config_path),
            "SYNTARA_RUNTIME_GRPC_ADDRESS": "LOCALHOST:50051",
            "SYNTARA_RUNTIME_GRPC_TLS_CERT": "/tmp/cert",
            "SYNTARA_RUNTIME_GRPC_TLS_KEY": "/tmp/key",
            "SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA": "/tmp/ca",
        }
    )

    assert config.address == "LOCALHOST:50051"


@pytest.mark.parametrize("address", ["::1", "grpc://localhost:50051", "localhost:²"])
def test_runtime_server_configuration_rejects_non_host_port_addresses(
    address: str,
    tmp_path: Path,
) -> None:
    config_path = write_runtime_config(tmp_path)
    with pytest.raises(RuntimeServerError, match="host:port"):
        load_runtime_server_config(
            {
                "SYNTARA_RUNTIME_CONFIG": str(config_path),
                "SYNTARA_RUNTIME_GRPC_ADDRESS": address,
            }
        )


def test_runtime_server_configuration_requires_a_config_path() -> None:
    with pytest.raises(RuntimeServerError, match="RUNTIME_CONFIG"):
        load_runtime_server_config({})


def test_runtime_server_configuration_rejects_an_invalid_address(
    tmp_path: Path,
) -> None:
    config_path = write_runtime_config(tmp_path)
    with pytest.raises(RuntimeServerError, match="host:port"):
        load_runtime_server_config(
            {
                "SYNTARA_RUNTIME_CONFIG": str(config_path),
                "SYNTARA_RUNTIME_GRPC_ADDRESS": "localhost:not-a-port",
            }
        )


def test_non_loopback_runtime_listener_requires_mutual_tls(tmp_path: Path) -> None:
    config_path = write_runtime_config(tmp_path)
    with pytest.raises(RuntimeServerError, match="mutual TLS"):
        load_runtime_server_config(
            {
                "SYNTARA_RUNTIME_CONFIG": str(config_path),
                "SYNTARA_RUNTIME_GRPC_ADDRESS": "0.0.0.0:50051",
            }
        )


def test_runtime_tls_material_must_be_complete(tmp_path: Path) -> None:
    config_path = write_runtime_config(tmp_path)
    with pytest.raises(RuntimeServerError, match="certificate, key, and client CA"):
        load_runtime_server_config(
            {
                "SYNTARA_RUNTIME_CONFIG": str(config_path),
                "SYNTARA_RUNTIME_GRPC_TLS_CERT": "/tmp/tls.crt",
            }
        )


def test_runtime_config_rejects_the_wrong_abi(tmp_path: Path) -> None:
    config_path = write_runtime_config(tmp_path, abi="syntara.container/v0")
    with pytest.raises(RuntimeServerError, match="ABI"):
        load_runtime_server_config(config_path=config_path)


def test_runtime_config_rejects_a_language_field(
    tmp_path: Path,
) -> None:
    config_path = write_runtime_config(tmp_path)
    document = json.loads(config_path.read_text(encoding="utf-8"))
    document["language"] = "python"
    config_path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(RuntimeServerError, match="exactly abi and adapter"):
        load_runtime_server_config(config_path=config_path)


def test_runtime_config_rejects_an_invalid_python_adapter(tmp_path: Path) -> None:
    config_path = write_runtime_config(tmp_path, adapter={"factory": "example:create"})
    with pytest.raises(RuntimeServerError, match="bindingsFactory"):
        load_runtime_server_config(config_path=config_path)


def test_runtime_bindings_factory_must_use_module_syntax() -> None:
    with pytest.raises(RuntimeServerError, match="module:factory"):
        load_runtime_bindings("example.create")


def test_runtime_bindings_factory_must_return_step_bindings() -> None:
    with pytest.raises(RuntimeServerError, match="return StepBindings"):
        load_runtime_bindings(f"{__name__}:not_bindings")


def test_runtime_bindings_factory_must_register_a_step() -> None:
    with pytest.raises(RuntimeServerError, match="at least one step type"):
        load_runtime_bindings(f"{__name__}:empty_bindings")


def test_runtime_bindings_factory_failure_stays_bounded() -> None:
    with pytest.raises(RuntimeServerError) as exc_info:
        load_runtime_bindings(f"{__name__}:failing_bindings")

    message = str(exc_info.value)
    assert "could not be loaded" in message
    assert "factory exploded" not in message
    assert isinstance(exc_info.value.__cause__, RuntimeError)


def _resolved_record(kind: str = "custom-runner") -> dict[str, object]:
    return {
        "stepRevisionId": REVISION,
        "stepIdentity": "smoke.echo.v1",
        "runtimeKind": kind,
        "entryPoint": f"{__name__}:EchoStep",
        "abi": "syntara.container/v1alpha1",
        "schemaDigests": _schema_digests(),
    }


def _resolved_config(
    tmp_path: Path, records: list[dict[str, object]], *, manifest: dict[str, object] | None = None
) -> RuntimeServerConfig:
    resolved = tmp_path / "resolved.json"
    resolved.write_text(json.dumps({"bindings": records}), encoding="utf-8")
    registration = tmp_path / "registration.json"
    if manifest is None:
        manifest = {
            "apiVersion": "syntara.registration/v1alpha1",
            "kind": "RegistrationManifest",
            "plugin_revision_id": "sha256:" + "b" * 64,
            "sdkVersion": "0.1.0",
            "workload": "plugin-workload",
            "steps": {REVISION: {
                "stepIdentity": "smoke.echo.v1",
                "entryPoint": f"{__name__}:EchoStep",
                "abi": "syntara.container/v1alpha1",
                "schemaDigests": _schema_digests(),
            }},
        }
    registration.write_text(json.dumps(manifest), encoding="utf-8")
    return RuntimeServerConfig(
        bindings_factory=f"{__name__}:create_bindings",
        resolved_execution_path=resolved,
        registration_manifest_path=registration,
    )


def test_custom_resolved_revision_dispatches_with_installed_schema(tmp_path: Path) -> None:
    config = _resolved_config(tmp_path, [_resolved_record()])
    registry = resolved_step_registry(config, create_bindings())

    assert registry.step_revision_ids == (REVISION,)
    assert registry.resolve(REVISION)(_invocation()).output == {"message": "hello"}
    invalid = replace(_invocation(), inputs={})
    result = registry.resolve(REVISION)(invalid)
    assert result.error_result is not None
    assert result.error_result["code"] == "INVALID_INPUT"
    with pytest.raises(ContainerInvocationError) as error:
        registry.resolve("smoke.echo.v1")
    assert error.value.code is FailureCode.NOT_FOUND


def test_platform_resolved_revision_needs_no_registration_manifest(tmp_path: Path) -> None:
    config = _resolved_config(tmp_path, [_resolved_record("platform-runner")])
    config.registration_manifest_path.unlink()
    registry = resolved_step_registry(config, create_bindings())
    assert registry.step_revision_ids == (REVISION,)
    assert registry.resolve(REVISION)(_invocation()).output == {"message": "hello"}


def test_server_requires_resolved_execution_data() -> None:
    config = RuntimeServerConfig(f"{__name__}:create_bindings")
    bindings = create_bindings()
    with pytest.raises(RuntimeServerError, match="RESOLVED_EXECUTION"):
        resolved_step_registry(config, bindings)


@pytest.mark.parametrize(
        ("changes", "message"),
    [
        ({"stepRevisionId": "smoke.echo.v1"}, "contract"),
        ({"runtimeKind": "other"}, "contract"),
        ({"abi": "syntara.container/v0"}, "contract"),
        ({"entryPoint": "has space"}, "contract"),
        ({"entryPoint": "bad-entry"}, "'bad-entry' is not served by this Python image"),
        ({"entryPoint": "cmd/echo#run"}, "Python adapter requires a 'module:Class'"),
        ({"entryPoint": "missing.module:Step"}, "could not be loaded"),
        ({"entryPoint": f"{__name__}:EchoInput"}, "step type"),
        ({"entryPoint": f"{__name__}:BarrierStep"}, "does not match"),
        ({"entryPoint": f"{__name__}:EchoAlias"}, "invalid installed binding"),
        ({"extra": "field"}, "contract"),
    ],
)
def test_invalid_resolved_bindings_fail_startup(
    tmp_path: Path, changes: dict[str, object], message: str
) -> None:
    record = _resolved_record("platform-runner") | changes
    config = _resolved_config(tmp_path, [record])
    bindings = create_bindings()
    with pytest.raises(RuntimeServerError, match=message):
        resolved_step_registry(config, bindings)


def test_duplicate_resolved_revision_fails_startup(tmp_path: Path) -> None:
    record = _resolved_record("platform-runner")
    config = _resolved_config(tmp_path, [record, record])
    bindings = create_bindings()
    with pytest.raises(RuntimeServerError, match="duplicate step type revision"):
        resolved_step_registry(config, bindings)


def test_duplicate_json_keys_fail_startup(tmp_path: Path) -> None:
    config = _resolved_config(tmp_path, [_resolved_record()])
    assert config.resolved_execution_path is not None
    config.resolved_execution_path.write_text('{"bindings": [], "bindings": []}', encoding="utf-8")
    bindings = create_bindings()
    with pytest.raises(RuntimeServerError, match="valid resolved execution"):
        resolved_step_registry(config, bindings)


def test_duplicate_registration_keys_fail_startup(tmp_path: Path) -> None:
    config = _resolved_config(tmp_path, [_resolved_record()])
    config.registration_manifest_path.write_text('{"steps": {}, "steps": {}}', encoding="utf-8")
    bindings = create_bindings()
    with pytest.raises(RuntimeServerError, match="valid registration manifest"):
        resolved_step_registry(config, bindings)


def test_entry_point_import_failure_is_reported_at_startup(tmp_path: Path, monkeypatch) -> None:
    config = _resolved_config(tmp_path, [_resolved_record("platform-runner")])
    bindings = create_bindings()
    original_import = importlib.import_module

    def fail_import(module: str) -> None:
        if module == __name__:
            raise RuntimeError("import failed")
        return original_import(module)

    monkeypatch.setattr("syntara_plugin.runtime.server.importlib.import_module", fail_import)
    with pytest.raises(RuntimeServerError, match="could not be loaded"):
        resolved_step_registry(config, bindings)


@pytest.mark.parametrize("change", ["revision", "identity", "entry", "abi", "schemas", "malformed"])
def test_custom_record_must_match_packaged_registration(tmp_path: Path, change: str) -> None:
    config = _resolved_config(tmp_path, [_resolved_record()])
    manifest = json.loads(config.registration_manifest_path.read_text(encoding="utf-8"))
    if change == "revision":
        manifest["steps"]["sha256:" + "c" * 64] = manifest["steps"].pop(REVISION)
    elif change == "identity":
        manifest["steps"][REVISION]["stepIdentity"] = "another.identity"
    elif change == "entry":
        manifest["steps"][REVISION]["entryPoint"] = f"{__name__}:BarrierStep"
    elif change == "abi":
        manifest["steps"][REVISION]["abi"] = "syntara.container/v0"
    elif change == "schemas":
        manifest["steps"][REVISION]["schemaDigests"]["input"] = "sha256:" + "c" * 64
    else:
        manifest["steps"][REVISION]["unexpected"] = True
    config.registration_manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    bindings = create_bindings()
    with pytest.raises(RuntimeServerError, match="registration manifest"):
        resolved_step_registry(config, bindings)


def test_untrusted_binding_is_rejected(tmp_path: Path) -> None:
    config = _resolved_config(tmp_path, [_resolved_record("platform-runner")])
    step = EchoStep()
    untrusted = StepBindings()
    untrusted.bind(StepDescriptor.for_step("smoke.echo.v1", step), step)
    with pytest.raises(RuntimeServerError, match="invalid installed binding"):
        resolved_step_registry(config, untrusted)


@pytest.mark.parametrize("kind", ["custom-runner", "platform-runner"])
def test_resolved_identity_cannot_fall_back_to_same_class(tmp_path: Path, kind: str) -> None:
    record = _resolved_record(kind) | {"stepIdentity": "another.identity"}
    config = _resolved_config(tmp_path, [record])
    if kind == "custom-runner":
        manifest = json.loads(config.registration_manifest_path.read_text(encoding="utf-8"))
        manifest["steps"][REVISION]["stepIdentity"] = "another.identity"
        config.registration_manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    bindings = create_bindings()
    with pytest.raises(RuntimeServerError, match="no installed binding"):
        resolved_step_registry(config, bindings)


def test_shared_class_uses_the_selected_binding_schemas(tmp_path: Path) -> None:
    other_revision = "sha256:" + "c" * 64
    records = [
        _resolved_record("platform-runner"),
        _resolved_record("platform-runner") | {
            "stepRevisionId": other_revision,
            "stepIdentity": "another.identity",
            "schemaDigests": _schema_digests(
                {
                    "$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "properties": {"message": {"type": "string", "minLength": 6}},
                    "required": ["message"],
                }
            ),
        },
    ]
    bindings = create_bindings()
    other = installed_action_bindings(
        "another.identity",
        EchoStep(),
        input_schema={
            "$schema": "https://json-schema.org/draft/2020-12/schema",
            "type": "object",
            "properties": {"message": {"type": "string", "minLength": 6}},
            "required": ["message"],
        },
    ).binding("another.identity")
    bindings.bind(other.descriptor, other.step)
    registry = resolved_step_registry(_resolved_config(tmp_path, records), bindings)

    assert registry.resolve(REVISION)(_invocation()).output == {"message": "hello"}
    result = registry.resolve(other_revision)(
        replace(_invocation(), step_revision_id=other_revision)
    )
    assert result.error_result is not None
    assert result.error_result["code"] == "INVALID_INPUT"


def test_resolved_schema_digests_must_match_the_installed_binding(tmp_path: Path) -> None:
    record = _resolved_record("platform-runner")
    record["schemaDigests"] = {**_schema_digests(), "input": "sha256:" + "c" * 64}
    config = _resolved_config(tmp_path, [record])
    bindings = create_bindings()

    with pytest.raises(RuntimeServerError, match="schema digests differ"):
        resolved_step_registry(config, bindings)


@pytest.mark.parametrize("address", ["127.0.0.1:50051", "localhost:50051", "[::1]:50051"])
def test_tcp_runtime_listener_requires_mutual_tls(address: str, tmp_path: Path) -> None:
    config_path = write_runtime_config(tmp_path)
    with pytest.raises(RuntimeServerError, match="mutual TLS"):
        load_runtime_server_config({
            "SYNTARA_RUNTIME_CONFIG": str(config_path),
            "SYNTARA_RUNTIME_GRPC_ADDRESS": address,
        })


def test_direct_runtime_config_rejects_plaintext_tcp(tmp_path: Path) -> None:
    async def scenario() -> None:
        config = replace(_resolved_config(tmp_path, [_resolved_record()]), address="127.0.0.1:50051")
        with pytest.raises(RuntimeServerError, match="mutual TLS"):
            create_runtime_server(config)
    asyncio.run(scenario())


def test_async_shutdown_emits_cancelled_event() -> None:
    async def scenario() -> None:
        started = threading.Event()
        release = threading.Event()

        def handler(invocation: ContainerInvocation) -> Any:
            started.set()
            release.wait(5)
            return None

        from syntara_plugin.runtime import StepRegistry
        service = AsyncContainerRuntimeService(StepRegistry({"example.step": handler}))
        invocation = replace(_invocation(), step_revision_id="example.step")
        from syntara_plugin.runtime.container import _request_from_invocation

        async def requests():
            yield container_pb2.ExecuteClientMessage(start=_request_from_invocation(invocation))
            await asyncio.Event().wait()

        async def consume():
            return [message async for message in service.Execute(requests(), FakeServicerContext())]

        task = asyncio.create_task(consume())
        try:
            assert await asyncio.to_thread(started.wait, 2)
            service.shutdown()
            messages = await asyncio.wait_for(task, 2)
            assert len(messages) == 1
            assert messages[0].event.failure.code == FailureCode.CANCELLED
            assert messages[0].event.failure.outcome == "not_completed"
        finally:
            release.set()
    asyncio.run(scenario())


def test_serve_runtime_waits_for_grace_before_revoking_invocations(monkeypatch: Any) -> None:
    from syntara_plugin.runtime import server as runtime_server

    async def scenario() -> None:
        stopping = None
        stop_started = asyncio.Event()
        stop_finished = asyncio.Event()
        revoked = False

        class Server:
            async def start(self) -> None:
                pass

            async def stop(self, grace: float) -> None:
                assert grace == 30
                stop_started.set()
                await stop_finished.wait()

        class Service:
            def shutdown(self) -> None:
                nonlocal revoked
                revoked = True

        def add_signal_handler(_signal: Any, callback: Any) -> None:
            nonlocal stopping
            stopping = callback

        loop = asyncio.get_running_loop()
        monkeypatch.setattr(loop, "add_signal_handler", add_signal_handler)
        monkeypatch.setattr(runtime_server, "_create_runtime_server", lambda _config: (Server(), Service()))
        task = asyncio.create_task(runtime_server.serve_runtime(None))
        await asyncio.sleep(0)
        assert stopping is not None
        stopping()
        await asyncio.wait_for(stop_started.wait(), 2)
        try:
            assert not revoked
        finally:
            stop_finished.set()
            await task
        assert revoked

    asyncio.run(scenario())




def _occupied_runtime_config(tmp_path: Path) -> tuple[RuntimeServerConfig, socket.socket]:
    """One runtime config whose TCP listener address another socket holds.

    The caller must close the returned blocker, which stays bound for the
    duration of the failed construction under test.
    """
    certificate, key, client_ca, _client_certificate, _client_key = _generate_tls_material(tmp_path)
    blocker = socket.socket()
    blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    blocker.bind(("127.0.0.1", 0))
    blocker.listen(1)
    port = blocker.getsockname()[1]
    config = RuntimeServerConfig(
        bindings_factory=f"{__name__}:create_bindings",
        resolved_execution_path=resolved_file(tmp_path, EchoStep),
        address=f"127.0.0.1:{port}",
        tls_certificate=certificate,
        tls_key=key,
        tls_client_ca=client_ca,
    )
    return config, blocker


def test_runtime_server_bind_failure_is_reported_as_server_error(
    tmp_path: Path,
) -> None:
    # Current grpc releases raise a raw RuntimeError from add_secure_port on a
    # failed bind; the hardened path promises RuntimeServerError.
    config, blocker = _occupied_runtime_config(tmp_path)
    try:

        async def scenario() -> None:
            with pytest.raises(RuntimeServerError, match="could not bind"):
                create_runtime_server(config)

        asyncio.run(scenario())
    finally:
        blocker.close()


def _record_aio_discard(monkeypatch: pytest.MonkeyPatch) -> tuple[list[bool], list[object]]:
    """Record AsyncContainerRuntimeService.shutdown and server.stop calls.

    ``grpc.aio.Server`` is only the abstract interface; the concrete server
    comes from the ``grpc.aio.server`` factory, so each created instance's
    ``stop`` is wrapped at the instance level.
    """

    shutdown_calls: list[bool] = []
    stop_calls: list[object] = []
    original_shutdown = AsyncContainerRuntimeService.shutdown
    original_server_factory = grpc.aio.server

    def shutdown(self) -> None:
        original_shutdown(self)
        shutdown_calls.append(True)

    def recording_server(*args, **kwargs):
        server = original_server_factory(*args, **kwargs)
        original_stop = server.stop

        async def stop(grace=None) -> None:
            stop_calls.append(grace)
            await original_stop(grace)

        server.stop = stop
        return server

    monkeypatch.setattr(AsyncContainerRuntimeService, "shutdown", shutdown)
    monkeypatch.setattr(grpc.aio, "server", recording_server)
    return shutdown_calls, stop_calls


def test_runtime_server_bind_failure_stops_the_server_and_service(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shutdown_calls, stop_calls = _record_aio_discard(monkeypatch)
    config, blocker = _occupied_runtime_config(tmp_path)
    try:

        async def scenario() -> None:
            with pytest.raises(RuntimeServerError, match="could not bind"):
                create_runtime_server(config)
            # Let the stop scheduled on the running loop complete.
            await asyncio.sleep(0)

        asyncio.run(scenario())
    finally:
        blocker.close()
    assert shutdown_calls, "the failed construction must shut the service down"
    assert stop_calls, "the failed construction must stop the server"


def test_runtime_server_bind_failure_stops_the_server_from_sync_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shutdown_calls, stop_calls = _record_aio_discard(monkeypatch)
    config, blocker = _occupied_runtime_config(tmp_path)
    loop = asyncio.new_event_loop()
    try:
        # A sync caller builds the server on a current, not-running loop.
        asyncio.set_event_loop(loop)
        with pytest.raises(RuntimeServerError, match="could not bind"):
            create_runtime_server(config)
    finally:
        asyncio.set_event_loop(None)
        loop.close()
        blocker.close()
    assert shutdown_calls, "the failed construction must shut the service down"
    assert stop_calls, "the failed construction must stop the server"


def test_private_key_access_accepts_owner_and_group_arrangements(tmp_path: Path) -> None:
    """Owner-only and group-readable keys are the supported restricted layouts."""

    owner_only = tmp_path / "owner.key"
    owner_only.write_text("key", encoding="utf-8")
    owner_only.chmod(0o600)
    check_private_key_access(owner_only)

    group = tmp_path / "group.key"
    group.write_text("key", encoding="utf-8")
    group.chmod(0o640)
    check_private_key_access(group)


def test_private_key_access_reports_unreadable_keys_without_contents(
    tmp_path: Path,
) -> None:
    """A key the runtime cannot read fails startup with path, mode, and reason."""

    key = tmp_path / "unreadable.key"
    key.write_text("SENTINEL-KEY-MATERIAL", encoding="utf-8")
    key.chmod(0o000)

    with pytest.raises(RuntimeServerError) as raised:
        check_private_key_access(key)

    message = str(raised.value)
    assert str(key) in message
    assert "0000" in message
    assert "SENTINEL-KEY-MATERIAL" not in message


def test_private_key_access_rejects_needlessly_world_readable_keys(
    tmp_path: Path,
) -> None:
    """World-readable is refused when a restricted arrangement already works."""

    key = tmp_path / "broad.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o644)

    with pytest.raises(RuntimeServerError, match="world-readable"):
        check_private_key_access(key)


def test_private_key_access_accepts_bind_mounted_keys_behind_restricted_traversal(
    tmp_path: Path, monkeypatch
) -> None:
    """A bind-mounted key still needs a restriction others cannot cross.

    An unprivileged test cannot create one, so the key file is faked as
    the mount point a secret bind creates, behind a delivered directory
    that withholds traverse from identities outside this process's owner
    and group.
    """

    directory = tmp_path / "delivered"
    directory.mkdir()
    directory.chmod(0o750)
    key = directory / "server.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o644)
    monkeypatch.setattr(os, "geteuid", lambda: 65534)
    monkeypatch.setattr(os, "getegid", lambda: 65534)
    monkeypatch.setattr(os, "getgroups", lambda: [65534])
    monkeypatch.setattr(os.path, "ismount", lambda target: Path(target) == key)

    check_private_key_access(key)


def test_private_key_access_rejects_bind_mounted_keys_beneath_public_directories(
    tmp_path: Path, monkeypatch
) -> None:
    """A bind-mounted key file is not itself a verified restriction.

    The mounted key stays readable by every identity that can traverse the
    publicly readable directories around it, so the mount must not bypass
    the access verification. This mirrors the review's reproduction: a
    world-readable file, mocked file-mount detection, publicly traversable
    ancestors, and an identity that is neither the owner nor the group.
    """

    directory = tmp_path / "public"
    directory.mkdir()
    directory.chmod(0o755)
    key = directory / "server.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o644)
    monkeypatch.setattr(os, "geteuid", lambda: 65534)
    monkeypatch.setattr(os, "getegid", lambda: 65534)
    monkeypatch.setattr(os, "getgroups", lambda: [65534])
    # The key is the mount a secret bind creates, and the directory stands
    # for the publicly traversable tree around it: the walk must stop at
    # the mount root instead of climbing into the private temporary tree.
    monkeypatch.setattr(
        os.path, "ismount", lambda target: Path(target) in (key, directory)
    )

    with pytest.raises(RuntimeServerError, match="world-readable"):
        check_private_key_access(key)


def test_private_key_access_accepts_traversal_restricted_delivery(
    tmp_path: Path, monkeypatch
) -> None:
    """A directory others cannot traverse contains the key's other-read.

    The delivered directory withholds traverse from identities outside
    this process's owner and group, so the world-readable key mode exposes
    the file to no other local identity.
    """

    directory = tmp_path / "delivered"
    directory.mkdir()
    directory.chmod(0o750)
    key = directory / "server.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o644)
    monkeypatch.setattr(os, "geteuid", lambda: 65534)
    monkeypatch.setattr(os, "getegid", lambda: 65534)
    monkeypatch.setattr(os, "getgroups", lambda: [65534])

    check_private_key_access(key)


def test_private_key_access_accepts_a_mounted_directory_that_withholds_traverse(
    tmp_path: Path, monkeypatch
) -> None:
    """A mounted key directory others cannot traverse is a verified restriction.

    This is the usual container delivery of the remediation: a 0750 key
    directory bind-mounted into the runtime. The mount root's own mode is
    inspected before the walk stops at the boundary, so the directory
    restricts the key wherever its filesystem is mounted.
    """

    directory = tmp_path / "tls"
    directory.mkdir()
    directory.chmod(0o750)
    key = directory / "server.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o644)
    monkeypatch.setattr(os, "geteuid", lambda: 65534)
    monkeypatch.setattr(os, "getegid", lambda: 65534)
    monkeypatch.setattr(os, "getgroups", lambda: [65534])
    monkeypatch.setattr(os.path, "ismount", lambda target: Path(target) == directory)

    check_private_key_access(key)


def test_private_key_access_rejects_hard_linked_keys_behind_restricted_traversal(
    tmp_path: Path, monkeypatch
) -> None:
    """A hard link reaches the key without crossing the restricted directory.

    The resolved path sits behind a directory others cannot traverse, but
    a second link to the same file beneath a public directory exposes the
    world-readable mode to every identity, so the walk over one path's
    ancestors verifies nothing about the file.
    """

    restricted = tmp_path / "restricted"
    restricted.mkdir()
    restricted.chmod(0o750)
    public = tmp_path / "public"
    public.mkdir()
    public.chmod(0o755)
    key = restricted / "server.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o644)
    os.link(key, public / "server.key")
    monkeypatch.setattr(os, "geteuid", lambda: 65534)
    monkeypatch.setattr(os, "getegid", lambda: 65534)
    monkeypatch.setattr(os, "getgroups", lambda: [65534])

    with pytest.raises(RuntimeServerError, match="world-readable"):
        check_private_key_access(key)


def test_private_key_access_rejects_world_readable_keys_at_mount_roots(
    tmp_path: Path, monkeypatch
) -> None:
    """A mount boundary alone does not verify restricted delivery.

    An ordinary world-readable key directly beneath a mount point, a
    filesystem root included, stays traversable by every identity, so the
    mount's presence must not lend the file a restriction it does not
    have.
    """

    directory = tmp_path / "mounted"
    directory.mkdir()
    directory.chmod(0o755)
    key = directory / "server.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o644)
    monkeypatch.setattr(os, "geteuid", lambda: 65534)
    monkeypatch.setattr(os, "getegid", lambda: 65534)
    monkeypatch.setattr(os, "getgroups", lambda: [65534])
    # The directory stands in for a mount root or the filesystem root
    # itself: the traversal walk must stop there instead of climbing into
    # the private temporary tree above it.
    monkeypatch.setattr(os.path, "ismount", lambda target: Path(target) == directory)

    with pytest.raises(RuntimeServerError, match="world-readable"):
        check_private_key_access(key)


def test_private_key_access_reports_an_unresolvable_key_path(
    tmp_path: Path, monkeypatch
) -> None:
    """A path that cannot even be resolved is a bounded startup error."""

    key = tmp_path / "unresolvable.key"
    key.write_text("key", encoding="utf-8")

    def unreachable(_path: object) -> str:
        raise OSError("unresolvable")

    monkeypatch.setattr(os.path, "realpath", unreachable)
    with pytest.raises(RuntimeServerError, match="could not be resolved"):
        check_private_key_access(key)


def test_private_key_access_diagnostics_stay_single_line(tmp_path: Path) -> None:
    """A deployer-controlled path cannot inject lines into the diagnostic."""

    key = tmp_path / "injected\n  mode: 9999 fake.key"
    key.write_text("key", encoding="utf-8")
    key.chmod(0o000)

    with pytest.raises(RuntimeServerError) as raised:
        check_private_key_access(key)

    message = str(raised.value)
    assert "\n  mode: 9999" not in message
    assert "\\n" in message
    assert str(key).splitlines()[0] in message


def test_private_key_access_follows_symlinks_and_names_dangling_ones(
    tmp_path: Path,
) -> None:
    """Secret mounts often symlink; the check resolves and reports the path."""

    real = tmp_path / "real.key"
    real.write_text("key", encoding="utf-8")
    real.chmod(0o600)
    link = tmp_path / "link.key"
    link.symlink_to(real)
    check_private_key_access(link)

    dangling = tmp_path / "dangling.key"
    dangling.symlink_to(tmp_path / "missing.key")
    with pytest.raises(RuntimeServerError) as raised:
        check_private_key_access(dangling)
    assert str(dangling) in str(raised.value)


def _tls_runtime_fixture(
    tmp_path: Path,
) -> tuple[RuntimeServerConfig, Path, Path, Path, Path, Path]:
    """One free-port runtime config with generated mTLS material.

    Shared by the transport-policy tests: the config's address is the connect
    target, and the material is returned as (server certificate, server key,
    client CA, client certificate, client key).
    """

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    certificate, key, client_ca, client_certificate, client_key = (
        _generate_tls_material(tmp_path)
    )
    config = replace(
        _resolved_config(tmp_path, [_resolved_record()]),
        address=f"localhost:{port}",
        tls_certificate=certificate,
        tls_key=key,
        tls_client_ca=client_ca,
    )
    return config, certificate, key, client_ca, client_certificate, client_key


def _health_probe_reachable(address: str, credentials: grpc.ChannelCredentials) -> bool:
    """Whether a client with these credentials completes a Health RPC."""

    channel = grpc.secure_channel(address, credentials)
    try:
        grpc.channel_ready_future(channel).result(timeout=5)
        try:
            ContainerClient(channel).health(timeout_seconds=3)
            return True
        except Exception:  # noqa: BLE001 - refusal is expected
            return False
    except Exception:  # noqa: BLE001 - refusal is expected
        return False
    finally:
        channel.close()


def test_runtime_startup_reports_an_unreadable_tls_key(tmp_path: Path) -> None:
    """The startup diagnostic names the path instead of a bare read failure."""

    config, _certificate, key, _client_ca, _client_certificate, _client_key = (
        _tls_runtime_fixture(tmp_path)
    )
    key.chmod(0o000)

    async def scenario() -> None:
        with pytest.raises(RuntimeServerError) as raised:
            create_runtime_server(config)
        assert str(key) in str(raised.value)

    asyncio.run(scenario())
    assert stat.S_IMODE(key.stat().st_mode) == 0o000


@pytest.mark.skipif(
    shutil.which("openssl") is None, reason="openssl is required for TLS floor probes"
)
def test_runtime_server_tls_floor_accepts_tls_12_and_tls_13(tmp_path: Path) -> None:
    """The pinned grpcio floor is TLS 1.2: both live versions handshake."""

    config, _certificate, _key, client_ca, client_certificate, client_key = (
        _tls_runtime_fixture(tmp_path)
    )
    address = config.address

    async def scenario() -> None:
        server = create_runtime_server(config)
        await server.start()
        try:
            # The probes block, and the aio server shares this loop.
            for tls_version in ("-tls1_2", "-tls1_3"):
                completed = await asyncio.to_thread(
                    subprocess.run,
                    [
                        "openssl", "s_client", "-connect", address,
                        tls_version, "-CAfile", str(client_ca),
                        "-cert", str(client_certificate), "-key", str(client_key),
                        "-brief",
                    ],
                    input="", capture_output=True, text=True,
                    timeout=30, check=False,
                )
                output = f"{completed.stdout}\n{completed.stderr}"
                assert "CONNECTION ESTABLISHED" in output, (tls_version, output)
                assert "Verification: OK" in output, (tls_version, output)
        finally:
            await server.stop(grace=0)

    asyncio.run(scenario())


@pytest.mark.skipif(
    shutil.which("openssl") is None, reason="openssl is required for TLS floor probes"
)
def test_runtime_server_tls_floor_refuses_tls_11(tmp_path: Path) -> None:
    """TLS 1.1 is below the supported floor and must not handshake."""

    config, _certificate, _key, client_ca, client_certificate, client_key = (
        _tls_runtime_fixture(tmp_path)
    )
    address = config.address

    async def scenario() -> None:
        server = create_runtime_server(config)
        await server.start()
        try:
            completed = await asyncio.to_thread(
                subprocess.run,
                [
                    "openssl", "s_client", "-connect", address,
                    "-tls1_1", "-cipher", "DEFAULT@SECLEVEL=0",
                    "-CAfile", str(client_ca),
                    "-cert", str(client_certificate), "-key", str(client_key),
                    "-brief",
                ],
                input="", capture_output=True, text=True,
                timeout=30, check=False,
            )
        finally:
            await server.stop(grace=0)

        output = f"{completed.stdout}\n{completed.stderr}"
        if "no protocols available" in output:
            pytest.skip("the local openssl build cannot offer TLS 1.1")
        assert "CONNECTION ESTABLISHED" not in output, output

    asyncio.run(scenario())


def test_runtime_server_refuses_a_channel_without_a_client_certificate(
    tmp_path: Path,
) -> None:
    """Mutual TLS stays mandatory: no client certificate, no runtime access."""

    config, _certificate, _key, client_ca, _client_certificate, _client_key = (
        _tls_runtime_fixture(tmp_path)
    )
    address = config.address

    async def scenario() -> None:
        server = create_runtime_server(config)
        await server.start()
        try:
            reachable = await asyncio.to_thread(
                _health_probe_reachable,
                address,
                grpc.ssl_channel_credentials(root_certificates=client_ca.read_bytes()),
            )
            assert not reachable, "the runtime served a client without a certificate"
        finally:
            await server.stop(grace=0)

    asyncio.run(scenario())


def test_runtime_server_refuses_a_client_certificate_from_an_untrusted_ca(
    tmp_path: Path,
) -> None:
    """Client authorization is scoped to the mounted CA.

    Both probes trust the server, so the failed handshake is specifically
    the server rejecting a client certificate signed by a different CA; the
    trusted client stays as the positive control.
    """

    config, _certificate, _key, client_ca, client_certificate, client_key = (
        _tls_runtime_fixture(tmp_path)
    )
    untrusted_certificate, untrusted_key = _generate_untrusted_client_material(tmp_path)
    address = config.address

    async def scenario() -> None:
        server = create_runtime_server(config)
        await server.start()
        try:
            trusted = await asyncio.to_thread(
                _health_probe_reachable,
                address,
                grpc.ssl_channel_credentials(
                    root_certificates=client_ca.read_bytes(),
                    certificate_chain=client_certificate.read_bytes(),
                    private_key=client_key.read_bytes(),
                ),
            )
            untrusted = await asyncio.to_thread(
                _health_probe_reachable,
                address,
                grpc.ssl_channel_credentials(
                    root_certificates=client_ca.read_bytes(),
                    certificate_chain=untrusted_certificate.read_bytes(),
                    private_key=untrusted_key.read_bytes(),
                ),
            )
            assert trusted, "the trusted client could not reach the runtime"
            assert not untrusted, (
                "the runtime served a client certificate from an untrusted CA"
            )
        finally:
            await server.stop(grace=0)

    asyncio.run(scenario())
