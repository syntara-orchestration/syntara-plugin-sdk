"""The shared unique-key YAML loader and its bounded entry point.

Both the workspace compiler and the packaged-plugin bindings wrapper parse
YAML with the same rules: duplicate mapping keys are
rejected, and complex (unhashable) mapping keys surface as a constructor
error instead of a raw ``TypeError``. This module is the single loader both
parsers use so their accepted document sets stay aligned.

``load_bounded_yaml`` adds the compiler's source-document bounds for readers
of untrusted author input: anchors and aliases are rejected, and depth and
node limits are enforced on the event stream before any object is built.
"""

from __future__ import annotations

from typing import Any

import yaml
from yaml.constructor import ConstructorError

__all__ = [
    "MAX_DOCUMENT_DEPTH",
    "MAX_DOCUMENT_NODES",
    "UniqueKeyLoader",
    "YamlLimitError",
    "construct_unique_mapping",
    "load_bounded_yaml",
]

MAX_DOCUMENT_DEPTH = 100
MAX_DOCUMENT_NODES = 10_000

_NODE_EVENTS = (yaml.ScalarEvent, yaml.SequenceStartEvent, yaml.MappingStartEvent)
_COLLECTION_START_EVENTS = (yaml.SequenceStartEvent, yaml.MappingStartEvent)
_COLLECTION_END_EVENTS = (yaml.SequenceEndEvent, yaml.MappingEndEvent)


class YamlLimitError(ValueError):
    """A YAML document uses anchors or aliases, or exceeds a structure bound."""


class UniqueKeyLoader(yaml.SafeLoader):
    """A YAML loader that rejects duplicate mapping keys."""


def construct_unique_mapping(
    loader: UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            duplicate = key in mapping
        except TypeError:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "unsupported unhashable mapping key",
                key_node.start_mark,
            ) from None
        if duplicate:
            raise ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueKeyLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, construct_unique_mapping
)


def load_bounded_yaml(raw: bytes) -> Any:
    """Parse one YAML document under the compiler's source-document bounds.

    Anchors and aliases are rejected, and the depth and node limits are
    checked on the parser's event stream before the document is composed, so
    no alias is expanded and no recursive construction runs on an unbounded
    document. Limits follow the compiler's counting: every value and
    collection is one node at depth one more than its enclosing collections,
    and scalar mapping keys are not counted.

    Raises ``YamlLimitError`` for a bound violation and ``yaml.YAMLError`` for
    syntax, duplicate-key, unsupported-tag, and invalid tagged-value errors.
    PyYAML's safe constructors raise plain ``ValueError``, ``KeyError``,
    ``AttributeError``, ``OverflowError``, or ``IndexError`` for values such
    as ``!!bool maybe``, very long sexagesimal floats, or empty ``!!int``
    scalars; those become a ``ConstructorError`` so callers handle one
    parse-error type.

    The size of ``raw`` is the caller's to bound: only the structural limits
    are enforced here. An empty or comment-only document parses to ``None``,
    and error messages keep the length of the offending token, so callers
    should cap what they print.
    """

    _check_event_stream(raw)
    try:
        return yaml.load(raw, Loader=UniqueKeyLoader)
    except RecursionError:
        raise YamlLimitError("document is nested too deeply to parse") from None
    except (ValueError, KeyError, AttributeError, TypeError, OverflowError, IndexError) as error:
        raise ConstructorError(
            None, None, f"cannot construct a value: {error}", None
        ) from error


def _check_event_stream(raw: bytes) -> None:
    """Reject anchors, aliases, and over-limit structure without composing."""

    # One entry per open collection: True for a mapping whose next node is a key.
    expecting_key: list[bool | None] = []
    nodes = 0
    for event in yaml.parse(raw, Loader=UniqueKeyLoader):
        _reject_anchor_or_alias(event)
        if isinstance(event, _COLLECTION_END_EVENTS):
            expecting_key.pop()
        elif isinstance(event, _NODE_EVENTS):
            nodes = _record_node(event, expecting_key, nodes)


def _reject_anchor_or_alias(event: yaml.Event) -> None:
    if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
        raise YamlLimitError("must not use YAML anchors or aliases")


def _record_node(event: yaml.Event, expecting_key: list[bool | None], nodes: int) -> int:
    """Count one node and update the key/value expectations of open mappings."""

    expectation = expecting_key[-1] if expecting_key else None
    if expectation is not None:
        expecting_key[-1] = not expectation
    if not (expectation is True and isinstance(event, yaml.ScalarEvent)):
        nodes += 1
        _reject_over_limit(nodes, len(expecting_key))
    if isinstance(event, _COLLECTION_START_EVENTS):
        expecting_key.append(True if isinstance(event, yaml.MappingStartEvent) else None)
    return nodes


def _reject_over_limit(nodes: int, depth: int) -> None:
    if nodes > MAX_DOCUMENT_NODES:
        raise YamlLimitError(f"exceeds {MAX_DOCUMENT_NODES} nodes")
    if depth + 1 > MAX_DOCUMENT_DEPTH:
        raise YamlLimitError(f"exceeds {MAX_DOCUMENT_DEPTH} nesting levels")
