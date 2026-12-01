"""RuntimeBinding source loading applies the compiler's bounded YAML policy."""

from __future__ import annotations

import json
import os
import re
import threading
from pathlib import Path

import pytest
import yaml
from syntara_plugin.runtime.yaml_loader import (
    MAX_DOCUMENT_DEPTH,
    MAX_DOCUMENT_NODES,
    UniqueKeyLoader,
    YamlLimitError,
    load_bounded_yaml,
)
from syntara_plugin.sdk.authoring import _enforce_document_limits
from syntara_plugin.sdk.cli import _read_runtime_binding_source, main
from syntara_plugin.sdk.settings import SettingsError

_MAX_SOURCE_BYTES = 1_048_576
_REPOSITORY_ROOT = Path(__file__).resolve().parents[4]

_REJECTED_SOURCES = {
    "anchor": (b"apiVersion: &v syntara.io/v1alpha1\nkind: RuntimeBinding\n", "anchors or aliases"),
    "alias": (b"a: &x 1\nb: *x\n", "anchors or aliases"),
    "recursive-alias": (b"a: &a [*a]\n", "anchors or aliases"),
    "billion-laughs": (
        b"a: &a [x, x, x, x, x, x, x, x, x]\n"
        b"b: &b [*a, *a, *a, *a, *a, *a, *a, *a, *a]\n"
        b"c: &c [*b, *b, *b, *b, *b, *b, *b, *b, *b]\n",
        "anchors or aliases",
    ),
    "duplicate-key": (b"kind: RuntimeBinding\nkind: RuntimeBinding\n", "duplicate key"),
    "deep-nesting": (b"spec: " + b"[" * 5000 + b"]" * 5000 + b"\n", "nesting levels"),
    "too-many-nodes": (
        b"spec: [" + b",".join([b"1"] * MAX_DOCUMENT_NODES) + b"]\n",
        f"exceeds {MAX_DOCUMENT_NODES} nodes",
    ),
    "oversized": (b"a: " + b"x" * _MAX_SOURCE_BYTES + b"\n", "between 1 byte and 1 MiB"),
    "empty": (b"", "between 1 byte and 1 MiB"),
    "unsafe-tag": (b"a: !!python/object/apply:os.system ['true']\n", "not valid YAML"),
    "invalid-tagged-bool": (b"a: !!bool maybe\n", "not valid YAML"),
    "invalid-timestamp": (b"a: !!timestamp nope\n", "not valid YAML"),
    "invalid-date": (b"a: 2020-02-30\n", "not valid YAML"),
    "sexagesimal-overflow": (b"a: 1" + b":00" * 200 + b".5\n", "not valid YAML"),
    "empty-tagged-int": (b'a: !!int ""\n', "not valid YAML"),
    "empty-tagged-float": (b'a: !!float ""\n', "not valid YAML"),
}
_JSON_CASES = ("alias", "deep-nesting", "oversized", "invalid-tagged-bool")


@pytest.fixture
def workspace(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    directory = tmp_path / "binding"
    assert main(["init", str(directory), "--template", "custom-workload"]) == 0
    capsys.readouterr()
    return directory


def _padded_source(total: int) -> bytes:
    """Return a valid mapping padded by a comment to exactly ``total`` bytes."""

    head = b"kind: RuntimeBinding\n#"
    return head + b"x" * (total - len(head) - 1) + b"\n"


@pytest.mark.parametrize(("content", "message"), _REJECTED_SOURCES.values(), ids=_REJECTED_SOURCES)
def test_validate_reports_rejected_sources_as_one_cli_error(
    workspace: Path, capsys: pytest.CaptureFixture[str], content: bytes, message: str
) -> None:
    binding = workspace / "runtime-bindings.yaml"
    binding.write_bytes(content)

    code = main(["validate", str(workspace / "plugin.yaml"), "--runtime-bindings", str(binding)])

    captured = capsys.readouterr()
    assert code == 2
    assert captured.err.startswith("error: ")
    assert message in captured.err
    assert "Traceback" not in captured.err
    assert len(captured.err) < 2048


@pytest.mark.parametrize("case", _JSON_CASES)
def test_validate_json_reports_rejected_sources(
    workspace: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    content, message = _REJECTED_SOURCES[case]
    binding = workspace / "runtime-bindings.yaml"
    binding.write_bytes(content)

    code = main(
        ["validate", str(workspace / "plugin.yaml"), "--runtime-bindings", str(binding), "--json"]
    )

    payload = json.loads(capsys.readouterr().out)
    assert code == 2
    assert payload["ok"] is False
    assert payload["error"]["kind"] == "SettingsError"
    assert message in payload["error"]["message"]


@pytest.mark.parametrize("case", ["alias", "deep-nesting", "oversized", "invalid-tagged-bool"])
def test_build_rejects_sources_before_building_images(
    workspace: Path, capsys: pytest.CaptureFixture[str], case: str
) -> None:
    content, message = _REJECTED_SOURCES[case]
    binding = workspace / "runtime-bindings.yaml"
    binding.write_bytes(content)

    code = main(
        [
            "build",
            str(workspace / "plugin.yaml"),
            "--runtime-bindings",
            str(binding),
            "--output",
            str(workspace / "dist/plugin.oci.tar"),
        ]
    )

    captured = capsys.readouterr()
    assert code == 1
    assert message in captured.err
    assert "Traceback" not in captured.err
    assert not (workspace / "dist").exists()


def test_inspect_keeps_oversized_sources_bounded(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The compile fallback enforces the same 1 MiB cap on oversized sources."""

    source = tmp_path / "runtime-bindings.yaml"
    source.write_bytes(b"kind: RuntimeBinding\n#" + b"x" * (2 * _MAX_SOURCE_BYTES))

    code = main(["inspect", str(source)])

    captured = capsys.readouterr()
    assert code == 1
    assert "DOCUMENT_TOO_LARGE" in captured.err
    assert "1048576" in captured.err
    assert "Traceback" not in captured.err
    assert len(captured.err) < 2048


def test_byte_limit_boundary(tmp_path: Path) -> None:
    source = tmp_path / "runtime-bindings.yaml"
    source.write_bytes(_padded_source(_MAX_SOURCE_BYTES))
    assert _read_runtime_binding_source(source) == {"kind": "RuntimeBinding"}

    source.write_bytes(_padded_source(_MAX_SOURCE_BYTES + 1))
    with pytest.raises(SettingsError, match="between 1 byte and 1 MiB"):
        _read_runtime_binding_source(source)


def test_depth_and_node_limit_boundaries(tmp_path: Path) -> None:
    source = tmp_path / "runtime-bindings.yaml"
    nested = b"[" * (MAX_DOCUMENT_DEPTH - 2) + b"1" + b"]" * (MAX_DOCUMENT_DEPTH - 2)
    source.write_bytes(b"spec: " + nested)
    assert _read_runtime_binding_source(source)["spec"]

    source.write_bytes(b"spec: [" + nested + b"]")
    with pytest.raises(SettingsError, match=f"exceeds {MAX_DOCUMENT_DEPTH} nesting levels"):
        _read_runtime_binding_source(source)

    source.write_bytes(b"spec: [" + b",".join([b"1"] * (MAX_DOCUMENT_NODES - 2)) + b"]")
    assert len(_read_runtime_binding_source(source)["spec"]) == MAX_DOCUMENT_NODES - 2

    source.write_bytes(b"spec: [" + b",".join([b"1"] * (MAX_DOCUMENT_NODES - 1)) + b"]")
    with pytest.raises(SettingsError, match=f"exceeds {MAX_DOCUMENT_NODES} nodes"):
        _read_runtime_binding_source(source)


def test_reading_stops_after_one_byte_past_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A file whose reported size is 0 (procfs style) is still read boundedly."""

    source = tmp_path / "runtime-bindings.yaml"
    source.write_bytes(b"a: " + b"x" * (4 * _MAX_SOURCE_BYTES))
    real_fstat, real_read = os.fstat, os.read
    read_bytes: list[int] = []

    def zero_size_fstat(descriptor: int) -> os.stat_result:
        result = real_fstat(descriptor)
        fields = list(result)
        fields[6] = 0
        return os.stat_result(fields)

    def counting_read(descriptor: int, size: int) -> bytes:
        chunk = real_read(descriptor, size)
        read_bytes.append(len(chunk))
        return chunk

    monkeypatch.setattr(os, "fstat", zero_size_fstat)
    monkeypatch.setattr(os, "read", counting_read)

    with pytest.raises(SettingsError, match="between 1 byte and 1 MiB"):
        _read_runtime_binding_source(source)
    assert sum(read_bytes) == _MAX_SOURCE_BYTES + 1


def test_reported_oversize_is_rejected_without_reading(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "runtime-bindings.yaml"
    with source.open("wb") as stream:
        stream.truncate(8 << 30)
    reads: list[int] = []
    real_read = os.read
    monkeypatch.setattr(os, "read", lambda fd, size: reads.append(size) or real_read(fd, size))

    with pytest.raises(SettingsError, match="between 1 byte and 1 MiB"):
        _read_runtime_binding_source(source)
    assert reads == []


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="FIFOs are POSIX-only")
def test_fifo_is_rejected_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "runtime-bindings.yaml"
    os.mkfifo(fifo)
    errors: list[BaseException] = []

    def read() -> None:
        try:
            _read_runtime_binding_source(fifo)
        except BaseException as error:  # noqa: BLE001 - surfaced to the test thread
            errors.append(error)

    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    worker.join(timeout=10)

    assert not worker.is_alive(), "reading a FIFO blocked"
    assert len(errors) == 1
    assert isinstance(errors[0], SettingsError)
    assert "must be a regular file" in str(errors[0])


def test_directory_is_rejected(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="must be a regular file"):
        _read_runtime_binding_source(tmp_path)


def test_missing_file_is_a_settings_error(tmp_path: Path) -> None:
    with pytest.raises(SettingsError, match="could not read RuntimeBinding source"):
        _read_runtime_binding_source(tmp_path / "missing.yaml")


def test_yaml_error_detail_does_not_dump_the_document(tmp_path: Path) -> None:
    key = "k" * 400_000
    source = tmp_path / "runtime-bindings.yaml"
    source.write_text(f"? {key}\n: 1\n? {key}\n: 2\n", encoding="utf-8")

    with pytest.raises(SettingsError) as raised:
        _read_runtime_binding_source(source)

    message = str(raised.value)
    assert "duplicate key" in message
    assert len(message) <= 1024


def test_scaffold_source_loads_unchanged_and_validates(
    workspace: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    binding = workspace / "runtime-bindings.yaml"

    assert _read_runtime_binding_source(binding) == yaml.safe_load(binding.read_bytes())
    assert (
        main(["validate", str(workspace / "plugin.yaml"), "--runtime-bindings", str(binding), "--json"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["runtimeBinding"]["valid"] is True


def _documented_runtime_bindings() -> list[str]:
    text = (_REPOSITORY_ROOT / "docs/runtime-bindings.md").read_text(encoding="utf-8")
    return [
        block
        for block in re.findall(r"```yaml\n(.*?)```", text, flags=re.DOTALL)
        if "kind: RuntimeBinding" in block
    ]


def test_documented_runtime_bindings_load_unchanged() -> None:
    blocks = _documented_runtime_bindings()

    assert blocks, "expected RuntimeBinding examples in the docs"
    for block in blocks:
        raw = block.encode("utf-8")
        assert load_bounded_yaml(raw) == yaml.safe_load(raw)


def _compiler_verdict(raw: bytes) -> bool:
    try:
        _enforce_document_limits(yaml.load(raw, Loader=UniqueKeyLoader))
    except ValueError:
        return False
    return True


def _bounded_verdict(raw: bytes) -> bool:
    try:
        load_bounded_yaml(raw)
    except YamlLimitError:
        return False
    return True


def _nested_mapping(depth: int) -> bytes:
    """Return nested single-key mappings whose innermost scalar is at ``depth``."""

    return b"{a: " * (depth - 1) + b"1" + b"}" * (depth - 1)


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param(b"[" * 99 + b"1" + b"]" * 99, id="sequence-depth-100"),
        pytest.param(b"[" * 100 + b"1" + b"]" * 100, id="sequence-depth-101"),
        pytest.param(b"[" * 100 + b"]" * 100, id="empty-sequence-depth-100"),
        pytest.param(_nested_mapping(MAX_DOCUMENT_DEPTH), id="mapping-depth-100"),
        pytest.param(_nested_mapping(MAX_DOCUMENT_DEPTH + 1), id="mapping-depth-101"),
        pytest.param(b"[" + b",".join([b"1"] * 9_999) + b"]", id="sequence-10000-nodes"),
        pytest.param(b"[" + b",".join([b"1"] * 10_000) + b"]", id="sequence-10001-nodes"),
        pytest.param(
            b"\n".join(b"k%d: 0" % index for index in range(9_999)), id="mapping-10000-nodes"
        ),
        pytest.param(
            b"\n".join(b"k%d: 0" % index for index in range(10_000)), id="mapping-10001-nodes"
        ),
        pytest.param(
            b"\n".join(b"k%d: [1, {x: 2}]" % index for index in range(2_499)), id="mixed-9996-nodes"
        ),
        pytest.param(
            b"\n".join(b"k%d: [1, {x: 2}]" % index for index in range(2_501)), id="mixed-10004-nodes"
        ),
    ],
)
def test_limits_match_the_compiler(raw: bytes) -> None:
    assert _bounded_verdict(raw) == _compiler_verdict(raw)
