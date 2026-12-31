"""Dataset loading and validation.

Item schema (shared contract):
    {"id", "task_id", "entry_point", "tags": [level, ...],
     "signature": {"params": [{"name", "type"}], "return": type},
     "preconditions": [str], "code_a": str, "code_b": str,
     optional "expected": "TRUE"|"FALSE",
     optional "witness": None | {"args": [...], "a": observable, "b": observable}}
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
from typing import Any

# Canonical, monomorphic type vocabulary. Validity is decided by
# is_valid_type() (recursive); TYPE_VOCABULARY is the legacy simple subset,
# kept exported for backwards compatibility.
# Accepts: int | float | bool | str, list[T], tuple[T1, ..., Tk] (k>=1),
# dict[str, T]. Rejects bare list/tuple/dict and depth > 3. Spaces ignored.

TYPE_VOCABULARY = {
    "int",
    "float",
    "bool",
    "str",
    "list[int]",
    "list[float]",
    "list[str]",
    "list[bool]",
    "dict[str,int]",
}

_SCALARS = {"int", "float", "bool", "str"}

REQUIRED_FIELDS = (
    "id",
    "task_id",
    "entry_point",
    "tags",
    "signature",
    "preconditions",
    "code_a",
    "code_b",
)

BANNED_IMPORTS = {
    "os",
    "sys",
    "random",
    "time",
    "hashlib",
    "socket",
    "urllib",
    "requests",
    "subprocess",
    "pathlib",
    "io",
}

BANNED_CALLS = {"eval", "exec", "open", "input", "compile", "__import__"}


def _strip_spaces(s: str) -> str:
    return s.replace(" ", "")


def _split_types(s: str) -> list[str]:
    """Split a comma-separated type string respecting nested brackets."""
    parts: list[str] = []
    depth = 0
    current: list[str] = []
    for ch in s:
        if ch in "[(":
            depth += 1
            current.append(ch)
        elif ch in "])":
            depth -= 1
            current.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(current).strip())
            current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current).strip())
    return parts


def is_valid_type(t: str, _depth: int = 0) -> bool:
    """True iff t is a valid monomorphic type (recursive, depth <= 3)."""
    if not isinstance(t, str) or _depth > 3:
        return False
    t = _strip_spaces(t)
    if not t:
        return False
    if t in _SCALARS:
        return True
    if t.startswith("list[") and t.endswith("]"):
        return is_valid_type(t[5:-1], _depth + 1)
    if t.startswith("tuple[") and t.endswith("]"):
        parts = _split_types(t[6:-1])
        return len(parts) >= 1 and all(
            is_valid_type(p, _depth + 1) for p in parts
        )
    if t.startswith("dict[") and t.endswith("]"):
        inner = t[5:-1]
        if not inner.startswith("str,"):
            return False
        return is_valid_type(inner[4:], _depth + 1)
    return False


_ALLOWED_PRED_NODES = (
    ast.Expression,
    ast.Compare,
    ast.BoolOp,
    ast.UnaryOp,
    ast.BinOp,
    ast.Name,
    ast.Constant,
    ast.Load,
    ast.Call,
    ast.And,
    ast.Or,
    ast.Not,
    ast.UAdd,
    ast.USub,
    ast.Add,
    ast.Sub,
    ast.Mult,
    ast.FloorDiv,
    ast.Mod,
    ast.Eq,
    ast.NotEq,
    ast.Lt,
    ast.LtE,
    ast.Gt,
    ast.GtE,
    ast.In,
    ast.NotIn,
)


def _precondition_problems(pc: str, param_names: set[str]) -> list[str]:
    if not isinstance(pc, str) or not pc.strip():
        return [f"unparseable precondition {pc!r}: not a non-empty string"]
    try:
        tree = ast.parse(pc, mode="eval")
    except SyntaxError as exc:
        return [f"unparseable precondition {pc!r}: {exc}"]
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, _ALLOWED_PRED_NODES):
            problems.append(
                f"disallowed precondition node {type(node).__name__} in {pc!r}"
            )
            continue
        if isinstance(node, ast.Name):
            if node.id != "len" and node.id not in param_names:
                problems.append(
                    f"unknown name {node.id!r} in precondition {pc!r}"
                )
        if isinstance(node, ast.Call):
            if (
                not isinstance(node.func, ast.Name)
                or node.func.id != "len"
                or node.keywords
                or len(node.args) != 1
            ):
                problems.append(
                    f"disallowed call in precondition {pc!r}: "
                    "only len(x) with one argument is allowed"
                )
    return problems


def _code_problems(label: str, code: Any) -> list[str]:
    problems: list[str] = []
    if not isinstance(code, str) or not code.strip():
        return [f"{label}: empty code"]
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [f"{label}: syntax error: {exc}"]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".")[0] in BANNED_IMPORTS:
                    problems.append(f"banned import: {alias.name}")
        elif isinstance(node, ast.ImportFrom):
            if node.module and node.module.split(".")[0] in BANNED_IMPORTS:
                problems.append(f"banned import from: {node.module}")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in BANNED_CALLS:
                problems.append(f"banned call: {node.func.id}")
    return [f"{label}: {p}" if label else p for p in problems]


def _item_label(item: Any, index: int) -> str:
    if isinstance(item, dict):
        return str(item.get("id") or item.get("task_id") or f"item#{index}")
    return f"item#{index}"


def validate_items(items: list[dict]) -> list[str]:
    """Return all validation problems for items (empty list means valid)."""
    problems: list[str] = []
    for index, item in enumerate(items):
        label = _item_label(item, index)
        if not isinstance(item, dict):
            problems.append(f"{label}: item is not an object")
            continue
        missing = [f for f in REQUIRED_FIELDS if f not in item]
        if missing:
            problems.append(f"{label}: missing required fields {missing}")
            continue
        sig = item.get("signature")
        if not isinstance(sig, dict):
            problems.append(f"{label}: signature is not an object")
            continue
        params = sig.get("params")
        if not isinstance(params, list):
            problems.append(f"{label}: signature.params is not a list")
            params = []
        param_names: set[str] = set()
        for p in params:
            if not isinstance(p, dict) or "name" not in p or "type" not in p:
                problems.append(f"{label}: malformed param {p!r}")
                continue
            param_names.add(str(p["name"]))
            if not is_valid_type(str(p["type"])):
                problems.append(
                    f"{label}: param {p['name']!r} type {p['type']!r} not in vocabulary"
                )
        ret = sig.get("return")
        if ret is None or not is_valid_type(str(ret)):
            problems.append(f"{label}: return type {ret!r} not in vocabulary")
        preconditions = item.get("preconditions")
        if not isinstance(preconditions, list):
            problems.append(f"{label}: preconditions must be a list of strings")
        else:
            for pc in preconditions:
                for prob in _precondition_problems(pc, param_names):
                    problems.append(f"{label}: {prob}")
        for field in ("code_a", "code_b"):
            for prob in _code_problems("", item.get(field)):
                # _code_problems with empty label returns bare problems;
                # prefix with item id while keeping the key phrases intact.
                problems.append(f"{label}: {prob}")
    return problems


def load_items(path: str | Path) -> list[dict]:
    """Load JSONL items, raising ValueError (with item id) on first violation."""
    items: list[dict] = []
    with open(path, encoding="utf-8") as fh:
        for idx, line in enumerate(fh):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                item = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise ValueError(f"line {idx + 1}: invalid JSON: {exc}") from exc
            problems = validate_items([item])
            if problems:
                raise ValueError("; ".join(problems))
            items.append(item)
    return items


def preconditions_hold(item: dict, args: Any) -> bool:
    """True iff every precondition holds for the positional argument values."""
    preconditions = item.get("preconditions") or []
    if not preconditions:
        sig = item.get("signature") or {}
        params = sig.get("params") or []
        return isinstance(args, (list, tuple)) and len(args) == len(params)
    sig = item.get("signature") or {}
    params = sig.get("params") or []
    if not isinstance(args, (list, tuple)) or len(args) != len(params):
        return False
    namespace: dict[str, Any] = {"len": len}
    for p, value in zip(params, args):
        namespace[str(p.get("name", ""))] = value
    for pc in preconditions:
        try:
            tree = ast.parse(pc, mode="eval")
            code = compile(tree, "<precondition>", "eval")
            result = eval(code, {"__builtins__": {}}, namespace)  # noqa: S307 - validated AST
        except Exception:
            return False
        if not result:
            return False
    return True
