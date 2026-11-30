from __future__ import annotations

import json
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import pytest
from contracts.helpers import step_document, target_metadata
from syntara_plugin.contracts import (
    build_validator,
    canonical_json_digest,
    load_bundle,
    registration_manifest,
    validate_document,
    validate_plugin_descriptor_semantics,
    validate_registration_manifest,
)
from syntara_plugin.sdk import (
    BuildRequest,
    CompilationError,
    Plugin,
    Target,
    build_plugin_artifact,
    compile_model,
    compile_workspace,
    read_plugin_artifact_archive,
    write_plugin_artifact_archive,
)
from syntara_plugin.sdk.authoring import _sdk_semver

DIGEST = "quay.io/acme/issue-tools@sha256:" + "a" * 64


@pytest.mark.parametrize(
    ("python_version", "semver"),
    [
        ("1.2.3", "1.2.3"),
        ("1.2.3a4", "1.2.3-alpha.4"),
        ("1.2.3b4", "1.2.3-beta.4"),
        ("1.2.3rc4", "1.2.3-rc.4"),
    ],
)
def test_sdk_version_is_compiled_as_semver(python_version: str, semver: str) -> None:
    assert _sdk_semver(python_version) == semver


def test_sdk_version_rejects_non_semver_compatible_python_metadata() -> None:
    with pytest.raises(RuntimeError, match="must be a three-part release"):
        _sdk_semver("1.2.3.post1")


def _plugin(target: str = "steps/create-issue/manifest.yaml") -> dict[str, object]:
    return {
        "apiVersion": "syntara.io/v1alpha1",
        "kind": "Plugin",
        "metadata": {
            "namespace": "acme",
            "name": "issue-tools",
            "version": "0.1.0",
            "displayName": "Issue tools",
            "description": "Creates GitHub issues.",
        },
        "spec": {
            "documentation": {"path": "docs/README.md"},
            "workloads": {"plugin-workload": {"image": "plugin-workload"}},
            "targets": [target],
        },
    }


def _action(source: dict[str, object]) -> dict[str, object]:
    return step_document(
        "Action",
        target_metadata("create-issue", "Create issue", "Creates one issue."),
        {
            "runtime": {
                "kind": "custom-runner",
                "entryPoint": "issue_tools.actions:CreateIssue",
            },
            "input": source,
            "output": {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}},
        },
    )


def _control() -> dict[str, object]:
    return step_document(
        "Control",
        target_metadata("invoke-deploy", "Invoke deploy", "Invokes a deployment workflow."),
        {
            "invocation": {"kind": "workflow-invocation", "workflow": "acme.issue-tools.deploy"},
            "runtime": {
                "kind": "custom-runner",
                "entryPoint": "issue_tools.controls:InvokeDeploy",
            },
            "input": {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}},
            "output": {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}},
        },
    )


def _trigger() -> dict[str, object]:
    return step_document(
        "Trigger",
        target_metadata("issue-opened", "Issue opened", "Receives issue-opened events."),
        {
            "driver": "webhook.v1",
            "runtime": {"kind": "platform-runner", "implementation": "syntara.webhook.event@1.0.0"},
            "configuration": {
                "kind": "inline",
                "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "properties": {"secret": {"type": "string"}}},
            },
            "input": {
                "kind": "inline",
                "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "properties": {"event": {"type": "string"}}},
            },
            "output": {
                "kind": "inline",
                "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "properties": {"runId": {"type": "string"}}},
            },
        },
    )


def _typed_plugin(document: dict[str, object]) -> Plugin:
    return Plugin(document, assets={"docs/README.md": b"# Issue tools\n"})


def test_compile_reports_an_unavailable_sdk_distribution(monkeypatch) -> None:
    def unavailable(_: str) -> str:
        raise PackageNotFoundError

    monkeypatch.setattr("syntara_plugin.sdk.authoring.version", unavailable)
    plugin = _typed_plugin(_plugin())
    targets = [
        Target(
            "steps/create-issue/manifest.yaml",
            _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}),
        )
    ]

    with pytest.raises(CompilationError) as error:
        compile_model(
            plugin,
            targets,
            image_bindings={"plugin-workload": DIGEST},
        )

    assert {diagnostic.code for diagnostic in error.value.diagnostics} == {
        "SDK_VERSION_UNAVAILABLE"
    }


def test_compile_reports_a_non_semver_sdk_distribution(monkeypatch) -> None:
    monkeypatch.setattr("syntara_plugin.sdk.authoring.version", lambda _: "0.1.0a1.dev3")

    with pytest.raises(CompilationError) as error:
        compile_model(
            _typed_plugin(_plugin()),
            [
                Target(
                    "steps/create-issue/manifest.yaml",
                    _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}),
                )
            ],
            image_bindings={"plugin-workload": DIGEST},
        )

    assert {diagnostic.code for diagnostic in error.value.diagnostics} == {"SDK_VERSION_INVALID"}


def _integration() -> dict[str, object]:
    return {
        "apiVersion": "syntara.io/v1alpha1",
        "kind": "IntegrationType",
        "metadata": {
            "name": "github-connection",
            "displayName": "GitHub connection",
            "description": "Connects a GitHub account or server.",
        },
        "spec": {
            "id": "acme.issue-tools.github-connection",
            "endpointKinds": ["github-cloud", "github-enterprise"],
            "credentialTypes": ["acme.issue-tools.github-token"],
            "configuration": {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}},
        },
    }


def _credential_recipe(
    *, integration_type: str = "acme.issue-tools.github-connection"
) -> dict[str, object]:
    return {
        "apiVersion": "syntara.io/v1alpha1",
        "kind": "CredentialRecipe",
        "metadata": {
            "name": "github-token",
            "displayName": "GitHub token",
            "description": "A GitHub service token.",
        },
        "spec": {
            "id": "acme.issue-tools.github-token",
            "integrationType": integration_type,
            "credentialSchema": {
                "kind": "inline",
                "value": {"$schema": "https://json-schema.org/draft/2020-12/schema",
                    "type": "object",
                    "additionalProperties": False,
                    "required": ["token"],
                    "properties": {"token": {"type": "string"}},
                },
            },
            "secretFields": ["token"],
            "issuance": {"kind": "static-bearer.v1"},
        },
    }


def _yaml(value: object) -> str:
    import yaml

    return yaml.safe_dump(value, sort_keys=False)


def _workspace(tmp_path: Path, *, action: dict[str, object]) -> Path:
    root = tmp_path / "plugin.yaml"
    target = tmp_path / "steps/create-issue/manifest.yaml"
    target.parent.mkdir(parents=True)
    root.write_text(_yaml(_plugin()))
    target.write_text(_yaml(action))
    documentation = tmp_path / "docs/README.md"
    documentation.parent.mkdir(exist_ok=True)
    documentation.write_text("# Issue tools\n", encoding="utf-8")
    return root


def _compile(root: Path):
    return compile_workspace(BuildRequest(root, image_bindings={"plugin-workload": DIGEST}))


@pytest.mark.parametrize(
    "entry_point",
    [
        "github.com/acme/issue-tools/handlers.CreateIssue",
        "./dist/handlers.js#createIssue",
        "greeter",
    ],
)
def test_compile_workspace_carries_an_opaque_entry_point_verbatim(
    tmp_path: Path, entry_point: str
) -> None:
    """A non-Python handler identifier compiles and reaches the registration manifest."""
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action["spec"]["runtime"]["entryPoint"] = entry_point
    root = _workspace(tmp_path, action=action)

    descriptor = _compile(root).descriptor
    (target,) = descriptor["spec"]["targets"]
    assert target["runtime"]["entryPoint"] == entry_point

    manifest = registration_manifest(descriptor, "plugin-workload")
    assert validate_document(load_bundle(), "registration_manifest", manifest) == []
    validate_registration_manifest(descriptor, "plugin-workload", manifest)
    assert manifest["steps"][target["step_revision_id"]]["entryPoint"] == entry_point


@pytest.mark.parametrize("entry_point", ["", "has space", "steps:Run\n", "x" * 257])
def test_compile_workspace_rejects_malformed_custom_runner_entry_points(
    tmp_path: Path, entry_point: str
) -> None:
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action["spec"]["runtime"]["entryPoint"] = entry_point
    root = _workspace(tmp_path, action=action)

    with pytest.raises(CompilationError) as error:
        _compile(root)
    assert "SCHEMA_INVALID" in {diagnostic.code for diagnostic in error.value.diagnostics}
    assert not (root / "dist").exists()


def _http_operation(*, asset_maps: bool = False) -> dict[str, object]:
    if asset_maps:
        request_map: dict[str, object] = {
            "kind": "asset",
            "path": "mappings/create-issue.request.yaml",
        }
        response_map: dict[str, object] = {
            "kind": "asset",
            "path": "mappings/create-issue.response.yaml",
        }
    else:
        request_map = {"kind": "inline", "value": {"title": {"from": "/title"}}}
        response_map = {"kind": "inline", "value": {"id": {"from": "/id"}}}
    return {
        "method": "POST",
        "path": "/repos/{input.owner}/{input.repository}/issues",
        "requestMap": request_map,
        "responseMap": response_map,
    }


def test_yaml_and_typed_authoring_compile_to_identical_canonical_output(tmp_path: Path) -> None:
    action = _action(
        {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object", "properties": {"title": {"type": "string"}}}}
    )
    root = _workspace(tmp_path, action=action)

    yaml_result = _compile(root)
    typed_result = compile_model(
        _typed_plugin(_plugin()),
        [Target("steps/create-issue/manifest.yaml", action)],
        image_bindings={"plugin-workload": DIGEST},
    )

    assert yaml_result.canonical_json() == typed_result.canonical_json()
    assert yaml_result.descriptor["spec"]["targets"][0]["runtime"] == {
        "abi": "syntara.container/v1alpha1",
        "entryPoint": "issue_tools.actions:CreateIssue",
        "kind": "custom-runner",
        "workload": "plugin-workload",
    }


def test_revision_ids_and_registration_bind_compiled_contract_not_image(tmp_path: Path) -> None:
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    root = _workspace(tmp_path, action=action)
    preflight = compile_workspace(BuildRequest(root, require_image_bindings=False))
    first = _compile(root)
    repeat = _compile(root)
    other_image = compile_workspace(BuildRequest(root, image_bindings={
        "plugin-workload": "quay.io/acme/other@sha256:" + "b" * 64,
    }))
    first_spec = first.descriptor["spec"]
    assert first_spec["sdkVersion"] == _sdk_semver(version("syntara-plugin-sdk"))
    assert first.canonical_json() == repeat.canonical_json()
    assert first_spec["plugin_revision_id"] == preflight.descriptor["spec"]["plugin_revision_id"]
    assert first_spec["plugin_revision_id"] == other_image.descriptor["spec"]["plugin_revision_id"]
    assert first_spec["targets"][0]["step_revision_id"] == other_image.descriptor["spec"]["targets"][0]["step_revision_id"]
    assert first.digest != other_image.digest
    manifest = registration_manifest(preflight.descriptor, "plugin-workload")
    assert manifest == registration_manifest(first.descriptor, "plugin-workload")
    assert manifest["steps"] == {first_spec["targets"][0]["step_revision_id"]: {
        "stepIdentity": first_spec["targets"][0]["identity"],
        "entryPoint": "issue_tools.actions:CreateIssue", "abi": "syntara.container/v1alpha1",
        "schemaDigests": first_spec["targets"][0]["schemaDigests"],
    }}
    validate_registration_manifest(first.descriptor, "plugin-workload", manifest)
    manifest["steps"] = {}
    _assert_registration_manifest_rejected(first.descriptor, manifest)
    _assert_missing_workload_rejected(first.descriptor)


def test_sdk_version_changes_metadata_not_compiled_contract_revisions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _workspace(tmp_path, action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}))
    monkeypatch.setattr("syntara_plugin.sdk.authoring.version", lambda _name: "1.2.3")
    first = _compile(root)
    monkeypatch.setattr("syntara_plugin.sdk.authoring.version", lambda _name: "1.2.4")
    second = _compile(root)

    first_spec = first.descriptor["spec"]
    second_spec = second.descriptor["spec"]
    assert first_spec["sdkVersion"] == "1.2.3"
    assert second_spec["sdkVersion"] == "1.2.4"
    assert first_spec["plugin_revision_id"] == second_spec["plugin_revision_id"]
    assert first_spec["targets"][0]["step_revision_id"] == second_spec["targets"][0]["step_revision_id"]
    assert first.digest != second.digest

    first_manifest = registration_manifest(first.descriptor, "plugin-workload")
    second_manifest = registration_manifest(second.descriptor, "plugin-workload")
    assert first_manifest["sdkVersion"] == "1.2.3"
    assert second_manifest["sdkVersion"] == "1.2.4"
    assert first_manifest["steps"] == second_manifest["steps"]
    validate_registration_manifest(first.descriptor, "plugin-workload", first_manifest)
    validate_registration_manifest(second.descriptor, "plugin-workload", second_manifest)
    with pytest.raises(ValueError, match="does not match"):
        validate_registration_manifest(first.descriptor, "plugin-workload", second_manifest)


def _assert_registration_manifest_rejected(descriptor, manifest) -> None:
    with pytest.raises(ValueError):
        validate_registration_manifest(descriptor, "plugin-workload", manifest)


def _assert_missing_workload_rejected(descriptor) -> None:
    with pytest.raises(ValueError, match="no custom-runner step types"):
        registration_manifest(descriptor, "missing")


def test_revision_ids_change_with_step_and_plugin_contracts(tmp_path: Path) -> None:
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    root = _workspace(tmp_path, action=action)
    original = _compile(root).descriptor
    action["spec"]["runtime"]["entryPoint"] = "issue_tools.actions:Other"
    (tmp_path / "steps/create-issue/manifest.yaml").write_text(_yaml(action))
    changed = _compile(root).descriptor
    assert changed["spec"]["targets"][0]["step_revision_id"] != original["spec"]["targets"][0]["step_revision_id"]
    assert changed["spec"]["plugin_revision_id"] != original["spec"]["plugin_revision_id"]
    (tmp_path / "docs/README.md").write_text("# Changed\n")
    docs_changed = _compile(root).descriptor
    assert docs_changed["spec"]["plugin_revision_id"] != changed["spec"]["plugin_revision_id"]
    assert docs_changed["spec"]["targets"][0]["step_revision_id"] == changed["spec"]["targets"][0]["step_revision_id"]


def _descriptor_with_stale_step_revision(tmp_path: Path) -> dict[str, object]:
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    root = _workspace(tmp_path, action=action)
    descriptor = _compile(root).descriptor
    descriptor["spec"]["targets"][0]["step_revision_id"] = "sha256:" + "0" * 64
    return descriptor


def test_stale_step_revision_is_reported_by_descriptor_validation(tmp_path: Path) -> None:
    descriptor = _descriptor_with_stale_step_revision(tmp_path)
    assert any("step type revision ID" in error for error in validate_plugin_descriptor_semantics(descriptor))


def test_stale_step_revision_is_rejected_by_registration(tmp_path: Path) -> None:
    descriptor = _descriptor_with_stale_step_revision(tmp_path)
    with pytest.raises(ValueError, match="step type revision ID"):
        validate_registration_manifest(descriptor, "plugin-workload", {})


def test_authored_revision_ids_are_rejected() -> None:
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action["spec"]["step_revision_id"] = "sha256:" + "0" * 64
    with pytest.raises(CompilationError):
        compile_model(_typed_plugin(_plugin()), [Target("steps/create-issue/manifest.yaml", action)], image_bindings={"plugin-workload": DIGEST})


def test_platform_runner_action_preserves_its_implementation() -> None:
    plugin = _plugin()
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": ["steps/create-issue/manifest.yaml"],
    }
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    specification = action["spec"]
    assert isinstance(specification, dict)
    specification["runtime"] = {
        "kind": "platform-runner",
        "implementation": "syntara.http.request@1.0.0",
        "operation": _http_operation(),
    }

    result = compile_model(
        _typed_plugin(plugin),
        [Target("steps/create-issue/manifest.yaml", action)],
    )

    assert result.descriptor["spec"]["targets"][0]["runtime"] == {
        "implementation": "syntara.http.request@1.0.0",
        "kind": "platform-runner",
        "operation": {
            "method": "POST",
            "path": "/repos/{input.owner}/{input.repository}/issues",
            "requestMap": {"title": {"from": "/title"}},
            "responseMap": {"id": {"from": "/id"}},
        },
    }
    assert result.descriptor["spec"]["workloads"] == {}


def test_platform_runner_trigger_preserves_implementation_and_ingress_driver() -> None:
    plugin = _plugin("triggers/issue-opened.yaml")
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": ["triggers/issue-opened.yaml"],
    }
    trigger = _trigger()

    result = compile_model(
        _typed_plugin(plugin),
        [Target("triggers/issue-opened.yaml", trigger)],
    )

    compiled_trigger = result.descriptor["spec"]["targets"][0]
    assert compiled_trigger["driver"] == "webhook.v1"
    assert compiled_trigger["runtime"]["implementation"] == "syntara.webhook.event@1.0.0"


def test_platform_runner_control_preserves_reference_without_resolved_binding() -> None:
    plugin = _plugin("controls/invoke.yaml")
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": ["controls/invoke.yaml"],
    }
    control = _control()
    control["spec"]["runtime"] = {
        "kind": "platform-runner", "implementation": "example.hello-world.hello@0.1.0"
    }

    result = compile_model(_typed_plugin(plugin), [Target("controls/invoke.yaml", control)])
    assert result.descriptor["spec"]["targets"][0]["runtime"] == {
        "kind": "platform-runner", "implementation": "example.hello-world.hello@0.1.0"
    }
    assert result.descriptor["spec"]["workloads"] == {}


def test_platform_runner_trigger_driver_is_independent_of_implementation() -> None:
    plugin = _plugin("triggers/issue-opened.yaml")
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": ["triggers/issue-opened.yaml"],
    }
    trigger = _trigger()
    specification = trigger["spec"]
    assert isinstance(specification, dict)
    specification["driver"] = "schedule.v1"

    result = compile_model(_typed_plugin(plugin), [Target("triggers/issue-opened.yaml", trigger)])
    compiled = result.descriptor["spec"]["targets"][0]
    assert compiled["driver"] == "schedule.v1"
    assert compiled["runtime"]["implementation"] == "syntara.webhook.event@1.0.0"


def test_compiler_emits_kind_and_deterministic_schema_digests_for_all_step_categories() -> None:
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["targets"] = [
        "steps/create-issue.yaml",
        "controls/invoke.yaml",
        "triggers/issue-opened.yaml",
    ]
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action["spec"]["error"] = {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    control = _control()
    control["spec"]["error"] = {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    trigger = _trigger()
    trigger["spec"]["error"] = {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    result = compile_model(
        _typed_plugin(plugin),
        [
            Target(
                "steps/create-issue.yaml", action
            ),
            Target("controls/invoke.yaml", control),
            Target("triggers/issue-opened.yaml", trigger),
        ],
        image_bindings={"plugin-workload": DIGEST},
    )

    targets = result.descriptor["spec"]["targets"]
    assert [target["kind"] for target in targets] == ["Action", "Control", "Trigger"]
    for target in targets:
        assert "category" not in target
        assert "taxonomy" not in target
        for name, digest in target["schemaDigests"].items():
            assert digest == canonical_json_digest(target[name])
    trigger = targets[-1]
    assert trigger["configuration"] != trigger["input"] != trigger["output"]
    assert validate_document(load_bundle(), "plugin_descriptor", result.descriptor) == []

    invalid = dict(result.descriptor)
    invalid_spec = dict(invalid["spec"])
    invalid_target = dict(targets[0])
    invalid_target["category"] = "action"
    invalid_spec["targets"] = [invalid_target, *targets[1:]]
    invalid["spec"] = invalid_spec
    assert validate_document(load_bundle(), "plugin_descriptor", invalid)

    legacy = dict(result.descriptor)
    legacy_spec = dict(legacy["spec"])
    legacy_target = dict(targets[0])
    legacy_target["taxonomy"] = "action"
    legacy_spec["targets"] = [legacy_target, *targets[1:]]
    legacy["spec"] = legacy_spec
    assert validate_document(load_bundle(), "plugin_descriptor", legacy)

    for target in targets:
        assert "error" in target
        assert target["schemaDigests"]["error"] == canonical_json_digest(target["error"])

    empty = dict(result.descriptor)
    empty_spec = dict(empty["spec"])
    empty_spec["targets"] = []
    empty["spec"] = empty_spec
    assert validate_document(load_bundle(), "plugin_descriptor", empty)

    invalid_trigger_driver = dict(result.descriptor)
    invalid_driver_spec = dict(invalid_trigger_driver["spec"])
    invalid_trigger = dict(targets[-1])
    invalid_trigger["driver"] = "webhook.v0"
    invalid_driver_spec["targets"] = [*targets[:-1], invalid_trigger]
    invalid_trigger_driver["spec"] = invalid_driver_spec
    assert validate_document(load_bundle(), "plugin_descriptor", invalid_trigger_driver)


def test_action_runner_ownership_is_orthogonal_to_action_category() -> None:
    platform_plugin = _plugin("steps/transform.yaml")
    platform_spec = platform_plugin["spec"]
    assert isinstance(platform_spec, dict)
    del platform_spec["workloads"]
    platform_action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    platform_action_spec = platform_action["spec"]
    assert isinstance(platform_action_spec, dict)
    platform_action_spec["runtime"] = {"kind": "platform-runner", "implementation": "syntara.transform.run@1.0.0"}
    managed = compile_model(
        _typed_plugin(platform_plugin),
        [
            Target("steps/transform.yaml", platform_action)
        ],
    )
    assert managed.descriptor["spec"]["targets"][0]["runtime"]["kind"] == "platform-runner"

    custom_action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    custom_spec = custom_action["spec"]
    assert isinstance(custom_spec, dict)
    custom_spec["runtime"] = {"kind": "custom-runner", "entryPoint": "steps:Transform"}
    custom = compile_model(
        _typed_plugin(_plugin("steps/transform.yaml")),
        [Target("steps/transform.yaml", custom_action)],
        image_bindings={"plugin-workload": DIGEST},
    )
    assert custom.descriptor["spec"]["targets"][0]["runtime"] == {
        "abi": "syntara.container/v1alpha1",
        "entryPoint": "steps:Transform",
        "kind": "custom-runner",
        "workload": "plugin-workload",
    }


def test_compiler_rejects_duplicate_compiled_identities_across_step_types() -> None:
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["targets"] = ["steps/create-issue.yaml", "steps/create-issue-copy.yaml"]
    duplicate_action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    duplicate_action["metadata"] = {
        "name": "create-issue",
        "displayName": "Duplicate identity",
        "description": "Shares the Action identity.",
    }
    typed_plugin = _typed_plugin(plugin)
    targets = [
        Target(
            "steps/create-issue.yaml",
            _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}),
        ),
        Target("steps/create-issue-copy.yaml", duplicate_action),
    ]

    with pytest.raises(CompilationError, match="COMPILED_IDENTITY_DUPLICATE"):
        compile_model(typed_plugin, targets, image_bindings={"plugin-workload": DIGEST})


def test_compiler_canonicalizes_connection_types_and_binds_an_action_to_them() -> None:
    plugin = _plugin()
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": [
            "integrations/github.yaml",
            "credentials/github-token.yaml",
            "steps/create-issue/manifest.yaml",
        ],
    }
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action_spec = action["spec"]
    assert isinstance(action_spec, dict)
    action_spec["runtime"] = {
        "kind": "platform-runner",
        "implementation": "syntara.http.request@1.0.0",
        "operation": _http_operation(),
    }
    action_spec["integrationType"] = "acme.issue-tools.github-connection"

    result = compile_model(
        _typed_plugin(plugin),
        [
            Target("integrations/github.yaml", _integration()),
            Target("credentials/github-token.yaml", _credential_recipe()),
            Target("steps/create-issue/manifest.yaml", action),
        ],
    )

    integration, credential, compiled_action = result.descriptor["spec"]["targets"]
    assert integration["kind"] == "IntegrationType"
    assert integration["configuration"] == {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
    }
    assert credential["kind"] == "CredentialRecipe"
    assert credential["credentialSchema"]["required"] == ["token"]
    assert "output" not in credential
    assert compiled_action["integrationType"] == "acme.issue-tools.github-connection"


@pytest.mark.parametrize("kind", ["Control", "Trigger"])
def test_compiler_binds_control_and_trigger_to_declared_integration(kind: str) -> None:
    path = f"steps/{kind.lower()}.yaml"
    plugin = _plugin()
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "workloads": {"plugin-workload": {"image": "plugin-workload"}},
        "targets": ["integrations/github.yaml", "credentials/github-token.yaml", path],
    }
    document = _control() if kind == "Control" else _trigger()
    spec = document["spec"]
    assert isinstance(spec, dict)
    spec["integrationType"] = "acme.issue-tools.github-connection"
    result = compile_model(
        _typed_plugin(plugin),
        [Target("integrations/github.yaml", _integration()),
         Target("credentials/github-token.yaml", _credential_recipe()),
         Target(path, document)],
        image_bindings={"plugin-workload": DIGEST},
    )
    compiled = result.descriptor["spec"]["targets"][2]
    assert compiled["kind"] == kind
    assert compiled["integrationType"] == "acme.issue-tools.github-connection"

    missing_plugin = _plugin()
    missing_plugin["spec"] = {
        "documentation": {"path": "docs/README.md"}, "workloads": {"plugin-workload": {"image": "plugin-workload"}},
        "targets": [path],
    }
    typed_missing_plugin = _typed_plugin(missing_plugin)
    missing_target = Target(path, document)
    with pytest.raises(CompilationError) as error:
        compile_model(
            typed_missing_plugin, [missing_target], image_bindings={"plugin-workload": DIGEST},
        )
    assert "STEP_INTEGRATION_UNDECLARED" in {item.code for item in error.value.diagnostics}


def test_compiler_rejects_a_connection_type_link_to_another_plugin_or_missing_type() -> None:
    plugin = _plugin()
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": ["credentials/github-token.yaml", "steps/create-issue/manifest.yaml"],
    }
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action_spec = action["spec"]
    assert isinstance(action_spec, dict)
    action_spec["integrationType"] = "acme.issue-tools.github-connection"
    typed_plugin = _typed_plugin(plugin)
    targets = [
        Target("credentials/github-token.yaml", _credential_recipe()),
        Target("steps/create-issue/manifest.yaml", action),
    ]

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, targets, image_bindings={"plugin-workload": DIGEST})

    assert {item.code for item in error.value.diagnostics} >= {
        "STEP_INTEGRATION_UNDECLARED",
        "CREDENTIAL_INTEGRATION_UNDECLARED",
    }


def test_platform_runner_action_without_an_implementation_is_rejected() -> None:
    plugin = _plugin()
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": ["steps/create-issue/manifest.yaml"],
    }
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    specification = action["spec"]
    assert isinstance(specification, dict)
    specification["runtime"] = {"kind": "platform-runner"}
    typed_plugin = _typed_plugin(plugin)
    target = Target("steps/create-issue/manifest.yaml", action)

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [target])

    assert "SCHEMA_INVALID" in {item.code for item in error.value.diagnostics}


def test_http_operation_assets_are_typed_and_bound_to_the_nested_operation_fields(
    tmp_path: Path,
) -> None:
    plugin = _plugin()
    plugin["spec"] = {
        "documentation": {"path": "docs/README.md"},
        "targets": ["steps/create-issue/manifest.yaml"],
    }
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    specification = action["spec"]
    assert isinstance(specification, dict)
    specification["runtime"] = {
        "kind": "platform-runner",
        "implementation": "syntara.http.request@1.0.0",
        "operation": _http_operation(asset_maps=True),
    }
    root = _workspace(tmp_path, action=action)
    root.write_text(_yaml(plugin))
    mappings = root.parent / "mappings"
    mappings.mkdir()
    (mappings / "create-issue.request.yaml").write_text("title:\n  from: /title\n")
    (mappings / "create-issue.response.yaml").write_text("id:\n  from: /id\n")

    result = _compile(root)

    assert result.descriptor["spec"]["targets"][0]["runtime"]["operation"] == {
        "method": "POST",
        "path": "/repos/{input.owner}/{input.repository}/issues",
        "requestMap": {"title": {"from": "/title"}},
        "responseMap": {"id": {"from": "/id"}},
    }
    assert (
        result.asset_index["mappings/create-issue.request.yaml"]["mediaType"] == "application/yaml"
    )
    assert result.asset_index["mappings/create-issue.request.yaml"]["references"] == [
        "steps/create-issue/manifest.yaml#/spec/runtime/operation/requestMap"
    ]


def test_http_operation_rejects_an_invalid_mapping_source() -> None:
    plugin = _plugin()
    plugin["spec"] = {"targets": ["steps/create-issue/manifest.yaml"]}
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    specification = action["spec"]
    assert isinstance(specification, dict)
    specification["runtime"] = {
        "kind": "platform-runner",
        "implementation": "syntara.http.request@1.0.0",
        "operation": {
            "method": "POST",
            "path": "/repos/{input.owner}/{input.repository}/issues",
            "requestMap": {"kind": "inline", "value": {"title": {"from": "title"}}},
        },
    }

    typed_plugin = _typed_plugin(plugin)
    target = Target("steps/create-issue/manifest.yaml", action)

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [target])

    assert "HTTP_MAPPING_INVALID" in {item.code for item in error.value.diagnostics}


def test_inline_and_asset_documents_preserve_identical_schema_semantics(tmp_path: Path) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "description": "Inputs used to create an issue.",
        "properties": {
            "title": {
                "type": "string",
                "description": "Title shown to repository collaborators.",
            }
        },
    }
    inline_root = _workspace(
        tmp_path / "inline", action=_action({"kind": "inline", "value": schema})
    )
    asset_root = _workspace(
        tmp_path / "asset", action=_action({"kind": "asset", "path": "schemas/input.json"})
    )
    asset_path = asset_root.parent / "schemas/input.json"
    asset_path.parent.mkdir()
    asset_path.write_text(
        '{"$schema":"https://json-schema.org/draft/2020-12/schema","description":"Inputs used to create an issue.",'
        '"properties":{"title":{"description":"Title shown to repository collaborators.",'
        '"type":"string"}},"type":"object"}'
    )

    inline = _compile(inline_root)
    asset = _compile(asset_root)

    assert (
        inline.descriptor["spec"]["targets"][0]["input"]
        == asset.descriptor["spec"]["targets"][0]["input"]
    )
    assert set(inline.asset_index) == {"docs/README.md"}
    assert set(asset.asset_index) == {"docs/README.md", "schemas/input.json"}
    assert asset.asset_index["schemas/input.json"]["mediaType"] == "application/schema+json"
    assert (
        b'"description":"Inputs used to create an issue."'
        in asset.assets["schemas/input.json"].content
    )


@pytest.mark.parametrize(
    ("kind", "asset_path"),
    [("Action", None), ("Control", "schemas/input.json"), ("Trigger", "schemas/input.yaml")],
)
def test_input_deprecations_survive_compilation_and_oci_packaging(
    tmp_path: Path, kind: str, asset_path: str | None
) -> None:
    input_schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "legacy": {
                "type": "string",
                "deprecated": True,
                "x-syntara-deprecation": {
                    "message": "Use the new field.",
                    "replacement": "/new~1name~0",
                    "removalVersion": "2.0.0-rc.1",
                },
            },
            "old": {"type": "integer", "deprecated": True},
            "new/name~": {"type": "string"},
        },
    }
    source = {"kind": "inline", "value": input_schema}
    if asset_path:
        source = {"kind": "asset", "path": asset_path}
    target = {"Action": lambda: _action(source), "Control": _control, "Trigger": _trigger}[kind]()
    target["spec"]["input"] = source
    root = _workspace(tmp_path, action=target)
    if asset_path:
        asset = tmp_path / asset_path
        asset.parent.mkdir()
        asset.write_text(json.dumps(input_schema) if asset.suffix == ".json" else _yaml(input_schema))

    compilation = _compile(root)
    (compiled,) = compilation.descriptor["spec"]["targets"]
    assert compiled["input"] == input_schema
    assert compiled["schemaDigests"]["input"] == canonical_json_digest(input_schema)
    if asset_path:
        assert compilation.assets[asset_path].content == asset.read_bytes()

    archive = tmp_path / "plugin.tar"
    write_plugin_artifact_archive(build_plugin_artifact(compilation), archive)
    packaged = json.loads(read_plugin_artifact_archive(archive).plugin_manifest.content)
    assert packaged["spec"]["targets"] == [compiled]


@pytest.mark.parametrize(
    ("property_schema", "error_suffix"),
    [
        ({"deprecated": "true"}, "/deprecated"),
        ({"x-syntara-deprecation": {}}, "/x-syntara-deprecation"),
        ({"deprecated": False, "x-syntara-deprecation": {}}, "/x-syntara-deprecation"),
        ({"deprecated": True, "x-syntara-deprecation": []}, "/x-syntara-deprecation"),
        ({"deprecated": True, "x-syntara-deprecation": {"unknown": "value"}}, "/x-syntara-deprecation/unknown"),
        ({"deprecated": True, "x-syntara-deprecation": {"message": " \n"}}, "/x-syntara-deprecation/message"),
        ({"deprecated": True, "x-syntara-deprecation": {"message": 123}}, "/x-syntara-deprecation/message"),
        ({"deprecated": True, "x-syntara-deprecation": {"replacement": "/bad~2escape"}}, "/x-syntara-deprecation/replacement"),
        ({"deprecated": True, "x-syntara-deprecation": {"replacement": "#/new"}}, "/x-syntara-deprecation/replacement"),
        ({"deprecated": True, "x-syntara-deprecation": {"replacement": ""}}, "/x-syntara-deprecation/replacement"),
        ({"deprecated": True, "x-syntara-deprecation": {"removalVersion": "v2.0"}}, "/x-syntara-deprecation/removalVersion"),
    ],
)
@pytest.mark.parametrize("asset_backed", [False, True])
def test_invalid_input_deprecation_reports_source_schema_path(
    tmp_path: Path, property_schema: dict[str, object], error_suffix: str, asset_backed: bool
) -> None:
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "properties": {"legacy/name~": property_schema},
    }
    if asset_backed:
        source = {"kind": "asset", "path": "input.json"}
        (tmp_path / "input.json").write_text(json.dumps(schema))
        file_name, prefix = "input.json", "$"
    else:
        source = {"kind": "inline", "value": schema}
        file_name, prefix = "steps/create-issue/manifest.yaml", "$/spec/input/value"
    root = _workspace(tmp_path, action=_action(source))

    with pytest.raises(CompilationError) as error:
        _compile(root)

    (diagnostic,) = error.value.diagnostics
    assert diagnostic.code == "SCHEMA_DOCUMENT_INVALID"
    assert diagnostic.location.file == file_name
    assert diagnostic.location.path == f"{prefix}/properties/legacy~1name~0{error_suffix}"
    assert diagnostic.location.path in diagnostic.message


def test_input_deprecation_changes_contract_identity_without_changing_validation() -> None:
    legacy = {"type": "string"}
    nested = {"type": "string", "deprecated": True, "x-syntara-deprecation": "opaque"}
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"legacy": legacy, "nested": {"properties": {"key": nested}}},
        "required": ["legacy"],
        "additionalProperties": False,
    }
    source = {"kind": "inline", "value": schema}
    results = []
    for metadata in ({}, {"deprecated": True}, {"x-syntara-deprecation": {}}):
        legacy.update(metadata)
        results.append(
            compile_model(
                _typed_plugin(_plugin()),
                [Target("steps/create-issue/manifest.yaml", _action(source))],
                image_bindings={"plugin-workload": DIGEST},
            )
        )

    specs = [result.descriptor["spec"] for result in results]
    targets = [spec["targets"][0] for spec in specs]
    assert len({target["schemaDigests"]["input"] for target in targets}) == len(targets)
    assert len({target["schemaDigests"]["output"] for target in targets}) == 1
    assert len({target["step_revision_id"] for target in targets}) == len(targets)
    assert len({spec["plugin_revision_id"] for spec in specs}) == len(specs)
    for target in targets:
        assert target["input"]["properties"]["nested"]["properties"]["key"] == nested
        validator = build_validator(target["input"])
        assert validator.is_valid({"legacy": "old value"})
        assert not validator.is_valid({"legacy": 123})
        assert not validator.is_valid({})


def test_workspace_documentation_is_a_signed_markdown_asset(tmp_path: Path) -> None:
    root = _workspace(tmp_path, action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}))
    document = b"# Issue tools\n\nCreate and label GitHub issues.\n"
    documentation = root.parent / "docs/README.md"
    documentation.parent.mkdir(exist_ok=True)
    documentation.write_bytes(document)
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["documentation"] = {"path": "docs/README.md"}
    root.write_text(_yaml(plugin))

    result = _compile(root)

    digest = f"sha256:{sha256(document).hexdigest()}"
    assert result.descriptor["spec"]["documentation"] == {
        "digest": digest,
        "path": "docs/README.md",
    }
    assert result.asset_index["docs/README.md"] == {
        "canonicalDigest": digest,
        "digest": digest,
        "mediaType": "text/markdown",
        "references": ["plugin.yaml#/spec/documentation"],
        "size": len(document),
    }


@pytest.mark.parametrize("content", [b"\x00", b"\xff"])
def test_workspace_documentation_rejects_binary_or_non_utf8_content(
    tmp_path: Path, content: bytes
) -> None:
    root = _workspace(tmp_path, action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}))
    documentation = root.parent / "docs/README.md"
    documentation.parent.mkdir(exist_ok=True)
    documentation.write_bytes(content)
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["documentation"] = {"path": "docs/README.md"}
    root.write_text(_yaml(plugin))

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "DOCUMENTATION_INVALID" in {item.code for item in error.value.diagnostics}


def test_provider_binding_materializes_the_provider_abi() -> None:
    plugin = _plugin()
    plugin["spec"]["providers"] = [{"id": "resource-provider", "image": "provider-image"}]
    result = compile_model(
        _typed_plugin(plugin),
        [
            Target(
                "steps/create-issue/manifest.yaml",
                _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}),
            )
        ],
        image_bindings={"plugin-workload": DIGEST, "provider-image": DIGEST},
    )

    assert result.descriptor["spec"]["workloads"]["provider-image"] == {
        "abi": "syntara.provider/v1alpha1",
        "image": DIGEST,
        "provider": "resource-provider",
    }


def test_declared_workload_requires_a_binding_without_custom_runner_steps() -> None:
    plugin = _plugin()
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action_spec = action["spec"]
    assert isinstance(action_spec, dict)
    action_spec["runtime"] = {
        "kind": "platform-runner",
        "implementation": "syntara.http.request@1.0.0",
        "operation": _http_operation(),
    }
    typed_plugin = _typed_plugin(plugin)
    target = Target("steps/create-issue/manifest.yaml", action)

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [target])

    assert "IMAGE_BINDING_MISSING" in {item.code for item in error.value.diagnostics}


def test_rejects_workload_and_provider_image_id_collisions() -> None:
    plugin = _plugin()
    plugin["spec"]["providers"] = [{"id": "resource-provider", "image": "plugin-workload"}]
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    typed_plugin = _typed_plugin(plugin)
    target = Target("steps/create-issue/manifest.yaml", action)

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [target], image_bindings={"plugin-workload": DIGEST})

    assert "WORKLOAD_PROVIDER_IMAGE_CONFLICT" in {
        item.code for item in error.value.diagnostics
    }


def test_rejects_workload_id_and_provider_image_id_collisions() -> None:
    plugin = _plugin()
    plugin["spec"]["workloads"] = {"provider-image": {"image": "workload-image"}}
    plugin["spec"]["providers"] = [{"id": "resource-provider", "image": "provider-image"}]
    target = Target(
        "steps/create-issue/manifest.yaml",
        _action({"kind": "inline", "value": {"type": "object"}}),
    )
    typed_plugin = _typed_plugin(plugin)
    image_bindings = {"workload-image": DIGEST, "provider-image": DIGEST}

    with pytest.raises(CompilationError) as error:
        compile_model(
            typed_plugin,
            [target],
            image_bindings=image_bindings,
        )

    diagnostic = next(item for item in error.value.diagnostics if item.code == "WORKLOAD_PROVIDER_ID_CONFLICT")
    assert "provider-image" in diagnostic.message
    assert diagnostic.location.file == "plugin.yaml"
    assert "workload" in diagnostic.remediation
    assert "provider" in diagnostic.remediation


def test_authoring_reports_stable_path_diagnostics(tmp_path: Path) -> None:
    root = _workspace(tmp_path, action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}))
    root.write_text(_yaml(_plugin("../outside.yaml")))

    with pytest.raises(CompilationError) as raised:
        _compile(root)

    assert "TARGET_PATH_INVALID" in {diagnostic.code for diagnostic in raised.value.diagnostics}
    assert all(diagnostic.location.file for diagnostic in raised.value.diagnostics)


def test_rejects_duplicate_yaml_keys_recursive_alias_and_mutable_image(tmp_path: Path) -> None:
    duplicate = tmp_path / "duplicate.yaml"
    duplicate.write_text("apiVersion: syntara.io/v1alpha1\napiVersion: syntara.io/v1alpha1\n")
    duplicate_request = BuildRequest(duplicate)
    with pytest.raises(CompilationError) as duplicate_error:
        compile_workspace(duplicate_request)
    assert duplicate_error.value.diagnostics[0].code == "YAML_INVALID"

    root = _workspace(
        tmp_path / "cycle", action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    )
    action_path = root.parent / "steps/create-issue/manifest.yaml"
    action_path.write_text(
        "apiVersion: syntara.io/v1alpha1\nkind: Action\nmetadata:\n  name: create-issue\n  displayName: Create issue\n  description: Creates one issue.\nspec: &cycle\n  runtime: {kind: custom-runner}\n  input: {kind: inline, value: {type: object}}\n  output: {kind: inline, value: {type: object}}\n  self: *cycle\n"
    )
    with pytest.raises(CompilationError) as cycle_error:
        _compile(root)
    assert cycle_error.value.diagnostics[0].code == "YAML_ALIAS_FORBIDDEN"

    root = _workspace(
        tmp_path / "image", action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    )
    image_request = BuildRequest(
        root, image_bindings={"plugin-workload": "quay.io/acme/issue-tools:latest"}
    )
    with pytest.raises(CompilationError) as image_error:
        compile_workspace(image_request)
    assert "IMAGE_REFERENCE_MUTABLE" in {
        diagnostic.code for diagnostic in image_error.value.diagnostics
    }


def test_custom_runner_accepts_digest_pinned_registry_reference_with_port(tmp_path: Path) -> None:
    """A local OCI registry port is part of an immutable repository reference."""
    root = _workspace(tmp_path, action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}))
    image = "localhost:8443/syntara-admin/plugins/echo@sha256:" + "a" * 64

    result = compile_workspace(BuildRequest(root, image_bindings={"plugin-workload": image}))

    assert result.descriptor["spec"]["workloads"] == {
        "plugin-workload": {"abi": "syntara.container/v1alpha1", "image": image}
    }


def test_plugin_supports_multiple_named_workloads() -> None:
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["workloads"] = {
        "python": {"image": "python-runtime"},
        "bash": {"image": "bash-runtime"},
    }
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action["spec"]["runtime"]["workload"] = "python"
    target = Target("steps/create-issue/manifest.yaml", action)

    result = compile_model(
        _typed_plugin(plugin),
        [target],
        image_bindings={"python-runtime": DIGEST, "bash-runtime": DIGEST},
    )

    assert result.descriptor["spec"]["workloads"] == {
        "bash": {"abi": "syntara.container/v1alpha1", "image": DIGEST},
        "python": {"abi": "syntara.container/v1alpha1", "image": DIGEST},
    }
    assert result.descriptor["spec"]["targets"][0]["runtime"]["workload"] == "python"


def test_plugin_workload_does_not_declare_a_language() -> None:
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["workloads"] = {"plugin-workload": {"image": "plugin-workload", "language": "python"}}

    typed_plugin = _typed_plugin(plugin)

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [])

    assert "SCHEMA_INVALID" in {item.code for item in error.value.diagnostics}


def test_custom_runner_action_requires_one_root_workload() -> None:
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    del specification["workloads"]
    typed_plugin = _typed_plugin(plugin)
    target = Target(
        "steps/create-issue/manifest.yaml",
        _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}),
    )

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [target])

    assert "WORKLOAD_MISSING" in {item.code for item in error.value.diagnostics}


def test_action_can_select_a_declared_workload() -> None:
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    specification = action["spec"]
    assert isinstance(specification, dict)
    runtime = specification["runtime"]
    assert isinstance(runtime, dict)
    runtime["workload"] = "plugin-workload"
    typed_plugin = _typed_plugin(_plugin())
    target = Target("steps/create-issue/manifest.yaml", action)

    result = compile_model(typed_plugin, [target], image_bindings={"plugin-workload": DIGEST})
    assert result.descriptor["spec"]["targets"][0]["runtime"]["workload"] == "plugin-workload"


def test_sole_workload_is_selected_by_id_not_image() -> None:
    plugin = _plugin()
    plugin["spec"]["workloads"] = {"python": {"image": "python-runtime"}}
    target = Target(
        "steps/create-issue/manifest.yaml",
        _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}),
    )

    result = compile_model(_typed_plugin(plugin), [target], image_bindings={"python-runtime": DIGEST})

    assert result.descriptor["spec"]["targets"][0]["runtime"]["workload"] == "python"
    assert result.descriptor["spec"]["workloads"]["python"]["image"] == DIGEST
    assert result.workload_images == {"python": "python-runtime"}


def test_multiple_workloads_require_explicit_step_assignment() -> None:
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["workloads"] = {
        "python": {"image": "python-runtime"},
        "bash": {"image": "bash-runtime"},
    }
    typed_plugin = _typed_plugin(plugin)
    targets = [
        Target(
            "steps/create-issue/manifest.yaml",
            _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}),
        )
    ]

    with pytest.raises(CompilationError) as error:
        compile_model(
            typed_plugin,
            targets,
            image_bindings={"python-runtime": DIGEST, "bash-runtime": DIGEST},
        )

    diagnostic = next(item for item in error.value.diagnostics if item.code == "WORKLOAD_STEP_ASSIGNMENT_MISSING")
    assert diagnostic.location.file == "steps/create-issue/manifest.yaml"
    assert "spec.runtime.workload" in diagnostic.remediation


def test_rejects_unknown_workload_assignment() -> None:
    action = _action({"kind": "inline", "value": {"type": "object"}})
    action["spec"]["runtime"]["workload"] = "unknown"
    target = Target("steps/create-issue/manifest.yaml", action)
    typed_plugin = _typed_plugin(_plugin())

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [target], image_bindings={"plugin-workload": DIGEST})

    diagnostic = next(item for item in error.value.diagnostics if item.code == "WORKLOAD_STEP_ASSIGNMENT_INVALID")
    assert "unknown" in diagnostic.message
    assert diagnostic.location.file == "steps/create-issue/manifest.yaml"
    assert "spec.runtime.workload" in diagnostic.remediation


def test_rejects_legacy_singular_workload() -> None:
    plugin = _plugin()
    plugin["spec"]["workload"] = {"image": "plugin-workload"}
    del plugin["spec"]["workloads"]
    target = Target("steps/create-issue/manifest.yaml", _action({"kind": "inline", "value": {"type": "object"}}))
    typed_plugin = _typed_plugin(plugin)

    with pytest.raises(CompilationError) as error:
        compile_model(typed_plugin, [target])

    assert "SCHEMA_INVALID" in {item.code for item in error.value.diagnostics}


def test_image_only_change_preserves_plugin_and_step_revision_ids() -> None:
    plugin = _plugin()
    specification = plugin["spec"]
    assert isinstance(specification, dict)
    specification["workloads"] = {"python": {"image": "python-runtime"}}
    action = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    action["spec"]["runtime"]["workload"] = "python"
    target = Target("steps/create-issue/manifest.yaml", action)
    first = compile_model(
        _typed_plugin(plugin), [target], image_bindings={"python-runtime": DIGEST}
    )
    second = compile_model(
        _typed_plugin(plugin),
        [target],
        image_bindings={"python-runtime": "quay.io/acme/issue-tools@sha256:" + "b" * 64},
    )

    assert first.descriptor["spec"]["plugin_revision_id"] == second.descriptor["spec"]["plugin_revision_id"]
    assert first.descriptor["spec"]["targets"][0]["step_revision_id"] == second.descriptor["spec"]["targets"][0]["step_revision_id"]


def test_rejects_case_collisions_archives_and_oversized_assets(tmp_path: Path) -> None:
    first = _action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}})
    second = {
        **first,
        "metadata": {
            "name": "other-action",
            "displayName": "Other action",
            "description": "Other.",
        },
    }
    model = _plugin("steps/create-issue/manifest.yaml")
    model["spec"]["targets"] = [
        "steps/create-issue/manifest.yaml",
        "steps/CREATE-issue/manifest.yaml",
    ]
    typed_plugin = _typed_plugin(model)
    targets = [
        Target("steps/create-issue/manifest.yaml", first),
        Target("steps/CREATE-issue/manifest.yaml", second),
    ]
    with pytest.raises(CompilationError) as collision:
        compile_model(typed_plugin, targets, image_bindings={"plugin-workload": DIGEST})
    assert "PATH_CASE_COLLISION" in {item.code for item in collision.value.diagnostics}

    root = _workspace(
        tmp_path / "archive", action=_action({"kind": "asset", "path": "schemas/input.zip"})
    )
    archive = root.parent / "schemas/input.zip"
    archive.parent.mkdir()
    archive.write_bytes(b"not an archive")
    with pytest.raises(CompilationError) as archive_error:
        _compile(root)
    assert "ASSET_ARCHIVE_FORBIDDEN" in {item.code for item in archive_error.value.diagnostics}

    root = _workspace(
        tmp_path / "size", action=_action({"kind": "asset", "path": "schemas/input.json"})
    )
    asset = root.parent / "schemas/input.json"
    asset.parent.mkdir()
    asset.write_text(" " * (1024 * 1024 + 1))
    with pytest.raises(CompilationError) as size_error:
        _compile(root)
    assert "ASSET_INVALID" in {item.code for item in size_error.value.diagnostics}


@pytest.mark.parametrize("asset_path", ["./schemas/input.json", "schemas/.input.json"])
def test_rejects_non_normalized_asset_paths(tmp_path: Path, asset_path: str) -> None:
    root = _workspace(
        tmp_path,
        action=_action({"kind": "asset", "path": asset_path}),
    )
    asset = root.parent / "schemas/input.json"
    asset.parent.mkdir()
    asset.write_text('{"type":"object"}')

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "ASSET_PATH_INVALID" in {item.code for item in error.value.diagnostics}


def test_reports_invalid_root_shapes_and_missing_root_as_diagnostics(tmp_path: Path) -> None:
    malformed = tmp_path / "malformed.yaml"
    malformed.write_text(_yaml({**_plugin(), "spec": {"targets": None}}))
    malformed_request = BuildRequest(malformed)

    with pytest.raises(CompilationError) as malformed_error:
        compile_workspace(malformed_request)
    assert "SCHEMA_INVALID" in {item.code for item in malformed_error.value.diagnostics}

    missing_request = BuildRequest(tmp_path / "missing.yaml")
    with pytest.raises(CompilationError) as missing_error:
        compile_workspace(missing_request)
    assert missing_error.value.diagnostics[0].code == "DOCUMENT_UNREADABLE"


def test_rejects_non_object_and_invalid_schema_documents(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path / "scalar", action=_action({"kind": "asset", "path": "schemas/input.json"})
    )
    asset = root.parent / "schemas/input.json"
    asset.parent.mkdir()
    asset.write_text("[]")

    with pytest.raises(CompilationError) as scalar_error:
        _compile(root)
    assert "SCHEMA_DOCUMENT_INVALID" in {item.code for item in scalar_error.value.diagnostics}

    root = _workspace(
        tmp_path / "invalid",
        action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "not": "a JSON Schema"}})
    )
    with pytest.raises(CompilationError) as invalid_error:
        _compile(root)
    assert "SCHEMA_DOCUMENT_INVALID" in {item.code for item in invalid_error.value.diagnostics}


def test_rejects_authored_schemas_declaring_an_unsupported_draft(tmp_path: Path) -> None:
    """Draft 2020-12 is the only accepted dialect for authored schemas."""

    root = _workspace(
        tmp_path / "draft-07",
        action=_action(
            {
                "kind": "inline",
                "value": {
                    "$schema": "http://json-schema.org/draft-07/schema#",
                    "type": "object",
                },
            }
        ),
    )

    with pytest.raises(CompilationError) as error:
        _compile(root)
    codes = {item.code for item in error.value.diagnostics}
    assert codes == {"SCHEMA_DOCUMENT_UNSUPPORTED_DRAFT"}
    assert "draft-07" in error.value.diagnostics[0].message


def test_rejects_authored_schemas_without_a_dialect_declaration(tmp_path: Path) -> None:
    """A missing $schema declaration is rejected, not defaulted."""

    root = _workspace(
        tmp_path / "missing-dialect",
        action=_action({"kind": "inline", "value": {"type": "object"}}),
    )

    with pytest.raises(CompilationError) as error:
        _compile(root)
    codes = {item.code for item in error.value.diagnostics}
    assert codes == {"SCHEMA_DOCUMENT_DIALECT_MISSING"}
    assert "$schema" in error.value.diagnostics[0].message


_DECLARED_ERROR_SCHEMA: dict[str, object] = {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "type": "object",
    "required": ["category", "code", "message", "retryable"],
    "properties": {
        "category": {"type": "string"},
        "code": {"const": "TRACKER_DOWN"},
        "message": {"type": "string"},
        "retryable": {"type": "boolean"},
    },
}


def test_rejects_a_declared_error_schema_that_cannot_carry_wrapper_errors(
    tmp_path: Path,
) -> None:
    """spec.error must admit the SDK's own wrapper-error shapes."""

    action = _action(
        {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    )
    action["spec"]["error"] = {"kind": "inline", "value": _DECLARED_ERROR_SCHEMA}
    root = _workspace(tmp_path / "wrapper-error", action=action)

    with pytest.raises(CompilationError) as error:
        _compile(root)
    codes = {item.code for item in error.value.diagnostics}
    assert codes == {"ERROR_SCHEMA_REJECTS_WRAPPER_ERROR"}
    assert "INVALID_INPUT" in error.value.diagnostics[0].message


def test_accepts_a_declared_error_schema_that_admits_wrapper_errors(
    tmp_path: Path,
) -> None:
    """A spec.error allowing the SDK wrapper codes compiles unchanged."""

    schema: dict[str, object] = {
        **_DECLARED_ERROR_SCHEMA,
        "properties": {
            **_DECLARED_ERROR_SCHEMA["properties"],
            "code": {"enum": ["INVALID_INPUT", "BUSINESS_RULE_FAILED"]},
            "providerCode": {"enum": ["TRACKER_DOWN"]},
        },
    }
    action = _action(
        {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    )
    action["spec"]["error"] = {"kind": "inline", "value": schema}
    root = _workspace(tmp_path / "wrapper-error-accepted", action=action)

    result = _compile(root)

    assert not result.diagnostics


def test_rejects_yaml_anchors_and_aliases(tmp_path: Path) -> None:
    root = _workspace(tmp_path, action=_action({"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}))
    root.write_text(
        "&root\napiVersion: syntara.io/v1alpha1\nkind: Plugin\nmetadata: {namespace: acme, name: issue-tools, version: 0.1.0, displayName: Issue tools, description: Creates GitHub issues.}\nspec: {targets: [steps/create-issue/manifest.yaml]}\n"
    )

    with pytest.raises(CompilationError) as error:
        _compile(root)
    assert error.value.diagnostics[0].code == "YAML_ALIAS_FORBIDDEN"


def test_rejects_complex_yaml_mapping_keys(tmp_path: Path) -> None:
    complex_keys = tmp_path / "complex-keys.yaml"
    complex_keys.write_text("? [a, b]\n: value\n")
    request = BuildRequest(complex_keys)

    with pytest.raises(CompilationError) as error:
        compile_workspace(request)
    assert error.value.diagnostics[0].code == "YAML_INVALID"
    assert "unhashable mapping key" in error.value.diagnostics[0].message


def test_deeply_nested_document_reports_a_bounded_diagnostic(tmp_path: Path) -> None:
    deep = tmp_path / "deep.yaml"
    deep.write_text("[" * 2000 + "1" + "]" * 2000)
    request = BuildRequest(deep)

    # Without the recursion guard, yaml.load itself raises RecursionError
    # before the document depth limit can fire.
    with pytest.raises(CompilationError) as error:
        compile_workspace(request)
    assert error.value.diagnostics[0].code == "DOCUMENT_LIMIT_EXCEEDED"
    assert "nested too deeply to parse" in error.value.diagnostics[0].message


def test_deeply_nested_document_named_after_a_classifier_keyword(tmp_path: Path) -> None:
    deep = tmp_path / "anchors.yaml"
    deep.write_text("[" * 2000 + "1" + "]" * 2000)
    request = BuildRequest(deep)

    # The diagnostic message embeds the filename; the nesting failure must
    # not be misclassified as a forbidden-anchor violation because the file
    # happens to be named "anchors.yaml".
    with pytest.raises(CompilationError) as error:
        compile_workspace(request)
    assert error.value.diagnostics[0].code == "DOCUMENT_LIMIT_EXCEEDED"
    assert "nested too deeply to parse" in error.value.diagnostics[0].message


def test_document_depth_limit_is_enforced_after_a_clean_parse(tmp_path: Path) -> None:
    deep = "\n".join(f"{'  ' * level}key{level}:" for level in range(150))
    deep_root = tmp_path / "depth"
    deep_root.write_text(deep + "\n")
    request = BuildRequest(deep_root)

    # Parses without hitting yaml's own recursion limit; only the compiler's
    # depth bound rejects it.
    with pytest.raises(CompilationError) as error:
        compile_workspace(request)
    assert error.value.diagnostics[0].code == "DOCUMENT_LIMIT_EXCEEDED"
    assert "exceeds 100 nesting levels" in error.value.diagnostics[0].message


def test_rejects_asset_with_complex_yaml_mapping_keys(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path / "complex-keys", action=_action({"kind": "asset", "path": "schemas/input.yaml"})
    )
    asset = root.parent / "schemas/input.yaml"
    asset.parent.mkdir()
    asset.write_text("? [a, b]\n: value\n")

    with pytest.raises(CompilationError) as error:
        _compile(root)
    assert "ASSET_INVALID" in {item.code for item in error.value.diagnostics}
    assert any("unhashable mapping key" in item.message for item in error.value.diagnostics)


def test_deeply_nested_yaml_asset_reports_a_bounded_diagnostic(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path / "deep", action=_action({"kind": "asset", "path": "schemas/input.yaml"})
    )
    asset = root.parent / "schemas/input.yaml"
    asset.parent.mkdir()
    asset.write_text("[" * 2000 + "1" + "]" * 2000)

    with pytest.raises(CompilationError) as error:
        _compile(root)
    assert "ASSET_INVALID" in {item.code for item in error.value.diagnostics}
    assert any("nested too deeply to parse" in item.message for item in error.value.diagnostics)


def test_deeply_nested_json_asset_reports_a_bounded_diagnostic(tmp_path: Path) -> None:
    root = _workspace(
        tmp_path / "deep-json", action=_action({"kind": "asset", "path": "schemas/input.json"})
    )
    asset = root.parent / "schemas/input.json"
    asset.parent.mkdir()
    asset.write_text("[" * 2000 + "1" + "]" * 2000)

    # The JSON branch has no parse-time depth bound, so the recursion guard
    # fires in the caller's cycle walk rather than in the parser itself.
    with pytest.raises(CompilationError) as error:
        _compile(root)
    assert "ASSET_INVALID" in {item.code for item in error.value.diagnostics}
    assert any("nested too deeply to parse" in item.message for item in error.value.diagnostics)


def test_compile_preserves_plugin_and_target_metadata_tags(tmp_path: Path) -> None:
    """Author discovery tags survive compilation into the descriptor (AAP-102213)."""
    plugin = _plugin()
    plugin["metadata"]["tags"] = ["issues", "github-api"]
    action = _action(
        {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    )
    action["metadata"]["tags"] = ["automation"]
    root = _workspace(tmp_path, action=action)
    (tmp_path / "plugin.yaml").write_text(_yaml(plugin))

    result = _compile(root)

    assert result.descriptor["metadata"]["tags"] == ["issues", "github-api"]
    (target,) = result.descriptor["spec"]["targets"]
    assert target["metadata"]["tags"] == ["automation"]
    assert validate_plugin_descriptor_semantics(result.descriptor) == ()


_SCHEMA_COMPACT = (
    '{"$schema":"https://json-schema.org/draft/2020-12/schema",'
    '"type":"object","properties":{"maximum":{"type":"number","maximum":1}}}'
)
_SCHEMA_FORMATTED = """{
  "properties": {
    "maximum": {
      "maximum": 1.0,
      "type": "number"
    }
  },
  "type": "object",
  "$schema": "https://json-schema.org/draft/2020-12/schema"
}
"""


def test_formatting_only_schema_edits_keep_canonical_digests_and_revision_ids(
    tmp_path: Path,
) -> None:
    """Reformatting a structured asset changes its bytes but not its identity."""
    action = _action({"kind": "asset", "path": "schemas/input.json"})
    first_root = _workspace(tmp_path / "first", action=action)
    first_asset = tmp_path / "first" / "schemas/input.json"
    first_asset.parent.mkdir(parents=True)
    first_asset.write_text(_SCHEMA_COMPACT, encoding="utf-8")
    first = _compile(first_root)

    second_root = _workspace(tmp_path / "second", action=action)
    second_asset = tmp_path / "second" / "schemas/input.json"
    second_asset.parent.mkdir(parents=True)
    second_asset.write_text(_SCHEMA_FORMATTED, encoding="utf-8")
    second = _compile(second_root)

    first_entry = first.asset_index["schemas/input.json"]
    second_entry = second.asset_index["schemas/input.json"]
    assert first_entry["digest"] != second_entry["digest"]
    assert first_entry["size"] != second_entry["size"]
    assert first_entry["canonicalDigest"] == second_entry["canonicalDigest"]

    (first_target,) = first.descriptor["spec"]["targets"]
    (second_target,) = second.descriptor["spec"]["targets"]
    assert first_target["schemaDigests"] == second_target["schemaDigests"]
    assert first_target["step_revision_id"] == second_target["step_revision_id"]
    # The plugin revision commits the exact source inventory (asset bytes and
    # sizes), so a formatting-only edit changes it: the contract identity above
    # is format-insensitive, while the artifact it ships in is byte-exact.
    assert (
        first.descriptor["spec"]["plugin_revision_id"]
        != second.descriptor["spec"]["plugin_revision_id"]
    )
    assert first.digest != second.digest


def _published_canonical_digest(value: object) -> str:
    """Digest as the published, pre-RFC 8785 serializer computed it.

    ADR 0005's original rule: UTF-8 JSON with sorted object keys, compact
    separators, and no non-finite numbers. A workload image built by the
    published SDK carries schema digests and step revision IDs derived from
    these bytes.
    """

    encoded = json.dumps(
        value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode("utf-8")
    return "sha256:" + sha256(encoded).hexdigest()


def _published_step_revision_id(
    descriptor: dict[str, object], target: dict[str, object]
) -> str:
    """Step revision ID as the published SDK's serializer computed it."""

    metadata = descriptor["metadata"]
    spec = descriptor["spec"]
    assert isinstance(metadata, dict)
    assert isinstance(spec, dict)
    preimage = {
        "projection": "syntara.compiled-contract/v1",
        "kind": "step",
        "plugin": {key: metadata[key] for key in ("namespace", "name", "version")},
        "contractBundleDigest": spec["contractBundleDigest"],
        "target": {key: value for key, value in target.items() if key != "step_revision_id"},
    }
    return _published_canonical_digest(preimage)


def test_candidate_host_rejects_an_image_hashed_by_the_published_serializer(
    tmp_path: Path,
) -> None:
    """The host/image digest boundary is checked across implementations.

    The maintained step-type compatibility check runs in source mode, so the
    candidate implementation sits on both sides of every digest it computes
    and cannot observe a published image whose digests were hashed by the
    previous serializer. This test is that boundary: a schema value of 1.0
    canonicalizes to 1 under RFC 8785 but survived as 1.0 in the published
    serializer, so an image built before the change carries different
    schema digests and step revision IDs. The candidate host must detect
    the mismatch instead of accepting it.
    """
    schema = {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {"maximum": {"type": "number", "maximum": 1.0}},
    }
    action = _action({"kind": "inline", "value": schema})
    root = _workspace(tmp_path, action=action)

    result = _compile(root)

    descriptor = result.descriptor
    (target,) = descriptor["spec"]["targets"]
    # The mismatch is real: the same schema hashes differently per
    # implementation, and so does the step revision ID keyed on it.
    assert target["schemaDigests"]["input"] != _published_canonical_digest(schema)
    assert target["step_revision_id"] != _published_step_revision_id(descriptor, target)

    # Positive control: the candidate's own registration manifest validates.
    manifest = registration_manifest(descriptor, "plugin-workload")
    validate_registration_manifest(descriptor, "plugin-workload", manifest)

    # The image built by the published SDK ships a manifest keyed by the
    # published step revision ID with the published schema digests.
    published_revision = _published_step_revision_id(descriptor, target)
    (candidate_revision, step), = manifest["steps"].items()
    image_manifest = {
        **manifest,
        "steps": {
            published_revision: {
                **step,
                "schemaDigests": {
                    "input": _published_canonical_digest(schema),
                    "output": step["schemaDigests"]["output"],
                },
            }
        },
    }
    with pytest.raises(ValueError, match="does not match"):
        validate_registration_manifest(descriptor, "plugin-workload", image_manifest)


def test_structured_assets_carry_distinct_source_and_canonical_digests(
    tmp_path: Path,
) -> None:
    """The exact-source-byte digest and the canonical digest are reported separately."""
    action = _action({"kind": "asset", "path": "schemas/input.json"})
    root = _workspace(tmp_path, action=action)
    asset = tmp_path / "schemas/input.json"
    asset.parent.mkdir(parents=True)
    asset.write_text(_SCHEMA_FORMATTED, encoding="utf-8")

    result = _compile(root)

    entry = result.asset_index["schemas/input.json"]
    assert entry["digest"] == f"sha256:{sha256(_SCHEMA_FORMATTED.encode()).hexdigest()}"
    assert entry["canonicalDigest"] != entry["digest"]
    compiled_asset = result.assets["schemas/input.json"]
    assert compiled_asset.content == _SCHEMA_FORMATTED.encode()


def test_documentation_assets_pin_the_exact_source_bytes(tmp_path: Path) -> None:
    """Markdown is not structured, so its canonical digest is its source-byte digest."""
    root = _workspace(tmp_path, action=_action(
        {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    ))

    result = _compile(root)

    entry = result.asset_index["docs/README.md"]
    assert entry["digest"] == entry["canonicalDigest"]
    assert result.descriptor["spec"]["documentation"]["digest"] == entry["digest"]


def test_compile_reports_a_structured_diagnostic_for_unrepresentable_inline_numbers(
    tmp_path: Path,
) -> None:
    """A schema integer beyond the double range fails with a located diagnostic."""
    action = _action(
        {
            "kind": "inline",
            "value": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "properties": {"id": {"type": "integer", "maximum": 9223372036854775807}},
            },
        }
    )
    root = _workspace(tmp_path, action=action)

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "SCHEMA_NUMBER_UNREPRESENTABLE" in {item.code for item in error.value.diagnostics}
    assert any(
        "9223372036854775807" in item.message for item in error.value.diagnostics
    )


def test_compile_reports_a_structured_diagnostic_for_unrepresentable_asset_numbers(
    tmp_path: Path,
) -> None:
    """An asset integer beyond the double range fails with a located diagnostic."""
    action = _action({"kind": "asset", "path": "schemas/input.json"})
    root = _workspace(tmp_path, action=action)
    asset = tmp_path / "schemas/input.json"
    asset.parent.mkdir(parents=True)
    asset.write_text(
        '{"$schema":"https://json-schema.org/draft/2020-12/schema",'
        '"type":"object","maximum":9007199254740993}',
        encoding="utf-8",
    )

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "ASSET_NUMBER_UNREPRESENTABLE" in {item.code for item in error.value.diagnostics}
    assert any(
        "9007199254740993" in item.message for item in error.value.diagnostics
    )


@pytest.mark.parametrize(
    "token",
    ["9007199254740993.0", "9007199254740993e0", "9007199254740993E0"],
)
def test_asset_decimal_number_tokens_are_rejected_before_float_rounding(
    tmp_path: Path, token: str
) -> None:
    """Integer-valued decimal and exponent tokens cannot round silently to binary64."""
    action = _action({"kind": "asset", "path": "schemas/input.json"})
    root = _workspace(tmp_path, action=action)
    asset = tmp_path / "schemas/input.json"
    asset.parent.mkdir()
    asset.write_text(
        '{"$schema":"https://json-schema.org/draft/2020-12/schema",'
        f'"type":"object","maximum":{token}}}',
        encoding="utf-8",
    )

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "ASSET_NUMBER_UNREPRESENTABLE" in {item.code for item in error.value.diagnostics}
    assert any(token in item.message for item in error.value.diagnostics)


@pytest.mark.parametrize(
    "token",
    ["9007199254740993:0.0", "-9007199254740993:0.0", "1:0:0:0:0:0:0:0:0:1.0"],
)
def test_manifest_inline_sexagesimal_token_is_rejected(
    tmp_path: Path, token: str
) -> None:
    """A sexagesimal float cannot round silently to binary64 before the guard."""
    action = _action(
        {
            "kind": "inline",
            "value": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "maximum": "NUMBER_TOKEN",
            },
        }
    )
    root = tmp_path / "plugin.yaml"
    target = tmp_path / "steps/create-issue/manifest.yaml"
    target.parent.mkdir(parents=True)
    root.write_text(_yaml(_plugin()))
    # Substitute after dumping so the raw sexagesimal token reaches the YAML
    # loader as written, instead of a Python float that already rounded.
    target.write_text(_yaml(action).replace("NUMBER_TOKEN", token), encoding="utf-8")
    (tmp_path / "docs/README.md").parent.mkdir(exist_ok=True)
    (tmp_path / "docs/README.md").write_text("# Issue tools\n", encoding="utf-8")

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "DOCUMENT_NUMBER_UNREPRESENTABLE" in {item.code for item in error.value.diagnostics}
    assert any(token in item.message for item in error.value.diagnostics)


@pytest.mark.parametrize(
    "token",
    ["9007199254740993:0.0", "1:0:0:0:0:0:0:0:0:1.0"],
)
def test_asset_sexagesimal_token_is_rejected(tmp_path: Path, token: str) -> None:
    """A YAML asset sexagesimal float beyond the double range fails at parse."""
    action = _action({"kind": "asset", "path": "schemas/input.yaml"})
    root = _workspace(tmp_path, action=action)
    asset = tmp_path / "schemas/input.yaml"
    asset.parent.mkdir()
    asset.write_text(
        "$schema: https://json-schema.org/draft/2020-12/schema\n"
        "type: object\n"
        f"maximum: {token}\n",
        encoding="utf-8",
    )

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "ASSET_NUMBER_UNREPRESENTABLE" in {item.code for item in error.value.diagnostics}
    assert any(token in item.message for item in error.value.diagnostics)


def test_manifest_inline_sexagesimal_token_in_range_is_accepted(
    tmp_path: Path,
) -> None:
    """An exact, in-range sexagesimal float keeps PyYAML semantics and compiles."""
    action = _action(
        {
            "kind": "inline",
            "value": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "maximum": "NUMBER_TOKEN",
            },
        }
    )
    root = tmp_path / "plugin.yaml"
    target = tmp_path / "steps/create-issue/manifest.yaml"
    target.parent.mkdir(parents=True)
    root.write_text(_yaml(_plugin()))
    target.write_text(_yaml(action).replace("NUMBER_TOKEN", "1:30.0"), encoding="utf-8")
    (tmp_path / "docs/README.md").parent.mkdir(exist_ok=True)
    (tmp_path / "docs/README.md").write_text("# Issue tools\n", encoding="utf-8")

    assert _compile(root) is not None


def test_manifest_inline_decimal_number_token_is_rejected(tmp_path: Path) -> None:
    """A decimal token a double cannot carry fails at manifest parse, not at hashing."""
    action = _action(
        {
            "kind": "inline",
            "value": {
                "$schema": "https://json-schema.org/draft/2020-12/schema",
                "type": "object",
                "maximum": "NUMBER_TOKEN",
            },
        }
    )
    root = tmp_path / "plugin.yaml"
    target = tmp_path / "steps/create-issue/manifest.yaml"
    target.parent.mkdir(parents=True)
    root.write_text(_yaml(_plugin()))
    # Substitute after dumping so the raw token reaches the YAML loader as
    # written, instead of a Python float that already rounded to binary64.
    target.write_text(
        _yaml(action).replace("NUMBER_TOKEN", "9007199254740993.0"), encoding="utf-8"
    )
    (tmp_path / "docs/README.md").parent.mkdir(exist_ok=True)
    (tmp_path / "docs/README.md").write_text("# Issue tools\n", encoding="utf-8")

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "DOCUMENT_NUMBER_UNREPRESENTABLE" in {item.code for item in error.value.diagnostics}
    assert any(
        "9007199254740993.0" in item.message for item in error.value.diagnostics
    )


@pytest.mark.parametrize(
    ("members", "described_key"),
    [
        (
            '"type":"object","maximum":1,"maximum":2',
            "'maximum'",
        ),
        (
            '"\\u006daximum":1,"maximum":2',
            "'maximum'",
        ),
    ],
)
def test_duplicate_json_property_names_are_rejected(
    tmp_path: Path, members: str, described_key: str
) -> None:
    """JCS requires unique property names; escaped equivalents collide too."""
    action = _action({"kind": "asset", "path": "schemas/input.json"})
    root = _workspace(tmp_path, action=action)
    asset = tmp_path / "schemas/input.json"
    asset.parent.mkdir()
    asset.write_text(
        '{"$schema":"https://json-schema.org/draft/2020-12/schema",' + members + "}",
        encoding="utf-8",
    )

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "ASSET_INVALID" in {item.code for item in error.value.diagnostics}
    assert any(
        f"duplicate JSON object key {described_key}" in item.message
        for item in error.value.diagnostics
    )


def test_target_revision_number_errors_report_the_target_manifest(tmp_path: Path) -> None:
    """An unrepresentable inline UI-schema number blames the target, not plugin.yaml."""
    action = _action(
        {"kind": "inline", "value": {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object"}}
    )
    action["spec"]["inputPresentation"] = {
        "renderer": "rjsf.v1",
        "uiSchema": {
            "kind": "inline",
            "value": {"ui:widget": "number", "ui:options": {"step": 9223372036854775807}},
        },
    }
    root = _workspace(tmp_path, action=action)

    with pytest.raises(CompilationError) as error:
        _compile(root)

    assert "DESCRIPTOR_NUMBER_UNREPRESENTABLE" in {item.code for item in error.value.diagnostics}
    number_errors = [
        item
        for item in error.value.diagnostics
        if item.code == "DESCRIPTOR_NUMBER_UNREPRESENTABLE"
    ]
    # The target-revision failure blames the target manifest; the separate
    # plugin-level projection failure still reports the root manifest.
    files = {item.location.file for item in number_errors}
    assert "steps/create-issue/manifest.yaml" in files
    assert "plugin.yaml" in files
