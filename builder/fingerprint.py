"""节点定义指纹：结构 diff 用它判断一个节点是否真的被改过。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .models import config_token

# A command names its helpers instead of carrying them, so the bytes have to be pulled
# in by name: otherwise "only the script changed" looks like an untouched node.
_SCRIPT = re.compile(r"(?<![\w.-])([A-Za-z0-9_][A-Za-z0-9_./-]*\.(?:py|sh|js|mjs|rb|pl))")


def _declaration(spec: Any) -> dict[str, Any]:
    """Normalize one declared knob into what the graph actually promises.

    The whole declaration is part of the fingerprint, not only `default`: widening an enum
    changes the graph (and the package pin) while no run behaves differently, so pricing
    that edit at zero would break "cost 0 means nothing changed". Enum order carries no
    meaning, so it is compared as a sorted set of type-tagged tokens.
    """
    if isinstance(spec, Mapping):
        kind = spec.get("type")
        enum = spec.get("enum") or ()
        default = spec.get("default")
    else:
        kind = getattr(spec, "type", None)
        enum = getattr(spec, "enum", ()) or ()
        default = getattr(spec, "default", None)
    return {"type": kind, "enum": sorted(config_token(item) for item in enum),
            "default": default}


def _digest(package_dir: str | Path, do: Any, config: Mapping[str, Any],
            call: Any) -> str:
    root = Path(package_dir).resolve()
    text = do if isinstance(do, str) else ""
    scripts: dict[str, str] = {}
    for name in sorted(set(_SCRIPT.findall(text))):
        candidate = (root / name).resolve()
        try:
            candidate.relative_to(root)
        except ValueError:
            continue
        if candidate.is_file():
            scripts[name] = hashlib.sha256(candidate.read_bytes()).hexdigest()
    payload = {
        "do": do,
        "config": dict(config),
        "call": call,
        "scripts": scripts,
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return "sha256:" + hashlib.sha256(encoded.encode()).hexdigest()


def node_fingerprint(package_dir: str | Path, node: Any) -> str:
    """Fingerprint what a compiled node declares, not how the YAML spells it.

    Covers the `do` template, the full `config` declaration (type, enum, effective value),
    a tool or await declaration, and the bytes of every package file the `do` template
    names. `verify` stays outside: tightening an acceptance rule is a different edit than
    changing the work itself.
    """
    call = None
    if node.tool is not None:
        call = {"tool": node.tool.name, "args": dict(node.tool.args)}
    elif node.await_call is not None:
        call = {"await": node.await_call.receipt}
    config = {key: _declaration(spec) for key, spec in getattr(node, "config", {}).items()}
    return _digest(package_dir, node.do, config, call)


def raw_node_fingerprint(package_dir: str | Path, raw: Mapping[str, Any]) -> str:
    """The same digest for a node still in its YAML form.

    Edit-space tooling diffs graphs it has not compiled, so it needs the identical
    answer without a compiled Node at hand.
    """
    do = raw.get("do")
    text = call = None
    if isinstance(do, Mapping) and len(do) == 1:
        kind, value = next(iter(do.items()))
        if kind == "tool":
            call = {"tool": value.get("name"), "args": dict(value.get("args") or {})} \
                if isinstance(value, Mapping) else {"tool": value}
        elif kind == "await":
            call = {"await": value.get("receipt")} if isinstance(value, Mapping) else {"await": value}
        else:
            text = value
    declared = raw.get("config") or {}
    config = {
        key: _declaration(spec) for key, spec in declared.items()
    } if isinstance(declared, Mapping) else {}
    return _digest(package_dir, text, config, call)
