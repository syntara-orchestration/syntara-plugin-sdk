"""Unit checks for the managed image-mode container engine."""

from __future__ import annotations

import json
import os
import shutil
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest
from syntara_plugin.sdk import container_engine
from syntara_plugin.sdk.container_engine import (
    _free_port,
    _generate_tls_material,
    detect_engine,
)
from syntara_plugin.sdk.runner import RunExecutionError, RunTarget


def test_detect_engine_returns_a_usable_engine() -> None:
    """Podman is preferred; docker is the fallback; neither yields None."""

    engine = detect_engine()
    if shutil.which("podman") is None and shutil.which("docker") is None:
        assert engine is None
        return
    assert engine is not None
    assert engine.command in {"podman", "docker"}


def test_free_port_returns_a_bindable_loopback_port() -> None:
    port = _free_port()

    assert 1 <= port <= 65_535
    with __import__("socket").socket() as probe:
        probe.bind(("127.0.0.1", port))


def test_generated_tls_material_is_complete_and_restricted(tmp_path: Path) -> None:
    """Keys stay restricted; the container reads its key through the group."""

    if shutil.which("openssl") is None:
        pytest.skip("openssl is required for TLS generation")
    material = _generate_tls_material(tmp_path)

    assert material is not None
    for path in (
        material.client_ca,
        material.client_certificate,
        material.client_key,
        material.server_certificate,
        material.server_key,
    ):
        assert path.is_file()
    # Host-only private material never becomes readable beyond its owner:
    # the CA and client keys are owner-only and stay on the host side.
    assert stat.S_IMODE((tmp_path / "ca.key").stat().st_mode) == 0o600
    assert stat.S_IMODE(material.client_key.stat().st_mode) == 0o600
    for certificate in (
        material.client_ca,
        material.client_certificate,
        material.server_certificate,
    ):
        assert stat.S_IMODE(certificate.stat().st_mode) == 0o644
    # The server key is the only key the workload reads. It is group-readable
    # for the container's supplemental group, and never world-readable.
    assert stat.S_IMODE(material.server_key.stat().st_mode) == 0o640
    assert material.server_key.stat().st_gid == os.getgid()


def test_generate_tls_material_returns_none_without_openssl(
    tmp_path: Path, monkeypatch
) -> None:
    """A missing openssl means no TLS; the managed path requires it."""

    monkeypatch.setattr(
        "syntara_plugin.sdk.container_engine.shutil.which", lambda name: None
    )

    assert _generate_tls_material(tmp_path) is None


def test_verify_loaded_image_normalizes_podman_config_digest(monkeypatch) -> None:
    """Podman omits the OCI sha256 prefix when printing an image ID."""
    digest = "a" * 64
    monkeypatch.setattr(
        container_engine.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=digest, stderr=""),
    )

    container_engine._verify_loaded_image("example/image:tag", f"sha256:{digest}")


def test_verify_loaded_image_rejects_a_different_config_digest(monkeypatch) -> None:
    expected = "sha256:" + "a" * 64
    actual = "b" * 64
    monkeypatch.setattr(
        container_engine.subprocess,
        "run",
        lambda *_args, **_kwargs: SimpleNamespace(returncode=0, stdout=actual, stderr=""),
    )

    with pytest.raises(RunExecutionError, match="does not match"):
        container_engine._verify_loaded_image("example/image:tag", expected)


def test_a_missing_image_fails_at_the_local_check_without_any_side_effect(
    monkeypatch,
) -> None:
    """A missing image is refused before any run, pull, or build is attempted."""

    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        if list(command[1:]) == ["image", "exists", "missing-image"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        raise AssertionError(f"unexpected engine command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(
        container_engine, "detect_engines", lambda: [container_engine.ContainerEngine("podman")]
    )

    with pytest.raises(RunExecutionError) as raised:
        with container_engine.managed_runtime("missing-image"):
            pass

    assert "no usable container engine" in raised.value.message
    # The local existence check is the only engine command ever issued: the
    # managed path never builds, pulls, or starts a missing image.
    assert commands == [["podman", "image", "exists", "missing-image"]]


def test_a_down_podman_is_not_reported_as_a_missing_image(monkeypatch) -> None:
    """A podman connection failure is an unusable engine, not a missing image."""

    def fake_run(command, **_kwargs):
        if list(command[1:]) == ["image", "exists", "some-image"]:
            return SimpleNamespace(
                returncode=125,
                stdout="",
                stderr="Error: unable to connect to Podman socket: "
                "unix:///run/user/1000/podman/podman.sock: no such file or directory\n",
            )
        raise AssertionError(f"unexpected engine command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    engine = container_engine.ContainerEngine("podman")

    with pytest.raises(RunExecutionError) as raised:
        container_engine._image_available(engine, "some-image")

    assert "podman is installed but not usable" in raised.value.message
    assert any("unable to connect" in line for line in raised.value.detail)
    assert any("--address" in step for step in raised.value.next_steps)


def test_managed_runtime_requires_openssl_instead_of_falling_back(
    monkeypatch,
) -> None:
    """Without openssl the managed path errors; there is no cleartext fallback."""

    monkeypatch.setattr(
        container_engine, "_generate_tls_material", lambda directory: None
    )
    monkeypatch.setattr(
        container_engine, "detect_engines", lambda: [container_engine.ContainerEngine("podman")]
    )

    def fake_run(command, **_kwargs):
        if list(command[1:]) == ["image", "exists", "some-image"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        raise AssertionError(f"unexpected engine command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    with pytest.raises(RunExecutionError) as raised:
        with container_engine.managed_runtime("some-image"):
            pass

    assert "openssl is required" in raised.value.message


def test_a_non_linux_host_fails_fast_instead_of_guessing_the_group_mapping(
    monkeypatch,
) -> None:
    """VM-backed engines present mounts with ownership we cannot map.

    Docker Desktop and podman machine run the engine inside a VM that
    presents bind mounts with its own ownership (typically root:root), so
    the host-side primary-group grant cannot match and the runtime would
    die reading a 0640 key the old 0644 mode let it read. The managed run
    refuses up front instead of guessing a mapping.
    """

    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout="container-id", stderr="")

    monkeypatch.setattr(container_engine.sys, "platform", "darwin")
    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(
        container_engine, "detect_engines", lambda: [container_engine.ContainerEngine("podman")]
    )

    with pytest.raises(RunExecutionError) as raised:
        with container_engine.managed_runtime("some-image"):
            pass

    assert "requires a Linux container engine" in raised.value.message
    assert any("--address" in step for step in raised.value.next_steps)
    # The refusal happens before any engine command: no container, no probe.
    assert commands == []


def test_published_runtime_never_pulls_and_never_uses_the_host_network(monkeypatch) -> None:
    """The managed run command pins the pull policy and avoids host networking."""

    from syntara_plugin.sdk.container_engine import _published_runtime

    material = _fake_material()
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        if command[1:3] == ["container", "inspect"]:
            return _mapping_response()
        commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout="container-id", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    runtime = _published_runtime(
        container_engine.ContainerEngine("podman"), "some-image", "a-name", material
    )

    assert runtime.address.startswith("127.0.0.1:")
    assert runtime.tls is not None
    run_command = next(command for command in commands if command[1] == "run")
    assert "--pull=never" in run_command
    assert "--network" not in run_command
    # No --rm: the container must survive its own exit so the liveness probe
    # can read its status and log, and the finally-block removal stays the
    # single cleanup path.
    assert "--rm" not in run_command


@pytest.mark.parametrize("engine_name", ["podman", "docker"])
def test_engine_assigns_and_reports_the_published_loopback_port(monkeypatch, engine_name) -> None:
    commands = []

    def fake_run(command, **kwargs):
        commands.append((list(command), kwargs))
        if command[1] == "run":
            return SimpleNamespace(returncode=0, stdout="container-id", stderr="")
        assert command == [
            engine_name,
            "container",
            "inspect",
            "--format",
            "{{json .NetworkSettings.Ports}}",
            "a-name",
        ]
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps({"50051/tcp": [{"HostIp": "127.0.0.1", "HostPort": "43123"}]}),
            stderr="",
        )

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(
        container_engine, "_free_port", lambda: pytest.fail("engine must assign the port")
    )
    # The managed run resolves its key group before starting, which is not
    # what this test exercises.
    monkeypatch.setattr(container_engine, "_engine_server_key_group", lambda engine: "0")
    runtime = container_engine._published_runtime(
        container_engine.ContainerEngine(engine_name), "image", "a-name", _fake_material()
    )

    assert runtime.address == "127.0.0.1:43123"
    run_command = commands[0][0]
    assert run_command[run_command.index("--publish") + 1] == "127.0.0.1::50051"
    assert commands[1][1]["timeout"] == container_engine._INSPECT_TIMEOUT_SECONDS


def test_macos_podman_probe_uses_the_internal_network_tunnel(monkeypatch, tmp_path) -> None:
    """Podman Desktop probes stay isolated and reach the workload through its VM."""

    from syntara_plugin.sdk.container_engine import _published_runtime, _TlsMaterial

    material = _TlsMaterial(
        client_ca=tmp_path / "ca.crt",
        client_certificate=tmp_path / "client.crt",
        client_key=tmp_path / "client.key",
        server_certificate=tmp_path / "server.crt",
        server_key=tmp_path / "server.key",
    )
    commands: list[list[str]] = []
    tunnel = object()

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout="container-id", stderr="")

    monkeypatch.setattr(container_engine.sys, "platform", "darwin")
    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(container_engine, "_free_port", lambda: 45678)
    monkeypatch.setattr(
        container_engine, "_podman_container_address", lambda name, network: "10.89.0.2"
    )
    monkeypatch.setattr(
        container_engine,
        "_start_podman_machine_tunnel",
        lambda port, address, tls: tunnel,
    )

    runtime = _published_runtime(
        container_engine.ContainerEngine("podman"),
        "some-image",
        "a-name",
        material,
        probe_network="syntara-probe-a-name",
        probe_only=True,
    )

    run_command = next(command for command in commands if command[1] == "run")
    assert "--publish" not in run_command
    assert run_command[run_command.index("--network") + 1] == "syntara-probe-a-name"
    assert runtime.address == "127.0.0.1:45678"
    assert runtime.tunnel_process is tunnel


def test_liveness_probe_raises_with_exit_status_and_logs(monkeypatch, capsys) -> None:
    """A dead container fails fast with its exit code and log tail."""

    def fake_run(command, **_kwargs):
        arguments = list(command)
        if "inspect" in arguments:
            return SimpleNamespace(returncode=0, stdout="false 1\n", stderr="")
        if "logs" in arguments:
            return SimpleNamespace(returncode=0, stdout="workload startup failed\n", stderr="")
        raise AssertionError(f"unexpected engine command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    engine = container_engine.ContainerEngine("podman")

    probe = container_engine._container_liveness(engine, "syntara-run-x", "some-image")

    with pytest.raises(RunExecutionError) as raised:
        probe()

    assert "exited with status 1" in raised.value.message
    assert raised.value.failure_code.value == "UPSTREAM_TRANSIENT"
    assert raised.value.outcome == "not_started"
    assert any("workload startup failed" in line for line in raised.value.detail)
    assert any("--mode source" in step for step in raised.value.next_steps)
    import argparse
    import json

    from syntara_plugin.sdk.cli import _print_run_error

    _print_run_error(raised.value, argparse.Namespace(json=True))
    payload = json.loads(capsys.readouterr().out)
    assert payload["errorResult"] is None
    assert payload["containerFailure"]["code"] == "UPSTREAM_TRANSIENT"
    assert payload["containerFailure"]["outcome"] == "not_started"


def test_liveness_probe_scrubs_secrets_before_truncating_log_lines(monkeypatch) -> None:
    """A credential a dying workload printed cannot survive as a fragment.

    Redaction must run on the full log line, before the bounded-length cut:
    truncating first could leave the head of a secret recognizable.
    """

    secret = "tok-abcdef123456"
    padding = "x" * (container_engine._LOG_LINE_LENGTH + 100)

    def fake_run(command, **_kwargs):
        arguments = list(command)
        if "inspect" in arguments:
            return SimpleNamespace(returncode=0, stdout="false 1\n", stderr="")
        if "logs" in arguments:
            return SimpleNamespace(
                returncode=0, stdout=f"startup failed: {secret} {padding}\n", stderr=""
            )
        raise AssertionError(f"unexpected engine command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    engine = container_engine.ContainerEngine("podman")

    def scrub(text: str) -> str:
        return text.replace(secret, "***")

    probe = container_engine._container_liveness(
        engine, "syntara-run-x", "some-image", scrub
    )

    with pytest.raises(RunExecutionError) as raised:
        probe()

    log_lines = [line for line in raised.value.detail if "startup failed" in line]
    assert log_lines, raised.value.detail
    joined = "\n".join(log_lines)
    assert secret not in joined
    assert "startup failed: ***" in joined
    assert all(len(line) <= container_engine._LOG_LINE_LENGTH for line in log_lines)


def test_liveness_probe_stays_quiet_while_the_container_runs(monkeypatch) -> None:
    """A running container never trips the probe."""

    def fake_run(command, **_kwargs):
        return SimpleNamespace(returncode=0, stdout="true 0\n", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    engine = container_engine.ContainerEngine("podman")

    probe = container_engine._container_liveness(engine, "syntara-run-x", "some-image")

    probe()


def test_managed_runtime_attaches_the_liveness_probe(monkeypatch, tmp_path) -> None:
    """The managed runtime carries a probe wired to its own container."""

    from syntara_plugin.sdk.container_engine import _TlsMaterial

    material = _TlsMaterial(
        client_ca=tmp_path / "ca.crt",
        client_certificate=tmp_path / "client.crt",
        client_key=tmp_path / "client.key",
        server_certificate=tmp_path / "server.crt",
        server_key=tmp_path / "server.key",
    )
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        if command[1:3] == ["container", "inspect"]:
            return _mapping_response()
        commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout="true 0\n", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(
        container_engine, "detect_engine", lambda: container_engine.ContainerEngine("podman")
    )
    monkeypatch.setattr(
        container_engine, "_image_available", lambda engine, image: True
    )
    monkeypatch.setattr(
        container_engine, "_generate_tls_material", lambda directory: material
    )

    with container_engine.managed_runtime("some-image") as runtime:
        assert runtime.liveness is not None
        runtime.liveness()
        run_command = next(command for command in commands if command[1] == "run")
        name = run_command[run_command.index("--name") + 1]
        assert name.startswith("syntara-run-")

    assert commands[-1][:3] == ["podman", "rm", "--force"]


def test_managed_runtime_mounts_selected_resolved_revision(monkeypatch, tmp_path: Path) -> None:
    from syntara_plugin.sdk.container_engine import _TlsMaterial

    material = _TlsMaterial(
        client_ca=tmp_path / "ca.crt", client_certificate=tmp_path / "client.crt",
        client_key=tmp_path / "client.key", server_certificate=tmp_path / "server.crt",
        server_key=tmp_path / "server.key",
    )
    revision = "sha256:" + "a" * 64
    target = RunTarget(
        "identity", "Action", "example:Echo", "echo", {},
        {"input": revision, "output": revision},
        workload_image="image",
        workload_id="python",
        step_revision_id=revision,
    )
    mounted: list[Path] = []

    def fake_run(command, **_kwargs):
        if command[1:3] == ["container", "inspect"]:
            return _mapping_response()
        if command[1] == "run":
            volume = next(value for value in command if ":/run/syntara/resolved.json:" in value)
            path = Path(volume.split(":", 1)[0])
            mounted.append(path)
            assert json.loads(path.read_text(encoding="utf-8")) == {"bindings": [{
                "stepRevisionId": revision, "stepIdentity": "identity", "runtimeKind": "custom-runner",
                "entryPoint": "example:Echo", "abi": "syntara.container/v1alpha1",
                "schemaDigests": {"input": revision, "output": revision},
            }]}
            assert volume.endswith(":ro,Z")
            assert "SYNTARA_RESOLVED_EXECUTION=/run/syntara/resolved.json" in command
        return SimpleNamespace(returncode=0, stdout="true 0\n", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(container_engine, "_select_engine", lambda image: container_engine.ContainerEngine("podman"))
    monkeypatch.setattr(container_engine, "_generate_tls_material", lambda directory: material)
    with container_engine.managed_runtime("image", target):
        assert mounted[0].exists()
    assert not mounted[0].exists()


@pytest.mark.parametrize("method", ["write_text", "chmod"])
def test_resolved_execution_file_failure_is_safe(monkeypatch, method: str) -> None:
    target = RunTarget(
        "identity", "Action", "example:Echo", "echo", {},
        {"input": "revision", "output": "revision"}, "image", "revision",
    )
    removed: list[str] = []
    original = getattr(Path, method)

    def fail_resolved(path, *args, **kwargs):
        if path.name == "resolved.json":
            raise OSError("private filesystem detail")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, method, fail_resolved)
    monkeypatch.setattr(container_engine, "_select_engine", lambda image: container_engine.ContainerEngine("podman"))
    monkeypatch.setattr(container_engine, "_generate_tls_material", lambda directory: object())
    monkeypatch.setattr(container_engine, "_remove_container", lambda engine, name: removed.append(name))
    monkeypatch.setattr(
        container_engine, "_published_runtime",
        lambda *args: pytest.fail("container should not start"),
    )

    entered_runtime = False
    with pytest.raises(RunExecutionError) as raised:
        with container_engine.managed_runtime("image", target):
            entered_runtime = True

    assert not entered_runtime
    assert "resolved execution data" in raised.value.message
    assert "private filesystem detail" not in str(raised.value)
    assert len(removed) == 1


def test_a_startup_failure_still_removes_the_container(monkeypatch) -> None:
    """A failure between container creation and yield must not leak the container."""

    removed: list[str] = []
    monkeypatch.setattr(
        container_engine,
        "_generate_tls_material",
        lambda directory: SimpleNamespace(
            client_ca=None, client_certificate=None, client_key=None,
            server_certificate=None, server_key=None,
        ),
    )
    monkeypatch.setattr(
        container_engine, "detect_engines", lambda: [container_engine.ContainerEngine("podman")]
    )
    monkeypatch.setattr(container_engine, "_image_available", lambda engine, image: True)
    monkeypatch.setattr(
        container_engine.subprocess,
        "run",
        lambda command, **_kwargs: _mapping_response(),
    )
    monkeypatch.setattr(
        container_engine,
        "_container_liveness",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("probe construction failed")),
    )
    monkeypatch.setattr(
        container_engine, "_remove_container", lambda engine, name: removed.append(name)
    )

    with pytest.raises(RuntimeError):
        with container_engine.managed_runtime("some-image"):
            pass

    assert len(removed) == 1


def test_docker_missing_image_is_not_reported_as_an_unusable_engine(
    monkeypatch,
) -> None:
    """Docker's ordinary missing-image response mentions the daemon; classify it."""

    engine = container_engine.ContainerEngine("docker")

    def fake_run(command, **_kwargs):
        if command[1:3] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="Error response from daemon: No such image: missing-image:latest",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    assert container_engine._image_available(engine, "missing-image") is False


def test_docker_connection_failure_is_reported_as_an_unusable_engine(
    monkeypatch,
) -> None:
    engine = container_engine.ContainerEngine("docker")

    def fake_run(command, **_kwargs):
        if command[1:3] == ["image", "inspect"]:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr="Cannot connect to the Docker daemon at unix:///var/run/docker.sock",
            )
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    with pytest.raises(RunExecutionError) as raised:
        container_engine._image_available(engine, "any-image")

    assert "not usable" in raised.value.message


def test_mounted_tls_material_is_relabelled_for_both_engines(monkeypatch) -> None:
    """Both podman and docker mounts carry the SELinux relabel flag."""

    material = _fake_material()
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        if command[1:3] == ["container", "inspect"]:
            return _mapping_response()
        commands.append(list(command))
        return SimpleNamespace(returncode=0, stdout="container-id", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    for command_name in ("podman", "docker"):
        commands.clear()
        container_engine._published_runtime(
            container_engine.ContainerEngine(command_name), "some-image", "a-name", material
        )
        run_command = next(command for command in commands if command[1] == "run")
        volumes = [part for part in run_command if ":/run/secrets/" in str(part)]
        assert volumes, command_name
        for volume in volumes:
            assert volume.endswith(":ro,Z"), (command_name, volume)


def test_published_runtime_grants_the_container_only_a_restricted_group(
    monkeypatch,
) -> None:
    """The managed run delivers the server key through one supplemental group.

    Rootless engines present the invoking user's primary group as container
    gid 0; rootful engines that keep the host's group semantics map it
    unchanged, and a remapped rootful engine is refused before the run. An
    unmapped id would make the engine refuse to start the container at all,
    so exactly one id is granted per mode. The flag applies to whatever user
    the selected image declares, so no runtime-identity resolution is needed.
    """

    material = _fake_material()
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        if command[1:3] == ["container", "inspect"]:
            return _mapping_response()
        return SimpleNamespace(returncode=0, stdout="container-id", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    for group, expected in (("0", {"0"}), (str(os.getgid()), {str(os.getgid())})):
        monkeypatch.setattr(
            container_engine,
            "_engine_server_key_group",
            lambda engine, group=group: group,
        )
        for command_name in ("podman", "docker"):
            commands.clear()
            container_engine._published_runtime(
                container_engine.ContainerEngine(command_name), "some-image", "a-name", material
            )
            run_command = next(command for command in commands if command[1] == "run")
            granted = {
                run_command[index + 1]
                for index, argument in enumerate(run_command)
                if argument == "--group-add"
            }
            assert granted == expected, (command_name, group, sorted(granted))


def test_published_runtime_refuses_a_remapped_rootful_engine(monkeypatch) -> None:
    """A rootful docker remapped through user namespaces gets no key.

    The remapping translates container group ids into subordinate ranges, so
    the granted host group never reaches the container and its runtime could
    not read the 0640 server key: the run fails fast with the remediation
    instead of starting a container that dies at startup.
    """

    material = _fake_material()
    commands: list[list[str]] = []

    def fake_run(command, **_kwargs):
        commands.append(list(command))
        if command[1] == "info":
            return SimpleNamespace(
                returncode=0,
                stdout="[name=seccomp,profile=builtin name=userns]\n",
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="container-id", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    with pytest.raises(RunExecutionError) as raised:
        container_engine._published_runtime(
            container_engine.ContainerEngine("docker"), "some-image", "a-name", material
        )

    assert "user namespaces" in raised.value.message
    assert "userns-remap" in raised.value.message
    assert not any(command[1] == "run" for command in commands), (
        "the container must not start when the engine remaps group ids"
    )


@pytest.mark.parametrize(
    ("answers", "expected"),
    [
        ({"podman": "true\n", "docker": "[name=seccomp,profile=builtin name=rootless]\n"}, "0"),
        ({"podman": "false\n", "docker": "[name=seccomp,profile=builtin]\n"}, str(os.getgid())),
    ],
)
def test_server_key_group_reads_the_engine_answer(
    monkeypatch, answers: dict[str, str], expected: str
) -> None:
    """Podman answers a boolean; docker names rootless among its options."""

    def fake_run(command, **_kwargs):
        if list(command[:3]) == [command[0], "info", "--format"]:
            return SimpleNamespace(returncode=0, stdout=answers[command[0]], stderr="")
        raise AssertionError(f"unexpected engine command: {command}")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    assert (
        container_engine._engine_server_key_group(container_engine.ContainerEngine("podman"))
        == expected
    )
    assert (
        container_engine._engine_server_key_group(container_engine.ContainerEngine("docker"))
        == expected
    )


def test_server_key_group_fails_fast_when_the_engine_cannot_answer(monkeypatch) -> None:
    """A stumped engine is an error with guidance, never a guessed mapping."""

    monkeypatch.setattr(
        container_engine.subprocess,
        "run",
        lambda command, **_kwargs: SimpleNamespace(
            returncode=1, stdout="", stderr="engine exploded"
        ),
    )
    with pytest.raises(RunExecutionError) as raised:
        container_engine._engine_server_key_group(container_engine.ContainerEngine("podman"))

    assert "could not determine whether podman runs rootless" in raised.value.message


def test_engine_fallback_tries_docker_when_podman_is_unusable(monkeypatch) -> None:
    """A stopped podman machine falls back to a working docker daemon."""

    from syntara_plugin.sdk import container_engine as ce

    def fake_run(command, **_kwargs):
        command = list(command)
        if command == ["podman", "image", "exists", "an-image"]:
            return SimpleNamespace(
                returncode=125, stdout="", stderr="Error: unable to connect to Podman socket"
            )
        if command[:3] == ["docker", "image", "inspect"]:
            return SimpleNamespace(returncode=0, stdout="[]", stderr="")
        if command[:2] == ["docker", "run"]:
            return SimpleNamespace(returncode=0, stdout="container-id", stderr="")
        if command[:2] == ["docker", "rm"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if command[:2] == ["docker", "inspect"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="no such object")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(
        ce, "detect_engines", lambda: [ce.ContainerEngine("podman"), ce.ContainerEngine("docker")]
    )
    monkeypatch.setattr(ce.subprocess, "run", fake_run)
    monkeypatch.setattr(ce, "_generate_tls_material", lambda directory: _fake_material())

    engine = ce._select_engine("an-image")
    assert engine.command == "docker"


def test_engine_failure_lists_every_candidate(monkeypatch) -> None:
    """When no engine works, one error says what happened to each."""

    from syntara_plugin.sdk import container_engine as ce

    monkeypatch.setattr(
        ce, "detect_engines", lambda: [ce.ContainerEngine("podman"), ce.ContainerEngine("docker")]
    )
    monkeypatch.setattr(
        ce.subprocess,
        "run",
        lambda command, **_k: SimpleNamespace(
            returncode=1, stdout="", stderr="no such image"
        ),
    )

    with pytest.raises(RunExecutionError) as raised:
        ce._select_engine("an-image")

    assert "no usable container engine" in raised.value.message
    assert "podman:" in raised.value.detail[0]
    assert "docker:" in raised.value.detail[1]


def test_docker_permission_denied_is_an_unusable_engine(monkeypatch) -> None:
    """A socket permission failure is classified as unusable, not missing."""

    from syntara_plugin.sdk import container_engine as ce

    monkeypatch.setattr(ce, "detect_engines", lambda: [ce.ContainerEngine("docker")])
    monkeypatch.setattr(
        ce.subprocess,
        "run",
        lambda command, **_k: SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="permission denied while trying to connect to the docker API",
        ),
    )

    with pytest.raises(RunExecutionError) as raised:
        ce._select_engine("an-image")

    assert "docker:" in raised.value.detail[0]


def test_removal_failure_warns_only_when_the_container_remains(monkeypatch, capsys) -> None:
    """A genuine rm failure warns with the cleanup command; not-found stays silent."""

    from syntara_plugin.sdk import container_engine as ce

    engine = ce.ContainerEngine("podman")

    def fake_run(command, **_kwargs):
        command = list(command)
        if command[:3] == ["podman", "rm", "--force"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="in use")
        if command[:2] == ["podman", "inspect"]:
            # First probe (existence): still there.
            return SimpleNamespace(returncode=0, stdout="false\n", stderr="")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(ce.subprocess, "run", fake_run)

    ce._remove_container(engine, "leftover")
    captured = capsys.readouterr()
    assert "warning: could not remove the managed container leftover" in captured.err
    assert "podman rm -f leftover" in captured.err

    # When the container is gone after the failed rm, no warning.
    def gone_run(command, **_kwargs):
        command = list(command)
        if command[:3] == ["podman", "rm", "--force"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="no such container")
        if command[:2] == ["podman", "inspect"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="no such object")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(ce.subprocess, "run", gone_run)
    ce._remove_container(engine, "gone")
    assert capsys.readouterr().err == ""


def _mapping_response(port: int = 43123):
    return SimpleNamespace(
        returncode=0,
        stdout=json.dumps({"50051/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(port)}]}),
        stderr="",
    )


def _fake_material():
    from syntara_plugin.sdk.container_engine import _TlsMaterial

    return _TlsMaterial(
        client_ca=Path("/tmp/x-ca.crt"),
        client_certificate=Path("/tmp/x-client.crt"),
        client_key=Path("/tmp/x-client.key"),
        server_certificate=Path("/tmp/x-server.crt"),
        server_key=Path("/tmp/x-server.key"),
    )


def test_sigterm_runs_the_cleanup(monkeypatch) -> None:
    """SIGTERM inside the managed block unwinds through the removal."""

    import os
    import signal
    import threading
    import time

    from syntara_plugin.sdk import container_engine as ce

    removed: list[str] = []
    monkeypatch.setattr(ce, "detect_engines", lambda: [ce.ContainerEngine("podman")])
    monkeypatch.setattr(ce, "_image_available", lambda engine, image: True)
    monkeypatch.setattr(ce, "_generate_tls_material", lambda directory: _fake_material())
    monkeypatch.setattr(
        ce.subprocess,
        "run",
        lambda command, **_k: _mapping_response(),
    )
    monkeypatch.setattr(
        ce, "_container_liveness", lambda *a, **k: (lambda: None)
    )
    monkeypatch.setattr(ce, "_remove_container", lambda engine, name: removed.append(name))
    managed = ce.managed_runtime("an-image")
    managed.__enter__()

    def send_sigterm() -> None:
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGTERM)

    thread = threading.Thread(target=send_sigterm, daemon=True)
    thread.start()
    try:
        with pytest.raises(SystemExit):
            time.sleep(2)  # the SIGTERM handler raises SystemExit in this thread
    finally:
        managed.__exit__(None, None, None)
    assert len(removed) == 1


def test_managed_runtime_mounts_nothing_without_credentials(monkeypatch, tmp_path: Path) -> None:
    from syntara_plugin.sdk.container_engine import _TlsMaterial

    material = _TlsMaterial(
        client_ca=tmp_path / "ca.crt", client_certificate=tmp_path / "client.crt",
        client_key=tmp_path / "client.key", server_certificate=tmp_path / "server.crt",
        server_key=tmp_path / "server.key",
    )
    seen: list[list[str]] = []

    def fake_run(command, **_kwargs):
        if command[1:3] == ["container", "inspect"]:
            return _mapping_response()
        if command[1] == "run":
            seen.append(list(command))
        return SimpleNamespace(returncode=0, stdout="true 0\n", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    monkeypatch.setattr(
        container_engine, "_select_engine", lambda image: container_engine.ContainerEngine("podman")
    )
    monkeypatch.setattr(container_engine, "_generate_tls_material", lambda directory: material)
    with container_engine.managed_runtime("image"):
        pass

    assert not [value for value in seen[0] if "/var/run/syntara/secrets" in value]


_CONFIG_HEX = "a" * 64


@pytest.mark.parametrize("printed_id", [_CONFIG_HEX, f"sha256:{_CONFIG_HEX}"])
def test_loaded_image_verification_accepts_both_image_id_forms(
    monkeypatch, printed_id: str
) -> None:
    # Podman prints `{{.Id}}` as bare hex; the OCI config digest is prefixed.
    def fake_run(command, **_):
        assert command[:4] == ["podman", "image", "inspect", "--format"]
        return SimpleNamespace(returncode=0, stdout=f"{printed_id}\n", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)

    container_engine._verify_loaded_image("localhost/loaded:tag", f"sha256:{_CONFIG_HEX}")


@pytest.mark.parametrize(
    ("returncode", "printed_id"),
    [(0, "b" * 64), (0, f"sha256:{'b' * 64}"), (0, ""), (125, _CONFIG_HEX)],
)
def test_loaded_image_verification_rejects_a_different_or_failed_inspect(
    monkeypatch, returncode: int, printed_id: str
) -> None:
    monkeypatch.setattr(
        container_engine.subprocess,
        "run",
        lambda *_, **__: SimpleNamespace(returncode=returncode, stdout=printed_id, stderr=""),
    )

    with pytest.raises(RunExecutionError, match="does not match the selected OCI archive"):
        container_engine._verify_loaded_image("localhost/loaded:tag", f"sha256:{_CONFIG_HEX}")


@pytest.mark.parametrize(
    "ports",
    [
        None,
        {},
        {"50051/tcp": None},
        {"50051/tcp": []},
        {"50051/tcp": [{"HostIp": "0.0.0.0", "HostPort": "1234"}]},
        {"50051/tcp": [{"HostIp": "::1", "HostPort": "1234"}]},
        {"50051/tcp": [{"HostIp": "127.0.0.1", "HostPort": "0"}]},
        {"50051/tcp": [{"HostIp": "127.0.0.1", "HostPort": "65536"}]},
        {"50051/tcp": [{"HostIp": "127.0.0.1", "HostPort": "１２３"}]},
        {"50051/tcp": [{"HostIp": "127.0.0.1", "HostPort": 1234}]},
        {"50051/tcp": [{"HostIp": "127.0.0.1", "HostPort": "1234"}] * 2},
    ],
)
def test_invalid_port_mapping_fails_closed_and_cleans_up(monkeypatch, ports) -> None:
    removed = []
    monkeypatch.setattr(
        container_engine, "_select_engine", lambda image: container_engine.ContainerEngine("podman")
    )
    monkeypatch.setattr(
        container_engine, "_generate_tls_material", lambda directory: _fake_material()
    )
    monkeypatch.setattr(
        container_engine, "_remove_container", lambda engine, name: removed.append(name)
    )

    def fake_run(command, **kwargs):
        if command[1:3] == ["container", "inspect"]:
            return SimpleNamespace(returncode=0, stdout=json.dumps(ports), stderr="private detail")
        if command[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="true 0", stderr="")
        return SimpleNamespace(returncode=0, stdout="container-id", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    runtime = container_engine.managed_runtime("image")
    with pytest.raises(RunExecutionError, match="loopback port") as raised:
        with runtime:
            pass
    assert "private detail" not in str(raised.value)
    assert len(removed) == 1


@pytest.mark.parametrize("failure", ["malformed", "failed", "timeout", "oserror"])
def test_inspect_failure_is_safe_and_cleans_up(monkeypatch, failure) -> None:
    removed = []
    monkeypatch.setattr(
        container_engine, "_select_engine", lambda image: container_engine.ContainerEngine("docker")
    )
    monkeypatch.setattr(
        container_engine, "_generate_tls_material", lambda directory: _fake_material()
    )
    monkeypatch.setattr(
        container_engine, "_remove_container", lambda engine, name: removed.append(name)
    )

    def fake_run(command, **kwargs):
        if command[1:3] == ["container", "inspect"]:
            if failure == "timeout":
                raise container_engine.subprocess.TimeoutExpired(command, 30)
            if failure == "oserror":
                raise OSError("private detail")
            return SimpleNamespace(
                returncode=1 if failure == "failed" else 0,
                stdout="private detail",
                stderr="private detail",
            )
        return SimpleNamespace(returncode=0, stdout="true 0", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    runtime = container_engine.managed_runtime("image")
    with pytest.raises(RunExecutionError, match="loopback port") as raised:
        with runtime:
            pass
    assert "private detail" not in str(raised.value)
    assert len(removed) == 1


def test_missing_mapping_from_exited_container_preserves_scrubbed_logs(monkeypatch) -> None:
    removed = []
    monkeypatch.setattr(
        container_engine, "_select_engine", lambda image: container_engine.ContainerEngine("podman")
    )
    monkeypatch.setattr(
        container_engine, "_generate_tls_material", lambda directory: _fake_material()
    )
    monkeypatch.setattr(
        container_engine, "_remove_container", lambda engine, name: removed.append(name)
    )

    def fake_run(command, **kwargs):
        if command[1:3] == ["container", "inspect"]:
            return SimpleNamespace(returncode=0, stdout='{"50051/tcp": null}', stderr="")
        if command[1] == "inspect":
            return SimpleNamespace(returncode=0, stdout="false 42", stderr="")
        if command[1] == "logs":
            return SimpleNamespace(returncode=0, stdout="failure: secret-token", stderr="")
        return SimpleNamespace(returncode=0, stdout="id", stderr="")

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    runtime = container_engine.managed_runtime(
        "image", scrub=lambda s: s.replace("secret-token", "***")
    )
    with pytest.raises(RunExecutionError, match="exited with status 42") as raised:
        with runtime:
            pass
    assert "failure: ***" in raised.value.detail
    assert "secret-token" not in str(raised.value.detail)
    assert len(removed) == 1


def test_concurrent_runs_inspect_their_own_assigned_ports(monkeypatch) -> None:
    from concurrent.futures import ThreadPoolExecutor

    barrier = __import__("threading").Barrier(8)

    def fake_run(command, **kwargs):
        if command[1] == "run":
            barrier.wait(timeout=5)
            return SimpleNamespace(returncode=0, stdout="id", stderr="")
        name = command[-1]
        return _mapping_response(43000 + int(name.removeprefix("run-")))

    monkeypatch.setattr(container_engine.subprocess, "run", fake_run)
    # The managed run resolves its key group before starting, which is not
    # what this test exercises.
    monkeypatch.setattr(container_engine, "_engine_server_key_group", lambda engine: "0")

    def start(index):
        return container_engine._published_runtime(
            container_engine.ContainerEngine("podman"), "image", f"run-{index}", _fake_material()
        ).address

    with ThreadPoolExecutor(max_workers=8) as pool:
        addresses = list(pool.map(start, range(8)))
    assert addresses == [f"127.0.0.1:{43000 + i}" for i in range(8)]
