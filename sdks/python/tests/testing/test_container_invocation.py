"""Tests for the container-adapter invocation path and path equivalence."""

from __future__ import annotations

import logging
import os
import socket
import time
from threading import Barrier
from typing import Any

import pytest
from pydantic import BaseModel
from syntara_plugin.runtime import (
    ContainerInvocationError,
    ControlStep,
    ExecutionContext,
    FailureCode,
    StepExecutionError,
)
from syntara_plugin.runtime.container import ContainerRemoteError
from syntara_plugin.testing import (
    INVALID_INPUT_CASES,
    LogCapture,
    assert_no_secrets,
    assert_outcomes_equivalent,
    build_execution_context,
    invoke_step,
    invoke_step_in_container,
    secret_sentinel,
)
from syntara_plugin.testing.payloads import (
    FailingReferenceStep,
    ReferenceControlStep,
    schema_violating_binding,
)


class CrashingStep(ReferenceControlStep):
    def run(self, inputs: Any, context: Any) -> Any:
        raise RuntimeError("the business logic crashed")


class SynchronizedStep(ReferenceControlStep):
    def __init__(self, barrier: Barrier) -> None:
        super().__init__()
        self._barrier = barrier

    def run(self, inputs: Any, context: Any) -> Any:
        self._barrier.wait(timeout=15)
        return super().run(inputs, context)


class TerminalFailureStep(ReferenceControlStep):
    """Raises a safe terminal failure instead of returning a wrapper."""

    def run(self, inputs: Any, context: Any) -> Any:
        raise ContainerInvocationError(
            FailureCode.UPSTREAM_TRANSIENT,
            "The upstream service is temporarily unavailable.",
            retryable=True,
            provider_code="upstream",
        )


class _EchoInput(BaseModel):
    value: str = "x"


class _InvocationEchoOutput(BaseModel):
    invocation_id: str


class _InvocationEchoStep(ControlStep[_EchoInput, _InvocationEchoOutput]):
    """Echoes the invocation id."""

    def run(self, inputs: _EchoInput, context: ExecutionContext) -> _InvocationEchoOutput:
        return _InvocationEchoOutput(invocation_id=context.invocation_id)


class _RunIdEchoOutput(BaseModel):
    invocation_id: str
    execution_id: str


class _RunIdEchoStep(ControlStep[_EchoInput, _RunIdEchoOutput]):
    """Echoes both context identifiers."""

    def run(self, inputs: _EchoInput, context: ExecutionContext) -> _RunIdEchoOutput:
        return _RunIdEchoOutput(
            invocation_id=context.invocation_id,
            execution_id=context.runtime_context.get("execution_id", "") or "",
        )


class _RunIdOutput(BaseModel):
    execution_id: str


class _RunIdStep(ControlStep[_EchoInput, _RunIdOutput]):
    """Echoes the workflow-run id."""

    def run(self, inputs: _EchoInput, context: ExecutionContext) -> _RunIdOutput:
        return _RunIdOutput(execution_id=context.runtime_context.get("execution_id", "") or "")


class _SleepyOutput(BaseModel):
    value: str = "done"


class _SleepyStep(ControlStep[_EchoInput, _SleepyOutput]):
    """Ignores cancellation and sleeps past the invocation timeout."""

    def run(self, inputs: _EchoInput, context: ExecutionContext) -> _SleepyOutput:
        time.sleep(30)
        return _SleepyOutput(value="done")


class _ExitingStep(ControlStep[_EchoInput, _SleepyOutput]):
    """Calls sys.exit from the business hook."""

    def run(self, inputs: _EchoInput, context: ExecutionContext) -> _SleepyOutput:
        raise SystemExit(3)


class _BigOutput(BaseModel):
    blob: str


class _BigResultStep(ControlStep[_EchoInput, _BigOutput]):
    """Returns a business result above the container inline bound."""

    def run(self, inputs: _EchoInput, context: ExecutionContext) -> _BigOutput:
        return _BigOutput(blob="x" * 2_000_001)


class _LoggingStep(ControlStep[_EchoInput, _SleepyOutput]):
    """Produces enough structured records to exercise the public test capture."""

    def __init__(self, *, terminal_failure: bool = False) -> None:
        super().__init__()
        self._terminal_failure = terminal_failure

    def run(self, inputs: _EchoInput, context: ExecutionContext) -> _SleepyOutput:
        for sequence in range(130):
            context.toolbox.log(
                "INFO", f"event-{sequence}", {"sequence": sequence}, event_name="test.event"
            )
        if self._terminal_failure:
            raise ContainerInvocationError(
                FailureCode.UPSTREAM_TRANSIENT,
                "The upstream service is temporarily unavailable.",
                retryable=True,
                provider_code="upstream",
            )
        return _SleepyOutput(value="done")


def test_success_over_the_container_abi() -> None:
    outcome = invoke_step_in_container(ReferenceControlStep(), {"title": "deploy"})
    assert outcome.ok
    assert outcome.status == 0
    assert outcome.run_calls == 1
    assert outcome.output == {"summary": "processed deploy", "priority": "low"}
    assert outcome.transport == "container"
    assert outcome.raw is not None


@pytest.mark.parametrize("terminal_failure", [False, True])
def test_container_invocation_captures_structured_logs_and_terminal_outcome(
    terminal_failure: bool,
) -> None:
    """Authors can test real container-delivered logs without protocol fakes."""

    outcome = invoke_step_in_container(_LoggingStep(terminal_failure=terminal_failure), {})

    assert isinstance(outcome.logs, LogCapture)
    assert [record.message for record in outcome.logs.records] == [
        f"event-{sequence}" for sequence in range(128)
    ]
    assert [record.attributes for record in outcome.logs.records] == [
        {"sequence": sequence} for sequence in range(128)
    ]
    assert [record.event_name for record in outcome.logs.records] == ["test.event"] * 128
    assert outcome.logs.dropped_count == 2
    assert [record.timestamp for record in outcome.logs.records] == sorted(
        record.timestamp for record in outcome.logs.records
    )
    if terminal_failure:
        assert isinstance(outcome.raised, ContainerRemoteError)
        assert outcome.raised.code is FailureCode.UPSTREAM_TRANSIENT
    else:
        assert outcome.ok
        assert outcome.output == {"value": "done"}


def test_direct_invocation_has_an_empty_log_capture() -> None:
    outcome = invoke_step(_LoggingStep(), {})

    assert outcome.logs == LogCapture()


def test_invalid_input_fails_before_the_hook_over_the_container_abi() -> None:
    outcome = invoke_step_in_container(ReferenceControlStep(), {"priority": "high"})
    assert not outcome.ok
    assert outcome.status == 1
    assert outcome.run_calls == 0
    assert outcome.error is not None
    assert outcome.error.code == "INVALID_INPUT"


@pytest.mark.parametrize("case", INVALID_INPUT_CASES, ids=lambda case: case.name)
def test_invalid_cases_are_equivalent_across_paths(case: Any) -> None:
    context = build_execution_context(invocation_id=f"equiv-{case.name}")
    direct = invoke_step(ReferenceControlStep(), case.inputs, context=context)
    container = invoke_step_in_container(ReferenceControlStep(), case.inputs, context=context)
    assert_outcomes_equivalent(direct, container)


def test_valid_outcomes_are_equivalent_across_paths() -> None:
    context = build_execution_context(invocation_id="equiv-valid")
    inputs = {"title": "deploy", "priority": "high", "count": 2}
    direct = invoke_step(ReferenceControlStep(), inputs, context=context)
    container = invoke_step_in_container(ReferenceControlStep(), inputs, context=context)
    assert_outcomes_equivalent(direct, container)


def test_deliberate_failures_are_equivalent_with_matching_codes() -> None:
    context = build_execution_context(invocation_id="equiv-failure")
    direct = invoke_step(FailingReferenceStep(), {"title": "x"}, context=context)
    container = invoke_step_in_container(FailingReferenceStep(), {"title": "x"}, context=context)

    # The container ABI carries the complete safe error metadata needed by the
    # public wrapper, including category, code, message, and retryability.
    assert not direct.ok
    assert not container.ok
    assert direct.raised is None
    assert container.raised is None
    assert_outcomes_equivalent(direct, container)
    assert direct.status == container.status == 17
    assert direct.status_message == container.status_message
    assert direct.output is container.output is None
    assert direct.error is not None
    assert container.error is not None
    assert direct.error.category == "dependency"
    assert container.error.category == "dependency"
    assert direct.error.code == container.error.code == "DEPENDENCY_FAILED"
    assert direct.error.message == container.error.message == "The upstream service rejected the request."
    assert direct.error.retryable is container.error.retryable is True


def test_terminal_failures_are_equivalent_as_raised_failures() -> None:
    context = build_execution_context(invocation_id="equiv-terminal-failure")
    direct = invoke_step(TerminalFailureStep(), {"title": "x"}, context=context)
    container = invoke_step_in_container(TerminalFailureStep(), {"title": "x"}, context=context)

    assert_outcomes_equivalent(direct, container)
    # A deliberate terminal failure keeps its code, message, retryability, and
    # outcome on both paths instead of degrading to OUTCOME_UNKNOWN.
    assert isinstance(direct.raised, ContainerInvocationError)
    assert direct.raised.code is FailureCode.UPSTREAM_TRANSIENT
    assert direct.raised.retryable is True
    assert direct.raised.safe_message == "The upstream service is temporarily unavailable."
    assert direct.raised.provider_code == "upstream"
    assert isinstance(container.raised, ContainerRemoteError)
    assert container.raised.source == "workload"
    assert container.raised.code is FailureCode.UPSTREAM_TRANSIENT
    assert container.raised.retryable is True
    assert container.raised.outcome == "not_completed"
    assert container.raised.message == "The upstream service is temporarily unavailable."
    assert container.raised.provider_code == "upstream"
    assert direct.raw is None
    assert container.raw is None


def test_schema_invalid_outputs_are_equivalent_as_raised_failures() -> None:
    binding = schema_violating_binding()
    context = build_execution_context(invocation_id="equiv-bad-output")
    direct = invoke_step(binding, {"title": "a-title-longer-than-three"}, context=context)
    container = invoke_step_in_container(
        binding, {"title": "a-title-longer-than-three"}, context=context
    )
    assert_outcomes_equivalent(direct, container)
    assert isinstance(direct.raised, StepExecutionError)
    assert direct.raised.failure_code is FailureCode.ABI_VIOLATION
    assert isinstance(container.raised, ContainerRemoteError)
    assert container.raised.code is FailureCode.ABI_VIOLATION
    assert direct.raw is container.raw is None
    assert direct.run_calls == container.run_calls == 1


def test_business_crashes_are_equivalent_as_raised_failures(
    caplog: pytest.LogCaptureFixture,
) -> None:
    context = build_execution_context(invocation_id="equiv-crash")
    with caplog.at_level(logging.INFO):
        direct = invoke_step(CrashingStep(), {"title": "x"}, context=context)
        container = invoke_step_in_container(CrashingStep(), {"title": "x"}, context=context)
    assert_outcomes_equivalent(direct, container)
    assert isinstance(direct.raised, StepExecutionError)
    assert direct.raised.failure_code is FailureCode.OUTCOME_UNKNOWN
    assert direct.raised.safe_message == "The step did not complete."
    assert isinstance(container.raised, ContainerRemoteError)
    assert container.raised.code is FailureCode.OUTCOME_UNKNOWN
    assert "the business logic crashed" not in container.raised.message
    assert direct.raw is container.raw is None
    assert direct.run_calls == container.run_calls == 1
    # Caller-visible messages and captured logs omit the internal exception.
    for outcome in (direct, container):
        assert_no_secrets(outcome, ["the business logic crashed"], caplog=caplog)


def test_missing_caller_context_is_equivalent_on_both_paths() -> None:
    """Neither path invents correlation context."""

    context = build_execution_context(invocation_id="equiv-run-id")
    direct = invoke_step(_RunIdEchoStep(), {}, context=context)
    container = invoke_step_in_container(_RunIdEchoStep(), {}, context=context)
    assert_outcomes_equivalent(direct, container)
    assert direct.output == container.output
    assert direct.output["execution_id"] == ""


def test_a_deadlocked_step_returns_its_timeout_without_hanging_the_session() -> None:
    """A step type that ignores cancellation cannot block beyond its timeout."""

    started = time.monotonic()
    outcome = invoke_step_in_container(
        _SleepyStep(), {}, context=build_execution_context(invocation_id="timeout-probe"),
        timeout_seconds=1,
    )
    elapsed = time.monotonic() - started
    assert not outcome.ok
    assert outcome.raised is not None
    assert outcome.raised.code.value == "TIMEOUT"
    assert elapsed < 10, f"cleanup was not bounded: {elapsed:.1f}s"


def test_system_exit_on_the_container_path_fails_promptly() -> None:
    """A BaseException from run() must not stall until the RPC deadline."""

    started = time.monotonic()
    outcome = invoke_step_in_container(
        _ExitingStep(),
        {},
        context=build_execution_context(invocation_id="sysexit-probe"),
        timeout_seconds=30,
    )
    elapsed = time.monotonic() - started
    assert not outcome.ok
    assert outcome.raised is not None
    assert outcome.raised.code.value == "OUTCOME_UNKNOWN"
    assert elapsed < 10, f"SystemExit was not converted promptly: {elapsed:.1f}s"


def test_boundary_length_invocation_ids_work_on_both_paths() -> None:
    """The full 256-character invocation identity fits both paths."""

    invocation_id = "x" * 256
    context = build_execution_context(invocation_id=invocation_id)
    direct = invoke_step(_InvocationEchoStep(), {}, context=context)
    container = invoke_step_in_container(_InvocationEchoStep(), {}, context=context)
    assert_outcomes_equivalent(direct, container)
    assert container.output == {"invocation_id": invocation_id}


def test_supplied_execution_ids_work_on_both_paths() -> None:
    """A caller-supplied run id must be presented identically by both paths."""

    context = build_execution_context(
        invocation_id="run-id-probe", runtime_context={"execution_id": "team.aap:run-42"}
    )
    direct = invoke_step(_RunIdStep(), {}, context=context)
    container = invoke_step_in_container(_RunIdStep(), {}, context=context)
    assert_outcomes_equivalent(direct, container)
    assert container.output == {"execution_id": "team.aap:run-42"}


def test_raw_contexts_use_the_full_abi_maximum() -> None:
    """Raw contexts have the same identity limit as harness-built contexts."""

    from syntara_plugin.runtime import ExecutionContext

    context = ExecutionContext(invocation_id="x" * 256, runtime_context={"execution_id": "run-1"})
    direct = invoke_step(ReferenceControlStep(), {"title": "x"}, context=context)
    container = invoke_step_in_container(
        ReferenceControlStep(), {"title": "x"}, context=context
    )
    assert_outcomes_equivalent(direct, container)


def test_equivalence_compares_failure_categories() -> None:
    """Raised outcomes must agree on category, not merely both be raised."""

    from syntara_plugin.runtime import FailureCode
    from syntara_plugin.runtime.container import ContainerRemoteError
    from syntara_plugin.testing import StepOutcome

    def raised(transport: str, error: BaseException) -> StepOutcome:
        return StepOutcome(
            ok=False, status=None, status_message="", output=None, error=None,
            run_calls=1, raised=error, transport=transport, raw=None,  # type: ignore[arg-type]
        )

    crash = RuntimeError("the business logic crashed")
    timeout = ContainerRemoteError(
        FailureCode.TIMEOUT, retryable=True, outcome="unknown", source="transport"
    )
    unknown = ContainerRemoteError(
        FailureCode.OUTCOME_UNKNOWN, retryable=False, outcome="unknown", source="workload"
    )
    # A direct business crash maps to OUTCOME_UNKNOWN, so an unrelated TIMEOUT
    # on the container path is a genuine inequivalence.
    mismatched_direct = raised("direct", crash)
    mismatched_container = raised("container", timeout)
    with pytest.raises(AssertionError, match="failure category"):
        assert_outcomes_equivalent(mismatched_direct, mismatched_container)
    assert_outcomes_equivalent(raised("direct", crash), raised("container", unknown))


def test_equivalence_compares_status_messages() -> None:
    from syntara_plugin.testing import StepOutcome

    def success(transport: str, status_message: str) -> StepOutcome:
        return StepOutcome(
            ok=True, status=0, status_message=status_message, output={"value": "x"},
            error=None, run_calls=1, raised=None, transport=transport, raw=None,  # type: ignore[arg-type]
        )

    differing_direct = success("direct", "Completed")
    differing_container = success("container", "Something else")
    with pytest.raises(AssertionError, match="status_message"):
        assert_outcomes_equivalent(differing_direct, differing_container)
    assert_outcomes_equivalent(success("direct", "Completed"), success("container", "Completed"))


def test_oversized_results_document_the_inline_bound_asymmetry() -> None:
    """Above the container inline bound, equivalence intentionally does not hold.

    The harness wires no ResultObjectStore, so a business result larger than
    the container ABI's 2,000,000-byte inline bound succeeds on the direct path and
    fails with ABI_VIOLATION on the container path; large outputs are a
    direct-path concern, as the invoke_step_in_container docstring and
    docs/testing.md state.
    """

    context = build_execution_context(invocation_id="inline-bound")
    direct = invoke_step(_BigResultStep(), {}, context=context)
    container = invoke_step_in_container(_BigResultStep(), {}, context=context)
    assert direct.ok
    assert not container.ok
    assert container.raised is not None
    assert container.raised.code.value == "ABI_VIOLATION"
    with pytest.raises(AssertionError, match="raised"):
        assert_outcomes_equivalent(direct, container)


def test_the_same_invocation_id_can_be_reused_sequentially() -> None:
    context = build_execution_context(invocation_id="reused-id")
    first = invoke_step_in_container(ReferenceControlStep(), {"title": "a"}, context=context)
    second = invoke_step_in_container(ReferenceControlStep(), {"title": "b"}, context=context)
    assert first.ok
    assert second.ok
    assert first.output != second.output


def test_equivalence_assertion_requires_direct_first() -> None:
    direct = invoke_step(ReferenceControlStep(), {"title": "x"})
    container = invoke_step_in_container(ReferenceControlStep(), {"title": "x"})
    with pytest.raises(AssertionError, match="direct outcome first"):
        assert_outcomes_equivalent(container, direct)


def test_synthetic_sensitive_input_does_not_leak_on_either_invocation_path() -> None:
    sentinel = secret_sentinel()
    inputs = {"title": "deploy", "api_token": sentinel}
    context = build_execution_context(invocation_id="sensitive-input-redaction")
    direct = invoke_step(ReferenceControlStep(), inputs, context=context)
    container = invoke_step_in_container(ReferenceControlStep(), inputs, context=context)

    assert_outcomes_equivalent(direct, container)
    assert direct.ok
    assert container.ok
    assert_no_secrets(direct, [sentinel])
    assert_no_secrets(container, [sentinel])


def test_equivalence_assertion_detects_different_outcomes() -> None:
    direct = invoke_step(ReferenceControlStep(), {"title": "x"})
    container = invoke_step_in_container(ReferenceControlStep(), {"priority": "urgent"})
    with pytest.raises(AssertionError, match="outcomes differ"):
        assert_outcomes_equivalent(direct, container)


def test_equivalence_failures_do_not_echo_secret_values() -> None:
    """Differing secret-bearing fields are named, never echoed."""

    from syntara_plugin.testing import StepOutcome, secret_sentinel

    token = secret_sentinel()
    direct = StepOutcome(
        ok=True, status=0, status_message="Completed", output={"token": token},
        error=None, run_calls=1, raised=None, transport="direct", raw=None,
    )
    container = StepOutcome(
        ok=True, status=0, status_message="Completed", output={"token": "different"},
        error=None, run_calls=1, raised=None, transport="container", raw=None,
    )
    with pytest.raises(AssertionError, match="output differs") as raised:
        assert_outcomes_equivalent(direct, container)
    message = str(raised.value)
    assert token not in message
    assert "dict with 1 keys" in message


def test_invalid_timeout_values_are_rejected_with_guidance() -> None:
    from syntara_plugin.testing import HarnessUsageError

    step = ReferenceControlStep()
    context = build_execution_context(invocation_id="timeout-validation")
    with pytest.raises(HarnessUsageError, match="timeout_seconds"):
        invoke_step_in_container(step, {"title": "x"}, context=context, timeout_seconds=0)
    with pytest.raises(HarnessUsageError, match="timeout_seconds"):
        invoke_step_in_container(
            step, {"title": "x"}, context=context, timeout_seconds=100_000
        )


_requires_unix_socket = pytest.mark.skipif(
    os.name != "posix" or not hasattr(socket, "AF_UNIX"),
    reason="the container test helper requires Unix socket support",
)


@_requires_unix_socket
def test_private_unix_endpoint_is_unique_and_removed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Concurrent real RPCs use separate owner-only directories."""
    from concurrent.futures import ThreadPoolExecutor
    from pathlib import Path
    from stat import S_IMODE

    from syntara_plugin.testing import invocation

    addresses: list[str] = []
    executors: list[Any] = []
    original_server = invocation.grpc.server
    barrier = Barrier(2)

    def record_server(*args: Any, **kwargs: Any) -> Any:
        executors.append(args[0])
        server = original_server(*args, **kwargs)
        original_bind = server.add_insecure_port

        def bind(address: str) -> int:
            assert address.startswith("unix:/")
            path = Path(address.removeprefix("unix:"))
            assert S_IMODE(path.parent.stat().st_mode) == 0o700
            assert len(os.fsencode(path)) <= 103
            addresses.append(address)
            return original_bind(address)

        monkeypatch.setattr(server, "add_insecure_port", bind)
        return server

    monkeypatch.setattr(invocation.grpc, "server", record_server)
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = {
            title: pool.submit(invoke_step_in_container, SynchronizedStep(barrier), {"title": title})
            for title in ("first", "second")
        }
        for title, future in futures.items():
            outcome = future.result(timeout=30)
            assert outcome.ok
            assert outcome.output == {"summary": f"processed {title}", "priority": "low"}
    assert len(set(addresses)) == 2
    assert all(not Path(address.removeprefix("unix:")).parent.exists() for address in addresses)
    assert all(executor._shutdown for executor in executors)
    assert all(not thread.is_alive() for executor in executors for thread in executor._threads)


@_requires_unix_socket
@pytest.mark.parametrize("failure", ["register", "zero", "bind", "unexpected", "start", "channel"])
def test_setup_failure_releases_resources(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from pathlib import Path
    from threading import Event
    from types import SimpleNamespace

    from syntara_plugin.testing import invocation

    events: list[str] = []
    directories: list[Path] = []
    real_mkdtemp = invocation.tempfile.mkdtemp

    def mkdtemp(*args: Any, **kwargs: Any) -> str:
        directory = real_mkdtemp(*args, **kwargs)
        directories.append(Path(directory))
        return directory

    class Server:
        def add_insecure_port(self, address: str) -> int:
            events.append("bind")
            if failure == "zero":
                return 0
            if failure == "bind":
                raise RuntimeError("bind failed")
            if failure == "unexpected":
                raise OSError("unexpected bind failure")
            return 1

        def start(self) -> None:
            events.append("start")
            if failure == "start":
                raise RuntimeError("start failed")

        def stop(self, grace: Any) -> Any:
            events.append("stop")
            done = Event()
            done.set()
            return done

    def register(*args: Any, **kwargs: Any) -> Any:
        events.append("register")
        if failure == "register":
            raise RuntimeError("register failed")
        return SimpleNamespace(shutdown=lambda: events.append("shutdown"))

    def fail_channel(address: str) -> Any:
        raise RuntimeError("channel failed")

    monkeypatch.setattr(invocation.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(invocation.grpc, "server", lambda *args, **kwargs: Server())
    monkeypatch.setattr(invocation, "add_container_runtime_service", register)
    monkeypatch.setattr(invocation.grpc, "insecure_channel", fail_channel)
    monkeypatch.setattr(invocation, "_close_toolbox", lambda toolbox: events.append("toolbox"))
    with pytest.raises((RuntimeError, OSError, invocation.HarnessUsageError)):
        invoke_step_in_container(ReferenceControlStep(), {"title": "test"})
    assert events[-2:] == ["stop", "toolbox"]
    assert ("shutdown" in events) is (failure != "register")
    if "shutdown" in events:
        assert events.index("shutdown") < events.index("stop")
    assert len(directories) == 1
    assert not directories[0].exists()


@_requires_unix_socket
def test_interrupted_stream_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    from syntara_plugin.testing import invocation

    closed: list[bool] = []

    class BrokenRecords:
        def __iter__(self) -> Any:
            raise KeyboardInterrupt

    class Batch:
        records = BrokenRecords()
        dropped_count = 0

    def interrupted_stream(*args: Any, **kwargs: Any) -> Any:
        try:
            yield Batch()
        finally:
            closed.append(True)

    monkeypatch.setattr(invocation, "ContainerLogBatch", Batch)
    monkeypatch.setattr(invocation.ContainerClient, "stream", interrupted_stream)
    with pytest.raises(KeyboardInterrupt):
        invoke_step_in_container(ReferenceControlStep(), {"title": "test"})
    assert closed == [True]


def test_missing_unix_socket_support_fails_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from syntara_plugin.testing import invocation

    monkeypatch.setattr(invocation, "os", SimpleNamespace(name="posix"))
    monkeypatch.delattr(invocation.socket, "AF_UNIX", raising=False)
    with pytest.raises(invocation.HarnessUsageError, match="Unix"):
        invoke_step_in_container(ReferenceControlStep(), {"title": "test"})


def test_non_posix_platform_fails_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    from syntara_plugin.testing import invocation

    monkeypatch.setattr(invocation, "os", SimpleNamespace(name="nt"))
    monkeypatch.setattr(invocation.socket, "AF_UNIX", 1, raising=False)
    with pytest.raises(invocation.HarnessUsageError, match="Unix"):
        invoke_step_in_container(ReferenceControlStep(), {"title": "test"})


@_requires_unix_socket
def test_overlong_socket_path_fails_before_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    from pathlib import Path

    from syntara_plugin.testing import invocation

    paths: list[Path] = []
    real_mkdtemp = invocation.tempfile.mkdtemp

    def long_mkdtemp(*args: Any, **kwargs: Any) -> str:
        path = real_mkdtemp(prefix="s" * 100, dir="/tmp")
        paths.append(Path(path))
        return path

    monkeypatch.setattr(invocation.tempfile, "mkdtemp", long_mkdtemp)
    with pytest.raises(invocation.HarnessUsageError, match="socket path"):
        invoke_step_in_container(ReferenceControlStep(), {"title": "test"})
    assert len(paths) == 1
    assert not paths[0].exists()


@_requires_unix_socket
@pytest.mark.parametrize("failure", ["channel", "shutdown"])
def test_cleanup_continues_when_a_cleanup_callback_raises(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    from pathlib import Path
    from threading import Event
    from types import SimpleNamespace

    from syntara_plugin.testing import invocation

    paths: list[Path] = []
    events: list[str] = []
    real_mkdtemp = invocation.tempfile.mkdtemp

    def mkdtemp(*args: Any, **kwargs: Any) -> str:
        directory = real_mkdtemp(*args, **kwargs)
        paths.append(Path(directory))
        return directory

    class Server:
        def add_insecure_port(self, address: str) -> int:
            return 1

        def start(self) -> None:
            pass

        def stop(self, grace: Any) -> Any:
            events.append("stop")
            done = Event()
            done.set()
            return done

    def shutdown() -> None:
        events.append("shutdown")
        if failure == "shutdown":
            raise RuntimeError("shutdown failed")

    def close_channel() -> None:
        events.append("channel")
        if failure == "channel":
            raise RuntimeError("channel failed")

    def stream(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("stream failed")
        yield  # pragma: no cover

    monkeypatch.setattr(invocation.tempfile, "mkdtemp", mkdtemp)
    monkeypatch.setattr(invocation.grpc, "server", lambda *args, **kwargs: Server())
    monkeypatch.setattr(
        invocation, "add_container_runtime_service",
        lambda *args, **kwargs: SimpleNamespace(shutdown=shutdown),
    )
    monkeypatch.setattr(
        invocation.grpc, "insecure_channel", lambda address: SimpleNamespace(close=close_channel)
    )
    monkeypatch.setattr(invocation, "ContainerClient", lambda channel: SimpleNamespace(stream=stream))
    monkeypatch.setattr(invocation, "_close_toolbox", lambda toolbox: events.append("toolbox"))
    with pytest.raises(RuntimeError, match=f"{failure} failed"):
        invoke_step_in_container(ReferenceControlStep(), {"title": "test"})
    assert events == ["channel", "shutdown", "stop", "toolbox"]
    assert len(paths) == 1
    assert not paths[0].exists()
