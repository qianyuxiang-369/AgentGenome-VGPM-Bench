from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from adapters import LocalShell
from builder import check, compile, node_fingerprint, package_pin, raw_node_fingerprint
from core import Ports, RunStatus, ToolResult, run


def write_graph(tmp_path: Path, body: str) -> Path:
    package = tmp_path / "pkg"
    package.mkdir(parents=True, exist_ok=True)
    (package / "graph.yaml").write_text(body, encoding="utf-8")
    return package


CONFIGURED = """\
version: "gt/1.0"
node:
  id: root
  mode: sequence
  output: {result: {type: json, compose: [work.output.result]}}
  verify: [{metric: "result.rows > 0"}]
  children:
    - id: work
      config:
        rows: {type: number, enum: [1, 3], default: 1}
      do: {run: "printf '{\\"rows\\": %s}' {config.rows} > {artifact}"}
      output: {result: {type: json}}
      verify: [{run: "test -s {artifact}"}]
"""


def test_config_default_is_materialized_and_injected(tmp_path: Path) -> None:
    package = write_graph(tmp_path, CONFIGURED)
    assert check(package) == []
    graph = compile(package)
    node = graph.node.children[0]
    assert node.config["rows"].default == 1
    assert node.config["rows"].enum == (1, 3)

    result = run(graph, {}, Ports(LocalShell()), tmp_path / "run")
    assert result.status == RunStatus.SUCCEEDED
    artifact = tmp_path / "run" / "artifacts" / "root--work.out"
    assert artifact.read_text(encoding="utf-8") == '{"rows": 1}'


def test_a_config_edit_changes_the_pin_and_the_fingerprint(tmp_path: Path) -> None:
    before = compile(write_graph(tmp_path / "a", CONFIGURED))
    after = compile(write_graph(tmp_path / "b", CONFIGURED.replace("default: 1}", "default: 3}")))

    assert before.pin != after.pin
    assert (node_fingerprint(before.package_dir, before.node.children[0])
            != node_fingerprint(after.package_dir, after.node.children[0]))
    # The command text carries the slot, not the value: only the config moved.
    assert before.node.children[0].do == after.node.children[0].do


def test_config_only_touches_its_own_node_fingerprint(tmp_path: Path) -> None:
    two_nodes = CONFIGURED.replace(
        "  children:\n    - id: work",
        "  children:\n    - id: prefix\n"
        "      do: {run: \"true\"}\n"
        "      output: {noise: {type: text}}\n"
        "      verify: [{run: \"true\"}]\n"
        "    - id: work",
    )
    before = compile(write_graph(tmp_path / "a", two_nodes))
    after = compile(write_graph(tmp_path / "b", two_nodes.replace("default: 1}", "default: 3}")))

    prefix_before, work_before = before.node.children
    prefix_after, work_after = after.node.children
    assert (node_fingerprint(before.package_dir, prefix_before)
            == node_fingerprint(after.package_dir, prefix_after))
    assert (node_fingerprint(before.package_dir, work_before)
            != node_fingerprint(after.package_dir, work_after))


SCRIPTED = """\
version: "gt/1.0"
node:
  id: root
  mode: sequence
  output: {result: {type: json, compose: [work.output.result]}}
  verify: [{metric: "result.rows > 0"}]
  children:
    - id: work
      do: {run: "sh scripts/emit.sh {artifact}"}
      output: {result: {type: json}}
      verify: [{run: "test -s {artifact}"}]
"""


def test_script_bytes_are_part_of_the_fingerprint(tmp_path: Path) -> None:
    package = write_graph(tmp_path, SCRIPTED)
    (package / "scripts").mkdir()
    script = package / "scripts" / "emit.sh"
    script.write_text("printf '{\"rows\": 1}' > \"$1\"\n", encoding="utf-8")
    node = compile(package).node.children[0]
    first = node_fingerprint(package, node)

    script.write_text("printf '{\"rows\": 2}' > \"$1\"\n", encoding="utf-8")
    assert node_fingerprint(package, node) != first


def test_an_unreferenced_package_file_does_not_change_the_fingerprint(tmp_path: Path) -> None:
    package = write_graph(tmp_path, SCRIPTED)
    (package / "scripts").mkdir()
    (package / "scripts" / "emit.sh").write_text("printf '{\"rows\": 1}' > \"$1\"\n",
                                                   encoding="utf-8")
    node = compile(package).node.children[0]
    first, pin = node_fingerprint(package, node), package_pin(package)

    (package / "notes.md").write_text("unrelated\n", encoding="utf-8")
    assert node_fingerprint(package, node) == first
    assert package_pin(package) != pin


def test_widening_an_enum_is_a_definition_edit(tmp_path: Path) -> None:
    """Only the enum grows and no run behaves differently, yet the graph changed."""
    before = compile(write_graph(tmp_path / "a", CONFIGURED))
    wider = CONFIGURED.replace("enum: [1, 3]", "enum: [1, 3, 5]")
    after = compile(write_graph(tmp_path / "b", wider))

    assert after.node.children[0].config["rows"].default == 1
    assert before.pin != after.pin
    assert (node_fingerprint(before.package_dir, before.node.children[0])
            != node_fingerprint(after.package_dir, after.node.children[0]))
    raw = yaml.safe_load(wider)["node"]["children"][0]
    assert (raw_node_fingerprint(after.package_dir, raw)
            != node_fingerprint(before.package_dir, before.node.children[0]))


def test_enum_order_carries_no_meaning(tmp_path: Path) -> None:
    before = compile(write_graph(tmp_path / "a", CONFIGURED))
    reordered = CONFIGURED.replace("enum: [1, 3]", "enum: [3, 1]")
    after = compile(write_graph(tmp_path / "b", reordered))

    assert (node_fingerprint(before.package_dir, before.node.children[0])
            == node_fingerprint(after.package_dir, after.node.children[0]))


def test_the_yaml_and_compiled_fingerprints_agree(tmp_path: Path) -> None:
    body = """\
version: "gt/1.0"
node:
  id: root
  mode: sequence
  output: {result: {type: json, compose: [work.output.result]}}
  verify: [{metric: "result.rows > 0"}]
  children:
    - id: work
      config:
        rows: {type: number, enum: [1, 3], default: 3}
      do: {run: "sh scripts/emit.sh {artifact}"}
      output: {result: {type: json}}
      verify: [{run: "test -s {artifact}"}]
"""
    package = write_graph(tmp_path, body)
    (package / "scripts").mkdir()
    (package / "scripts" / "emit.sh").write_text("printf '{\"rows\": 3}' > \"$1\"\n",
                                                   encoding="utf-8")
    graph = compile(package)
    raw = yaml.safe_load((package / "graph.yaml").read_text(encoding="utf-8"))["node"]["children"][0]
    assert node_fingerprint(package, graph.node.children[0]) == raw_node_fingerprint(package, raw)

    raw["config"]["rows"]["default"] = 1
    assert raw_node_fingerprint(package, raw) != node_fingerprint(package, graph.node.children[0])


def test_a_json_config_reaches_the_command_as_json(tmp_path: Path) -> None:
    body = """\
version: "gt/1.0"
node:
  id: root
  mode: sequence
  output: {result: {type: text, compose: [work.output.result]}}
  verify: [{run: "test -s {output.result}"}]
  children:
    - id: work
      config:
        spec: {type: json, default: {rows: 1}}
        flag: {type: bool, default: true}
      do: {run: "printf '%s|%s' {config.spec} {config.flag} > {artifact}"}
      output: {result: {type: text}}
      verify: [{run: "test -s {artifact}"}]
"""
    graph = compile(write_graph(tmp_path, body))
    result = run(graph, {}, Ports(LocalShell()), tmp_path / "run")
    assert result.status == RunStatus.SUCCEEDED
    artifact = tmp_path / "run" / "artifacts" / "root--work.out"
    # json renders as JSON (no Python repr), bool stays a Python literal.
    assert artifact.read_text(encoding="utf-8") == '{"rows":1}|True'


def test_tool_arguments_keep_the_declared_json_type(tmp_path: Path) -> None:
    body = """\
version: "gt/1.0"
node:
  id: submit
  mode: sequence
  output: {submission: {type: json, compose: [call.output.submission]}}
  verify: [{metric: "submission.accepted"}]
  children:
    - id: call
      config:
        retries: {type: number, default: 2}
      do:
        tool:
          name: df_submit
          args:
            retries: "{config.retries}"
      output: {submission: {type: json}}
      verify: [{metric: "submission.accepted"}]
"""

    class Tool:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def call(self, name: str, arguments: dict[str, object], *, execution_id: str) -> ToolResult:
            self.calls.append(arguments)
            return ToolResult(False, {"accepted": bool(arguments.get("retries"))}, "ok")

        def cancel(self, execution_id: str) -> None:
            raise AssertionError("no cancellation expected")

    package = write_graph(tmp_path, body)
    assert check(package) == []
    tool = Tool()
    result = run(compile(package), {}, Ports(LocalShell(), tool=tool), tmp_path / "run")
    assert result.status == RunStatus.SUCCEEDED
    assert tool.calls == [{"retries": 2}]


@pytest.mark.parametrize(
    "declaration",
    [
        "{type: text, default: 1}",
        "{type: text}",
        "{type: path, default: x}",
        "{type: text, default: a, values: [a]}",
        "{type: text, default: avg, enum: [sum, max]}",
        "{type: text, default: sum, enum: [sum, sum]}",
        "{type: number, default: 1, enum: [1, true]}",
        "{type: json, default: 1, enum: [true]}",
        "{type: json, default: true, enum: [1]}",
        "{type: number, default: 1.0, enum: [1]}",
        "{type: text, default: sum, enum: []}",
        "'sum'",
    ],
)
def test_a_bad_config_declaration_is_refused(tmp_path: Path, declaration: str) -> None:
    body = CONFIGURED.replace(
        "        rows: {type: number, enum: [1, 3], default: 1}\n",
        f"        rows: {declaration}\n",
    )
    diagnostics = check(write_graph(tmp_path, body))
    codes = [item.code for item in diagnostics]
    assert codes[0] == "E_CONFIG"
    # A refused declaration also leaves its slot unbound; both belong to the same gate.
    assert set(codes) <= {"E_CONFIG", "E_SLOT"}


def test_config_is_refused_on_a_group(tmp_path: Path) -> None:
    body = CONFIGURED.replace(
        "  verify: [{metric:",
        "  config:\n    rows: {type: number, default: 1}\n  verify: [{metric:",
    )
    diagnostics = check(write_graph(tmp_path, body))
    assert [item.code for item in diagnostics] == ["E_CONFIG"]


def test_an_undeclared_config_slot_is_refused(tmp_path: Path) -> None:
    body = CONFIGURED.replace("{config.rows}", "{config.columns}")
    diagnostics = check(write_graph(tmp_path, body))
    assert [item.code for item in diagnostics] == ["E_SLOT"]


def test_a_leaf_may_not_declare_two_outputs(tmp_path: Path) -> None:
    body = CONFIGURED.replace(
        "      output: {result: {type: json}}\n",
        "      output: {result: {type: json}, extra: {type: text}}\n",
    )
    assert "E_MULTI_OUTPUT" in {item.code for item in check(write_graph(tmp_path, body))}

    group = """\
version: "gt/1.0"
node:
  id: root
  mode: sequence
  output:
    rows: {type: json, compose: [first.output.rows]}
    count: {type: number, compose: [second.output.count]}
  verify: [{metric: "len(rows) > 0"}]
  children:
    - id: first
      do: {run: "echo 1 > {artifact}"}
      output: {rows: {type: json}}
      verify: [{run: "test -s {artifact}"}]
    - id: second
      do: {run: "echo 1 > {artifact}"}
      output: {count: {type: number}}
      verify: [{run: "test -s {artifact}"}]
"""
    assert check(write_graph(tmp_path / "group", group)) == []


def test_an_unknown_node_key_is_refused(tmp_path: Path) -> None:
    body = CONFIGURED.replace("      config:\n", "      confg:\n")
    codes = {item.code for item in check(write_graph(tmp_path, body))}
    assert "E_NODE_KEY" in codes


def test_config_stays_out_of_the_runtime_parameters(tmp_path: Path) -> None:
    package = write_graph(tmp_path, CONFIGURED)
    assert package_pin(package) == compile(package).pin
    assert compile(package).params == frozenset()
