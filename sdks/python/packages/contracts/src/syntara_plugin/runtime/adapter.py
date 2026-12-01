"""Adapter that dispatches container invocations to typed Python steps."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from typing import Any, Protocol, runtime_checkable
from urllib.parse import unquote

from syntara_plugin.contracts import (
    CanonicalJsonError,
    build_validator,
    canonical_json_bytes,
    canonical_json_digest,
)

from . import _telemetry, invoke
from .abi import ContainerInvocationError
from .bindings import (
    InstalledStepManifest,
    StepBinding,
    StepBindingError,
    StepBindings,
    StepDescriptor,
    _thaw_json_document,
    validate_executable_step_binding,
)
from .container import (
    ContainerInvocation,
    ContainerResult,
    ContainerStepHandler,
    FailureCode,
    StepRegistry,
    _PartialResultReporter,
)
from .context import ExecutionContext
from .credential_callback import CallbackCredentialProvider
from .execution import StepExecutionError
from .outcome import StandardOutputWrapper, thaw_json
from .step import BaseStep

_REFERENCE = re.compile(r"^[A-Za-z0-9._:-]{1,256}$")
_INVALID_STEP_RESPONSE = "The step returned an invalid response."
# Inline business output is capped at this canonical-JSON size. On deliberate
# failures, error metadata shares this budget and reduces the inline allowance.
_MAX_INLINE_RESULT_BYTES = 2_000_000
_PARTIAL_DEFINITIONS_KEYWORD = "$defs"

_PARTIAL_SCHEMA_MAP_KEYWORDS = frozenset(
    {
        _PARTIAL_DEFINITIONS_KEYWORD,
        "definitions",
        "dependentSchemas",
        "patternProperties",
        "properties",
    }
)
_PARTIAL_SCHEMA_LIST_KEYWORDS = frozenset({"allOf", "anyOf", "oneOf"})
_PARTIAL_SCHEMA_SINGLE_KEYWORDS = frozenset(
    {"additionalProperties", "else", "propertyNames", "then", "unevaluatedProperties"}
)
_PARTIAL_SCHEMA_OMIT_KEYWORDS = frozenset(
    {"required", "minProperties", "dependentRequired"}
)
_PARTIAL_SCHEMA_PRESERVED_KEYWORDS = frozenset(
    {"not", "if", "items", "prefixItems", "contains"}
)
_ANCHOR_SCHEMA_MAP_KEYWORDS = (
    _PARTIAL_DEFINITIONS_KEYWORD,
    "definitions",
    "properties",
    "patternProperties",
    "dependentSchemas",
)
_ANCHOR_SCHEMA_SINGLE_KEYWORDS = (
    "additionalProperties",
    "unevaluatedProperties",
    "unevaluatedItems",
    "propertyNames",
    "items",
    "contains",
    "contentSchema",
    "not",
    "if",
    "then",
    "else",
)
_ANCHOR_SCHEMA_LIST_KEYWORDS = ("allOf", "anyOf", "oneOf", "prefixItems")


def _is_partial_object_schema(
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any] | None = None,
    seen_references: frozenset[tuple[int, str]] = frozenset(),
    resource_root: Mapping[str, Any] | None = None,
) -> bool:
    """Whether a schema node describes an object view that may be incomplete."""

    root = schema if root_schema is None else root_schema
    resource = _schema_resource(schema, resource_root or root)
    target, next_references = _resolve_unseen_reference(
        schema, root, resource, seen_references
    )
    if target is not None:
        return _is_partial_object_schema(
            target, root, next_references, resource
        )
    if _schema_declares_object(schema):
        return True
    return _schema_has_partial_object_branches(schema, root, seen_references, resource)


def _resolve_unseen_reference(
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any],
    resource: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
) -> tuple[Mapping[str, Any] | None, frozenset[tuple[int, str]]]:
    reference = schema.get("$ref")
    if not isinstance(reference, str):
        return None, seen_references
    reference_key = (id(resource), reference)
    if reference_key in seen_references:
        return None, seen_references
    target = _resolve_local_schema(root_schema, reference, resource)
    if not isinstance(target, Mapping):
        return None, seen_references
    return target, seen_references | {reference_key}


def _schema_declares_object(schema: Mapping[str, Any]) -> bool:
    schema_type = schema.get("type")
    return (
        schema_type == "object"
        or (isinstance(schema_type, list) and "object" in schema_type)
        or any(
            keyword in schema
            for keyword in (
                "properties",
                "required",
                "additionalProperties",
                "patternProperties",
                "dependentRequired",
                "dependentSchemas",
                "minProperties",
                "maxProperties",
                "propertyNames",
                "unevaluatedProperties",
            )
        )
    )


def _schema_has_partial_object_branches(
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    resource: Mapping[str, Any],
) -> bool:
    all_of = schema.get("allOf")
    if _has_partial_object_branch(
        all_of, root_schema, seen_references, resource, require_all=False
    ):
        return True
    return any(
        _has_partial_object_branch(
            schema.get(keyword), root_schema, seen_references, resource, require_all=True
        )
        for keyword in ("anyOf", "oneOf")
    )


def _has_partial_object_branch(
    branches: Any,
    root_schema: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    resource: Mapping[str, Any],
    *,
    require_all: bool,
) -> bool:
    if not isinstance(branches, list) or not branches:
        return False
    matches = [
        isinstance(branch, Mapping)
        and _is_partial_object_schema(branch, root_schema, seen_references, resource)
        for branch in branches
    ]
    return all(matches) if require_all else any(matches)


@runtime_checkable
class ResultObjectStore(Protocol):
    """Execution-Plane boundary that externalizes an oversized business result.

    The SDK hands the serialized business result and its content digest to the
    object store and receives back a Syntara-identity reference to carry on
    ``ContainerResult.object_reference``. The SDK never owns storage, transport,
    or addressing policy; the host supplies the implementation.
    """

    def store(self, payload: bytes, *, content_digest: str) -> str:
        """Persist ``payload`` and return its object-store reference identity."""
        ...


def _schema_resource(
    schema: Any, current_resource: Mapping[str, Any]
) -> Mapping[str, Any]:
    """Return the nearest schema resource root for a schema node."""

    if isinstance(schema, Mapping) and "$id" in schema:
        return schema
    return current_resource


def _resolve_local_schema(
    root_schema: Mapping[str, Any],
    reference: str,
    resource_root: Mapping[str, Any] | None = None,
) -> Any | None:
    """Resolve a local JSON Pointer or anchor against its output schema."""

    if not reference.startswith("#"):
        return None
    fragment = unquote(reference[1:])
    resource = root_schema if resource_root is None else resource_root
    if not fragment:
        return resource
    if not fragment.startswith("/"):
        return _find_schema_anchor(resource, fragment, resource, set())
    return _resolve_json_pointer(resource, fragment)


def _find_schema_anchor(
    schema: Any,
    anchor: str,
    resource: Mapping[str, Any],
    seen: set[int],
) -> Any | None:
    if not isinstance(schema, Mapping) or id(schema) in seen:
        return None
    seen.add(id(schema))
    if schema is not resource and "$id" in schema:
        return None
    if schema.get("$anchor") == anchor:
        return schema
    for child in _schema_children(schema):
        found = _find_schema_anchor(child, anchor, resource, seen)
        if found is not None:
            return found
    return None


def _schema_children(schema: Mapping[str, Any]) -> Iterator[Any]:
    for keyword in _ANCHOR_SCHEMA_MAP_KEYWORDS:
        children = schema.get(keyword)
        if isinstance(children, Mapping):
            yield from children.values()
    for keyword in _ANCHOR_SCHEMA_SINGLE_KEYWORDS:
        yield schema.get(keyword)
    for keyword in _ANCHOR_SCHEMA_LIST_KEYWORDS:
        children = schema.get(keyword)
        if isinstance(children, list):
            yield from children


def _resolve_json_pointer(resource: Mapping[str, Any], fragment: str) -> Any | None:
    current: Any = resource
    for raw_segment in fragment[1:].split("/"):
        segment = raw_segment.replace("~1", "/").replace("~0", "~")
        if not isinstance(current, Mapping) or segment not in current:
            return None
        current = current[segment]
    return current


def _conditional_schema_members(
    schema: Any,
    root_schema: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]] = frozenset(),
    resource_root: Mapping[str, Any] | None = None,
) -> set[str]:
    """Collect the object members a conditional schema uses at this level."""

    if not isinstance(schema, Mapping):
        return set()
    resource = _schema_resource(schema, resource_root or root_schema)
    reference = schema.get("$ref")
    if isinstance(reference, str):
        reference_key = (id(resource), reference)
        if reference_key not in seen_references:
            target = _resolve_local_schema(root_schema, reference, resource)
            if isinstance(target, Mapping):
                return _conditional_schema_members(
                    target, root_schema, seen_references | {reference_key}, resource
                ) | _conditional_schema_members(
                    {key: value for key, value in schema.items() if key != "$ref"},
                    root_schema,
                    seen_references,
                    resource,
                )
    members = {
        name for name in schema.get("required", []) if isinstance(name, str)
    }
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        members.update(name for name in properties if isinstance(name, str))
    for keyword in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for branch in branches:
                members.update(
                    _conditional_schema_members(
                        branch, root_schema, seen_references, resource
                    )
                )
    negated = schema.get("not")
    if isinstance(negated, Mapping):
        members.update(
            _conditional_schema_members(
                negated, root_schema, seen_references, resource
            )
        )
    return members


def _conditional_property_schemas(
    schema: Any,
    root_schema: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]] = frozenset(),
    resource_root: Mapping[str, Any] | None = None,
) -> dict[str, list[Any]]:
    """Collect same-level property declarations from conditional branches."""

    if not isinstance(schema, Mapping):
        return {}
    resource = _schema_resource(schema, resource_root or root_schema)
    referenced = _conditional_property_reference(
        schema, root_schema, seen_references, resource
    )
    if referenced is not None:
        return referenced
    properties: dict[str, list[Any]] = {}
    declared = schema.get("properties")
    if isinstance(declared, Mapping):
        properties.update({name: [subschema] for name, subschema in declared.items()})
    _merge_conditional_property_branches(
        properties, schema, root_schema, seen_references, resource
    )
    return properties


def _conditional_property_reference(
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    resource: Mapping[str, Any],
) -> dict[str, list[Any]] | None:
    reference = schema.get("$ref")
    if not isinstance(reference, str):
        return None
    reference_key = (id(resource), reference)
    if reference_key in seen_references:
        return None
    target = _resolve_local_schema(root_schema, reference, resource)
    if not isinstance(target, Mapping):
        return None
    properties = _conditional_property_schemas(
        target, root_schema, seen_references | {reference_key}, resource
    )
    siblings = {key: value for key, value in schema.items() if key != "$ref"}
    sibling_properties = _conditional_property_schemas(
        siblings, root_schema, seen_references, resource
    )
    for name, values in sibling_properties.items():
        properties.setdefault(name, []).extend(values)
    return properties


def _merge_conditional_property_branches(
    properties: dict[str, list[Any]],
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    resource: Mapping[str, Any],
) -> None:
    for keyword in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            for branch in branches:
                for name, values in _conditional_property_schemas(
                    branch, root_schema, seen_references, resource
                ).items():
                    properties.setdefault(name, []).extend(values)


def _conditional_partial_guard(
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any],
    resource_root: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Require a selector when a partial object supplies branch-specific fields."""

    condition = schema.get("if")
    then_schema = schema.get("then")
    else_schema = schema.get("else")
    if not isinstance(condition, Mapping) or not (
        isinstance(then_schema, Mapping) or isinstance(else_schema, Mapping)
    ):
        return None
    selectors = _conditional_schema_members(condition, root_schema, resource_root=resource_root)
    if not selectors:
        return None
    then_members = _conditional_schema_members(
        then_schema, root_schema, resource_root=resource_root
    )
    else_members = _conditional_schema_members(
        else_schema, root_schema, resource_root=resource_root
    )
    branch_members = then_members ^ else_members
    then_properties = _conditional_property_schemas(
        then_schema, root_schema, resource_root=resource_root
    )
    else_properties = _conditional_property_schemas(
        else_schema, root_schema, resource_root=resource_root
    )
    for name in then_members & else_members:
        if then_properties.get(name, []) != else_properties.get(name, []):
            branch_members.add(name)
    branch_members.difference_update(selectors)
    if not branch_members:
        return None
    branch_field_present = {
        "not": {
            "anyOf": [{"required": [name]} for name in sorted(branch_members)]
        }
    }
    selector_present = _conditional_selector_presence_schema(
        condition, root_schema, resource_root=resource_root
    ) or {"required": sorted(selectors)}
    return {"anyOf": [branch_field_present, selector_present]}


def _conditional_selector_presence_schema(
    schema: Any,
    root_schema: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]] = frozenset(),
    resource_root: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Keep conditional selector alternatives when requiring a partial discriminator."""

    if not isinstance(schema, Mapping):
        return None
    resource = _schema_resource(schema, resource_root or root_schema)
    reference = schema.get("$ref")
    if isinstance(reference, str):
        reference_key = (id(resource), reference)
        if reference_key not in seen_references:
            target = _resolve_local_schema(root_schema, reference, resource)
            if isinstance(target, Mapping):
                referenced = _conditional_selector_presence_schema(
                    target, root_schema, seen_references | {reference_key}, resource
                )
                siblings = _conditional_selector_presence_schema(
                    {key: value for key, value in schema.items() if key != "$ref"},
                    root_schema,
                    seen_references,
                    resource,
                )
                parts = [part for part in (referenced, siblings) if part is not None]
                if len(parts) == 1:
                    return parts[0]
                if parts:
                    return {"allOf": parts}

    selector_names = {
        name for name in schema.get("required", []) if isinstance(name, str)
    }
    properties = schema.get("properties")
    if isinstance(properties, Mapping):
        selector_names.update(name for name in properties if isinstance(name, str))
    parts: list[dict[str, Any]] = []
    if selector_names:
        parts.append({"required": sorted(selector_names)})
    for keyword in ("allOf", "anyOf", "oneOf"):
        branches = schema.get(keyword)
        if isinstance(branches, list):
            branch_schemas = [
                branch_schema
                for branch in branches
                if (branch_schema := _conditional_selector_presence_schema(
                    branch, root_schema, seen_references, resource
                )) is not None
            ]
            if branch_schemas:
                parts.append({keyword: branch_schemas})
    negated = schema.get("not")
    if isinstance(negated, Mapping):
        negated_selectors = _conditional_selector_presence_schema(
            negated, root_schema, seen_references, resource
        )
        if negated_selectors is not None:
            # Negation can determine which branch applies, but its selector
            # fields still need to be present to make a partial unambiguous.
            parts.append(negated_selectors)
    if len(parts) == 1:
        return parts[0]
    if parts:
        return {"allOf": parts}
    return None


def _dependent_schema_partial_guards(
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any],
    resource_root: Mapping[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Require dependency triggers when their schemas govern supplied fields."""

    dependent_schemas = schema.get("dependentSchemas")
    if not isinstance(dependent_schemas, Mapping):
        return []
    guards = []
    for trigger, dependent_schema in dependent_schemas.items():
        if not isinstance(trigger, str):
            continue
        members = _conditional_schema_members(
            dependent_schema, root_schema, resource_root=resource_root
        )
        members.discard(trigger)
        if not members:
            continue
        dependent_field_present = {
            "anyOf": [{"required": [name]} for name in sorted(members)]
        }
        guards.append({
            "anyOf": [
                {"not": dependent_field_present},
                {"required": [trigger]},
            ]
        })
    return guards


def _attach_partial_resource_definitions(
    partial: Any,
    resource: Mapping[str, Any],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
) -> None:
    """Attach generated recursive definitions to their owning schema resource."""

    resource_entry = partial_definitions.get(id(resource))
    if resource_entry is None or not resource_entry[1] or not isinstance(partial, MutableMapping):
        return

    source_resource, generated_definitions = resource_entry
    source_definitions = source_resource.get(_PARTIAL_DEFINITIONS_KEYWORD)
    partial_resource_definitions = partial.get(_PARTIAL_DEFINITIONS_KEYWORD)
    definitions = (
        dict(source_definitions) if isinstance(source_definitions, Mapping) else {}
    )
    if isinstance(partial_resource_definitions, Mapping):
        definitions.update(partial_resource_definitions)
    definitions.update(generated_definitions)
    partial[_PARTIAL_DEFINITIONS_KEYWORD] = definitions
    if isinstance(source_resource, MutableMapping):
        source_resource[_PARTIAL_DEFINITIONS_KEYWORD] = definitions


def _partial_schema_reference(
    schema: Mapping[str, Any],
    root: Mapping[str, Any],
    resource: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
    partial_reference_names: dict[tuple[int, str], str],
) -> Any | None:
    reference = schema.get("$ref")
    if not isinstance(reference, str):
        return None
    reference_key = (id(resource), reference)
    target = _resolve_local_schema(root, reference, resource)
    if not isinstance(target, Mapping):
        return None
    if reference_key in seen_references:
        result = _recursive_partial_schema_reference(
            schema,
            target,
            reference_key,
            root,
            resource,
            seen_references,
            partial_definitions,
            partial_reference_names,
        )
    else:
        expanded = _partial_schema(
            target,
            root,
            seen_references | {reference_key},
            partial_definitions,
            partial_reference_names,
            resource,
        )
        result = _partial_schema_reference_siblings(
            schema,
            expanded,
            root,
            resource,
            seen_references,
            partial_definitions,
            partial_reference_names,
        )
    if schema is resource:
        _attach_partial_resource_definitions(result, resource, partial_definitions)
    return result


def _recursive_partial_schema_reference(
    schema: Mapping[str, Any],
    target: Mapping[str, Any],
    reference_key: tuple[int, str],
    root: Mapping[str, Any],
    resource: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
    partial_reference_names: dict[tuple[int, str], str],
) -> Any:
    partial_name = partial_reference_names.get(reference_key)
    if partial_name is None:
        partial_name = _allocate_partial_definition_name(
            resource, partial_definitions, partial_reference_names
        )
        partial_reference_names[reference_key] = partial_name
        resource_definitions = partial_definitions[id(resource)][1]
        partial_definition: dict[str, Any] = {}
        resource_definitions[partial_name] = partial_definition
        partial_definition.update(
            _partial_schema(
                target,
                root,
                seen_references,
                partial_definitions,
                partial_reference_names,
                resource,
            )
        )
    partial_reference = {
        "$ref": f"#/{_PARTIAL_DEFINITIONS_KEYWORD}/{partial_name}"
    }
    return _partial_schema_reference_siblings(
        schema,
        partial_reference,
        root,
        resource,
        seen_references,
        partial_definitions,
        partial_reference_names,
    )


def _allocate_partial_definition_name(
    resource: Mapping[str, Any],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
    partial_reference_names: Mapping[tuple[int, str], str],
) -> str:
    resource_entry = partial_definitions.get(id(resource))
    if resource_entry is None:
        resource_entry = (resource, {})
        partial_definitions[id(resource)] = resource_entry
    resource_definitions = resource_entry[1]
    declared_definitions = resource.get(_PARTIAL_DEFINITIONS_KEYWORD, {})
    name_index = len(partial_reference_names)
    partial_name = f"__syntara_partial_{name_index}"
    while (
        isinstance(declared_definitions, Mapping)
        and partial_name in declared_definitions
    ) or partial_name in resource_definitions:
        name_index += 1
        partial_name = f"__syntara_partial_{name_index}"
    return partial_name


def _partial_schema_reference_siblings(
    schema: Mapping[str, Any],
    expanded: Any,
    root: Mapping[str, Any],
    resource: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
    partial_reference_names: dict[tuple[int, str], str],
) -> Any:
    siblings = {keyword: value for keyword, value in schema.items() if keyword != "$ref"}
    if not siblings:
        return expanded
    return {
        "allOf": [
            expanded,
            _partial_schema(
                siblings,
                root,
                seen_references,
                partial_definitions,
                partial_reference_names,
                resource,
            ),
        ]
    }


def _partial_schema_mapping(
    value: Mapping[str, Any],
    root: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
    partial_reference_names: dict[tuple[int, str], str],
    resource: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        name: _partial_schema(
            subschema,
            root,
            seen_references,
            partial_definitions,
            partial_reference_names,
            resource,
        )
        for name, subschema in value.items()
    }


def _partial_schema_alternatives(
    schema: Mapping[str, Any],
    keyword: str,
    branches: list[Any],
    root: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
    partial_reference_names: dict[tuple[int, str], str],
    resource: Mapping[str, Any],
    partial: dict[str, Any],
) -> None:
    transformed = [
        _partial_schema(
            branch,
            root,
            seen_references,
            partial_definitions,
            partial_reference_names,
            resource,
        )
        for branch in branches
    ]
    object_union = bool(transformed) and all(
        isinstance(original, Mapping)
        and isinstance(partial_branch, Mapping)
        and (
            _is_partial_object_schema(original, root, resource_root=resource)
            or _is_partial_object_schema(partial_branch, root, resource_root=resource)
        )
        for original, partial_branch in zip(branches, transformed, strict=True)
    )
    if keyword == "oneOf" and (
        _is_partial_object_schema(schema, root, resource_root=resource) or object_union
    ):
        partial.setdefault("allOf", []).append({"anyOf": transformed})
    elif keyword == "allOf":
        partial.setdefault("allOf", []).extend(transformed)
    else:
        partial[keyword] = transformed


def _partial_schema_keyword(
    keyword: str,
    value: Any,
    root: Mapping[str, Any],
    seen_references: frozenset[tuple[int, str]],
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]],
    partial_reference_names: dict[tuple[int, str], str],
    resource: Mapping[str, Any],
) -> Any:
    if keyword in _PARTIAL_SCHEMA_MAP_KEYWORDS and isinstance(value, Mapping):
        return _partial_schema_mapping(
            value,
            root,
            seen_references,
            partial_definitions,
            partial_reference_names,
            resource,
        )
    if keyword in _PARTIAL_SCHEMA_SINGLE_KEYWORDS:
        return _partial_schema(
            value,
            root,
            seen_references,
            partial_definitions,
            partial_reference_names,
            resource,
        )
    return value


def _partial_schema(
    schema: Any,
    root_schema: Mapping[str, Any] | None = None,
    seen_references: frozenset[tuple[int, str]] = frozenset(),
    partial_definitions: dict[int, tuple[Mapping[str, Any], dict[str, Any]]] | None = None,
    partial_reference_names: dict[tuple[int, str], str] | None = None,
    resource_root: Mapping[str, Any] | None = None,
) -> Any:
    """Build a schema for partial objects, relaxing object completeness only."""

    if not isinstance(schema, Mapping):
        return schema
    root = root_schema or schema
    resource = _schema_resource(schema, resource_root or root)
    partial_defs = partial_definitions if partial_definitions is not None else {}
    partial_names = partial_reference_names if partial_reference_names is not None else {}
    expanded_reference = _partial_schema_reference(
        schema, root, resource, seen_references, partial_defs, partial_names
    )
    if expanded_reference is not None:
        return expanded_reference
    partial: dict[str, Any] = {}
    for keyword, value in schema.items():
        if keyword in _PARTIAL_SCHEMA_OMIT_KEYWORDS:
            continue
        if keyword in _PARTIAL_SCHEMA_LIST_KEYWORDS and isinstance(value, list):
            _partial_schema_alternatives(
                schema,
                keyword,
                value,
                root,
                seen_references,
                partial_defs,
                partial_names,
                resource,
                partial,
            )
            continue
        if keyword in {_PARTIAL_DEFINITIONS_KEYWORD, "definitions"}:
            # Keep originals so array item references still enforce the full
            # item schema. Object-property references are expanded below.
            partial[keyword] = value
        elif keyword in _PARTIAL_SCHEMA_PRESERVED_KEYWORDS:
            # These schemas define exclusions, branch selection, or complete
            # array values. Applying object-subset rules inside them changes
            # their meaning, so preserve their original validation semantics.
            partial[keyword] = value
        else:
            partial[keyword] = _partial_schema_keyword(
                keyword,
                value,
                root,
                seen_references,
                partial_defs,
                partial_names,
                resource,
            )
    conditional_guard = _conditional_partial_guard(schema, root, resource)
    guards = _dependent_schema_partial_guards(schema, root, resource)
    if conditional_guard is not None:
        guards.append(conditional_guard)
    if guards:
        constraints = partial.setdefault("allOf", [])
        if isinstance(constraints, list):
            constraints.extend(guards)
    if schema is resource:
        _attach_partial_resource_definitions(partial, resource, partial_defs)
    return partial


def _partial_result_validator(
    output_schema: Mapping[str, Any],
) -> Callable[[Mapping[str, Any]], None]:
    """Build a validator that accepts schema-compatible partial object views."""

    source_schema = _thaw_json_document(output_schema)
    partial_definitions: dict[
        int, tuple[Mapping[str, Any], dict[str, Any]]
    ] = {}
    partial_schema = _partial_schema(
        source_schema,
        source_schema,
        partial_definitions=partial_definitions,
        partial_reference_names={},
    )
    for keyword in (_PARTIAL_DEFINITIONS_KEYWORD, "definitions"):
        if keyword in source_schema:
            if (
                keyword == _PARTIAL_DEFINITIONS_KEYWORD
                and isinstance(partial_schema.get(keyword), Mapping)
            ):
                definitions = dict(source_schema[keyword])
                definitions.update(partial_schema[keyword])
                partial_schema[keyword] = definitions
            else:
                partial_schema.setdefault(keyword, source_schema[keyword])
    validator = build_validator(partial_schema)

    def validate(data: Mapping[str, Any]) -> None:
        try:
            valid = validator.is_valid(_thaw_json_document(data))
        except Exception:
            valid = False
        if not valid:
            raise ValueError("partial result is incompatible with the output schema")

    return validate


def _execution_context(
    invocation: ContainerInvocation,
) -> ExecutionContext:
    """Build the transport-independent context for one container invocation."""

    context = ExecutionContext(
        credential_provider=invocation.credential_provider,
        invocation_id=invocation.invocation_id,
        runtime_context=invocation.runtime_context,
        cancellation=invocation.cancellation,
        _partial_result_reporter=invocation._partial_result_reporter,
    )
    if isinstance(invocation.credential_provider, CallbackCredentialProvider):
        object.__setattr__(context, "_toolbox", invocation.credential_provider._public_toolbox)
    return context


def _applied_output_schema_digest(binding: StepBinding) -> str:
    """Return the digest of the output schema the executor actually applies.

    The digest is computed over the descriptor's declared output schema in the
    SDK's normative canonical JSON form, so equivalent schemas hash identically
    across language SDKs. Binding the digest to the applied schema keeps the
    terminal ``Result`` self-describing: a digest-resolving consumer reads the
    same schema the business result was validated against.
    """

    return canonical_json_digest(_thaw_json_document(binding.descriptor.output_schema))


def _place_business_result(
    result: Mapping[str, Any],
    object_store: ResultObjectStore | None,
    *,
    inline_limit_bytes: int = _MAX_INLINE_RESULT_BYTES,
) -> tuple[Mapping[str, Any] | None, str | None]:
    """Return the business result as inline output or an object-store reference.

    A result within the supplied inline bound travels inline. A larger result
    is externalized through ``object_store``; when no store is wired, an
    oversized result is a safe ABI violation rather than a silently truncated
    response. Failed outcomes pass a lower bound so output and error JSON fit
    together within the container message budget.
    """

    invalid_result = False
    try:
        payload = canonical_json_bytes(thaw_json(result))
    except (CanonicalJsonError, RecursionError):
        invalid_result = True
    if invalid_result:
        raise ContainerInvocationError(
            FailureCode.ABI_VIOLATION,
            _INVALID_STEP_RESPONSE,
            outcome="unknown",
        )
    if len(payload) <= inline_limit_bytes:
        return json.loads(payload), None
    if object_store is None:
        raise ContainerInvocationError(
            FailureCode.ABI_VIOLATION,
            "The business result exceeds the inline limit and no object store is configured.",
            outcome="unknown",
        )
    content_digest = "sha256:" + hashlib.sha256(payload).hexdigest()
    store_failed = False
    reference = ""
    try:
        reference = object_store.store(payload, content_digest=content_digest)
    except Exception:
        store_failed = True
    if store_failed:
        raise ContainerInvocationError(
            FailureCode.ABI_VIOLATION,
            "The business result could not be externalized to the object store.",
            outcome="unknown",
        )
    if not isinstance(reference, str) or not _REFERENCE.fullmatch(reference):
        raise ContainerInvocationError(
            FailureCode.ABI_VIOLATION,
            "The object store returned an invalid result reference.",
            outcome="unknown",
        )
    return None, reference


def _container_result(
    wrapper: StandardOutputWrapper,
    output_schema_digest: str,
    error_schema_digest: str,
    object_store: ResultObjectStore | None,
) -> ContainerResult:
    """Map the complete runtime envelope onto the container ABI result.

    ``ContainerResult`` is the transport representation of a valid SDK
    outcome: status, status message, optional output, and optional error
    metadata all survive the mapping. Inline versus object-reference placement
    applies to any business output, regardless of whether the step type deliberately
    returned a nonzero status. Exceptions that cannot produce a valid wrapper
    are mapped separately to the container ``Failure`` event.
    """

    output: Mapping[str, Any] | None = None
    object_reference: str | None = None
    business_result = wrapper.result
    error_result = (
        wrapper.error.model_dump(mode="json") if wrapper.error is not None else None
    )
    inline_output_limit = _MAX_INLINE_RESULT_BYTES
    if error_result is not None:
        # The EP gRPC channel is capped at 2 MiB. Keep output and error JSON
        # together below the SDK's 2,000,000-byte result budget, leaving room
        # for protobuf fields and the invocation envelope.
        inline_output_limit -= len(canonical_json_bytes(error_result))
    if business_result is not None:
        if not isinstance(business_result, Mapping):
            raise ContainerInvocationError(
                FailureCode.ABI_VIOLATION,
                _INVALID_STEP_RESPONSE,
                outcome="unknown",
            )
        output, object_reference = _place_business_result(
            business_result,
            object_store,
            inline_limit_bytes=inline_output_limit,
        )

    error = wrapper.error
    invalid_wrapper = False
    try:
        return ContainerResult(
            output_schema_digest,
            output=output,
            object_reference=object_reference,
            status_code=wrapper.status_code,
            status_message=wrapper.status_message,
            error_result=error_result,
            error_schema_digest=error_schema_digest if error is not None else "",
        )
    except (TypeError, ValueError):
        invalid_wrapper = True
    if invalid_wrapper:
        raise ContainerInvocationError(
            FailureCode.ABI_VIOLATION,
            _INVALID_STEP_RESPONSE,
            outcome="unknown",
        )


def container_step_for_binding(
    binding: StepBinding,
    *,
    object_store: ResultObjectStore | None = None,
    step_revision_id: str | None = None,
) -> ContainerStepHandler:
    """Wrap one step type as a container handler.

    The handler validates the invocation's raw JSON inputs against the installed
    manifest schema for a custom-runner Step, invokes the public
    ``runtime.invoke()`` operation, and converts its typed output into a
    ``ContainerResult``. The wrapper's business result and status fields map
    onto the terminal ``Result`` envelope. The output schema digest is the
    canonical digest of the declared schema applied by ``runtime.invoke()``;
    that public operation also verifies any digest in the invocation context.

    A ``ContainerInvocationError`` raised from ``run()`` propagates unchanged
    so the container service reports it as a terminal failure with its code,
    message, retryability, and outcome preserved.

    A successful business result that exceeds the inline limit is externalized
    through ``object_store`` and carried as an ``object_reference``; without a
    store, an oversized result is a safe ABI violation.
    """

    validate_executable_step_binding(binding.descriptor, binding.step)
    output_schema_digest = _applied_output_schema_digest(binding)
    partial_validator = _partial_result_validator(binding.descriptor.output_schema)

    def execute(invocation: ContainerInvocation) -> ContainerResult:
        if invocation.step_revision_id != (step_revision_id or binding.descriptor.step_identity):
            raise ContainerInvocationError(
                FailureCode.NOT_FOUND,
                "The requested step type is not available in this container image.",
                outcome="not_started",
            )
        reporter = invocation._partial_result_reporter
        if isinstance(reporter, _PartialResultReporter):
            reporter.set_validator(partial_validator)
        context = _execution_context(invocation)
        try:
            wrapper = invoke(binding, invocation.inputs, context)
        except StepExecutionError as error:
            raise ContainerInvocationError(
                error.failure_code,
                error.safe_message,
                outcome=error.outcome,
            ) from error
        with _telemetry.measure_detail("container_result"):
            return _container_result(
                wrapper,
                output_schema_digest,
                wrapper.error_schema_digest or "",
                object_store,
            )

    def handler(invocation: ContainerInvocation) -> ContainerResult:
        telemetry = _telemetry.runtime_telemetry
        if telemetry is None:
            return execute(invocation)
        with telemetry.measure("container_invocation") as measurement:
            result = execute(invocation)
            measurement.failed = result.status_code != 0
            return result

    return handler


def container_step_for_installed_manifest(
    step: BaseStep[Any, Any],
    *,
    installed_step: InstalledStepManifest,
    object_store: ResultObjectStore | None = None,
) -> ContainerStepHandler:
    """Wrap one custom-runner step type with its trusted installed identity and schema."""

    descriptor = StepDescriptor.for_installed_step(step, installed_step)
    return container_step_for_binding(StepBinding(descriptor, step), object_store=object_store)


def container_step_for_bindings(
    bindings: StepBindings,
    *,
    object_store: ResultObjectStore | None = None,
) -> ContainerStepHandler:
    """Wrap step type bindings as a handler resolving by step type identity.

    This helper uses declared identities and is intended for local invocation.
    Server startup uses resolved revisions with :func:`container_step_for_binding`.
    """

    def handler(invocation: ContainerInvocation) -> ContainerResult:
        try:
            binding = bindings.binding(invocation.step_revision_id)
            return container_step_for_binding(binding, object_store=object_store)(invocation)
        except StepBindingError:
            message = "The requested step type is not available in this container image."
            raise ContainerInvocationError(
                FailureCode.NOT_FOUND,
                message,
                outcome="not_started",
            ) from None

    return handler


def step_registry_from_bindings(
    bindings: StepBindings,
    *,
    object_store: ResultObjectStore | None = None,
) -> StepRegistry:
    """Build a container type registry with one handler per step type.

    This local helper uses declared identities. Server startup supplies exact
    resolved revision IDs separately from their installed descriptors.
    """

    handlers = {
        step_identity: container_step_for_binding(
            bindings.binding(step_identity), object_store=object_store
        )
        for step_identity in bindings.step_identities
    }
    if not handlers:
        message = "at least one step type must be registered"
        raise ValueError(message)
    return StepRegistry(handlers)
