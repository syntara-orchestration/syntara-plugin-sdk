"""Canonical, side-effect-free compilation of Syntara plugin source workspaces."""

from __future__ import annotations

import json
import math
import os
import re
import stat
import unicodedata
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, field, replace
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path, PurePosixPath
from typing import Any, Literal, cast

import yaml
from jsonschema import SchemaError
from syntara_plugin.contracts import (
    STEP_KINDS,
    CanonicalJsonError,
    ContractBundle,
    SchemaDocumentError,
    canonical_json_bytes,
    canonical_json_digest,
    load_bundle,
    plugin_revision_id,
    revision_errors,
    schema_digests,
    step_revision_id,
    validate_authored_schema,
    validate_declared_error_schema,
    validate_document,
)
from syntara_plugin.runtime.yaml_loader import UniqueKeyLoader
from yaml.constructor import SafeConstructor
from yaml.tokens import AliasToken, AnchorToken

DEFAULT_CONTAINER_ABI = "syntara.container/v1alpha1"
DEFAULT_PROVIDER_ABI = "syntara.provider/v1alpha1"
PLUGIN_MANIFEST_FILENAME = "plugin.yaml"
_JSON_SUFFIX = ".json"
_DIGEST_REFERENCE = re.compile(
    r"^(?:[a-z0-9][a-z0-9.-]*(?::[0-9]{1,5})?/)?"
    r"[a-z0-9][a-z0-9._-]*(?:/[a-z0-9][a-z0-9._-]*)*"
    r"@sha256:[a-f0-9]{64}$"
)
_MAX_DOCUMENT_BYTES = 1024 * 1024
_MAX_DOCUMENT_DEPTH = 100
_MAX_DOCUMENT_NODES = 10_000
_RECURSIVE_ALIAS_REMEDIATION = "Replace the recursive alias with finite data."
_NUMBER_REMEDIATION = (
    "Use numbers an IEEE 754 double carries exactly: integers within ±2**53"
    " and finite values, per the RFC 8785 canonicalization used for digests."
)
_PYTHON_SDK_PRE_RELEASE = re.compile(
    r"^(?P<major>0|[1-9][0-9]*)\.(?P<minor>0|[1-9][0-9]*)\.(?P<patch>0|[1-9][0-9]*)"
    r"(?:(?P<phase>a|b|rc)(?P<serial>0|[1-9][0-9]*))?$"
)
_SEMVER_PRE_RELEASE_PHASE = {"a": "alpha", "b": "beta", "rc": "rc"}
_INPUT_DEPRECATION = "x-syntara-deprecation"
_NON_ROOT_JSON_POINTER = re.compile(r"(?:/(?:[^~/]|~[01])*)+")


@dataclass(frozen=True, order=True)
class SourceLocation:
    """A location in author-owned source, suitable for IDE and JSON output."""

    file: str
    path: str = "$"
    line: int = 1
    column: int = 1


@dataclass(frozen=True, order=True)
class Diagnostic:
    """A stable compiler diagnostic; codes form the public adapter contract."""

    code: str
    message: str
    location: SourceLocation
    remediation: str

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


class CompilationError(Exception):
    """Raised when source cannot safely compile into a canonical descriptor."""

    def __init__(self, diagnostics: Sequence[Diagnostic]) -> None:
        self.diagnostics = tuple(sorted(diagnostics))
        super().__init__("; ".join(f"{item.code}: {item.message}" for item in self.diagnostics))


def _sdk_semver(distribution_version: str) -> str:
    """Convert the SDK's controlled PEP 440 release version to SemVer."""

    match = _PYTHON_SDK_PRE_RELEASE.fullmatch(distribution_version)
    if match is None:
        raise RuntimeError(
            "syntara-plugin-sdk version must be a three-part release with an optional "
            "a, b, or rc pre-release suffix to compile a SemVer sdkVersion"
        )
    release = ".".join(match.group(name) for name in ("major", "minor", "patch"))
    phase = match.group("phase")
    if phase is None:
        return release
    return f"{release}-{_SEMVER_PRE_RELEASE_PHASE[phase]}.{match.group('serial')}"


def _compiled_sdk_version(diagnostics: list[Diagnostic]) -> str | None:
    """Return the compiler's SemVer version or append a stable diagnostic."""

    try:
        distribution_version = version("syntara-plugin-sdk")
    except PackageNotFoundError:
        diagnostics.append(
            _diagnostic(
                "SDK_VERSION_UNAVAILABLE",
                "Cannot determine the installed syntara-plugin-sdk version.",
                PLUGIN_MANIFEST_FILENAME,
                "Install syntara-plugin-sdk before compiling this plugin.",
            )
        )
        return None
    try:
        return _sdk_semver(distribution_version)
    except RuntimeError:
        diagnostics.append(
            _diagnostic(
                "SDK_VERSION_INVALID",
                f"Installed syntara-plugin-sdk version {distribution_version!r} is not SemVer-compatible.",
                PLUGIN_MANIFEST_FILENAME,
                "Use an SDK release with a three-part version and optional a, b, or rc prerelease suffix.",
            )
        )
        return None


@dataclass(frozen=True)
class BuildRequest:
    """All explicit inputs needed to compile one plugin workspace.

    ``image_bindings`` must already contain immutable image references when
    compiling a releasable descriptor. Structural validation may defer those
    release-only bindings until the workload image exists. Network resolution
    belongs to a later OCI adapter, which records its resolution in this
    request before invoking this pure compiler.
    """

    root_manifest: Path
    image_bindings: Mapping[str, str] | None = None
    require_image_bindings: bool = True
    bind_workload_images: bool = True
    max_document_bytes: int = _MAX_DOCUMENT_BYTES


@dataclass(frozen=True)
class Plugin:
    """Typed in-process authoring input, equivalent to a root YAML manifest.

    ``assets`` supplies the exact bytes of externally declared source files.
    In particular, a typed plugin declaring ``spec.documentation.path`` must
    provide that Markdown file under the same normalized path.
    """

    document: Mapping[str, Any]
    locations: Mapping[str, SourceLocation] = field(default_factory=dict)
    assets: Mapping[str, bytes] = field(default_factory=dict)


@dataclass(frozen=True)
class Target:
    """Typed in-process plugin target input, equivalent to a target YAML file."""

    path: str
    document: Mapping[str, Any]
    locations: Mapping[str, SourceLocation] = field(default_factory=dict)


@dataclass(frozen=True)
class CompiledAsset:
    """One verified source asset retained for deterministic artifact assembly.

    ``content`` is the exact bounded byte sequence read from the author
    workspace.  The compiler also records the canonical parsed-document digest
    because source formatting is allowed to differ from its semantic value.
    The OCI builder indexes the former; installed schema validation relies on
    the latter.
    """

    path: str
    media_type: str
    content: bytes
    source_digest: str
    canonical_digest: str
    references: tuple[str, ...]

    def index_entry(self) -> dict[str, object]:
        """Return the JSON-safe source-byte inventory entry for this asset."""

        return {
            "canonicalDigest": self.canonical_digest,
            "digest": self.source_digest,
            "mediaType": self.media_type,
            "references": list(self.references),
            "size": len(self.content),
        }


@dataclass(frozen=True)
class CompilationResult:
    """Canonical metadata plus exact workspace assets for an artifact builder."""

    descriptor: Mapping[str, Any]
    assets: Mapping[str, CompiledAsset]
    workload_images: Mapping[str, str] = field(default_factory=dict)
    diagnostics: tuple[Diagnostic, ...] = ()
    deferred_image_bindings: tuple[str, ...] = ()

    @property
    def digest(self) -> str:
        return _canonical_digest(self.descriptor)

    def canonical_json(self) -> bytes:
        return _canonical_bytes(self.descriptor)

    @property
    def asset_index(self) -> Mapping[str, Mapping[str, object]]:
        """Return the deterministic, JSON-safe index of bundled source files."""

        return {path: self.assets[path].index_entry() for path in sorted(self.assets)}


def compile_workspace(request: BuildRequest) -> CompilationResult:
    """Compile one explicit root manifest and its explicitly named targets."""

    root = request.root_manifest.resolve()
    root_document = _read_document(root, root.parent, request.max_document_bytes)
    documents: list[Target] = []
    targets = _declared_target_paths(root_document.value)
    if targets is not None:
        for target_path in targets:
            if not isinstance(target_path, str):
                continue
            target = _resolve_path(
                root.parent, target_path, root_document.location, "TARGET_PATH_INVALID"
            )
            target_document = _read_document(target, root.parent, request.max_document_bytes)
            documents.append(
                Target(
                    path=target_path,
                    document=target_document.value,
                    locations=target_document.locations,
                )
            )
    return _compile(
        plugin=Plugin(root_document.value, root_document.locations),
        targets=documents,
        image_bindings=request.image_bindings or {},
        require_image_bindings=request.require_image_bindings,
        bind_workload_images=request.bind_workload_images,
        root_directory=root.parent,
        typed_assets=None,
        max_document_bytes=request.max_document_bytes,
    )


def compile_model(
    plugin: Plugin, targets: Sequence[Target], *, image_bindings: Mapping[str, str] | None = None
) -> CompilationResult:
    """Compile typed input using exactly the same canonicalization as YAML input."""

    return _compile(
        plugin=plugin,
        targets=targets,
        image_bindings=image_bindings or {},
        require_image_bindings=True,
        bind_workload_images=True,
        root_directory=None,
        typed_assets=plugin.assets,
        max_document_bytes=_MAX_DOCUMENT_BYTES,
    )


@dataclass(frozen=True)
class _LoadedDocument:
    value: Mapping[str, Any]
    location: SourceLocation
    locations: Mapping[str, SourceLocation]


def _compile(
    plugin: Plugin,
    targets: Sequence[Target],
    *,
    image_bindings: Mapping[str, str],
    require_image_bindings: bool,
    bind_workload_images: bool,
    root_directory: Path | None,
    typed_assets: Mapping[str, bytes] | None,
    max_document_bytes: int,
) -> CompilationResult:
    diagnostics: list[Diagnostic] = []
    bundle = load_bundle()
    _validate_contract(
        bundle, "plugin", plugin.document, PLUGIN_MANIFEST_FILENAME, plugin.locations, diagnostics
    )
    _validate_target_declarations(plugin.document, targets, diagnostics)
    canonical_targets, assets = _canonicalize_targets(
        plugin,
        targets,
        bundle,
        root_directory,
        max_document_bytes,
        diagnostics,
    )
    documentation = _documentation_source(
        plugin.document,
        root_directory,
        typed_assets,
        max_document_bytes,
        assets,
        diagnostics,
    )
    _validate_asset_paths(assets, diagnostics)
    _validate_bindings(
        plugin.document,
        canonical_targets,
        image_bindings,
        diagnostics,
        require_image_bindings=require_image_bindings,
    )
    _validate_connection_contracts(canonical_targets, diagnostics)
    _validate_unique_target_identities(canonical_targets, diagnostics)
    if diagnostics:
        raise CompilationError(diagnostics)
    sdk_version = _compiled_sdk_version(diagnostics)
    if diagnostics:
        raise CompilationError(diagnostics)
    descriptor_spec: dict[str, object] = {
        "assets": {key: assets[key].index_entry() for key in sorted(assets)},
        "contractBundleDigest": bundle.digest,
        "sdkVersion": sdk_version,
        "targets": canonical_targets,
        "workloads": _canonical_workloads(
            plugin.document, image_bindings, bind_workload_images=bind_workload_images
        ),
    }
    if documentation is not None:
        descriptor_spec["documentation"] = documentation
    descriptor = {
        "apiVersion": "syntara.io/v1alpha1",
        "kind": "PluginDescriptor",
        "metadata": _ordered(plugin.document["metadata"]),
        "spec": descriptor_spec,
    }
    for target in canonical_targets:
        if target.get("kind") not in STEP_KINDS:
            continue
        try:
            target["step_revision_id"] = step_revision_id(descriptor, target)
        except CanonicalJsonError as error:
            diagnostics.append(
                _diagnostic(
                    "DESCRIPTOR_NUMBER_UNREPRESENTABLE",
                    f"Cannot hash the compiled contract of "
                    f"{target.get('sourcePath', PLUGIN_MANIFEST_FILENAME)!r}: {error}",
                    str(target.get("sourcePath", PLUGIN_MANIFEST_FILENAME)),
                    _NUMBER_REMEDIATION,
                )
            )
    try:
        descriptor_spec["plugin_revision_id"] = plugin_revision_id(descriptor)
    except CanonicalJsonError as error:
        diagnostics.append(
            _diagnostic(
                "DESCRIPTOR_NUMBER_UNREPRESENTABLE",
                f"Cannot hash the compiled contract: {error}",
                PLUGIN_MANIFEST_FILENAME,
                _NUMBER_REMEDIATION,
            )
        )
    for message in revision_errors(descriptor):
        diagnostics.append(
            _diagnostic(
                "DESCRIPTOR_INVALID",
                message,
                PLUGIN_MANIFEST_FILENAME,
                "Correct the compiled revision metadata.",
            )
        )
    for message in validate_document(bundle, "plugin_descriptor", descriptor):
        diagnostics.append(
            _diagnostic(
                "DESCRIPTOR_INVALID",
                message,
                PLUGIN_MANIFEST_FILENAME,
                "Correct the source manifests so the compiled descriptor satisfies its contract.",
            )
        )
    if diagnostics:
        raise CompilationError(diagnostics)
    return CompilationResult(
        descriptor=cast(Mapping[str, Any], _ordered(descriptor)),
        assets={key: assets[key] for key in sorted(assets)},
        workload_images=_source_workload_images(plugin.document),
        deferred_image_bindings=tuple(
            sorted(
                identifier
                for identifier in _required_image_bindings(plugin.document)
                if identifier not in image_bindings
            )
        ),
    )


def _validate_target_declarations(
    document: Mapping[str, Any],
    targets: Sequence[Target],
    diagnostics: list[Diagnostic],
) -> None:
    """Reject duplicate targets and a compiled order that disagrees with the manifest."""

    declared_targets = _declared_target_paths(document)
    paths = [target.path for target in targets]
    if declared_targets is not None and (
        len(set(paths)) != len(paths) or len(set(declared_targets)) != len(declared_targets)
    ):
        diagnostics.append(
            _diagnostic(
                "TARGET_DUPLICATE",
                "Each target must be declared once.",
                PLUGIN_MANIFEST_FILENAME,
                "Remove the duplicate target entry.",
            )
        )
    if declared_targets is not None and list(declared_targets) != paths:
        diagnostics.append(
            _diagnostic(
                "TARGET_DECLARATION_MISMATCH",
                "Targets must be compiled in the root manifest's explicit order.",
                PLUGIN_MANIFEST_FILENAME,
                "Pass exactly the explicitly declared target manifests.",
            )
        )


def _canonicalize_targets(
    plugin: Plugin,
    targets: Sequence[Target],
    bundle: ContractBundle,
    root_directory: Path | None,
    max_document_bytes: int,
    diagnostics: list[Diagnostic],
) -> tuple[list[dict[str, Any]], dict[str, CompiledAsset]]:
    """Validate and normalize target documents in their declared order."""

    canonical_targets: list[dict[str, Any]] = []
    assets: dict[str, CompiledAsset] = {}
    seen_casefold: dict[str, str] = {}
    for target in targets:
        kind = _contract_kind(target.document)
        _validate_contract(
            bundle, kind, target.document, target.path, target.locations, diagnostics
        )
        _report_path_case_collision(target.path, seen_casefold, diagnostics)
        if _contains_cycle(target.document):
            diagnostics.append(
                _diagnostic(
                    "DOCUMENT_RECURSIVE",
                    "YAML anchors may not create recursive documents.",
                    target.path,
                    _RECURSIVE_ALIAS_REMEDIATION,
                )
            )
            continue
        normalized = _normalize_target(
            target.document,
            target.path,
            plugin.document,
            bundle,
            root_directory,
            max_document_bytes,
            assets,
            diagnostics,
        )
        if normalized is not None:
            canonical_targets.append(normalized)
    return canonical_targets, assets


def _report_path_case_collision(
    path: str, seen_casefold: dict[str, str], diagnostics: list[Diagnostic]
) -> None:
    """Report a target path that collides on a case-insensitive filesystem."""

    folded = _path_key(path)
    previous = seen_casefold.setdefault(folded, path)
    if previous == path:
        return
    diagnostics.append(
        _diagnostic(
            "PATH_CASE_COLLISION",
            f"{path!r} collides with {previous!r} on case-insensitive filesystems.",
            path,
            "Use one uniquely cased path.",
        )
    )


def _normalize_target(
    document: Mapping[str, Any],
    path: str,
    plugin: Mapping[str, Any],
    bundle: ContractBundle,
    root_directory: Path | None,
    max_bytes: int,
    assets: dict[str, CompiledAsset],
    diagnostics: list[Diagnostic],
) -> dict[str, Any] | None:
    kind = document.get("kind")
    spec = document.get("spec")
    if not isinstance(spec, Mapping) or kind not in {
        "Action",
        "Control",
        "CredentialRecipe",
        "IntegrationType",
        "Trigger",
    }:
        return None
    target: dict[str, Any] = {
        "kind": kind,
        "identity": f"{plugin.get('metadata', {}).get('namespace', '')}.{plugin.get('metadata', {}).get('name', '')}.{document.get('metadata', {}).get('name', '')}",
        "version": plugin.get("metadata", {}).get("version"),
        "metadata": _ordered(document.get("metadata", {})),
        "sourcePath": path,
    }
    context = _NormalizationContext(
        path=path,
        bundle=bundle,
        root_directory=root_directory,
        max_bytes=max_bytes,
        assets=assets,
        diagnostics=diagnostics,
    )
    if kind == "Action":
        _normalize_action(target, spec, plugin, context)
    elif kind == "Control":
        _normalize_control(target, spec, plugin, context)
    elif kind == "Trigger":
        _normalize_trigger(target, spec, plugin, context)
    elif kind == "IntegrationType":
        _normalize_integration_type(target, spec, context)
    else:
        _normalize_credential_recipe(target, spec, context)
    _record_schema_digests(target, path, diagnostics)
    return cast(dict[str, Any], _ordered(target))


@dataclass
class _NormalizationContext:
    path: str
    bundle: ContractBundle
    root_directory: Path | None
    max_bytes: int
    assets: dict[str, CompiledAsset]
    diagnostics: list[Diagnostic]


def _normalize_action(
    target: dict[str, Any],
    spec: Mapping[str, Any],
    plugin: Mapping[str, Any],
    context: _NormalizationContext,
) -> None:
    runtime = _normalize_action_runtime(spec.get("runtime"), plugin, context)
    target["runtime"] = _ordered(runtime)
    for field_name in ("input", "output"):
        target[field_name] = _target_document_source(spec.get(field_name), field_name, context)
    _normalize_input_presentation(target, spec, context)
    if "error" in spec:
        target["error"] = _target_document_source(spec.get("error"), "error", context)
    for field_name in ("domain", "integrationType"):
        value = spec.get(field_name)
        if value is not None:
            target[field_name] = value


def _normalize_action_runtime(
    raw_runtime: object, plugin: Mapping[str, Any], context: _NormalizationContext
) -> dict[str, Any]:
    runtime = _normalize_runner_runtime(raw_runtime, plugin)
    if runtime.get("kind") == "platform-runner" and "operation" in runtime:
        _normalize_http_operation(runtime, context)
    return runtime


def _normalize_control(
    target: dict[str, Any],
    spec: Mapping[str, Any],
    plugin: Mapping[str, Any],
    context: _NormalizationContext,
) -> None:
    """Normalize control metadata and its selected runner."""

    target["invocation"] = _ordered(spec.get("invocation"))
    target["runtime"] = _ordered(_normalize_step_runtime(spec.get("runtime"), plugin))
    for field_name in ("input", "output"):
        target[field_name] = _target_document_source(spec.get(field_name), field_name, context)
    _normalize_input_presentation(target, spec, context)
    if "error" in spec:
        target["error"] = _target_document_source(spec.get("error"), "error", context)
    if "integrationType" in spec:
        target["integrationType"] = spec["integrationType"]


def _normalize_http_operation(runtime: dict[str, Any], context: _NormalizationContext) -> None:
    operation = runtime.get("operation")
    if not isinstance(operation, Mapping):
        return
    normalized = dict(operation)
    for field_name in ("requestMap", "responseMap"):
        if field_name in normalized:
            normalized[field_name] = _target_document_source(
                normalized[field_name],
                f"runtime/operation/{field_name}",
                context,
                document_kind="http_mapping",
            )
    runtime["operation"] = _ordered(normalized)


def _normalize_trigger(
    target: dict[str, Any],
    spec: Mapping[str, Any],
    plugin: Mapping[str, Any],
    context: _NormalizationContext,
) -> None:
    target["driver"] = spec.get("driver")
    target["runtime"] = _ordered(_normalize_step_runtime(spec.get("runtime"), plugin))
    target["configuration"] = _target_document_source(
        spec.get("configuration"), "configuration", context
    )
    for field_name in ("input", "output"):
        target[field_name] = _target_document_source(spec.get(field_name), field_name, context)
    _normalize_input_presentation(target, spec, context)
    if "error" in spec:
        target["error"] = _target_document_source(spec.get("error"), "error", context)
    if "integrationType" in spec:
        target["integrationType"] = spec["integrationType"]


def _normalize_step_runtime(raw_runtime: object, plugin: Mapping[str, Any]) -> dict[str, Any]:
    """Materialize the shared runner metadata for non-Action step types."""

    return _normalize_runner_runtime(raw_runtime, plugin)


def _normalize_input_presentation(
    target: dict[str, Any], spec: Mapping[str, Any], context: _NormalizationContext
) -> None:
    """Resolve an optional declarative input presentation into the descriptor."""

    presentation = spec.get("inputPresentation")
    if not isinstance(presentation, Mapping):
        return
    target["inputPresentation"] = {
        "renderer": presentation.get("renderer"),
        "uiSchema": _target_document_source(
            presentation.get("uiSchema"),
            "inputPresentation/uiSchema",
            context,
            document_kind="ui_schema",
        ),
    }


def _normalize_runner_runtime(raw_runtime: object, plugin: Mapping[str, Any]) -> dict[str, Any]:
    """Materialize runner metadata shared by every executable step type."""

    runtime = dict(raw_runtime) if isinstance(raw_runtime, Mapping) else {}
    if runtime.get("kind") != "custom-runner":
        return runtime
    plugin_spec = plugin.get("spec", {})
    if not isinstance(plugin_spec, Mapping):
        plugin_spec = {}
    runtime["workload"] = _normalized_runner_workload(runtime, plugin_spec)
    runtime["abi"] = DEFAULT_CONTAINER_ABI
    return runtime


def _normalized_runner_workload(runtime: Mapping[str, Any], plugin_spec: Mapping[str, Any]) -> Any:
    workloads = plugin_spec.get("workloads")
    selected = runtime.get("workload")
    if selected is None and isinstance(workloads, Mapping) and len(workloads) == 1:
        return next(iter(workloads))
    return selected


def _normalize_integration_type(
    target: dict[str, Any], spec: Mapping[str, Any], context: _NormalizationContext
) -> None:
    target["id"] = spec.get("id")
    target["endpointKinds"] = _ordered(spec.get("endpointKinds"))
    target["credentialTypes"] = _ordered(spec.get("credentialTypes"))
    target["configuration"] = _target_document_source(
        spec.get("configuration"), "configuration", context
    )


def _normalize_credential_recipe(
    target: dict[str, Any], spec: Mapping[str, Any], context: _NormalizationContext
) -> None:
    target["id"] = spec.get("id")
    target["integrationType"] = spec.get("integrationType")
    target["credentialSchema"] = _target_document_source(
        spec.get("credentialSchema"), "credentialSchema", context
    )
    target["secretFields"] = _ordered(spec.get("secretFields"))
    target["issuance"] = _ordered(spec.get("issuance"))
    output = spec.get("output")
    if output is not None:
        target["output"] = _target_document_source(output, "output", context)


def _record_schema_digests(
    target: dict[str, Any], path: str, diagnostics: list[Diagnostic]
) -> None:
    """Attach canonical digests for every materialized schema in a target."""

    try:
        digests = schema_digests(target)
    except CanonicalJsonError as error:
        diagnostics.append(
            _diagnostic(
                "SCHEMA_NUMBER_UNREPRESENTABLE",
                f"Cannot hash the schemas of {path!r}: {error}",
                path,
                _NUMBER_REMEDIATION,
            )
        )
        return
    if digests:
        target["schemaDigests"] = digests


def _validate_unique_target_identities(
    targets: Sequence[Mapping[str, Any]], diagnostics: list[Diagnostic]
) -> None:
    """Reject identities shared by any compiled targets, regardless of kind."""

    identities: dict[str, str] = {}
    for target in targets:
        identity = target.get("identity")
        path = target.get("sourcePath", PLUGIN_MANIFEST_FILENAME)
        if not isinstance(identity, str) or not isinstance(path, str):
            continue
        previous = identities.setdefault(identity, path)
        if previous != path:
            diagnostics.append(
                _diagnostic(
                    "COMPILED_IDENTITY_DUPLICATE",
                    f"Compiled identity {identity!r} is declared by both {previous!r} and {path!r}.",
                    path,
                    "Give every target a unique metadata.name, regardless of its step type.",
                )
            )


def _target_document_source(
    source: object,
    field_name: str,
    context: _NormalizationContext,
    *,
    document_kind: Literal["schema", "http_mapping", "ui_schema"] = "schema",
) -> object:
    return _document_source(
        source,
        context.path,
        field_name,
        context.bundle,
        context.root_directory,
        context.max_bytes,
        context.assets,
        context.diagnostics,
        document_kind=document_kind,
    )


def _document_source(
    source: object,
    target_path: str,
    field_name: str,
    bundle: ContractBundle,
    root_directory: Path | None,
    max_bytes: int,
    assets: dict[str, CompiledAsset],
    diagnostics: list[Diagnostic],
    *,
    document_kind: Literal["schema", "http_mapping", "ui_schema"] = "schema",
) -> object:
    if not isinstance(source, Mapping):
        return source
    if source.get("kind") == "inline":
        canonical = _ordered(source.get("value"))
        _validate_typed_document(
            canonical, target_path, diagnostics, bundle, document_kind, field_name
        )
        return canonical
    if source.get("kind") != "asset" or not isinstance(source.get("path"), str):
        return source
    asset_path = source["path"]
    if Path(asset_path).suffix in {".zip", ".gz", ".tgz", ".tar", ".xz", ".bz2"}:
        diagnostics.append(
            _diagnostic(
                "ASSET_ARCHIVE_FORBIDDEN",
                f"Archive asset {asset_path!r} is not allowed.",
                target_path,
                "Extract and reference a bounded JSON or YAML document instead.",
            )
        )
        return None
    try:
        asset_path = _normalise_asset_path(asset_path)
    except ValueError as error:
        diagnostics.append(
            _diagnostic(
                "ASSET_PATH_INVALID",
                str(error),
                target_path,
                "Use a normalized relative POSIX path inside the plugin workspace.",
            )
        )
        return None
    if root_directory is None:
        diagnostics.append(
            _diagnostic(
                "ASSET_UNAVAILABLE",
                f"Typed input cannot resolve asset {asset_path!r} without a workspace.",
                target_path,
                "Use an inline document or compile a workspace.",
            )
        )
        return None
    try:
        resolved = _resolve_path(
            root_directory, asset_path, SourceLocation(target_path), "ASSET_PATH_INVALID"
        )
        raw = _read_regular_file(resolved, max_bytes, root=root_directory)
        value = _parse_asset(resolved, raw)
        if _contains_cycle(value):
            raise ValueError("asset contains recursive YAML aliases")
    except CompilationError as error:
        diagnostics.extend(error.diagnostics)
        return None
    except RecursionError:
        # Deep JSON assets reach _contains_cycle without a parse-time depth
        # bound, so the interpreter stack can overflow here rather than in
        # _parse_asset's guarded YAML branch.
        diagnostics.append(
            _diagnostic(
                "ASSET_INVALID",
                f"Cannot load asset {asset_path!r}: it is nested too deeply to parse.",
                target_path,
                "Use a contained JSON or YAML document within the size limit.",
            )
        )
        return None
    except _NumberTokenError as error:
        diagnostics.append(
            _diagnostic(
                "ASSET_NUMBER_UNREPRESENTABLE",
                f"Asset {asset_path!r} cannot be parsed exactly: {error}",
                target_path,
                _NUMBER_REMEDIATION,
            )
        )
        return None
    except (OSError, ValueError, yaml.YAMLError) as error:
        diagnostics.append(
            _diagnostic(
                "ASSET_INVALID",
                f"Cannot load asset {asset_path!r}: {error}",
                target_path,
                "Use a contained JSON or YAML document within the size limit.",
            )
        )
        return None
    canonical = _ordered(value)
    _validate_typed_document(
        canonical, target_path, diagnostics, bundle, document_kind, field_name, asset_path=asset_path
    )
    try:
        canonical_digest = _canonical_digest(canonical)
    except CanonicalJsonError as error:
        diagnostics.append(
            _diagnostic(
                "ASSET_NUMBER_UNREPRESENTABLE",
                f"Asset {asset_path!r} cannot be canonically hashed: {error}",
                target_path,
                _NUMBER_REMEDIATION,
            )
        )
        return None
    asset = CompiledAsset(
        path=asset_path,
        media_type=_structured_media_type(Path(asset_path), document_kind),
        content=raw,
        source_digest=f"sha256:{sha256(raw).hexdigest()}",
        canonical_digest=canonical_digest,
        references=(f"{target_path}#/spec/{field_name}",),
    )
    _record_compiled_asset(assets, asset, target_path, diagnostics)
    return canonical


def _record_compiled_asset(
    assets: dict[str, CompiledAsset],
    asset: CompiledAsset,
    target_path: str,
    diagnostics: list[Diagnostic],
) -> None:
    """Store one asset, merging references when the same path is reused."""

    existing = assets.get(asset.path)
    if existing is None:
        assets[asset.path] = asset
        return
    if (
        existing.media_type != asset.media_type
        or existing.content != asset.content
        or existing.source_digest != asset.source_digest
        or existing.canonical_digest != asset.canonical_digest
    ):
        diagnostics.append(
            _diagnostic(
                "ASSET_CONFLICT",
                f"Asset {asset.path!r} resolved to different source bytes.",
                target_path,
                "Reference each asset path consistently within the plugin workspace.",
            )
        )
        return
    assets[asset.path] = replace(
        existing, references=tuple(sorted({*existing.references, *asset.references}))
    )


def _documentation_source(
    plugin: Mapping[str, Any],
    root_directory: Path | None,
    typed_assets: Mapping[str, bytes] | None,
    max_bytes: int,
    assets: dict[str, CompiledAsset],
    diagnostics: list[Diagnostic],
) -> dict[str, str] | None:
    """Load required Markdown documentation into the deterministic asset bundle."""
    specification = plugin.get("spec")
    source = specification.get("documentation") if isinstance(specification, Mapping) else None
    if not isinstance(source, Mapping) or not isinstance(source.get("path"), str):
        return None
    try:
        asset_path = _normalise_asset_path(source["path"])
        if not asset_path.endswith(".md"):
            raise ValueError("Documentation must use a .md Markdown path.")
    except ValueError as error:
        diagnostics.append(
            _diagnostic(
                "DOCUMENTATION_PATH_INVALID",
                str(error),
                PLUGIN_MANIFEST_FILENAME,
                "Use a normalized relative .md file inside the plugin workspace.",
            )
        )
        return None
    if root_directory is None and typed_assets is None:
        diagnostics.append(
            _diagnostic(
                "DOCUMENTATION_UNAVAILABLE",
                f"Typed input cannot resolve documentation {asset_path!r} without a workspace.",
                PLUGIN_MANIFEST_FILENAME,
                "Compile a workspace when the root manifest declares documentation.",
            )
        )
        return None
    try:
        if root_directory is None:
            assert typed_assets is not None
            raw = typed_assets[asset_path]
            if not isinstance(raw, bytes):
                raise ValueError("Typed documentation must be bytes.")
            if len(raw) > max_bytes:
                raise ValueError("Typed documentation exceeds the maximum document size.")
        else:
            resolved = _resolve_path(
                root_directory,
                asset_path,
                SourceLocation(PLUGIN_MANIFEST_FILENAME),
                "DOCUMENTATION_PATH_INVALID",
            )
            raw = _read_regular_file(resolved, max_bytes, root=root_directory)
        _validate_markdown(raw)
    except (CompilationError, KeyError) as error:
        if isinstance(error, KeyError):
            diagnostics.append(
                _diagnostic(
                    "DOCUMENTATION_UNAVAILABLE",
                    f"Typed input did not provide documentation {asset_path!r}.",
                    PLUGIN_MANIFEST_FILENAME,
                    "Provide the declared Markdown file through Plugin.assets.",
                )
            )
            return None
        diagnostics.extend(error.diagnostics)
        return None
    except (OSError, UnicodeDecodeError, ValueError) as error:
        diagnostics.append(
            _diagnostic(
                "DOCUMENTATION_INVALID",
                f"Cannot load documentation {asset_path!r}: {error}",
                PLUGIN_MANIFEST_FILENAME,
                "Use a bounded UTF-8 Markdown file inside the plugin workspace.",
            )
        )
        return None
    digest = f"sha256:{sha256(raw).hexdigest()}"
    asset = CompiledAsset(
        path=asset_path,
        media_type="text/markdown",
        content=raw,
        source_digest=digest,
        canonical_digest=digest,
        references=("plugin.yaml#/spec/documentation",),
    )
    if asset_path in assets:
        diagnostics.append(
            _diagnostic(
                "DOCUMENTATION_ASSET_CONFLICT",
                f"Documentation path {asset_path!r} is already used by another asset.",
                PLUGIN_MANIFEST_FILENAME,
                "Use a unique Markdown path for documentation.",
            )
        )
        return None
    assets[asset_path] = asset
    return {"digest": digest, "path": asset_path}


def _canonical_workloads(
    plugin: Mapping[str, Any],
    bindings: Mapping[str, str],
    *,
    bind_workload_images: bool = True,
) -> dict[str, object]:
    result: dict[str, object] = {}
    specification = plugin.get("spec", {})
    if not isinstance(specification, Mapping):
        specification = {}
    workloads = specification.get("workloads")
    if isinstance(workloads, Mapping):
        for workload_id, workload in workloads.items():
            _add_workload_binding(
                result,
                str(workload_id),
                workload.get("image") if isinstance(workload, Mapping) else None,
                bindings,
                bind_workload_images,
            )
    _add_provider_bindings(result, specification, bindings)
    return {key: result[key] for key in sorted(result)}


def _add_workload_binding(
    result: dict[str, object],
    workload_id: str,
    image_id: object,
    bindings: Mapping[str, str],
    bind_workload_images: bool,
) -> None:
    if not bind_workload_images:
        result[workload_id] = {"abi": DEFAULT_CONTAINER_ABI}
        return
    image = bindings.get(image_id) if isinstance(image_id, str) else None
    if image is not None:
        result[workload_id] = {"image": image, "abi": DEFAULT_CONTAINER_ABI}


def _add_provider_bindings(
    result: dict[str, object], specification: Mapping[str, Any], bindings: Mapping[str, str]
) -> None:
    providers = specification.get("providers", [])
    if not isinstance(providers, Sequence) or isinstance(providers, (str, bytes)):
        return
    for provider in providers:
        if not isinstance(provider, Mapping):
            continue
        identifier = str(provider["image"])
        image = bindings.get(identifier)
        if image is not None:
            result[identifier] = {
                "image": image,
                "abi": DEFAULT_PROVIDER_ABI,
                "provider": str(provider["id"]),
            }


def _validate_bindings(
    plugin: Mapping[str, Any],
    targets: Sequence[Mapping[str, Any]],
    bindings: Mapping[str, str],
    diagnostics: list[Diagnostic],
    *,
    require_image_bindings: bool,
) -> None:
    _validate_custom_workload_assignments(plugin, targets, diagnostics)
    _validate_unique_workload_images(plugin, diagnostics)
    _validate_required_image_bindings(plugin, bindings, diagnostics, require_image_bindings)


def _validate_custom_workload_assignments(
    plugin: Mapping[str, Any],
    targets: Sequence[Mapping[str, Any]],
    diagnostics: list[Diagnostic],
) -> None:
    workloads = _root_workloads(plugin)
    custom_targets = [
        target
        for target in targets
        if isinstance(target.get("runtime"), Mapping)
        and target["runtime"].get("kind") == "custom-runner"
    ]
    if not workloads and custom_targets:
        diagnostics.append(
            _diagnostic(
                "WORKLOAD_MISSING",
                "A custom-runner Step type requires a non-empty spec.workloads map.",
                PLUGIN_MANIFEST_FILENAME,
                "Declare at least one workload in plugin.yaml under spec.workloads.",
            )
        )
        return
    declared_workload_ids = set(workloads)
    for target in custom_targets:
        runtime = target["runtime"]
        workload_id = runtime.get("workload")
        source_path = str(target.get("sourcePath") or PLUGIN_MANIFEST_FILENAME)
        if workload_id is None and len(declared_workload_ids) > 1:
            diagnostics.append(
                _diagnostic(
                    "WORKLOAD_STEP_ASSIGNMENT_MISSING",
                    f"Custom-runner target {target.get('identity', '<unknown>')!r} must select a workload when multiple workloads are declared.",
                    source_path,
                    "Set spec.runtime.workload to a workload declared in plugin.yaml.",
                )
            )
        elif workload_id is not None and (
            not isinstance(workload_id, str) or workload_id not in declared_workload_ids
        ):
            diagnostics.append(
                _diagnostic(
                    "WORKLOAD_STEP_ASSIGNMENT_INVALID",
                    f"Custom-runner target {target.get('identity', '<unknown>')!r} references undeclared workload {workload_id!r}.",
                    source_path,
                    "Set spec.runtime.workload to a workload declared in plugin.yaml.",
                )
            )


def _validate_unique_workload_images(
    plugin: Mapping[str, Any], diagnostics: list[Diagnostic]
) -> None:
    id_collisions = set(_root_workloads(plugin)) & _provider_image_ids(plugin)
    for workload_id in sorted(id_collisions):
        diagnostics.append(
            _diagnostic(
                "WORKLOAD_PROVIDER_ID_CONFLICT",
                f"Workload ID {workload_id!r} is also used as a provider image ID.",
                PLUGIN_MANIFEST_FILENAME,
                "Use distinct IDs for named workloads and provider images.",
            )
        )
    collisions = _workload_image_ids(plugin) & _provider_image_ids(plugin)
    for image_id in sorted(collisions):
        diagnostics.append(
            _diagnostic(
                "WORKLOAD_PROVIDER_IMAGE_CONFLICT",
                f"Workload image build ID {image_id!r} is also used by a provider.",
                PLUGIN_MANIFEST_FILENAME,
                "Use a unique logical image build ID for the workload and each provider.",
            )
        )


def _validate_required_image_bindings(
    plugin: Mapping[str, Any],
    bindings: Mapping[str, str],
    diagnostics: list[Diagnostic],
    require_image_bindings: bool,
) -> None:
    for identifier in sorted(_required_image_bindings(plugin)):
        image = bindings.get(identifier)
        if image is None and require_image_bindings:
            diagnostics.append(
                _diagnostic(
                    "IMAGE_BINDING_MISSING",
                    f"No explicit immutable binding was supplied for {identifier!r}.",
                    PLUGIN_MANIFEST_FILENAME,
                    "Supply an image binding for this logical image ID.",
                )
            )
        elif image is not None and not _DIGEST_REFERENCE.fullmatch(image):
            diagnostics.append(
                _diagnostic(
                    "IMAGE_REFERENCE_MUTABLE",
                    f"Image binding for {identifier!r} must be repository@sha256:digest.",
                    PLUGIN_MANIFEST_FILENAME,
                    "Resolve the image to an immutable sha256 digest before compilation.",
                )
            )


def _required_image_bindings(plugin: Mapping[str, Any]) -> set[str]:
    """Return every image build ID declared by a workload or provider."""

    required = _provider_image_ids(plugin) | _workload_image_ids(plugin)
    return required


def _root_workloads(plugin: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return named root workloads."""
    specification = plugin.get("spec", {})
    workloads = specification.get("workloads") if isinstance(specification, Mapping) else None
    return workloads if isinstance(workloads, Mapping) else {}


def _source_workload_images(plugin: Mapping[str, Any]) -> dict[str, str]:
    """Return source image IDs keyed by their logical workload IDs."""

    return {
        str(workload_id): str(workload["image"])
        for workload_id, workload in _root_workloads(plugin).items()
        if isinstance(workload, Mapping) and isinstance(workload.get("image"), str)
    }


def _workload_image_ids(plugin: Mapping[str, Any]) -> set[str]:
    """Return declared image build IDs."""
    return {
        str(workload["image"])
        for workload in _root_workloads(plugin).values()
        if isinstance(workload, Mapping) and isinstance(workload.get("image"), str)
    }


def _provider_image_ids(plugin: Mapping[str, Any]) -> set[str]:
    images: set[str] = set()
    for provider in plugin.get("spec", {}).get("providers", []):
        if isinstance(provider, Mapping):
            images.add(str(provider.get("image")))
    return images


def _validate_connection_contracts(
    targets: Sequence[Mapping[str, Any]], diagnostics: list[Diagnostic]
) -> None:
    """Validate immutable integration and credential links within one plugin."""

    integrations, credentials = _collect_connection_types(targets, diagnostics)
    _validate_credential_integration_links(credentials, integrations, diagnostics)
    _validate_integration_credential_links(integrations, credentials, diagnostics)
    _validate_step_integration_links(targets, integrations, diagnostics)


def _collect_connection_types(
    targets: Sequence[Mapping[str, Any]], diagnostics: list[Diagnostic]
) -> tuple[dict[str, Mapping[str, Any]], dict[str, Mapping[str, Any]]]:
    integrations: dict[str, Mapping[str, Any]] = {}
    credentials: dict[str, Mapping[str, Any]] = {}
    for target in targets:
        kind = target.get("kind")
        if kind == "IntegrationType":
            _record_connection_type("Integration", target, integrations, diagnostics)
        elif kind == "CredentialRecipe":
            _record_connection_type("Credential", target, credentials, diagnostics)
    return integrations, credentials


def _record_connection_type(
    label: str,
    target: Mapping[str, Any],
    records: dict[str, Mapping[str, Any]],
    diagnostics: list[Diagnostic],
) -> None:
    target_id = target.get("id")
    if not isinstance(target_id, str):
        return
    if target_id in records:
        diagnostics.append(
            _diagnostic(
                f"{label.upper()}_TYPE_DUPLICATE",
                f"{label} type {target_id!r} is declared more than once.",
                str(target.get("sourcePath", PLUGIN_MANIFEST_FILENAME)),
                f"Declare each {label.lower()} type identity once per plugin.",
            )
        )
    records[target_id] = target


def _validate_credential_integration_links(
    credentials: Mapping[str, Mapping[str, Any]],
    integrations: Mapping[str, Mapping[str, Any]],
    diagnostics: list[Diagnostic],
) -> None:
    for credential_id, credential in credentials.items():
        integration_id = credential.get("integrationType")
        if not isinstance(integration_id, str) or integration_id not in integrations:
            diagnostics.append(
                _diagnostic(
                    "CREDENTIAL_INTEGRATION_UNDECLARED",
                    f"Credential type {credential_id!r} references undeclared integration {integration_id!r}.",
                    str(credential.get("sourcePath", PLUGIN_MANIFEST_FILENAME)),
                    "Declare the referenced IntegrationType in this plugin.",
                )
            )


def _validate_integration_credential_links(
    integrations: Mapping[str, Mapping[str, Any]],
    credentials: Mapping[str, Mapping[str, Any]],
    diagnostics: list[Diagnostic],
) -> None:
    for integration_id, integration in integrations.items():
        declared_credentials = integration.get("credentialTypes")
        if not isinstance(declared_credentials, list):
            continue
        for credential_id in declared_credentials:
            resolved_credential = (
                credentials.get(credential_id) if isinstance(credential_id, str) else None
            )
            if (
                resolved_credential is None
                or resolved_credential.get("integrationType") != integration_id
            ):
                diagnostics.append(
                    _diagnostic(
                        "INTEGRATION_CREDENTIAL_UNDECLARED",
                        f"Integration type {integration_id!r} references undeclared or incompatible credential type {credential_id!r}.",
                        str(integration.get("sourcePath", PLUGIN_MANIFEST_FILENAME)),
                        "Declare a CredentialRecipe for this integration type in the same plugin.",
                    )
                )


def _validate_step_integration_links(
    targets: Sequence[Mapping[str, Any]],
    integrations: Mapping[str, Mapping[str, Any]],
    diagnostics: list[Diagnostic],
) -> None:
    for target in targets:
        if target.get("kind") not in {"Action", "Control", "Trigger"}:
            continue
        integration_id = target.get("integrationType")
        if integration_id is not None and integration_id not in integrations:
            diagnostics.append(
                _diagnostic(
                    "STEP_INTEGRATION_UNDECLARED",
                    f"Step type references undeclared integration type {integration_id!r}.",
                    str(target.get("sourcePath", PLUGIN_MANIFEST_FILENAME)),
                    "Declare the referenced IntegrationType in this plugin.",
                )
            )


def _declared_target_paths(document: Mapping[str, Any]) -> list[object] | None:
    spec = document.get("spec")
    if not isinstance(spec, Mapping):
        return None
    targets = spec.get("targets")
    return targets if isinstance(targets, list) else None


def _validate_schema_document(
    value: object,
    target_path: str,
    diagnostics: list[Diagnostic],
    field_name: str,
    bundle: ContractBundle,
    *,
    asset_path: str | None,
) -> None:
    if not isinstance(value, Mapping):
        diagnostics.append(
            _diagnostic(
                "SCHEMA_DOCUMENT_INVALID",
                "A schema document must be a JSON object.",
                target_path,
                "Use a JSON Schema object for the document source.",
            )
        )
        return
    try:
        validate_authored_schema(value)
    except SchemaDocumentError as error:
        diagnostics.append(
            _diagnostic(
                error.code,
                error.message,
                target_path,
                "Declare $schema as https://json-schema.org/draft/2020-12/schema.",
            )
        )
        return
    except SchemaError as error:
        if field_name == "input":
            location = _input_schema_location(target_path, asset_path)
            diagnostics.append(_schema_error(location, tuple(error.absolute_path), error.message))
        else:
            diagnostics.append(
                _diagnostic(
                    "SCHEMA_DOCUMENT_INVALID",
                    f"Invalid JSON Schema: {error.message}",
                    target_path,
                    "Correct the JSON Schema before compiling.",
                )
            )
        return
    if field_name == "input":
        location = _input_schema_location(target_path, asset_path)
        _validate_input_deprecations(value, location, bundle, diagnostics)
    if field_name != "error":
        return
    try:
        validate_declared_error_schema(value)
    except SchemaDocumentError as error:
        diagnostics.append(
            _diagnostic(
                error.code,
                error.message,
                target_path,
                "Allow the SDK wrapper error codes (at minimum INVALID_INPUT "
                "and BUSINESS_RULE_FAILED) alongside the step type's own codes.",
            )
        )


def _input_schema_location(target_path: str, asset_path: str | None) -> SourceLocation:
    if asset_path:
        return SourceLocation(asset_path)
    return SourceLocation(target_path, "$/spec/input/value")


def _schema_error(
    location: SourceLocation, path: Sequence[str | int], message: str
) -> Diagnostic:
    pointer = "".join(f"/{str(part).replace('~', '~0').replace('/', '~1')}" for part in path)
    location = replace(location, path=location.path + pointer)
    return Diagnostic(
        "SCHEMA_DOCUMENT_INVALID",
        f"Invalid JSON Schema at {location.path}: {message}",
        location,
        "Correct the JSON Schema before compiling.",
    )


def _validate_input_deprecations(
    schema: Mapping[str, Any],
    location: SourceLocation,
    bundle: ContractBundle,
    diagnostics: list[Diagnostic],
) -> None:
    """Check annotation data only on the input schema's directly declared properties."""

    properties = schema.get("properties", {})
    metadata = bundle.documents["common.schema.json"]["$defs"]["metadata"]
    plugin_version_pattern = metadata["properties"]["version"]["pattern"]
    for name, property_schema in properties.items():
        if isinstance(property_schema, Mapping) and _INPUT_DEPRECATION in property_schema:
            path = ("properties", name, _INPUT_DEPRECATION)
            for suffix, message in _input_deprecation_errors(property_schema, plugin_version_pattern):
                diagnostics.append(_schema_error(location, (*path, *suffix), message))


def _input_deprecation_errors(
    property_schema: Mapping[str, Any], plugin_version_pattern: str
) -> Iterator[tuple[tuple[str, ...], str]]:
    if property_schema.get("deprecated") is not True:
        yield (), f"{_INPUT_DEPRECATION} requires deprecated: true on the same property."
        return
    annotation = property_schema[_INPUT_DEPRECATION]
    if not isinstance(annotation, Mapping):
        yield (), f"{_INPUT_DEPRECATION} must be an object."
        return
    for field_name, value in annotation.items():
        match field_name:
            case "message":
                if not isinstance(value, str) or not value.strip():
                    yield (field_name,), "message must be a nonempty string containing text."
            case "replacement":
                if not isinstance(value, str) or not _NON_ROOT_JSON_POINTER.fullmatch(value):
                    yield (field_name,), "replacement must be a non-root RFC 6901 JSON Pointer."
            case "removalVersion":
                if not isinstance(value, str) or not re.fullmatch(plugin_version_pattern, value):
                    yield (field_name,), "removalVersion must use the Plugin metadata.version syntax."
            case _:
                yield (field_name,), "Use only message, replacement, and removalVersion."


def _validate_typed_document(
    value: object,
    target_path: str,
    diagnostics: list[Diagnostic],
    bundle: ContractBundle,
    document_kind: Literal["schema", "http_mapping", "ui_schema"],
    field_name: str,
    *,
    asset_path: str | None = None,
) -> None:
    """Validate an inert document source according to its declared contract."""

    if document_kind == "schema":
        _validate_schema_document(
            value, target_path, diagnostics, field_name, bundle, asset_path=asset_path
        )
        return
    if document_kind == "ui_schema":
        if not isinstance(value, Mapping):
            diagnostics.append(
                _diagnostic(
                    "UI_SCHEMA_INVALID",
                    "The RJSF uiSchema must be an object.",
                    target_path,
                    "Use a JSON or YAML mapping containing declarative uiSchema options.",
                )
            )
        return
    for message in validate_document(bundle, "http_mapping", value):
        diagnostics.append(
            _diagnostic(
                "HTTP_MAPPING_INVALID",
                message,
                target_path,
                "Use the bounded HTTP mapping format declared by the local contract bundle.",
            )
        )


def _validate_asset_paths(
    assets: Mapping[str, CompiledAsset], diagnostics: list[Diagnostic]
) -> None:
    """Reject source paths that cannot be represented safely on every host."""

    seen_casefold: dict[str, str] = {}
    for path in sorted(assets):
        folded = _path_key(path)
        previous = seen_casefold.setdefault(folded, path)
        if previous != path:
            diagnostics.append(
                _diagnostic(
                    "ASSET_PATH_CASE_COLLISION",
                    f"Asset path {path!r} collides with {previous!r} on case-insensitive filesystems.",
                    path,
                    "Use one uniquely cased asset path.",
                )
            )


def _validate_contract(
    bundle: ContractBundle,
    kind: str,
    document: Mapping[str, Any],
    file: str,
    locations: Mapping[str, SourceLocation],
    diagnostics: list[Diagnostic],
) -> None:
    if kind not in {
        "plugin",
        "action",
        "control",
        "credential_recipe",
        "integration",
        "trigger",
    }:
        diagnostics.append(
            _diagnostic(
                "TARGET_KIND_INVALID",
                "Target kind must be Action, Control, Trigger, IntegrationType, or CredentialRecipe.",
                file,
                "Use one supported target kind.",
            )
        )
        return
    for message in validate_document(
        bundle,
        cast(
            Literal[
                "plugin",
                "action",
                "control",
                "credential_recipe",
                "integration",
                "trigger",
            ],
            kind,
        ),
        document,
    ):
        path = message.partition(":")[0].replace(".", "/")
        diagnostics.append(
            _diagnostic(
                "SCHEMA_INVALID",
                message,
                file,
                "Correct the source document to satisfy the published contract.",
                locations.get(path),
            )
        )


def _contract_kind(document: Mapping[str, Any]) -> str:
    return {
        "Action": "action",
        "Control": "control",
        "CredentialRecipe": "credential_recipe",
        "IntegrationType": "integration",
        "Trigger": "trigger",
    }.get(str(document.get("kind")), "unknown")


def _read_document(path: Path, root: Path, max_bytes: int) -> _LoadedDocument:
    _ensure_contained(path, root)
    try:
        raw = _read_regular_file(path, max_bytes, root=root)
        _reject_yaml_aliases(raw)
        try:
            value = yaml.load(raw, Loader=_StrictNumberLoader)
        except _NumberTokenError as error:
            raise CompilationError(
                [
                    _diagnostic(
                        "DOCUMENT_NUMBER_UNREPRESENTABLE",
                        f"{path.name} cannot be parsed exactly: {error}",
                        str(path),
                        _NUMBER_REMEDIATION,
                    )
                ]
            ) from error
        except RecursionError as error:
            # Raised directly, not as a ValueError: _document_value_error_code
            # inspects the message, and this message embeds the filename,
            # which could itself contain a classifier keyword like "anchors".
            raise CompilationError(
                [
                    _diagnostic(
                        "DOCUMENT_LIMIT_EXCEEDED",
                        f"{path.name} is nested too deeply to parse.",
                        str(path),
                        "Use a bounded YAML document without anchors or aliases.",
                    )
                ]
            ) from error
        _enforce_document_limits(value)
    except OSError as error:
        raise CompilationError(
            [
                _diagnostic(
                    "DOCUMENT_UNREADABLE",
                    f"Cannot read {path.name}: {error}",
                    str(path),
                    "Use a readable regular file inside the plugin workspace.",
                )
            ]
        ) from error
    except ValueError as error:
        message = str(error)
        raise CompilationError(
            [
                _diagnostic(
                    _document_value_error_code(message),
                    message,
                    str(path),
                    "Use a bounded YAML document without anchors or aliases.",
                )
            ]
        ) from error
    except yaml.YAMLError as error:
        recursive = "recursive" in str(error).lower()
        code = "DOCUMENT_RECURSIVE" if recursive else "YAML_INVALID"
        remediation = (
            _RECURSIVE_ALIAS_REMEDIATION if recursive else "Fix the YAML syntax or duplicate key."
        )
        raise CompilationError([_diagnostic(code, str(error), str(path), remediation)]) from error
    if not isinstance(value, Mapping):
        raise CompilationError(
            [
                _diagnostic(
                    "DOCUMENT_INVALID",
                    "A manifest must be a YAML mapping.",
                    str(path),
                    "Use an object at the document root.",
                )
            ]
        )
    if _contains_cycle(value):
        raise CompilationError(
            [
                _diagnostic(
                    "DOCUMENT_RECURSIVE",
                    "YAML anchors may not create recursive documents.",
                    str(path),
                    _RECURSIVE_ALIAS_REMEDIATION,
                )
            ]
        )
    relative_file = str(path.relative_to(root))
    return _LoadedDocument(
        value=value,
        location=SourceLocation(file=relative_file),
        locations=_yaml_locations(raw, relative_file),
    )


def _document_value_error_code(message: str) -> str:
    """Map a bounded-document guard message to its diagnostic code."""

    if "larger than" in message:
        return "DOCUMENT_TOO_LARGE"
    if "anchors" in message:
        return "YAML_ALIAS_FORBIDDEN"
    return "DOCUMENT_LIMIT_EXCEEDED"


class _NumberTokenError(ValueError):
    """A numeric token an IEEE 754 double cannot carry exactly."""


class _StrictNumberLoader(UniqueKeyLoader):
    """The unique-key loader with the I-JSON number policy applied to floats."""


def _construct_checked_float(loader: _StrictNumberLoader, node: yaml.Node) -> float:
    value = SafeConstructor.construct_yaml_float(loader, node)
    _check_number_token(str(node.value), value)
    return value


_StrictNumberLoader.add_constructor(
    "tag:yaml.org,2002:float", _construct_checked_float
)


def _check_number_token(token: str, value: float) -> None:
    """Apply the exact-integer policy before a decimal token rounds to binary64.

    ``json`` and ``yaml`` convert every decimal and exponent token to a float
    first, so ``9007199254740993.0`` would silently become ``...992.0`` before
    the canonical serializer could reject it. Comparing the token's decimal
    value against the parsed double preserves the author's intent.
    """

    try:
        decimal = Decimal(token.replace("_", ""))
    except InvalidOperation:
        if ":" not in token:
            # Exotic YAML scalar forms keep their PyYAML semantics.
            return
        try:
            decimal = _sexagesimal_decimal(token)
        except ValueError:
            raise _NumberTokenError(
                f"number {token} is not a supported YAML numeric form"
            ) from None
    if decimal != decimal.to_integral_value():
        return
    if not math.isfinite(value) or decimal != Decimal(value):
        raise _NumberTokenError(
            f"number {token} is not exactly representable as an IEEE 754 double"
        )


def _sexagesimal_decimal(token: str) -> Decimal:
    """Compute the exact base-60 value of a YAML sexagesimal float token.

    PyYAML rounds these scalars to a double as it constructs them, so the
    guard needs the pre-rounding value. Raises ``ValueError`` for any token
    that is not a plain sexagesimal float.
    """

    body = token.replace("_", "")
    sign = Decimal(1)
    if body.startswith(("-", "+")):
        sign = Decimal(-1) if body[0] == "-" else Decimal(1)
        body = body[1:]
    if "e" in body or "E" in body:
        raise ValueError(token)
    whole, _, fraction = body.partition(".")
    result = Decimal(0)
    for group in whole.split(":"):
        if not group.isdigit():
            raise ValueError(token)
        result = result * 60 + Decimal(group)
    scale = Decimal(1)
    if fraction:
        for group in fraction.split(":"):
            if not group.isdigit():
                raise ValueError(token)
            scale /= 60
            result += Decimal(group) * scale
    return sign * result


def _checked_json_float(token: str) -> float:
    value = float(token)
    _check_number_token(token, value)
    return value


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Reject duplicate JSON property names before the last value wins.

    JSON parsing keeps the last duplicate silently, so a schema asset with
    ``{"type": "string", "type": "integer"}`` would hash as if it declared
    only the integer. Keys are compared after escape decoding, so ``"type"``
    and ``"\\u0074ype"`` collide as RFC 8785 requires.
    """

    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON object key {key!r}")
        result[key] = value
    return result


def _parse_asset(path: Path, raw: bytes) -> object:
    if path.suffix == _JSON_SUFFIX:
        return json.loads(
            raw,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_float=_checked_json_float,
        )
    if path.suffix in {".yaml", ".yml"}:
        _reject_yaml_aliases(raw)
        try:
            value = yaml.load(raw, Loader=_StrictNumberLoader)
        except RecursionError as error:
            raise ValueError("asset is nested too deeply to parse.") from error
        _enforce_document_limits(value)
        return value
    raise ValueError("only .json, .yaml, and .yml assets are supported")


def _structured_media_type(
    path: Path, document_kind: Literal["schema", "http_mapping", "ui_schema"]
) -> str:
    """Return the source-byte media type for a bounded structured document."""

    if document_kind == "schema":
        return (
            "application/schema+json" if path.suffix == _JSON_SUFFIX else "application/schema+yaml"
        )
    return "application/json" if path.suffix == _JSON_SUFFIX else "application/yaml"


def _validate_markdown(raw: bytes) -> None:
    """Reject ambiguous binary/non-text documentation before it enters an artifact."""
    if b"\x00" in raw:
        raise ValueError("documentation contains a NUL byte")
    _ = raw.decode("utf-8")


def _normalise_asset_path(raw: str) -> str:
    """Validate an authored asset location before it becomes an OCI tar entry."""

    if not raw:
        raise ValueError("Asset path must not be empty.")
    if raw != unicodedata.normalize("NFC", raw):
        raise ValueError("Asset paths must use Unicode NFC normalization.")
    if "\\" in raw or raw.startswith("/") or PurePosixPath(raw).is_absolute():
        raise ValueError("Asset paths must be relative POSIX paths.")
    if len(raw) > 1024:
        raise ValueError("Asset paths must not exceed 1024 characters.")
    if any(ord(character) < 32 or ord(character) == 127 for character in raw):
        raise ValueError("Asset paths must not contain control characters.")
    parts = raw.split("/")
    if any(part in {"", ".", ".."} or part.startswith(".") for part in parts):
        raise ValueError("Asset paths must not contain empty, hidden, '.' or '..' segments.")
    return str(PurePosixPath(raw))


def _read_regular_file(path: Path, max_bytes: int, *, root: Path) -> bytes:
    nofollow = getattr(os, "O_NOFOLLOW", None)
    directory = getattr(os, "O_DIRECTORY", None)
    if nofollow is None or directory is None:
        raise OSError("the platform does not support no-follow file opens")
    try:
        relative = path.relative_to(root.resolve())
    except ValueError as error:
        raise OSError("path escapes the workspace") from error
    flags = os.O_RDONLY | nofollow | getattr(os, "O_CLOEXEC", 0)
    directory_descriptor = os.open(root, flags | directory)
    try:
        for component in relative.parts[:-1]:
            next_descriptor = os.open(component, flags | directory, dir_fd=directory_descriptor)
            os.close(directory_descriptor)
            directory_descriptor = next_descriptor
        descriptor = os.open(relative.parts[-1], flags, dir_fd=directory_descriptor)
    finally:
        os.close(directory_descriptor)
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise OSError("path is not a regular file")
        if metadata.st_size > max_bytes:
            raise ValueError(f"document is larger than {max_bytes} bytes")
        chunks: list[bytes] = []
        remaining = max_bytes + 1
        while remaining:
            chunk = os.read(descriptor, min(64 * 1024, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > max_bytes:
            raise ValueError(f"document is larger than {max_bytes} bytes")
        return raw
    finally:
        os.close(descriptor)


def _reject_yaml_aliases(raw: bytes) -> None:
    for token in yaml.scan(raw):
        if isinstance(token, (AliasToken, AnchorToken)):
            raise ValueError("YAML anchors and aliases are not supported")


def _enforce_document_limits(value: object) -> None:
    pending: list[tuple[object, int]] = [(value, 1)]
    nodes = 0
    while pending:
        item, depth = pending.pop()
        nodes += 1
        if nodes > _MAX_DOCUMENT_NODES:
            raise ValueError(f"document exceeds {_MAX_DOCUMENT_NODES} nodes")
        if depth > _MAX_DOCUMENT_DEPTH:
            raise ValueError(f"document exceeds {_MAX_DOCUMENT_DEPTH} nesting levels")
        if isinstance(item, Mapping):
            pending.extend((child, depth + 1) for child in item.values())
        elif isinstance(item, (list, tuple)):
            pending.extend((child, depth + 1) for child in item)


def _resolve_path(root: Path, relative: str, location: SourceLocation, code: str) -> Path:
    candidate = (root / relative).resolve()
    try:
        candidate.relative_to(root.resolve())
    except ValueError as error:
        raise CompilationError(
            [
                _diagnostic(
                    code,
                    f"{relative!r} escapes the plugin workspace.",
                    location.file,
                    "Use a relative path inside the plugin workspace.",
                )
            ]
        ) from error
    if not candidate.is_file():
        raise CompilationError(
            [
                _diagnostic(
                    code,
                    f"{relative!r} is not a regular file.",
                    location.file,
                    "Reference an existing regular file inside the plugin workspace.",
                )
            ]
        )
    return candidate


def _ensure_contained(path: Path, root: Path) -> None:
    try:
        path.relative_to(root.resolve())
    except ValueError as error:
        raise CompilationError(
            [
                _diagnostic(
                    "PATH_OUTSIDE_WORKSPACE",
                    f"{path} escapes the plugin workspace.",
                    str(path),
                    "Use a contained root manifest.",
                )
            ]
        ) from error


def _contains_cycle(value: object, ancestors: set[int] | None = None) -> bool:
    ancestors = ancestors or set()
    if not isinstance(value, (Mapping, list, tuple)):
        return False
    identifier = id(value)
    if identifier in ancestors:
        return True
    return any(
        _contains_cycle(item, ancestors | {identifier})
        for item in (value.values() if isinstance(value, Mapping) else value)
    )


def _path_key(path: str) -> str:
    """Filesystem-safe comparison key for explicit manifest paths."""

    return unicodedata.normalize("NFC", path).casefold()


def _yaml_locations(raw: bytes, file: str) -> Mapping[str, SourceLocation]:
    """Return JSON-pointer-like locations without coupling adapters to PyYAML nodes."""

    root = yaml.compose(raw)
    locations: dict[str, SourceLocation] = {"$": SourceLocation(file=file)}
    if root is not None:
        _record_yaml_locations(root, file, locations, set(), "")
    return locations


def _record_yaml_locations(
    node: yaml.Node,
    file: str,
    locations: dict[str, SourceLocation],
    visited: set[int],
    pointer: str,
) -> None:
    if id(node) in visited:
        return
    visited.add(id(node))
    locations[pointer] = SourceLocation(
        file=file,
        path=f"$/{pointer}" if pointer else "$",
        line=node.start_mark.line + 1,
        column=node.start_mark.column + 1,
    )
    if isinstance(node, yaml.MappingNode):
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode):
                _record_yaml_locations(
                    value, file, locations, visited, f"{pointer}/{key.value}".strip("/")
                )
    elif isinstance(node, yaml.SequenceNode):
        for index, value in enumerate(node.value):
            _record_yaml_locations(value, file, locations, visited, f"{pointer}/{index}".strip("/"))


def _ordered(value: object) -> object:
    if isinstance(value, Mapping):
        return {str(key): _ordered(value[key]) for key in sorted(value, key=str)}
    if isinstance(value, list):
        return [_ordered(item) for item in value]
    return value


def _canonical_bytes(value: object) -> bytes:
    """Return the RFC 8785 canonical bytes shared with the contracts package."""

    return canonical_json_bytes(value)


def _canonical_digest(value: object) -> str:
    """Return the RFC 8785 canonical SHA-256 digest of one descriptor value."""

    return canonical_json_digest(value)


def _diagnostic(
    code: str, message: str, file: str, remediation: str, location: SourceLocation | None = None
) -> Diagnostic:
    return Diagnostic(code, message, location or SourceLocation(file=file), remediation)
