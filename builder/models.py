"""编译产物的数据模型。"""

from __future__ import annotations

import ast
import json
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any, Mapping


def freeze_mapping(values: Mapping[str, Any]) -> Mapping[str, Any]:
    return MappingProxyType(dict(values))


def config_token(value: Any) -> str:
    """Type-tagged token, so an enum treats 1, 1.0, "1" and true as four values."""
    return f"{type(value).__name__}:{json.dumps(value, sort_keys=True, default=str)}"


def _empty() -> Mapping[str, Any]:
    return MappingProxyType({})


@dataclass(frozen=True)
class Diagnostic:
    code: str
    node: str | None
    message: str


class CompileError(Exception):
    def __init__(self, diagnostics: list[Diagnostic]):
        self.diagnostics = diagnostics
        super().__init__("\n".join(
            f"{item.code} {item.node or '-'}: {item.message}" for item in diagnostics
        ))


@dataclass(frozen=True)
class SourceRef:
    kind: str  # params | ancestor_input | sibling_output
    key: str
    node_path: str | None = None


@dataclass(frozen=True)
class InputSpec:
    type: str
    source: SourceRef
    select: tuple[str | int, ...] | None = None


@dataclass(frozen=True)
class OutputRef:
    node_path: str
    key: str


@dataclass(frozen=True)
class OutputSpec:
    type: str
    compose: tuple[OutputRef, ...] = ()


@dataclass(frozen=True)
class ConfigSpec:
    """A declared, editable knob of one node: part of the graph, not of the run.

    `default` is the value the node runs with; the compiler materializes it so a run
    never derives a default and the package pin covers the exact value used.
    """

    type: str  # text | number | bool | json
    default: Any
    enum: tuple[Any, ...] = ()


@dataclass(frozen=True)
class VerifyRule:
    kind: str  # run | metric
    value: str
    expression: ast.Expression | None = None


@dataclass(frozen=True)
class ToolCall:
    """A leaf that delegates to a host tool: no model in the loop, only a fixed call."""

    name: str
    args: Mapping[str, Any]


@dataclass(frozen=True)
class AwaitCall:
    """A leaf that waits for an asynchronous task's product, without holding a worker."""

    receipt: str
    timeout: float | None = None


@dataclass(frozen=True)
class StateEdge:
    source: str
    target: str
    resource: str


@dataclass(frozen=True)
class LoopSpec:
    over: str
    max_items: int


@dataclass(frozen=True)
class Node:
    id: str
    path: str
    input: Mapping[str, InputSpec]
    output: Mapping[str, OutputSpec]
    verify: tuple[VerifyRule, ...]
    do: str | None
    do_kind: str | None
    children: tuple["Node", ...]
    mode: str | None
    retry: int | None
    on_fail: str
    needs: frozenset[str]
    danger: bool
    route: str | None
    route_hint: str
    artifact_ext: str | None = None
    artifact_at: str | None = None
    tool: ToolCall | None = None
    await_call: AwaitCall | None = None
    config: Mapping[str, ConfigSpec] = field(default_factory=_empty)
    state_edges: tuple[StateEdge, ...] = ()
    loop: LoopSpec | None = None


@dataclass(frozen=True)
class Graph:
    node: Node
    pin: str
    package_dir: Path
    params: frozenset[str]
