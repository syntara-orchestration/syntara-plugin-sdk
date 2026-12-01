"""Bounded YAML loading shared by source-document readers."""

from __future__ import annotations

import pytest
import yaml
from syntara_plugin.runtime.yaml_loader import (
    MAX_DOCUMENT_DEPTH,
    MAX_DOCUMENT_NODES,
    YamlLimitError,
    load_bounded_yaml,
)

BILLION_LAUGHS = b"""\
a: &a [x, x, x, x, x, x, x, x, x]
b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]
c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b]
d: &d [*c, *c, *c, *c, *c, *c, *c, *c, *c]
"""


def _nested_sequence(depth: int) -> bytes:
    """Return a document whose innermost scalar sits at ``depth``."""

    return b"[" * (depth - 1) + b"1" + b"]" * (depth - 1)


def _flat_sequence(nodes: int) -> bytes:
    """Return a root sequence holding ``nodes - 1`` scalars."""

    return b"[" + b",".join([b"1"] * (nodes - 1)) + b"]"


def test_valid_documents_load_like_the_unique_key_loader() -> None:
    raw = b"apiVersion: v1\nspec:\n  items:\n    - name: a\n      count: 2\n    - {name: b}\n"

    assert load_bounded_yaml(raw) == yaml.safe_load(raw)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"a: &x 1\nb: 2\n", id="unused-anchor"),
        pytest.param(b"a: &x 1\nb: *x\n", id="alias"),
        pytest.param(b"a: &a [*a]\n", id="recursive-alias"),
        pytest.param(b"base: &base {x: 1}\nchild:\n  <<: *base\n", id="merge-alias"),
        pytest.param(BILLION_LAUGHS, id="billion-laughs"),
    ],
)
def test_anchors_and_aliases_are_rejected_before_construction(raw: bytes) -> None:
    with pytest.raises(YamlLimitError, match="must not use YAML anchors or aliases"):
        load_bounded_yaml(raw)


def test_duplicate_keys_stay_rejected() -> None:
    with pytest.raises(yaml.YAMLError, match="duplicate key 'a'"):
        load_bounded_yaml(b"a: 1\na: 2\n")


def test_unsafe_tags_stay_rejected() -> None:
    with pytest.raises(yaml.YAMLError, match="could not determine a constructor"):
        load_bounded_yaml(b"a: !!python/object/apply:os.system ['true']\n")


def test_depth_limit_boundary() -> None:
    at_limit = _nested_sequence(MAX_DOCUMENT_DEPTH)
    assert load_bounded_yaml(at_limit) is not None

    over_limit = _nested_sequence(MAX_DOCUMENT_DEPTH + 1)
    with pytest.raises(YamlLimitError, match=f"exceeds {MAX_DOCUMENT_DEPTH} nesting levels"):
        load_bounded_yaml(over_limit)


def test_node_limit_boundary() -> None:
    at_limit = _flat_sequence(MAX_DOCUMENT_NODES)
    assert len(load_bounded_yaml(at_limit)) == MAX_DOCUMENT_NODES - 1

    over_limit = _flat_sequence(MAX_DOCUMENT_NODES + 1)
    with pytest.raises(YamlLimitError, match=f"exceeds {MAX_DOCUMENT_NODES} nodes"):
        load_bounded_yaml(over_limit)


def test_scalar_mapping_keys_do_not_count_as_nodes() -> None:
    entries = MAX_DOCUMENT_NODES - 1
    raw = b"\n".join(b"k%d: 0" % index for index in range(entries))

    assert len(load_bounded_yaml(raw)) == entries


def test_scalar_mapping_keys_do_not_add_depth() -> None:
    raw = b"k: " + _nested_sequence(MAX_DOCUMENT_DEPTH - 1)

    assert load_bounded_yaml(raw) is not None


def test_collection_keys_are_bounded_before_construction() -> None:
    raw = b"? " + _nested_sequence(MAX_DOCUMENT_DEPTH + 5) + b"\n: 1\n"

    with pytest.raises(YamlLimitError, match="nesting levels"):
        load_bounded_yaml(raw)


def test_deep_nesting_is_rejected_without_recursion_error() -> None:
    with pytest.raises(YamlLimitError, match="nesting levels"):
        load_bounded_yaml(b"a: " + b"[" * 5000 + b"]" * 5000)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"a: !!bool maybe\n", id="bool-key-error"),
        pytest.param(b"a: !!timestamp nope\n", id="timestamp-attribute-error"),
        pytest.param(b"a: 2020-02-30\n", id="date-value-error"),
        pytest.param(b"a: !!int abc\n", id="int-value-error"),
        pytest.param(b"a: 1" + b":00" * 200 + b".5\n", id="sexagesimal-overflow-error"),
        pytest.param(b'a: !!int ""\n', id="empty-int-index-error"),
        pytest.param(b'a: !!float ""\n', id="empty-float-index-error"),
    ],
)
def test_invalid_tagged_values_are_yaml_errors(raw: bytes) -> None:
    with pytest.raises(yaml.constructor.ConstructorError, match="cannot construct a value"):
        load_bounded_yaml(raw)


def test_recursion_error_during_construction_is_a_limit_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*_args: object, **_kwargs: object) -> object:
        raise RecursionError("maximum recursion depth exceeded")

    monkeypatch.setattr(yaml, "load", explode)

    with pytest.raises(YamlLimitError, match="nested too deeply to parse"):
        load_bounded_yaml(b"a: 1\n")


def test_syntax_errors_propagate_as_yaml_errors() -> None:
    with pytest.raises(yaml.YAMLError):
        load_bounded_yaml(b"a: [1, 2\n")
