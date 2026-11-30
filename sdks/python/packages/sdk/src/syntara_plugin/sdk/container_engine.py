"""Container-engine detection and lifecycle for managed image-mode runs.

When ``syntara-plugin run --mode image`` is invoked without ``--address`` or
TLS options, the CLI manages the workload container itself: it detects Podman
or Docker, verifies the workspace's declared workload image exists locally,
runs it, waits for its gRPC health endpoint, and removes it afterwards.

The container publishes an ephemeral loopback host port secured with mutual
TLS generated for this invocation (one throwaway CA plus server and client
certificates, removed afterwards). The managed path requires a Linux
container engine and openssl, and never falls
back to an unauthenticated listener: a fixed-port cleartext runtime would let
any local process impersonate the container and capture inputs. The author
can always opt out by running the runtime themselves and passing
``--address`` (and ``--tls-*``) explicitly.
Private keys never become world-readable: the CA and client keys stay
owner-only on the host, and the server key is delivered to the container
through a restricted supplemental group instead of a broad file mode, so no
other local identity can read it through the per-file bind mount.
A container whose process exits before its runtime becomes healthy is
reported fast: the health retry loop consults a liveness probe that reads
the container's exit status and its last log lines, so the author sees why
the workload died instead of a generic timeout.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from syntara_plugin.runtime.abi import CONTAINER_ABI, FailureCode

from .runner import RunExecutionError, RunTarget, TlsOptions

_ENGINE_COMMANDS = ("podman", "docker")
_SELF_MANAGED_NEXT_STEP = "or start the runtime yourself and pass --address HOST:PORT"
_START_ENGINE_NEXT_STEP = "start the engine and rerun"
_VERSION_TIMEOUT_SECONDS = 10
_ROOTLESS_TIMEOUT_SECONDS = 10
_INSPECT_TIMEOUT_SECONDS = 30
_DIGEST_PREFIX = "sha256:"
_RUN_TIMEOUT_SECONDS = 60
_OPENSSL_TIMEOUT_SECONDS = 30
_LOG_TAIL_LINES = 20
_LOG_LINE_LENGTH = 400
_LIVENESS_INTERVAL_SECONDS = 1.0
_OCI_INDEX_NAME = "index.json"
_OCI_INDEX_MAX_BYTES = 1024 * 1024
_OCI_BLOB_MAX_BYTES = 16 * 1024 * 1024
_LOCAL_IMAGE_REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]*:syntara-registered-[0-9a-f]{32}")
_UNUSABLE_PROBE_ADDRESS = "the isolated Podman probe has no usable IPv4 address"


@dataclass(frozen=True)
class ContainerEngine:
    """One usable local container engine."""

    command: str


@dataclass(frozen=True)
class ManagedRuntime:
    """One container-managed workload runtime owned by this invocation."""

    engine: ContainerEngine
    image: str
    container_name: str
    address: str
    tls: TlsOptions | None = None
    liveness: Callable[[], None] | None = None
    tunnel_process: subprocess.Popen[bytes] | None = None


def detect_engine() -> ContainerEngine | None:
    """Return the first working engine, preferring Podman over Docker."""

    engines = detect_engines()
    return engines[0] if engines else None


def detect_engines() -> list[ContainerEngine]:
    """Return every installed engine in preference order (Podman first).

    ``--version`` only proves the client binary runs; a stopped machine or
    daemon, or an image living in the other engine's storage, is handled by
    :func:`_select_engine` trying the next candidate.
    """

    engines: list[ContainerEngine] = []
    for command in _ENGINE_COMMANDS:
        if shutil.which(command) is None:
            continue
        try:
            completed = subprocess.run(
                [command, "--version"],
                capture_output=True,
                text=True,
                timeout=_VERSION_TIMEOUT_SECONDS,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if completed.returncode == 0:
            engines.append(ContainerEngine(command=command))
    return engines


@contextmanager
def load_oci_archive(archive: Path, *, expected_digest: str) -> Iterator[str]:
    """Load one verified SDK-built OCI archive into Podman for an image-mode run."""
    from .workload import workload_archive_digest

    archive = archive.expanduser()
    if workload_archive_digest(archive) != expected_digest:
        raise RunExecutionError(
            "workload OCI archive digest differs from the selected RuntimeBinding"
        )
    if shutil.which("podman") is None:
        raise RunExecutionError(
            "Podman is required to load a RuntimeBinding OCI archive for image-mode execution",
            next_steps=("install Podman and retry", _SELF_MANAGED_NEXT_STEP),
        )

    local_reference, config_digest = _inspect_oci_archive_for_load(archive)

    loaded = False
    try:
        _load_image_with_podman(archive)
        loaded = True
        _verify_loaded_image(local_reference, config_digest)
        yield local_reference
    finally:
        if loaded:
            _remove_loaded_image(local_reference)


def _inspect_oci_archive_for_load(archive: Path) -> tuple[str, str]:
    try:
        with tarfile.open(archive, mode="r:") as image_archive:
            members = {member.name: member for member in image_archive.getmembers()}
            index_document = _read_oci_json_member(
                image_archive,
                members,
                _OCI_INDEX_NAME,
                _OCI_INDEX_MAX_BYTES,
                missing_message="workload OCI archive has no bounded index.json",
                read_message="workload OCI archive index.json cannot be read",
            )
            local_reference, manifest_digest = _archive_image_descriptor(index_document)
            manifest = _read_oci_json_member(
                image_archive,
                members,
                _oci_blob_name(manifest_digest),
                _OCI_BLOB_MAX_BYTES,
                missing_message="workload OCI archive manifest is missing or oversized",
                read_message="workload OCI archive manifest cannot be read",
            )
            config = manifest.get("config")
            config_digest = config.get("digest") if isinstance(config, Mapping) else None
            if not isinstance(config_digest, str) or not config_digest.startswith(_DIGEST_PREFIX):
                raise RunExecutionError("workload OCI archive config digest is invalid")
            config_bytes = _read_oci_member_bytes(
                image_archive,
                members,
                _oci_blob_name(config_digest),
                _OCI_BLOB_MAX_BYTES,
                missing_message="workload OCI archive config is missing or oversized",
                read_message="workload OCI archive config cannot be read",
            )
            if _DIGEST_PREFIX + sha256(config_bytes).hexdigest() != config_digest:
                raise RunExecutionError(
                    "workload OCI archive config digest does not match its bytes"
                )
    except RunExecutionError:
        raise
    except (
        OSError,
        tarfile.TarError,
        json.JSONDecodeError,
        AttributeError,
        KeyError,
        TypeError,
    ) as error:
        raise RunExecutionError("could not inspect the selected workload OCI archive") from error
    return local_reference, config_digest


def _archive_image_descriptor(index: Mapping[str, Any]) -> tuple[str, str]:
    manifests = index.get("manifests")
    if not isinstance(manifests, list) or len(manifests) != 1:
        raise RunExecutionError("workload OCI archive must contain one image manifest")
    descriptor = manifests[0]
    annotations = descriptor.get("annotations")
    local_reference = annotations.get("org.opencontainers.image.ref.name")
    if (
        not isinstance(local_reference, str)
        or _LOCAL_IMAGE_REFERENCE.fullmatch(local_reference) is None
    ):
        raise RunExecutionError("workload OCI archive has no SDK-generated local image reference")
    manifest_digest = descriptor.get("digest")
    if not isinstance(manifest_digest, str) or not manifest_digest.startswith(_DIGEST_PREFIX):
        raise RunExecutionError("workload OCI archive manifest digest is invalid")
    return local_reference, manifest_digest


def _read_oci_json_member(
    archive: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    name: str,
    maximum_size: int,
    *,
    missing_message: str,
    read_message: str,
) -> Mapping[str, Any]:
    content = _read_oci_member_bytes(
        archive,
        members,
        name,
        maximum_size,
        missing_message=missing_message,
        read_message=read_message,
    )
    value = json.loads(content)
    if not isinstance(value, Mapping):
        raise RunExecutionError(f"OCI archive member {name} must contain an object")
    return value


def _read_oci_member_bytes(
    archive: tarfile.TarFile,
    members: Mapping[str, tarfile.TarInfo],
    name: str,
    maximum_size: int,
    *,
    missing_message: str,
    read_message: str,
) -> bytes:
    member = members.get(name)
    if member is None or not member.isfile() or member.size > maximum_size:
        raise RunExecutionError(missing_message)
    handle = archive.extractfile(member)
    if handle is None:
        raise RunExecutionError(read_message)
    return handle.read()


def _oci_blob_name(digest: str) -> str:
    return f"blobs/sha256/{digest.removeprefix(_DIGEST_PREFIX)}"


def _load_image_with_podman(archive: Path) -> None:
    try:
        result = subprocess.run(
            ["podman", "load", "--input", str(archive)],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RunExecutionError(
            "Podman could not load the selected workload OCI archive"
        ) from error
    if result.returncode != 0:
        raise RunExecutionError("Podman could not load the selected workload OCI archive")


def _verify_loaded_image(local_reference: str, expected_config_digest: str) -> None:
    try:
        inspected = subprocess.run(
            ["podman", "image", "inspect", "--format", "{{.Id}}", local_reference],
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RunExecutionError("could not verify the image loaded from the OCI archive") from error
    # Podman prints the image ID as bare hex; the OCI config digest carries the
    # algorithm prefix. Compare the hex exactly, accepting either form.
    loaded_id = inspected.stdout.strip().removeprefix(_DIGEST_PREFIX)
    if inspected.returncode != 0 or loaded_id != expected_config_digest.removeprefix(_DIGEST_PREFIX):
        raise RunExecutionError("loaded workload image does not match the selected OCI archive")


def _remove_loaded_image(local_reference: str) -> None:
    try:
        subprocess.run(
            ["podman", "image", "rm", "--ignore", local_reference],
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _select_engine(image: str) -> ContainerEngine:
    """Return the first engine that is usable and holds the image.

    An engine whose daemon is unreachable, or whose storage lacks the image,
    is skipped in favor of the next installed one; when none works, one error
    lists what happened to each candidate.
    """

    engines = detect_engines()
    if not engines:
        raise RunExecutionError(
            "neither podman nor docker is available to run the workload image",
            error_kind="MissingImage",
            next_steps=(
                "install podman or docker",
                _SELF_MANAGED_NEXT_STEP,
            ),
        )
    failures: list[str] = []
    for engine in engines:
        try:
            if _image_available(engine, image):
                return engine
            failures.append(f"{engine.command}: the image is not in its local storage")
        except RunExecutionError as error:
            failures.append(f"{engine.command}: {error.message}")
    raise RunExecutionError(
        f"no usable container engine has the workload image {image!r} locally",
        error_kind="MissingImage",
        detail=tuple(failures),
        next_steps=(
            f"build and tag the image as {image!r} (see the image-mode guide)",
            _SELF_MANAGED_NEXT_STEP,
        ),
    )


def _write_resolved_execution(
    temporary: Path,
    target: RunTarget | None,
    resolved_execution: Mapping[str, Any] | None,
) -> Path | None:
    """Write the one resolved-execution document supplied to a runtime."""

    if target is not None and resolved_execution is not None:
        raise RunExecutionError(
            "managed runtime cannot use both a step target and probe resolution data"
        )
    document: Mapping[str, Any] | None = resolved_execution
    if target is not None:
        document = {
            "bindings": [
                {
                    "stepRevisionId": target.step_revision_id,
                    "stepIdentity": target.identity,
                    "runtimeKind": "custom-runner",
                    "entryPoint": target.entry_point,
                    "abi": CONTAINER_ABI,
                    "schemaDigests": target.schema_digests,
                }
            ]
        }
    if document is None:
        return None

    path = temporary / "resolved.json"
    try:
        path.write_text(json.dumps(document, allow_nan=False), encoding="utf-8")
        path.chmod(0o644)
    except OSError as error:
        raise RunExecutionError(
            "could not prepare resolved execution data for the managed workload container",
            next_steps=(
                "check the permissions and available space in the temporary directory",
                _SELF_MANAGED_NEXT_STEP,
            ),
        ) from error
    return path


@contextmanager
def managed_runtime(
    image: str,
    target: RunTarget | None = None,
    *,
    scrub: Callable[[str], str] | None = None,
    probe_only: bool = False,
    resolved_execution: Mapping[str, Any] | None = None,
) -> Iterator[ManagedRuntime]:
    """Run one workload image for the duration of the block, then remove it.

    Raises :class:`RunExecutionError` with author-facing guidance when no
    engine is usable, the image is not available locally, the local TLS
    material cannot be generated, or the container cannot start. Images are
    never pulled: a missing image is an error, not a side effect. There is
    deliberately no unauthenticated fallback: a fixed-port cleartext listener
    would let any local process impersonate the runtime and capture inputs.

    The restricted key delivery grants the container the invoking user's
    primary group, a mapping that is only defined where the engine sees the
    host's uid and gid semantics directly. Engines behind a VM boundary
    (Docker Desktop, podman machine on macOS) present bind mounts with their
    own ownership, and a rootful engine remapped through user namespaces
    (docker userns-remap) translates group ids into subordinate ranges; no
    host-side group grant can match either, so the managed path requires a
    Linux container engine, refuses remapped rootful engines, and refuses
    non-Linux hosts instead of shipping a key the runtime cannot read. A
    VM-boundary engine on a Linux host is not detected and fails at the
    runtime's key check.

    The container is started without ``--rm`` and removed only after the
    block, so a container that exits early keeps its exit status and log
    readable for the liveness probe and for post-mortem inspection.

    """

    if sys.platform != "linux":
        raise RunExecutionError(
            "the managed workload container requires a Linux container engine",
            detail=(
                "the restricted TLS key delivery maps the invoking user's"
                " primary group into the container, which is only defined"
                " where the engine sees this host's uid and gid semantics",
            ),
            next_steps=(
                "run the command on Linux with podman or docker",
                _SELF_MANAGED_NEXT_STEP,
            ),
        )
    engine = _select_engine(image)
    name = f"syntara-run-{uuid.uuid4().hex[:12]}"
    with tempfile.TemporaryDirectory(prefix="syntara-run-tls-") as temporary:
        material = _generate_tls_material(Path(temporary))
        if material is None:
            raise RunExecutionError(
                "openssl is required to secure the managed workload container",
                next_steps=(
                    "install openssl",
                    _SELF_MANAGED_NEXT_STEP,
                ),
            )
        # SIGTERM (timeout, CI cancellation, IDE stop) must unwind through
        # the finally like Ctrl-C does; restore the previous handler after.
        previous_handler = _install_sigterm_exit()
        # The cleanup guard starts before the container is created, not after:
        # a start failure (the engine timeout, Ctrl-C) must not
        # leave the named container behind. Removal is best effort, so a
        # failure before creation is harmless.
        runtime: ManagedRuntime | None = None
        try:
            probe_network = (
                _create_probe_network(engine, name) if probe_only else None
            )
            resolved_path = _write_resolved_execution(Path(temporary), target, resolved_execution)
            runtime = _published_runtime(
                engine,
                image,
                name,
                material,
                resolved_path,
                probe_network=probe_network,
                probe_only=probe_only,
                scrub=scrub,
            )
            container_liveness = _container_liveness(engine, name, image, scrub)

            def check_liveness() -> None:
                container_liveness()
                if runtime is not None and runtime.tunnel_process is not None:
                    if runtime.tunnel_process.poll() is not None:
                        raise RunExecutionError(
                            "the isolated Podman health tunnel stopped unexpectedly"
                        )

            runtime = replace(runtime, liveness=check_liveness)
            yield runtime
        finally:
            _restore_sigterm(previous_handler)
            if runtime is not None and runtime.tunnel_process is not None:
                _stop_tunnel(runtime.tunnel_process)
            _remove_container(engine, name)
            if probe_only:
                _remove_probe_network(engine, name)


def _engine_server_key_group(engine: ContainerEngine) -> str:
    """The container-side group id that receives the restricted server key.

    Rootless engines present the invoking user's primary group as container
    gid 0; rootful engines that keep the host's group semantics map it
    unchanged. A rootful engine remapped through user namespaces (docker
    userns-remap) translates container group ids into subordinate ranges, so
    no host group id reaches the container and the run fails fast with
    remediation instead of delivering a key the runtime cannot read. Fails
    with guidance when the engine cannot answer.
    """

    if engine.command == "podman":
        command = [engine.command, "info", "--format", "{{.Host.Security.Rootless}}"]
    else:
        command = [engine.command, "info", "--format", "{{.SecurityOptions}}"]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_ROOTLESS_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RunExecutionError(
            f"could not determine whether {engine.command} runs rootless",
            detail=(str(error),),
            next_steps=(_START_ENGINE_NEXT_STEP, _SELF_MANAGED_NEXT_STEP),
        ) from error
    if completed.returncode != 0:
        raise RunExecutionError(
            f"could not determine whether {engine.command} runs rootless",
            detail=_stderr_tail(completed.stderr),
            next_steps=("check the engine error above and rerun", _SELF_MANAGED_NEXT_STEP),
        )
    if engine.command == "podman":
        rootless = completed.stdout.strip().lower() == "true"
    else:
        options = completed.stdout.lower()
        rootless = "rootless" in options
        if not rootless and "userns" in options:
            raise RunExecutionError(
                f"{engine.command} remaps container ids through user namespaces (userns-remap)",
                detail=(
                    "the restricted TLS key delivery grants the invoking user's"
                    " primary group, which the remapping translates into a"
                    " subordinate range the container never sees",
                ),
                next_steps=(
                    f"restart the {engine.command} daemon without userns-remap"
                    " or use an engine that keeps the host's group ids",
                    _SELF_MANAGED_NEXT_STEP,
                ),
            )
    return "0" if rootless else str(os.getgid())


def _published_runtime(
    engine: ContainerEngine,
    image: str,
    name: str,
    material: _TlsMaterial,
    resolved_path: Path | None = None,
    *,
    probe_network: str | None = None,
    probe_only: bool = False,
    scrub: Callable[[str], str] | None = None,
) -> ManagedRuntime:
    """Run the container on a published loopback port with generated mTLS.

    The run grants the container the invoking user's primary group as a
    supplemental group, which is how the group-readable server key reaches
    the workload without a world-readable mode.
    """
    # The group grant is resolved before anything runs: an engine that
    # remaps container ids (userns-remap) cannot receive the restricted
    # server key, and the run must fail before a container starts.
    server_key_group = _engine_server_key_group(engine)
    use_podman_machine_tunnel = (
        probe_only and engine.command == "podman" and sys.platform == "darwin"
    )
    # Both engines support the SELinux relabel; without it, Docker on an
    # SELinux-enforcing host cannot read the mounted material (it stays
    # labeled user_tmp_t) and the runtime dies with EACCES. Where SELinux is
    # off the flag is a no-op.
    mount_mode = "ro,Z"
    try:
        completed = subprocess.run(
            [
                engine.command,
                "run",
                # No --rm: the finally-block removal keeps an exited
                # container's status and log readable for the liveness probe.
                "--detach",
                "--name",
                name,
                # Never resolve the image from a registry: the local check above
                # is the authority, and a pull would run unrequested content.
                "--pull=never",
                # Restricted server-key delivery: the server key is 0640 in
                # the invoking user's primary group, and the run grants the
                # container exactly that group's container-side id. Rootless
                # engines present it as gid 0; rootful engines that keep the
                # host's group semantics map it unchanged, and a rootful
                # engine remapped through user namespaces is refused before
                # this point. The flag applies to whatever user the selected
                # image declares, so no runtime-identity resolution is needed.
                "--group-add",
                server_key_group,
                *(
                    []
                    if use_podman_machine_tunnel
                    else ["--publish", "127.0.0.1::50051"]
                ),
                "--volume",
                f"{material.server_certificate}:/run/secrets/server.crt:{mount_mode}",
                "--volume",
                f"{material.server_key}:/run/secrets/server.key:{mount_mode}",
                "--volume",
                f"{material.client_ca}:/run/secrets/client-ca.crt:{mount_mode}",
                "--env",
                "SYNTARA_RUNTIME_GRPC_ADDRESS=0.0.0.0:50051",
                "--env",
                "SYNTARA_RUNTIME_GRPC_TLS_CERT=/run/secrets/server.crt",
                "--env",
                "SYNTARA_RUNTIME_GRPC_TLS_KEY=/run/secrets/server.key",
                "--env",
                "SYNTARA_RUNTIME_GRPC_TLS_CLIENT_CA=/run/secrets/client-ca.crt",
                *(
                    [
                        "--network",
                        probe_network or "none",
                        "--read-only",
                        "--cap-drop=all",
                        "--security-opt=no-new-privileges",
                        "--pids-limit=64",
                        "--memory=256m",
                        "--cpus=1",
                        "--tmpfs",
                        "/tmp:rw,noexec,nosuid,size=64m",
                    ]
                    if probe_only
                    else []
                ),
                *(
                    [
                        "--volume",
                        f"{resolved_path}:/run/syntara/resolved.json:{mount_mode}",
                        "--env",
                        "SYNTARA_RESOLVED_EXECUTION=/run/syntara/resolved.json",
                    ]
                    if resolved_path is not None
                    else []
                ),
                image,
            ],
            capture_output=True,
            text=True,
            timeout=_RUN_TIMEOUT_SECONDS,
            check=False,
        )
    except subprocess.TimeoutExpired as error:
        raise RunExecutionError(
            f"the workload container {image!r} did not start within {_RUN_TIMEOUT_SECONDS} seconds",
            next_steps=("check the engine and the image, then rerun",),
        ) from error
    if completed.returncode != 0:
        raise RunExecutionError(
            f"the workload container {image!r} could not start "
            f"({engine.command} exit {completed.returncode})",
            detail=_stderr_tail(completed.stderr),
            next_steps=(
                "check the engine error above",
                _SELF_MANAGED_NEXT_STEP,
            ),
        )
    tunnel_process: subprocess.Popen[bytes] | None = None
    if use_podman_machine_tunnel:
        port = _free_port()
        try:
            container_address = _podman_container_address(name, probe_network)
            tunnel_process = _start_podman_machine_tunnel(
                port,
                container_address,
                material,
            )
        except RunExecutionError:
            if tunnel_process is not None:
                _stop_tunnel(tunnel_process)
            raise
    else:
        port = _published_port(engine, name, image, scrub)
    runtime = ManagedRuntime(
        engine=engine,
        image=image,
        container_name=name,
        address=f"127.0.0.1:{port}",
        tls=TlsOptions(
            ca=material.client_ca,
            certificate=material.client_certificate,
            key=material.client_key,
        ),
        tunnel_process=tunnel_process,
    )
    return runtime


def _published_port(
    engine: ContainerEngine,
    name: str,
    image: str,
    scrub: Callable[[str], str] | None,
) -> int:
    """Read and validate the engine's loopback mapping for this container."""

    try:
        completed = subprocess.run(
            [
                engine.command,
                "container",
                "inspect",
                "--format",
                "{{json .NetworkSettings.Ports}}",
                name,
            ],
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
        ports = json.loads(completed.stdout) if completed.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        ports = None
    mappings = ports.get("50051/tcp") if isinstance(ports, Mapping) else None
    mapping = mappings[0] if isinstance(mappings, list) and len(mappings) == 1 else None
    host_ip = mapping.get("HostIp") if isinstance(mapping, Mapping) else None
    host_port = mapping.get("HostPort") if isinstance(mapping, Mapping) else None
    if (
        host_ip == "127.0.0.1"
        and isinstance(host_port, str)
        and re.fullmatch(r"\d{1,5}", host_port, flags=re.ASCII) is not None
        and 1 <= int(host_port) <= 65535
    ):
        return int(host_port)

    exit_code = _container_exit_code(engine, name)
    if exit_code is not None:
        raise _container_exit_error(engine, name, image, exit_code, scrub)
    raise RunExecutionError("could not resolve the managed workload container's loopback port")


def _podman_container_address(name: str, network: str | None) -> str:
    """Resolve the probe container's address on its isolated Podman network."""

    if not network:
        raise RunExecutionError("the isolated Podman probe network was not created")
    try:
        completed = subprocess.run(
            ["podman", "inspect", "--format", "{{json .NetworkSettings.Networks}}", name],
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
        networks = json.loads(completed.stdout) if completed.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        networks = None
    if not isinstance(networks, Mapping):
        raise RunExecutionError("could not resolve the isolated Podman probe address")
    settings = networks.get(network)
    address = settings.get("IPAddress") if isinstance(settings, Mapping) else None
    if not isinstance(address, str) or not address:
        raise RunExecutionError(_UNUSABLE_PROBE_ADDRESS)
    try:
        parsed_address = ipaddress.ip_address(address)
    except ValueError:
        raise RunExecutionError(_UNUSABLE_PROBE_ADDRESS) from None
    if not isinstance(parsed_address, ipaddress.IPv4Address):
        raise RunExecutionError(_UNUSABLE_PROBE_ADDRESS)
    return address


def _start_podman_machine_tunnel(
    local_port: int,
    container_address: str,
    material: _TlsMaterial,
) -> subprocess.Popen[bytes]:
    """Tunnel host gRPC through Podman VM into an internal-only network.

    Podman Desktop on macOS does not forward published ports from an
    ``--internal`` network. The SSH tunnel originates inside the Podman VM,
    reaches only the probe container's internal address, and keeps the
    workload disconnected from external networks.
    """

    if shutil.which("ssh") is None:
        raise RunExecutionError("OpenSSH is required to probe an isolated Podman workload on macOS")
    try:
        completed = subprocess.run(
            ["podman", "machine", "inspect"],
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
        machines = json.loads(completed.stdout) if completed.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        machines = None
    machine = machines[0] if isinstance(machines, list) and machines else None
    ssh_config = machine.get("SSHConfig") if isinstance(machine, Mapping) else None
    identity = ssh_config.get("IdentityPath") if isinstance(ssh_config, Mapping) else None
    username = ssh_config.get("RemoteUsername") if isinstance(ssh_config, Mapping) else None
    machine_port = ssh_config.get("Port") if isinstance(ssh_config, Mapping) else None
    if (
        not isinstance(identity, str)
        or not Path(identity).is_file()
        or not isinstance(username, str)
        or re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", username) is None
        or not isinstance(machine_port, int)
        or not 1 <= machine_port <= 65535
    ):
        raise RunExecutionError("could not resolve the active Podman machine SSH settings")

    known_hosts = material.client_ca.parent / "podman-machine-known-hosts"
    command = [
        "ssh",
        "-N",
        "-T",
        "-L",
        f"127.0.0.1:{local_port}:{container_address}:50051",
        "-p",
        str(machine_port),
        "-i",
        identity,
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=5",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        f"UserKnownHostsFile={known_hosts}",
        "-o",
        "ServerAliveInterval=2",
        "-o",
        "ServerAliveCountMax=3",
        f"{username}@127.0.0.1",
    ]
    try:
        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError as error:
        raise RunExecutionError("could not start the isolated Podman health tunnel") from error
    time.sleep(0.1)
    if process.poll() is not None:
        _stop_tunnel(process)
        raise RunExecutionError("could not establish the isolated Podman health tunnel")
    return process


def _stop_tunnel(process: subprocess.Popen[bytes]) -> None:
    """Stop a temporary SSH tunnel without masking the probe result."""

    if process.poll() is not None:
        return
    process.terminate()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=2)


def _create_probe_network(engine: ContainerEngine, container_name: str) -> str:
    """Create a temporary internal network so image probes cannot egress."""

    network = f"syntara-probe-{container_name.removeprefix('syntara-run-')}"
    try:
        completed = subprocess.run(
            [engine.command, "network", "create", "--internal", network],
            capture_output=True,
            text=True,
            timeout=_RUN_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RunExecutionError("could not create an isolated workload probe network") from error
    if completed.returncode != 0:
        raise RunExecutionError("could not create an isolated workload probe network")
    return network


def _remove_probe_network(engine: ContainerEngine, container_name: str) -> None:
    """Remove the per-probe internal network after its container is removed."""

    network = f"syntara-probe-{container_name.removeprefix('syntara-run-')}"
    try:
        subprocess.run(
            [engine.command, "network", "rm", network],
            capture_output=True,
            text=True,
            timeout=_RUN_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def _install_sigterm_exit() -> Any:
    """Turn SIGTERM into an exception so cleanup paths run; return the old handler."""

    def _terminate(signum: int, _frame: Any) -> None:
        raise SystemExit(128 + signum)

    try:
        previous = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, _terminate)
        return previous
    except ValueError:
        # Not the main thread; the process-level default applies.
        return None


def _restore_sigterm(previous: Any) -> None:
    """Restore the SIGTERM handler captured by _install_sigterm_exit."""

    if previous is None:
        return
    try:
        signal.signal(signal.SIGTERM, previous)
    except ValueError:
        pass


def _container_liveness(
    engine: ContainerEngine,
    name: str,
    image: str,
    scrub: Callable[[str], str] | None = None,
) -> Callable[[], None]:
    """Return a probe that raises once the managed container has exited.

    The probe is consulted by the runner's health retry loop, so a container
    whose process died fails fast with its exit status and log instead of
    consuming the whole startup window. Checks are rate-limited to once per
    second because the loop retries every quarter second. ``scrub`` redacts
    the run's secrets from each log line as it is read.
    """

    last_check = 0.0

    def probe() -> None:
        nonlocal last_check
        now = time.monotonic()
        if now - last_check < _LIVENESS_INTERVAL_SECONDS:
            return
        last_check = now
        exit_code = _container_exit_code(engine, name)
        if exit_code is not None:
            raise _container_exit_error(engine, name, image, exit_code, scrub)

    return probe


def _container_exit_code(engine: ContainerEngine, name: str) -> int | None:
    """Return the container's exit status, or None while it is still running."""

    try:
        completed = subprocess.run(
            [
                engine.command,
                "inspect",
                "--format",
                "{{.State.Running}} {{.State.ExitCode}}",
                name,
            ],
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    running, _, code = completed.stdout.partition(" ")
    if running.strip().lower() == "true":
        return None
    try:
        return int(code.strip())
    except ValueError:
        return None


def _container_exit_error(
    engine: ContainerEngine,
    name: str,
    image: str,
    exit_code: int,
    scrub: Callable[[str], str] | None = None,
) -> RunExecutionError:
    """Build the failure for a managed container that exited before health."""

    detail = [f"container {name} exited with status {exit_code}"]
    logs = _container_log_tail(engine, name, scrub=scrub)
    if logs:
        detail.append("container log (last lines):")
        detail.extend(logs)
    return RunExecutionError(
        f"the workload container for {image!r} exited with status {exit_code} "
        "before its runtime became healthy",
        failure_code=FailureCode.UPSTREAM_TRANSIENT,
        outcome="not_started",
        detail=tuple(detail),
        next_steps=(
            "check the container log above",
            "or rerun with --mode source to execute the step type from the workspace",
        ),
    )


def _container_log_tail(
    engine: ContainerEngine,
    name: str,
    *,
    limit: int = _LOG_TAIL_LINES,
    scrub: Callable[[str], str] | None = None,
) -> tuple[str, ...]:
    """Return the last lines of the container's combined output, bounded.

    Redaction runs on the full line before it is truncated, so cutting a line
    to its bounded length cannot leave a recognizable fragment of a secret
    the workload printed as it died.
    """

    try:
        completed = subprocess.run(
            [engine.command, "logs", "--tail", str(limit), name],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ()
    if completed.returncode != 0:
        return ()
    lines = completed.stdout.splitlines()[-limit:]
    if scrub is not None:
        lines = [scrub(line) for line in lines]
    return tuple(line[:_LOG_LINE_LENGTH] for line in lines)


def _remove_container(engine: ContainerEngine, name: str) -> None:
    """Remove the managed container; best effort so cleanup never masks a failure.

    ``rm --force`` on a container that never existed exits nonzero by design,
    so a failed removal only warns when the container is still present
    afterwards; the author then gets the exact command to clean it up.
    """

    try:
        completed = subprocess.run(
            [engine.command, "rm", "--force", name],
            capture_output=True,
            timeout=_RUN_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        completed = None
    if (completed is None or completed.returncode != 0) and _container_exists(engine, name):
        print(
            f"warning: could not remove the managed container {name}; "
            f"remove it with `{engine.command} rm -f {name}`",
            file=sys.stderr,
        )


def _container_exists(engine: ContainerEngine, name: str) -> bool:
    """Return whether the named container is still present."""

    try:
        completed = subprocess.run(
            [engine.command, "inspect", "--format", "{{.State.Running}}", name],
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return completed.returncode == 0


@dataclass(frozen=True)
class _TlsMaterial:
    """One ephemeral CA with server and client certificates."""

    client_ca: Path
    client_certificate: Path
    client_key: Path
    server_certificate: Path
    server_key: Path


def _generate_tls_material(directory: Path) -> _TlsMaterial | None:
    """Generate one ephemeral CA plus server and client certificates.

    The certificates live only for this invocation and are removed with their
    temporary directory afterwards. Returns ``None`` when openssl is not
    installed; any generation failure raises with the underlying stderr.
    """

    if shutil.which("openssl") is None:
        return None
    ca_key = directory / "ca.key"
    ca_certificate = directory / "ca.crt"
    server_key = directory / "server.key"
    server_certificate = directory / "server.crt"
    client_key = directory / "client.key"
    client_certificate = directory / "client.crt"
    extensions = directory / "server.ext"
    extensions.write_text("subjectAltName=DNS:localhost,IP:127.0.0.1\n", encoding="utf-8")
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
        "/CN=syntara-run-ca",
    )
    for role, key, certificate in (
        ("server", server_key, server_certificate),
        ("client", client_key, client_certificate),
    ):
        request = directory / f"{role}.csr"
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
            f"/CN=syntara-run-{role}",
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
            command.extend(("-extfile", str(extensions)))
        _run_openssl(*command)
    # Private keys never become world-readable. openssl already writes them
    # owner-only; the CA and client keys stay that way because they never
    # leave the host. The server key is the only key the workload reads: it
    # is group-readable in the invoking user's primary group, and the run
    # grants the container that group, so the per-file bind mount exposes it
    # to the workload without granting read access to any other identity.
    for host_only_key in (ca_key, client_key):
        host_only_key.chmod(0o600)
    os.chown(server_key, -1, os.getgid())
    server_key.chmod(0o640)
    for certificate in (ca_certificate, server_certificate, client_certificate):
        certificate.chmod(0o644)
    return _TlsMaterial(
        client_ca=ca_certificate,
        client_certificate=client_certificate,
        client_key=client_key,
        server_certificate=server_certificate,
        server_key=server_key,
    )


def _run_openssl(*arguments: str) -> None:
    try:
        completed = subprocess.run(
            ("openssl", *arguments),
            capture_output=True,
            text=True,
            check=False,
            timeout=_OPENSSL_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as error:
        raise RunExecutionError(
            "the local TLS material for the managed container could not be generated",
            detail=(f"openssl did not finish within {_OPENSSL_TIMEOUT_SECONDS} seconds",),
            next_steps=("check the openssl error above and rerun",),
        ) from error
    if completed.returncode != 0:
        raise RunExecutionError(
            "the local TLS material for the managed container could not be generated",
            detail=_stderr_tail(completed.stderr),
            next_steps=("check the openssl error above and rerun",),
        )


def _free_port() -> int:
    """Choose a local port for the macOS Podman-machine SSH tunnel."""

    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return int(listener.getsockname()[1])


def _image_available(engine: ContainerEngine, image: str) -> bool:
    if engine.command == "podman":
        command = [engine.command, "image", "exists", image]
    else:
        command = [engine.command, "image", "inspect", image]
    try:
        completed = subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=_INSPECT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise RunExecutionError(
            f"{engine.command} is installed but not usable",
            detail=(str(error),),
            next_steps=(_START_ENGINE_NEXT_STEP, "or pass --address HOST:PORT"),
        ) from error
    if completed.returncode == 0:
        return True
    stderr = completed.stderr.lower()
    if engine.command == "docker":
        # Docker's ordinary missing-image response also mentions the daemon
        # ("Error response from daemon: No such image: ..."), so that case
        # must be classified as a missing image before any engine check.
        if "no such image" in stderr:
            return False
        unusable = (
            "cannot connect" in stderr
            or "daemon is unreachable" in stderr
            or "permission denied" in stderr
        )
    else:
        # Podman flags an infrastructure failure (no machine started, a dead
        # PODMAN_HOST) with its infra-failure exit status 125 or a connection
        # complaint on stderr. The image name is schema-constrained to
        # ^[a-z][a-z0-9-]{0,62}$ (a logical image ID), so exit 125 cannot be
        # a malformed-reference case here.
        unusable = (
            completed.returncode == 125
            or "cannot connect" in stderr
            or "unable to connect" in stderr
        )
    if unusable:
        raise RunExecutionError(
            f"{engine.command} is installed but not usable",
            detail=_stderr_tail(completed.stderr),
            next_steps=(_START_ENGINE_NEXT_STEP, "or pass --address HOST:PORT"),
        )
    return False


def _stderr_tail(stderr: str, *, limit: int = 400) -> tuple[str, ...]:
    text = stderr.strip()
    if not text:
        return ()
    return tuple(text.splitlines()[-limit // 40 :])
