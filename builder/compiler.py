"""Graph YAML 的机械编译、静态校验与整包 pin 计算。"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any

import yaml

from .models import (
    AwaitCall,
    CompileError,
    ConfigSpec,
    Diagnostic,
    Graph,
    InputSpec,
    LoopSpec,
    Node,
    OutputRef,
    OutputSpec,
    SourceRef,
    StateEdge,
    ToolCall,
    VerifyRule,
    config_token,
    freeze_mapping,
)

_ID = re.compile(r"^[a-z][a-z0-9_-]*$")
_TOOL_NAME = re.compile(r"^[a-z][a-z0-9_.-]*$")
_SLOT = re.compile(r"\{(artifact|config\.[^{}]+|(?:input|output)\.[^{}]+)\}")
_TRIED_SLOT = re.compile(r"\{tried\.([a-z][a-z0-9_-]*)\.(stage|reason|attempt)\}")
_ARTIFACT_AT = re.compile(r"^\{input\.([a-z][a-z0-9_-]*)\.dir\}/([^/{}]+)$")
_TYPES = {"text", "json", "path", "number", "bool"}
_CONFIG_TYPES = {"text", "number", "bool", "json"}
_NEEDS = {"shell", "llm", "human", "tool", "await"}
_NODE_KEYS = {
    "id", "do", "children", "mode", "input", "output", "verify", "artifact",
    "on_fail", "needs", "danger", "route", "route_hint", "budget", "config",
    "provenance",  # 由 capture 写入的轨迹来源证据，编译器不解释它
    "state_edges", "loop",
}
_ARTIFACT_EXT = re.compile(r"[A-Za-z0-9]{1,12}")
_DO_SHAPE = ("do 必须是 {run: <shell 字符串>}、{llm: <prompt 模板>}、"
             "{tool: {name, args}}、{await: {receipt, timeout?}} 或 {human: <问题模板>}")


class _Compiler:
    def __init__(self, package_dir: Path) -> None:
        self.package_dir = package_dir.resolve()
        self.diagnostics: list[Diagnostic] = []
        self.params: set[str] = set()
        self.all_paths: set[str] = set()
        self.all_ids: set[str] = set()

    def error(self, code: str, node: str | None, message: str) -> None:
        self.diagnostics.append(Diagnostic(code, node, message))

    def load(self) -> Any | None:
        path = self.package_dir / "graph.yaml"
        try:
            with path.open(encoding="utf-8") as stream:
                return yaml.safe_load(stream)
        except (OSError, yaml.YAMLError) as exc:
            self.error("E_YAML_PARSE", None, f"无法解析 graph.yaml：{exc}")
            return None

    def compile(self) -> Graph | None:
        data = self.load()
        if data is None:
            return None
        if not isinstance(data, dict) or set(data) != {"version", "node"}:
            self.error("E_TOPLEVEL", None, "顶层必须且只能包含 version 与 node")
            return None
        if data["version"] != "gt/1.0":
            self.error("E_VERSION", None, 'version 必须为 "gt/1.0"')
        if not isinstance(data["node"], dict):
            self.error("E_TOPLEVEL", None, "node 必须是映射")
            return None
        self._collect_ids(data["node"])
        root = self.node(data["node"], "", [], [], {})
        if root is None or self.diagnostics:
            return None
        try:
            pin = package_pin(self.package_dir)
        except ValueError as exc:
            self.error("E_PACKAGE_SYMLINK", None, str(exc))
            return None
        return Graph(root, pin, self.package_dir, frozenset(self.params))

    def _collect_ids(self, raw: dict[str, Any]) -> None:
        """预收集 id，令跨分支/前序违规稳定归到 E_EDGE_SCOPE。"""
        raw_id = raw.get("id")
        if isinstance(raw_id, str):
            self.all_ids.add(raw_id)
        children = raw.get("children", [])
        if isinstance(children, list):
            for child in children:
                if isinstance(child, dict):
                    self._collect_ids(child)

    def node(
        self,
        raw: dict[str, Any],
        parent_path: str,
        ancestors: list[tuple[str, dict[str, Any]]],
        prior_siblings: list[tuple[str, str, dict[str, Any]]],
        sibling_ids: dict[str, int],
        loop_parent: str | None = None,
    ) -> Node | None:
        raw_id = raw.get("id")
        path = f"{parent_path}.{raw_id}" if parent_path and isinstance(raw_id, str) else str(raw_id or parent_path or "<root>")
        for unknown in sorted(str(key) for key in set(raw) - _NODE_KEYS):
            self.error("E_NODE_KEY", path, f"未识别的节点键 {unknown!r}")
        if not isinstance(raw_id, str) or not _ID.fullmatch(raw_id):
            self.error("E_NODE_ID", path, "id 必须匹配 ^[a-z][a-z0-9_-]*$")
        else:
            path = f"{parent_path}.{raw_id}" if parent_path else raw_id
            if raw_id in sibling_ids:
                self.error("E_NODE_ID", path, "同一父节点下 id 必须唯一")
            sibling_ids[raw_id] = sibling_ids.get(raw_id, 0) + 1
            self.all_paths.add(path)
            self.all_ids.add(raw_id)

        for disabled in ("budget",):
            if disabled in raw:
                self.error("E_M0_DISABLED", path, f"{disabled} 在 schema 中合法但 M0 未启用")
        danger = raw.get("danger", False)
        if not isinstance(danger, bool):
            self.error("E_NODE_KIND", path, "danger 必须为 bool")
            danger = False
        has_do, has_children, has_mode = "do" in raw, "children" in raw, "mode" in raw
        mode = raw.get("mode")
        is_leaf = has_do and not has_children and not has_mode
        is_group = not has_do and has_children and has_mode
        if not (is_leaf or is_group):
            self.error("E_NODE_KIND", path, "节点必须恰为叶子 do 或非叶子 children + mode")

        outputs_raw = raw.get("output", {})
        if not isinstance(outputs_raw, dict):
            self.error("E_COMPOSE", path, "output 必须是映射")
            outputs_raw = {}
        inputs_raw = raw.get("input", {})
        if not isinstance(inputs_raw, dict):
            self.error("E_INPUT_FROM", path, "input 必须是映射")
            inputs_raw = {}

        children_raw = raw.get("children", [])
        if has_children and not isinstance(children_raw, list):
            self.error("E_NODE_KIND", path, "children 必须是列表")
            children_raw = []
        if is_group and mode not in {"sequence", "try", "dag", "loop"}:
            self.error("E_NODE_KIND", path, "非叶子 mode 必须为 sequence、try、dag 或 loop")
        if loop_parent is not None and not is_leaf:
            self.error("E_LOOP", path, "loop 首版只允许叶子子节点")
        route = raw.get("route", "static") if raw.get("mode") == "try" else None
        if "route" in raw and raw.get("mode") != "try":
            self.error("E_ROUTE", path, "route 仅可挂在 mode: try 节点")
        elif raw.get("mode") == "try" and route not in {"static", "llm"}:
            self.error("E_ROUTE", path, "try 的 route 必须为 static 或 llm")
        route_hint = raw.get("route_hint", "")
        if not isinstance(route_hint, str):
            self.error("E_ROUTE", path, "route_hint 必须为字符串")
            route_hint = ""

        child_outputs = {
            child.get("id"): child.get("output", {})
            for child in children_raw
            if isinstance(child, dict) and isinstance(child.get("id"), str)
        }
        output_specs = self.outputs(outputs_raw, path, is_group, child_outputs)
        if raw.get("mode") == "try":
            signatures = {
                tuple(sorted((key, spec.get("type")) for key, spec in output.items()
                             if isinstance(key, str) and isinstance(spec, dict)))
                for output in child_outputs.values() if isinstance(output, dict)
            }
            if len(signatures) > 1:
                self.error("E_TRY_CANDIDATE", path, "try 的候选 output 声明必须同构")
        input_specs = self.inputs(inputs_raw, path, ancestors, prior_siblings, loop_parent)
        loop = self.loop_spec(raw, path, input_specs, output_specs)
        verifies = self.verifies(raw.get("verify"), path, output_specs)
        command, do_kind, tool, await_call = (
            self.command(raw.get("do"), path) if has_do else (None, None, None, None)
        )
        config = self.config(raw.get("config"), path, is_leaf)
        artifact_ext, artifact_at = self.artifact(
            raw.get("artifact"), path, is_leaf, set(input_specs), do_kind
        )
        retry, on_fail = self.on_fail(raw.get("on_fail"), path)
        needs = self.needs(raw, path)
        if loop_parent is not None and (danger or "on_fail" in raw or artifact_at is not None
                                         or needs.intersection({"llm", "human", "await"})):
            self.error("E_LOOP", path, "loop 子节点要求非交互、默认失败策略和独立产物")

        children: list[Node] = []
        state_edges = self.state_edges(raw, path, child_outputs)
        if isinstance(children_raw, list):
            child_siblings: list[tuple[str, str, dict[str, Any]]] = []
            if mode == "dag":
                child_siblings = [(cid, f"{path}.{cid}", outputs)
                                  for cid, outputs in child_outputs.items()]
            child_ids: dict[str, int] = {}
            for child_raw in children_raw:
                if not isinstance(child_raw, dict):
                    self.error("E_NODE_KIND", path, "children 的每项必须是节点映射")
                    continue
                child = self.node(
                    child_raw, path, ancestors + [(path, inputs_raw)], child_siblings, child_ids,
                    path if mode == "loop" else None,
                )
                if child is not None:
                    children.append(child)
                    if mode != "dag":
                        child_siblings.append((child.id, child.path, child_raw.get("output", {})))
        if mode == "dag":
            children = self.dag_order(path, children, state_edges)
        if raw.get("mode") == "try":
            self.tried_slots(children_raw, path, route)

        # Slots are checked after declarations have been inspected.
        config_keys = set(config)
        if command is not None:
            self.slots(command, path, set(input_specs), set(output_specs), allow_artifact=True,
                       config=config_keys)
        if tool is not None:
            self.slots_value(dict(tool.args), path, set(input_specs), set(output_specs),
                             config_keys)
        if await_call is not None:
            self.slots(await_call.receipt, path, set(input_specs), set(output_specs),
                       allow_artifact=False, config=config_keys)
        for rule in verifies:
            if rule.kind in {"run", "llm", "human"}:
                self.slots(rule.value, path, set(input_specs), set(output_specs),
                           allow_artifact=True, config=config_keys)
        return Node(
            raw_id if isinstance(raw_id, str) else "",
            path,
            freeze_mapping(input_specs),
            freeze_mapping(output_specs),
            tuple(verifies),
            command,
            do_kind,
            tuple(children),
            raw.get("mode") if is_group else None,
            retry,
            on_fail,
            needs,
            danger,
            route,
            route_hint,
            artifact_ext,
            artifact_at,
            tool,
            await_call,
            freeze_mapping(config),
            state_edges,
            loop,
        )

    def loop_spec(self, raw, path, inputs, outputs) -> LoopSpec | None:
        if raw.get("mode") != "loop":
            if "loop" in raw:
                self.error("E_LOOP", path, "loop 配置仅可用于 mode: loop")
            return None
        spec = raw.get("loop")
        if not isinstance(spec, dict) or set(spec) != {"over", "max_items"}:
            self.error("E_LOOP", path, "loop 必须声明 over 和 max_items")
            return None
        over, cap = spec["over"], spec["max_items"]
        if not isinstance(over, str) or over not in inputs or inputs[over].type != "json":
            self.error("E_LOOP", path, "over 必须指向 json 输入")
            return None
        if (type(cap) is not int or cap < 1 or "on_fail" in raw
                or any(spec.type != "json" or len(spec.compose) != 1 for spec in outputs.values())):
            self.error("E_LOOP", path, "loop 要求正数 max_items、单源 JSON 输出和默认失败策略")
            return None
        return LoopSpec(over, cap)

    def state_edges(self, raw, path, children) -> tuple[StateEdge, ...]:
        if "state_edges" not in raw:
            return ()
        entries = raw["state_edges"]
        if raw.get("mode") != "dag" or not isinstance(entries, list):
            self.error("E_STATE_EDGE", path, "state_edges 必须是 dag 节点内的列表")
            return ()
        edges = []
        for entry in entries:
            if (not isinstance(entry, dict) or set(entry) != {"from", "to", "resource"}
                    or any(not isinstance(value, str) or not value.strip()
                           for value in entry.values())
                    or entry["from"] not in children or entry["to"] not in children):
                self.error("E_STATE_EDGE", path, "状态边需要同组子节点端点和非空 resource")
                continue
            edge = StateEdge(entry["from"], entry["to"], entry["resource"])
            if edge in edges:
                self.error("E_STATE_EDGE", path, "重复状态边")
                continue
            edges.append(edge)
        return tuple(edges)

    def dag_order(self, path, children, state_edges) -> list[Node]:
        by_path = {child.path: child for child in children}
        dependencies = {child.path: set() for child in children}
        for child in children:
            for spec in child.input.values():
                if spec.source.kind == "sibling_output" and spec.source.node_path in by_path:
                    dependencies[child.path].add(spec.source.node_path)
        for edge in state_edges:
            if f"{path}.{edge.target}" in dependencies and f"{path}.{edge.source}" in dependencies:
                dependencies[f"{path}.{edge.target}"].add(f"{path}.{edge.source}")
        try:
            return [by_path[key] for key in TopologicalSorter(
                {key: sorted(value) for key, value in dependencies.items()}).static_order()]
        except CycleError:
            self.error("E_DAG_CYCLE", path, "数据边与状态边存在循环")
            return children

    def config(
        self, raw: Any, path: str, is_leaf: bool
    ) -> dict[str, ConfigSpec]:
        """Declared node knobs: the only place a definition-level edit can land.

        The declaration lives in the graph, so the vocabulary stays with whoever built
        the graph; the compiler only checks that the value the node runs with is the
        value the declaration allows. Defaults are materialized here, never at run time,
        so `package_pin` covers the exact value a run used.
        """
        if raw is None:
            return {}
        if not is_leaf:
            self.error("E_CONFIG", path, "config 仅可声明在叶子 do 节点")
            return {}
        if not isinstance(raw, dict) or not raw:
            self.error("E_CONFIG", path, "config 必须是 {键: {type, default, enum?}} 的非空映射")
            return {}
        result: dict[str, ConfigSpec] = {}
        for key, spec in raw.items():
            if not isinstance(key, str) or not _ID.fullmatch(key):
                self.error("E_CONFIG", path, f"config 键 {key!r} 必须匹配 ^[a-z][a-z0-9_-]*$")
                continue
            if (not isinstance(spec, dict) or set(spec) - {"type", "enum", "default"}
                    or spec.get("type") not in _CONFIG_TYPES):
                self.error(
                    "E_CONFIG", path,
                    f"config.{key} 必须是 {{type: text|number|bool|json, default: <值>, enum?: [...]}}",
                )
                continue
            if "default" not in spec:
                self.error("E_CONFIG", path, f"config.{key} 必须给出 default，运行期不推导默认值")
                continue
            type_name, default = spec["type"], spec["default"]
            if not self.config_value(type_name, default):
                self.error("E_CONFIG", path, f"config.{key} 的 default 与 type {type_name} 不符")
                continue
            enum = spec.get("enum")
            if enum is not None:
                if (not isinstance(enum, list) or not enum
                        or any(not self.config_value(type_name, item) for item in enum)
                        or len({config_token(item) for item in enum}) != len(enum)):
                    self.error(
                        "E_CONFIG", path,
                        f"config.{key}.enum 必须是非空、去重、与 type {type_name} 一致的列表",
                    )
                    continue
                if config_token(default) not in {config_token(item) for item in enum}:
                    self.error("E_CONFIG", path, f"config.{key} 的 default 必须取自 enum")
                    continue
                enum = tuple(enum)
            result[key] = ConfigSpec(type_name, default, tuple(enum) if enum else ())
        return result

    @staticmethod
    def config_value(type_name: str, value: Any) -> bool:
        if type_name == "text":
            return isinstance(value, str)
        if type_name == "number":
            return not isinstance(value, bool) and isinstance(value, (int, float))
        if type_name == "bool":
            return isinstance(value, bool)
        try:
            json.dumps(value)
        except (TypeError, ValueError):
            return False
        return True

    def tried_slots(self, children: list[Any], path: str, route: Any) -> None:
        for index, child in enumerate(children):
            if not isinstance(child, dict):
                continue
            text = str(child)
            for candidate, _field in _TRIED_SLOT.findall(text):
                prior = {item.get("id") for item in children[:index] if isinstance(item, dict)}
                if route != "static" or candidate not in prior:
                    self.error("E_SLOT", path, "{tried.*} 仅可在 static try 的后序候选引用")

    def needs(self, raw: dict[str, Any], path: str) -> frozenset[str]:
        """在编译期归一化端口需求；CORE 仅消费这个已钉死的结果。"""
        declared_raw = raw.get("needs")
        declared: set[str] = set()
        if declared_raw is not None:
            if not isinstance(declared_raw, list) or any(
                not isinstance(item, str) or item not in _NEEDS for item in declared_raw
            ):
                self.error("E_NEEDS", path, "needs 必须是 shell/llm/human/tool/await 的子集列表")
            else:
                declared = set(declared_raw)

        inferred: set[str] = set()
        do = raw.get("do")
        if isinstance(do, dict) and len(do) == 1:
            if "run" in do:
                inferred.add("shell")
            elif "llm" in do:
                inferred.add("llm")
            elif "tool" in do:
                inferred.add("tool")
            elif "await" in do:
                inferred.add("await")
            elif "human" in do:
                inferred.add("human")
        verify = raw.get("verify")
        if isinstance(verify, list):
            for rule in verify:
                if isinstance(rule, dict) and len(rule) == 1:
                    kind = next(iter(rule))
                    if kind == "run":
                        inferred.add("shell")
                    elif kind in {"llm", "human"}:
                        inferred.add(kind)
        if raw.get("danger") is True or raw.get("on_fail") == "ask":
            inferred.add("human")
        if raw.get("mode") == "try" and raw.get("route", "static") == "llm":
            inferred.add("llm")

        missing = inferred - declared
        if declared_raw is not None and missing:
            self.error("E_NEEDS", path, f"needs 声明缺少结构推导需求：{', '.join(sorted(missing))}")
        return frozenset(declared | inferred)

    def artifact(
        self, raw: Any, path: str, is_leaf: bool, inputs: set[str], do_kind: str | None
    ) -> tuple[str | None, str | None]:
        """`{artifact}` 的后缀与落点；读取方按扩展名选解析器，缺省 .out 保持兼容。

        `at` 把产物钉在一个输入旁边（`{input.<键>.dir}/<文件名>`）。带相对引用的产物
        ——比如用相对路径指向同目录图片的 manifest——只有留在原位才仍然有效，落到
        运行目录的 artifacts/ 里就会指向不存在的位置。

        只有 run 节点能用 `at`：它的命令自己写文件，落点就是命令里的路径；tool 节点
        的产物是引擎写下的回执，llm/human 节点的产物由 agent 或人写，都不该被钉到
        Storage 的绝对路径上。
        """
        if raw is None:
            return None, None
        if not is_leaf:
            self.error("E_ARTIFACT", path, "artifact 仅可声明在叶子 do 节点")
            return None, None
        if not isinstance(raw, dict) or not raw or not set(raw) <= {"ext", "at"}:
            self.error("E_ARTIFACT", path, "artifact 必须是 {ext: <后缀>} 或 {ext: <后缀>, at: <落点模板>}")
            return None, None
        ext: str | None = None
        if "ext" in raw:
            suffix = str(raw["ext"]).lstrip(".")
            if not _ARTIFACT_EXT.fullmatch(suffix):
                self.error("E_ARTIFACT", path, "artifact.ext 必须是不带点的短后缀，例如 jsonl")
                return None, None
            ext = f".{suffix.lower()}"
        at = raw.get("at")
        if at is None:
            return ext, None
        if not isinstance(at, str):
            self.error("E_ARTIFACT", path, "artifact.at 必须是字符串模板")
            return ext, None
        if do_kind != "run":
            self.error("E_ARTIFACT", path, "artifact.at 仅可用于 run 叶子节点")
            return ext, None
        match = _ARTIFACT_AT.fullmatch(at)
        if match is None:
            self.error(
                "E_ARTIFACT", path,
                "artifact.at 必须形如 {input.<键>.dir}/<文件名>，只允许一个目录槽位加一个文件名",
            )
            return ext, None
        if match.group(1) not in inputs:
            self.error("E_SLOT", path, f"槽位 {{input.{match.group(1)}.dir}} 未引用已声明输入")
            return ext, None
        return ext, at

    def outputs(
        self, raw: dict[str, Any], path: str, is_group: bool, child_outputs: dict[str, Any]
    ) -> dict[str, OutputSpec]:
        if not is_group and len(raw) > 1:
            # A leaf materializes one artifact; alias keys would all describe that same
            # file, so the declaration itself is refused until multi-output is specified.
            self.error("E_MULTI_OUTPUT", path, "M0 叶子只能声明一个输出键，多输出端口尚未冻结")
        result: dict[str, OutputSpec] = {}
        for key, spec in raw.items():
            if not isinstance(key, str) or not isinstance(spec, dict) or spec.get("type") not in _TYPES:
                self.error("E_COMPOSE", path, f"输出 {key!r} 必须声明有效 type")
                continue
            compose_raw = spec.get("compose")
            refs: list[OutputRef] = []
            if is_group:
                if not isinstance(compose_raw, list) or not compose_raw:
                    self.error("E_COMPOSE", path, f"非叶子输出 {key} 必须有非空 compose")
                else:
                    for item in compose_raw:
                        parsed = self.compose_ref(item, path, child_outputs)
                        if parsed:
                            refs.append(parsed)
            elif "compose" in spec:
                self.error("E_COMPOSE", path, f"叶子输出 {key} 不可声明 compose")
            result[key] = OutputSpec(spec["type"], tuple(refs))
        return result

    def compose_ref(self, value: Any, path: str, child_outputs: dict[str, Any]) -> OutputRef | None:
        if not isinstance(value, str):
            self.error("E_COMPOSE", path, "compose 项必须是 child.output.key")
            return None
        pieces = value.split(".")
        if (len(pieces) != 3 or pieces[1] != "output" or pieces[0] not in child_outputs
                or not isinstance(child_outputs[pieces[0]], dict)
                or pieces[2] not in child_outputs[pieces[0]]):
            self.error("E_COMPOSE", path, f"无效 compose 来源 {value!r}")
            return None
        return OutputRef(f"{path}.{pieces[0]}", pieces[2])

    def inputs(
        self,
        raw: dict[str, Any],
        path: str,
        ancestors: list[tuple[str, dict[str, Any]]],
        siblings: list[tuple[str, str, dict[str, Any]]],
        loop_parent: str | None = None,
    ) -> dict[str, InputSpec]:
        result: dict[str, InputSpec] = {}
        for key, spec in raw.items():
            if not isinstance(key, str) or not isinstance(spec, dict) or spec.get("type") not in _TYPES:
                self.error("E_INPUT_FROM", path, f"输入 {key!r} 必须声明有效 type")
                continue
            value = spec.get("from")
            if loop_parent is not None and value == "item":
                source = SourceRef("loop_item", key, loop_parent)
            else:
                source = self.resolve_source(value, key, path, ancestors, siblings)
            selection = spec.get("select")
            if "select" in spec and (spec["type"] != "json" or not isinstance(selection, list)
                                     or any(type(part) not in (str, int) for part in selection)):
                self.error("E_INPUT_FROM", path, "select 必须是 json 输入的字段路径列表")
                continue
            if source:
                result[key] = InputSpec(spec["type"], source,
                                        tuple(selection) if selection is not None else None)
        return result

    def resolve_source(
        self, value: Any, key: str, path: str, ancestors: list[tuple[str, dict[str, Any]]],
        siblings: list[tuple[str, str, dict[str, Any]]],
    ) -> SourceRef | None:
        if value is None:
            sibling_matches = [
                SourceRef("sibling_output", key, sibling_path)
                for _, sibling_path, outputs in siblings
                if isinstance(outputs, dict) and key in outputs
            ]
            if len(sibling_matches) == 1:
                return sibling_matches[0]
            if len(sibling_matches) > 1:
                self.error("E_INPUT_FROM", path, f"输入 {key} 的自动兄弟来源不唯一")
                return None
            ancestor_matches = [
                SourceRef("ancestor_input", key, ancestor_path)
                for ancestor_path, inputs in reversed(ancestors)
                if isinstance(inputs, dict) and key in inputs
            ]
            if len(ancestor_matches) == 1:
                return ancestor_matches[0]
            if len(ancestor_matches) > 1:
                self.error("E_INPUT_FROM", path, f"输入 {key} 的自动祖先来源不唯一")
                return None
            self.params.add(key)
            return SourceRef("params", key)
        if not isinstance(value, str):
            self.error("E_INPUT_FROM", path, f"输入 {key} 的 from 必须是字符串")
            return None
        parts = value.split(".")
        if len(parts) == 2 and parts[0] == "params":
            self.params.add(parts[1])
            return SourceRef("params", parts[1])
        if len(parts) == 3 and parts[1] == "output":
            for sibling_id, sibling_path, outputs in siblings:
                if sibling_id == parts[0] and isinstance(outputs, dict) and parts[2] in outputs:
                    return SourceRef("sibling_output", parts[2], sibling_path)
            code = "E_EDGE_SCOPE" if parts[0] in self.all_ids else "E_INPUT_FROM"
            self.error(code, path, f"来源 {value!r} 不是前序兄弟输出")
            return None
        if len(parts) == 3 and parts[1] == "input":
            for ancestor_path, inputs in reversed(ancestors):
                if ancestor_path.rsplit(".", 1)[-1] == parts[0] and isinstance(inputs, dict) and parts[2] in inputs:
                    return SourceRef("ancestor_input", parts[2], ancestor_path)
            code = "E_EDGE_SCOPE" if parts[0] in self.all_ids else "E_INPUT_FROM"
            self.error(code, path, f"来源 {value!r} 不是祖先输入")
            return None
        self.error("E_INPUT_FROM", path, f"无效输入来源 {value!r}")
        return None

    def command(self, raw: Any, path: str) -> tuple[str | None, str | None, ToolCall | None,
                                                    AwaitCall | None]:
        if not isinstance(raw, dict) or len(raw) != 1:
            self.error("E_NODE_KIND", path, _DO_SHAPE)
            return None, None, None, None
        kind, value = next(iter(raw.items()))
        if kind == "tool":
            return None, "tool", self.tool_call(value, path), None
        if kind == "await":
            return None, "await", None, self.await_call(value, path)
        if kind not in {"run", "llm", "human"} or not isinstance(value, str):
            self.error("E_NODE_KIND", path, _DO_SHAPE)
            return None, None, None, None
        return value, kind, None, None

    def await_call(self, raw: Any, path: str) -> AwaitCall | None:
        """An await leaf names the receipt, never the platform behind it."""
        if (not isinstance(raw, dict) or set(raw) - {"receipt", "timeout"}
                or not isinstance(raw.get("receipt"), str) or not raw["receipt"].strip()):
            self.error("E_AWAIT_CALL", path,
                       "await 必须是 {receipt: <受理单路径模板>, timeout?: <秒>}")
            return None
        timeout = raw.get("timeout")
        if timeout is not None:
            if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
                self.error("E_AWAIT_CALL", path, "await.timeout 必须是正数秒")
                return None
            timeout = float(timeout)
        return AwaitCall(raw["receipt"].strip(), timeout)

    def tool_call(self, raw: Any, path: str) -> ToolCall | None:
        """A host tool call: the leaf runs it directly, with no model in the loop."""
        if (not isinstance(raw, dict) or set(raw) - {"name", "args"}
                or not isinstance(raw.get("name"), str)):
            self.error("E_TOOL_CALL", path, "tool 必须是 {name: <工具名>, args: <参数映射>}")
            return None
        name = raw["name"]
        if not _TOOL_NAME.fullmatch(name):
            self.error("E_TOOL_CALL", path, "tool.name 必须匹配 ^[a-z][a-z0-9_.-]*$")
            return None
        args = raw.get("args", {})
        if not isinstance(args, dict):
            self.error("E_TOOL_CALL", path, "tool.args 必须是映射")
            return None
        return ToolCall(name, freeze_mapping(args))

    def slots_value(self, value: Any, path: str, inputs: set[str], outputs: set[str],
                    config: set[str] | frozenset[str] = frozenset()) -> None:
        """Every string in a tool call's args may carry slots; check them like a command."""
        if isinstance(value, str):
            self.slots(value, path, inputs, outputs, allow_artifact=True, config=config)
        elif isinstance(value, dict):
            for item in value.values():
                self.slots_value(item, path, inputs, outputs, config)
        elif isinstance(value, list):
            for item in value:
                self.slots_value(item, path, inputs, outputs, config)

    def on_fail(self, raw: Any, path: str) -> tuple[int | None, str]:
        if raw is None or raw == "report":
            return None, "report"
        if isinstance(raw, str) and raw in {"abort", "ask"}:
            return None, raw
        if isinstance(raw, dict) and set(raw) == {"retry"}:
            number = raw["retry"]
            if isinstance(number, bool) or not isinstance(number, int) or number <= 0:
                self.error("E_RETRY_N", path, "retry 必须为正整数")
                return None, "report"
            return number, "retry"
        if isinstance(raw, (str, dict)):
            self.error("E_M0_DISABLED", path, "on_fail 仅支持 retry/report/abort/ask")
        else:
            self.error("E_RETRY_N", path, "on_fail 必须为 report 或 {retry: N}")
        return None, "report"

    def verifies(self, raw: Any, path: str, outputs: dict[str, OutputSpec]) -> list[VerifyRule]:
        if not isinstance(raw, list) or not raw:
            self.error("E_VERIFY_REQUIRED", path, "verify 必须是非空规则列表")
            return []
        result: list[VerifyRule] = []
        for item in raw:
            if not isinstance(item, dict) or len(item) != 1:
                self.error("E_VERIFY_REQUIRED", path, "每条 verify 必须是单键映射")
                continue
            kind, value = next(iter(item.items()))
            if kind == "run" and isinstance(value, str):
                result.append(VerifyRule("run", value))
            elif kind == "metric" and isinstance(value, str):
                expression = self.metric(value, path, set(outputs))
                if expression:
                    result.append(VerifyRule("metric", value, expression))
            elif kind in {"llm", "human"} and isinstance(value, str):
                result.append(VerifyRule(kind, value))
            else:
                self.error("E_VERIFY_REQUIRED", path, "verify 必须是 run/metric/llm/human 字符串")
        return result

    def metric(self, text: str, path: str, outputs: set[str]) -> ast.Expression | None:
        try:
            parsed = ast.parse(text, mode="eval")
        except SyntaxError as exc:
            self.error("E_METRIC_EXPR", path, f"metric 语法错误：{exc.msg}")
            return None
        valid = True
        for node in ast.walk(parsed):
            if isinstance(node, ast.Name):
                if node.id not in outputs and node.id != "len":
                    self.error("E_METRIC_EXPR", path, f"metric 引用了未声明输出 {node.id}")
                    valid = False
            elif isinstance(node, ast.Call):
                if not (isinstance(node.func, ast.Name) and node.func.id == "len"
                        and len(node.args) == 1 and not node.keywords):
                    self.error("E_METRIC_EXPR", path, "metric 仅允许调用 len(value)")
                    valid = False
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Pow):
                self.error("E_METRIC_EXPR", path, "metric 禁止 ** 运算")
                valid = False
            elif isinstance(node, (ast.Expression, ast.Load, ast.Name, ast.Attribute, ast.Subscript,
                                  ast.Constant, ast.Compare, ast.BoolOp, ast.BinOp, ast.UnaryOp,
                                  ast.Call, ast.And, ast.Or, ast.Not, ast.USub, ast.UAdd,
                                  ast.Add, ast.Sub, ast.Mult, ast.Div, ast.FloorDiv, ast.Mod,
                                  ast.Eq, ast.NotEq, ast.Lt, ast.LtE, ast.Gt, ast.GtE,
                                  ast.In, ast.NotIn, ast.Is, ast.IsNot)):
                continue
            else:
                self.error("E_METRIC_EXPR", path, f"metric 不允许 {type(node).__name__}")
                valid = False
        return parsed if valid else None

    def slots(self, text: str, path: str, inputs: set[str], outputs: set[str], allow_artifact: bool,
              config: set[str] | frozenset[str] = frozenset()) -> None:
        for token in _SLOT.findall(text):
            if token == "artifact" and allow_artifact:
                continue
            parts = token.split(".")
            valid = ((len(parts) == 2 and parts[0] == "input" and parts[1] in inputs)
                     or (len(parts) == 2 and parts[0] == "output" and parts[1] in outputs)
                     or (len(parts) == 2 and parts[0] == "config" and parts[1] in config))
            if not valid:
                self.error("E_SLOT", path, f"槽位 {{{token}}} 未引用已声明键")


def package_pin(package_dir: str | Path) -> str:
    """依照设计文档 §10.2 为图包所有常规文件计算确定性 pin。"""
    root = Path(package_dir)
    if not root.is_dir():
        raise ValueError(f"图包目录不存在：{root}")
    files: list[Path] = []
    for current, dirs, names in os.walk(root, followlinks=False):
        current_path = Path(current)
        for name in list(dirs):
            candidate = current_path / name
            if candidate.is_symlink():
                raise ValueError(f"图包内不允许符号链接：{candidate.relative_to(root)}")
            if name == "__pycache__":
                dirs.remove(name)
        for name in names:
            candidate = current_path / name
            if candidate.is_symlink():
                raise ValueError(f"图包内不允许符号链接：{candidate.relative_to(root)}")
            if name.endswith(".pyc") or name == ".DS_Store" or not candidate.is_file():
                continue
            files.append(candidate)
    lines = []
    for file in sorted(files, key=lambda item: item.relative_to(root).as_posix()):
        content_hash = hashlib.sha256(file.read_bytes()).hexdigest()
        lines.append(f"{file.relative_to(root).as_posix()}  {content_hash}\n")
    return "sha256:" + hashlib.sha256("".join(lines).encode()).hexdigest()


def check(package_dir: str | Path) -> list[Diagnostic]:
    compiler = _Compiler(Path(package_dir))
    compiler.compile()
    return compiler.diagnostics


def compile(package_dir: str | Path) -> Graph:
    compiler = _Compiler(Path(package_dir))
    graph = compiler.compile()
    if compiler.diagnostics:
        raise CompileError(compiler.diagnostics)
    assert graph is not None
    return graph
