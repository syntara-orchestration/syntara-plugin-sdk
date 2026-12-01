"""Invocation-scoped credential callbacks over the container stream."""

from __future__ import annotations

import json
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from threading import Event, Lock
from typing import Any, NoReturn
from weakref import finalize, ref

from syntara_plugin.contracts import canonical_json_bytes

from ._toolbox import _ContainerToolbox, _InvocationRequestContext
from .credentials import CredentialAccessError, ScopedCredentialProvider, _DeferredLogProvider
from .protocol import container_pb2
from .toolbox import (
    _cancel_toolbox,
    _close_toolbox,
    _discard_toolbox,
    _new_toolbox,
    _states_lock,
)

_MAX_PENDING = 16
_READ_TIMEOUT = 30.0
_MAX_BYTES = 1_048_576
_MAX_HOST_BYTES = 512 * 1024


def _invalid_constant(value: str) -> NoReturn:
    raise ValueError("invalid JSON number")


def _unique_members(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


class _CredentialScopeState:
    """Scope policy shared with the transport under one lock."""

    def __init__(self) -> None:
        self.lock = Lock()
        self.active = True
        self.allowed: frozenset[str] | None = None


class _CredentialCallbackTransport:
    """Correlate credential messages over one invocation's stream."""

    def __init__(
        self,
        send: Callable[[container_pb2.CredentialRequest], None],
        scope: _CredentialScopeState,
    ) -> None:
        self._send = send
        self._scope = scope
        self._pending: dict[str, tuple[Event, list[container_pb2.CredentialResponse]]] = {}

    @contextmanager
    def request_credential(
        self, name: str, context: _InvocationRequestContext
    ) -> Iterator[container_pb2.CredentialResponse]:
        request_id = uuid.uuid4().hex
        ready = Event()
        responses: list[container_pb2.CredentialResponse] = []
        try:
            self._begin_read(name, context, request_id, ready, responses)
            yield self._await_response(context, ready, responses)
        finally:
            with self._scope.lock:
                self._pending.pop(request_id, None)

    def _begin_read(
        self,
        name: str,
        context: _InvocationRequestContext,
        request_id: str,
        ready: Event,
        responses: list[container_pb2.CredentialResponse],
    ) -> None:
        with self._scope.lock:
            if (
                not self._scope.active
                or context.cancellation.is_set()
                or time.monotonic() >= context.deadline
            ):
                raise CredentialAccessError("expired")
            if self._scope.allowed is None or name not in self._scope.allowed:
                raise CredentialAccessError("missing")
            if len(self._pending) >= _MAX_PENDING:
                raise CredentialAccessError("unavailable")
            self._pending[request_id] = (ready, responses)
            self._send(
                container_pb2.CredentialRequest(
                    invocation_id=context.invocation_id, request_id=request_id, name=name
                )
            )

    def _await_response(
        self,
        context: _InvocationRequestContext,
        ready: Event,
        responses: list[container_pb2.CredentialResponse],
    ) -> container_pb2.CredentialResponse:
        deadline = min(context.deadline, time.monotonic() + _READ_TIMEOUT)
        while not ready.wait(min(0.1, max(0.0, deadline - time.monotonic()))):
            if context.cancellation.is_set() or time.monotonic() >= deadline:
                raise CredentialAccessError("unavailable")
        with self._scope.lock:
            if not self._scope.active or context.cancellation.is_set() or not responses:
                raise CredentialAccessError("expired")
            if time.monotonic() >= deadline:
                raise CredentialAccessError("unavailable")
            return responses[0]

    def receive_credential_response(
        self, response: container_pb2.CredentialResponse, context: _InvocationRequestContext
    ) -> None:
        with self._scope.lock:
            pending = self._pending.get(response.request_id)
            if (
                not self._scope.active
                or response.invocation_id != context.invocation_id
                or pending is None
            ):
                return
            ready, responses = pending
            if not ready.is_set():
                responses.append(response)
                ready.set()

    def close(self) -> None:
        with self._scope.lock:
            self._scope.active = False
            self._scope.allowed = None
            for ready, responses in self._pending.values():
                responses.clear()
                ready.set()
            self._pending.clear()


class CallbackCredentialProvider(_DeferredLogProvider):
    """One invocation's revocable credential provider."""

    def __init__(
        self,
        invocation_id: str,
        send: Callable[[container_pb2.CredentialRequest], None],
        cancellation: Event,
        timeout: float,
        send_host: Callable[[container_pb2.HostRequest], None] | None = None,
    ) -> None:
        self._context = _InvocationRequestContext(
            invocation_id, cancellation, time.monotonic() + timeout
        )
        self._scope = _CredentialScopeState()
        self._toolbox = _ContainerToolbox(
            self._context, _CredentialCallbackTransport(send, self._scope)
        )
        self._host_send = send_host
        self._host_lock = Lock()
        self._host_pending: dict[str, tuple[Event, list[container_pb2.HostResponse]]] = {}
        provider_ref = ref(self)

        def request_host(operation: str, payload: Mapping[str, Any]) -> dict[str, Any]:
            provider = provider_ref()
            if provider is None:
                raise RuntimeError("Host operation is unavailable for this invocation.")
            return provider.request_host(operation, payload)

        host_call = request_host if send_host is not None else None
        self._public_toolbox = _new_toolbox(cancellation, invocation_id, host_call)
        self._defer_log_finalization = False
        # One terminal event per invocation. The step's worker prepares its
        # event before log finalization; every terminal path claims through
        # the gate, so a prepared outcome wins over cancellation or timeout.
        self._gate_lock = Lock()
        self._prepared_event: container_pb2.ExecutionEvent | None = None
        self._terminal_committed = False

    def request_host(self, operation: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Send one correlated host operation and wait within this invocation's deadline."""
        if operation not in {"agent.model.turn", "agent.mcp.call"} or self._host_send is None:
            raise RuntimeError("Host operation is unavailable.")
        try:
            encoded = canonical_json_bytes(dict(payload))
        except (TypeError, ValueError, RecursionError):
            raise ValueError("Host operation payload must be valid JSON.") from None
        if len(encoded) > _MAX_HOST_BYTES:
            raise ValueError("Host operation payload exceeds the transport limit.")
        request_id = str(uuid.uuid4())
        ready = Event()
        responses: list[container_pb2.HostResponse] = []
        with self._host_lock:
            if (
                not self._scope.active
                or self._context.cancellation.is_set()
                or time.monotonic() >= self._context.deadline
                or len(self._host_pending) >= _MAX_PENDING
            ):
                raise RuntimeError("Host operation is no longer available.")
            self._host_pending[request_id] = (ready, responses)
        try:
            self._host_send(
                container_pb2.HostRequest(
                    invocation_id=self._context.invocation_id,
                    request_id=request_id,
                    operation=operation,
                    payload_json=encoded,
                )
            )
            while not ready.wait(min(0.1, max(0.0, self._context.deadline - time.monotonic()))):
                if (
                    self._context.cancellation.is_set()
                    or time.monotonic() >= self._context.deadline
                ):
                    raise TimeoutError("Host operation deadline expired.")
            if not responses:
                from .toolbox import HostOperationError

                raise HostOperationError(
                    "cancelled",
                    "The workload ended before the host operation completed.",
                    outcome_unknown=True,
                )
            response = responses[0]
            if response.WhichOneof("outcome") == "error":
                error = response.error
                from .toolbox import HostOperationError

                raise HostOperationError(
                    error.code or "host_error",
                    error.message or "Host operation failed.",
                    outcome_unknown=error.outcome_unknown,
                )
            if (
                response.WhichOneof("outcome") != "result_json"
                or len(response.result_json) > _MAX_HOST_BYTES
            ):
                raise RuntimeError("Host returned an invalid operation response.")
            value = json.loads(
                response.result_json,
                parse_constant=_invalid_constant,
                object_pairs_hook=_unique_members,
            )
            if not isinstance(value, dict):
                raise ValueError
            canonical_json_bytes(value)
            return value
        except (TypeError, ValueError, RecursionError):
            raise RuntimeError("Host returned an invalid operation response.") from None
        finally:
            with self._host_lock:
                self._host_pending.pop(request_id, None)

    def receive_host(self, response: container_pb2.HostResponse) -> None:
        """Resolve a pending host operation response from the Execute stream."""
        if response.invocation_id != self._context.invocation_id:
            return
        with self._host_lock:
            pending = self._host_pending.get(response.request_id)
            if pending is None:
                return
            ready, responses = pending
            if not ready.is_set():
                responses.append(response)
                ready.set()

    def restrict(
        self, names: frozenset[str], on_read: Callable[[Mapping[str, Any]], None]
    ) -> ScopedCredentialProvider:
        with self._scope.lock:
            if not self._scope.active or self._scope.allowed is not None:
                raise CredentialAccessError("unauthorized")
            self._scope.allowed = names
        return _new_scoped_callback(self, names, on_read)

    def read(self, name: str) -> dict[str, Any]:
        with self._toolbox._request_credential(name) as response:
            return self._decode_response(response)

    @staticmethod
    def _decode_response(response: container_pb2.CredentialResponse) -> dict[str, Any]:
        if response.WhichOneof("outcome") == "error":
            reason = (
                "missing"
                if response.error == container_pb2.CREDENTIAL_ERROR_MISSING
                else "unavailable"
            )
            raise CredentialAccessError(reason)
        if (
            response.WhichOneof("outcome") != "document_json"
            or len(response.document_json) > _MAX_BYTES
        ):
            raise CredentialAccessError("unavailable")
        try:
            document = json.loads(
                response.document_json,
                parse_constant=_invalid_constant,
                object_pairs_hook=_unique_members,
            )
            if not isinstance(document, dict):
                raise ValueError
            canonical_json_bytes(document)
        except (TypeError, ValueError, RecursionError):
            raise CredentialAccessError("unavailable") from None
        return document

    def receive(self, response: container_pb2.CredentialResponse) -> None:
        self._toolbox._receive_credential_response(response)

    def record(
        self, document: Mapping[str, Any], on_read: Callable[[Mapping[str, Any]], None]
    ) -> None:
        with self._scope.lock:
            if (
                not self._scope.active
                or self._context.cancellation.is_set()
                or time.monotonic() >= self._context.deadline
            ):
                raise CredentialAccessError("expired")
            try:
                on_read(document)
            except Exception:
                raise CredentialAccessError("unavailable") from None

    def close_credentials(self) -> None:
        """Stop reads when the client half-closes without ending logging."""
        self._toolbox._close()

    def _prepare_terminal(self, event: container_pb2.ExecutionEvent) -> bool:
        """Record the step's own outcome; false once another path committed."""
        with self._gate_lock:
            if self._terminal_committed:
                return False
            if self._prepared_event is None:
                self._prepared_event = event
            return True

    def _claim_terminal(
        self, fallback: Callable[[], container_pb2.ExecutionEvent]
    ) -> container_pb2.ExecutionEvent | None:
        """Claim the single terminal event: the prepared outcome, else ``fallback()``.

        The claim happens before ``fallback`` runs, so an outcome prepared after
        another path started committing cannot replace that path's event.
        """
        with self._gate_lock:
            if self._terminal_committed:
                return None
            self._terminal_committed = True
            prepared = self._prepared_event
        return prepared if prepared is not None else fallback()

    def cancel_logs(self) -> None:
        """Stop reads, then screen queued records instead of discarding them."""
        try:
            self.close_credentials()
        except Exception:
            # The terminal is already claimed and the scan's freeze revokes
            # reads; a stuck transport read ends on its own deadline.
            pass
        try:
            _cancel_toolbox(self._public_toolbox)
        except Exception:
            try:
                _discard_toolbox(self._public_toolbox, force=True)
            except Exception:
                pass

    def close(self, *, discard_logs: bool = False) -> None:
        try:
            self.close_credentials()
        except Exception:
            # The invocation outcome must not depend on stopping reads.
            pass
        with self._host_lock:
            for ready, _responses in self._host_pending.values():
                ready.set()
            self._host_pending.clear()
        try:
            if discard_logs:
                _discard_toolbox(self._public_toolbox)
            else:
                _close_toolbox(self._public_toolbox)
        except Exception:
            # Log finalization must not replace the invocation outcome.
            try:
                _discard_toolbox(self._public_toolbox, force=True)
            except Exception:
                pass


class _ScopedCallbackState:
    def __init__(
        self,
        provider: CallbackCredentialProvider,
        names: frozenset[str],
        on_read: Callable[[Mapping[str, Any]], None],
    ) -> None:
        self.provider: CallbackCredentialProvider | None = provider
        self.names = names
        self.on_read: Callable[[Mapping[str, Any]], None] | None = on_read
        self.lock = Lock()


# A step can reach the scoped view through its context. Keep the raw callback
# provider off the view's direct attribute path so ordinary view reads record
# their documents. This is not a sandbox for arbitrary in-process introspection.
_callback_states: dict[int, _ScopedCallbackState] = {}
# The toolbox registry's lock: see toolbox._states_lock for why it is shared.
_callback_states_lock = _states_lock


def _callback_state(view: _ScopedCallback) -> _ScopedCallbackState:
    with _callback_states_lock:
        return _callback_states[id(view)]


def _discard_callback_state(view_id: int) -> None:
    with _callback_states_lock:
        _callback_states.pop(view_id, None)


def _new_scoped_callback(
    provider: CallbackCredentialProvider,
    names: frozenset[str],
    on_read: Callable[[Mapping[str, Any]], None],
) -> _ScopedCallback:
    view = _ScopedCallback()
    with _callback_states_lock:
        _callback_states[id(view)] = _ScopedCallbackState(provider, names, on_read)
    finalize(view, _discard_callback_state, id(view))
    return view


class _ScopedCallback:
    __slots__ = ("__weakref__",)

    def read(self, name: str) -> Mapping[str, Any]:
        state = _callback_state(self)
        with state.lock:
            provider = state.provider
            if state.on_read is None or provider is None:
                raise CredentialAccessError("expired")
            if name not in state.names:
                raise CredentialAccessError("missing")
        document = provider.read(name)
        with state.lock:
            if state.on_read is None:
                raise CredentialAccessError("expired")
            provider.record(document, state.on_read)
            return document

    def close(self) -> None:
        state = _callback_state(self)
        with state.lock:
            state.on_read = None
            state.names = frozenset()
            if state.provider is not None:
                try:
                    state.provider.close_credentials()
                finally:
                    state.provider = None
