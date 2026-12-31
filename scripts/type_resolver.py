#!/usr/bin/env python3
"""Standard-library AST helpers for resolving Python parameter types.

The dataset builder uses two entry points with the same shapes as the
original build pipeline:

* :func:`index_module` parses a module and returns the functions it defines,
  with extracted parameter hints and return annotations.
* :func:`compile_params_datatypes` resolves a function's ``(name, hint)``
  parameters to Dafny-style type strings (the builder converts those back to
  the benchmark's JSON type vocabulary).

Unannotated and bare-sequence parameters are inferred from local AST usage,
matching the deterministic behavior the released dataset was built with.
The module is standard-library only: :mod:`ast`, :mod:`re`,
:mod:`textwrap`, :mod:`dataclasses`, and :mod:`typing`.
"""

from __future__ import annotations

import ast
import re
import textwrap
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ExtractedFunction:
    """A function signature extracted from source."""

    qualified_name: str
    params: list[tuple[str, str]] = field(default_factory=list)
    return_annotation: str = ""


# --- Annotation mapping -----------------------------------------------------

_PY_ANNOTATION_TO_DAFNY: dict[str, str] = {
    "bool": "bool",
    "boolean": "bool",
    "str": "string",
    "string": "string",
    "int": "int",
    "integer": "int",
    "float": "real",
    "decimal": "int",
    "none": "int",
    "nonetype": "int",
    "any": "int",
    "object": "int",
    "typing.any": "int",
    "list[int]": "seq<int>",
    "seq<int>": "seq<int>",
    "list[str]": "seq<string>",
    "seq<string>": "seq<string>",
    "dict[str, int]": "map<string, int>",
    "map<string, int>": "map<string, int>",
}

_BARE_SEQ_RE = re.compile(r"^(?:typing\.)?(?:list|List|Sequence|Iterable)$")


def _split_top_level(text: str, sep: str) -> list[str]:
    """Split ``text`` on ``sep`` only at bracket depth zero; drop empties."""
    parts: list[str] = []
    depth = 0
    buf: list[str] = []
    for ch in text:
        if ch in "[({<":
            depth += 1
        elif ch in "])}>":
            depth = max(0, depth - 1)
        elif ch == sep and depth == 0:
            part = "".join(buf).strip()
            if part:
                parts.append(part)
            buf = []
            continue
        buf.append(ch)
    tail = "".join(buf).strip()
    if tail:
        parts.append(tail)
    return parts


def _python_annotation_to_dafny(annotation: str) -> str:
    """Map a Python type annotation to its Dafny-style type string.

    Unknown or empty annotations fall back to ``int``; this mirrors the
    deterministic compiler the dataset was originally built with.
    """
    raw = (annotation or "").strip()
    if not raw:
        return "int"

    lower = raw.lower()
    if lower in _PY_ANNOTATION_TO_DAFNY:
        return _PY_ANNOTATION_TO_DAFNY[lower]
    if raw in {"FnResult", "DBState"} or raw.startswith(
        ("seq<", "map<", "set<", "Option<", "Outcome<", "Params_", "Row_")
    ):
        return raw

    if _BARE_SEQ_RE.fullmatch(raw):
        return "seq<int>"

    # PEP-604 unions such as ``int | None``.
    pipe_parts = _split_top_level(raw, "|")
    if len(pipe_parts) >= 2:
        has_none = any(p.strip().lower() in {"none", "nonetype"} for p in pipe_parts)
        non_none = [
            p for p in pipe_parts if p.strip().lower() not in {"none", "nonetype"}
        ]
        if has_none and len(non_none) == 1:
            inner_t = _python_annotation_to_dafny(non_none[0])
            return inner_t if inner_t.startswith("Option<") else f"Option<{inner_t}>"
        return "int"

    union_match = re.fullmatch(r"(?:typing\.)?Union\[(.+)\]", raw)
    if union_match:
        u_parts = _split_top_level(union_match.group(1), ",")
        has_none = any(p.strip().lower() in {"none", "nonetype"} for p in u_parts)
        non_none = [
            p for p in u_parts if p.strip().lower() not in {"none", "nonetype"}
        ]
        if has_none and len(non_none) == 1:
            inner_t = _python_annotation_to_dafny(non_none[0])
            return inner_t if inner_t.startswith("Option<") else f"Option<{inner_t}>"
        return "int"

    opt_match = re.fullmatch(r"(?:typing\.)?Optional\[(.+)\]", raw)
    if opt_match:
        inner_t = _python_annotation_to_dafny(opt_match.group(1))
        return inner_t if inner_t.startswith("Option<") else f"Option<{inner_t}>"

    seq_match = re.fullmatch(
        r"(?:typing\.)?(?:list|List|Sequence|Iterable)\[(.+)\]", raw
    )
    if seq_match:
        return f"seq<{_python_annotation_to_dafny(seq_match.group(1))}>"

    tuple_match = re.fullmatch(r"(?:typing\.)?(?:tuple|Tuple)\[(.+)\]", raw)
    if tuple_match:
        parts = _split_top_level(tuple_match.group(1), ",")
        if len(parts) == 2 and parts[1] == "...":
            return f"seq<{_python_annotation_to_dafny(parts[0])}>"
        mapped = [_python_annotation_to_dafny(p) for p in parts]
        if len(mapped) == 1:
            return mapped[0]
        if len(mapped) >= 2:
            return f"({', '.join(mapped)})"

    set_match = re.fullmatch(
        r"(?:typing\.)?(?:set|Set|frozenset|FrozenSet)\[(.+)\]", raw
    )
    if set_match:
        return f"set<{_python_annotation_to_dafny(set_match.group(1))}>"

    map_match = re.fullmatch(r"(?:typing\.)?(?:dict|Dict|Mapping)\[(.+)\]", raw)
    if map_match:
        parts = _split_top_level(map_match.group(1), ",")
        if len(parts) == 2:
            return (
                f"map<{_python_annotation_to_dafny(parts[0])}, "
                f"{_python_annotation_to_dafny(parts[1])}>"
            )

    # Parenthesized Dafny tuple types such as ``(int, string)``.
    if raw.startswith("(") and raw.endswith(")"):
        parts = _split_top_level(raw[1:-1], ",")
        if len(parts) >= 2:
            inner = ", ".join(_python_annotation_to_dafny(p) for p in parts)
            return f"({inner})"

    return "int"


# --- Module / signature indexing -------------------------------------------


def _extract_params(
    func_node: ast.FunctionDef | ast.AsyncFunctionDef,
    is_method: bool,
) -> list[tuple[str, str]]:
    """Extract ``(param_name, type_hint)`` pairs from a function signature."""
    args = func_node.args
    positional = list(args.posonlyargs) + list(args.args)
    is_staticmethod = any(
        (isinstance(d, ast.Name) and d.id == "staticmethod")
        or (isinstance(d, ast.Attribute) and d.attr == "staticmethod")
        for d in func_node.decorator_list
    )
    if (
        is_method
        and not is_staticmethod
        and positional
        and positional[0].arg in ("self", "cls")
    ):
        positional = positional[1:]

    result: list[tuple[str, str]] = []
    for arg in positional:
        hint = ast.unparse(arg.annotation) if arg.annotation is not None else ""
        result.append((arg.arg, hint))

    if args.vararg is not None:
        hint = (
            ast.unparse(args.vararg.annotation)
            if args.vararg.annotation is not None
            else ""
        )
        result.append((f"*{args.vararg.arg}", hint))

    for arg in args.kwonlyargs:
        hint = ast.unparse(arg.annotation) if arg.annotation is not None else ""
        result.append((arg.arg, hint))

    if args.kwarg is not None:
        hint = ast.unparse(args.kwarg.annotation) if args.kwarg.annotation is not None else ""
        result.append((f"**{args.kwarg.arg}", hint))

    return result


def index_module(
    source: str,
    file_path: Optional[object] = None,
) -> tuple[list[str], dict[str, ExtractedFunction], list[str]]:
    """Parse source and return ``(lines, functions, top_level_names)``.

    Top-level functions are keyed by their bare name; class methods are keyed
    by their qualified ``Class.method`` name. ``file_path`` is accepted for
    signature compatibility but unused (imported constants are not needed).
    """
    tree = ast.parse(source)
    lines = source.splitlines(keepends=True)

    functions: dict[str, ExtractedFunction] = {}
    top_level_names: list[str] = []

    def add_function(
        node: ast.FunctionDef | ast.AsyncFunctionDef,
        qualified_name: str,
        is_method: bool,
    ) -> None:
        functions[qualified_name] = ExtractedFunction(
            qualified_name=qualified_name,
            params=_extract_params(node, is_method),
            return_annotation=(
                ast.unparse(node.returns) if node.returns is not None else ""
            ),
        )

    def visit_class(cls_node: ast.ClassDef, prefix: str = "") -> None:
        qual_cls = cls_node.name if not prefix else f"{prefix}.{cls_node.name}"
        for stmt in cls_node.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add_function(stmt, f"{qual_cls}.{stmt.name}", True)
            elif isinstance(stmt, ast.ClassDef):
                visit_class(stmt, qual_cls)

    for stmt in tree.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            top_level_names.append(stmt.name)
            add_function(stmt, stmt.name, False)
        elif isinstance(stmt, ast.ClassDef):
            visit_class(stmt)

    return lines, functions, top_level_names


# --- Usage-based type inference --------------------------------------------

_CONVERTIBLE_DICT_HINTS: frozenset[str] = frozenset(
    {
        "",
        "Any",
        "object",
        "dict",
        "Dict",
        "dict[str,Any]",
        "Dict[str,Any]",
        "dict[str,object]",
        "Dict[str,object]",
        "typing.Any",
        "typing.Dict",
        "typing.Dict[str,Any]",
        "typing.Dict[str,object]",
    }
)

_STR_METHODS: frozenset[str] = frozenset(
    {
        "strip",
        "lstrip",
        "rstrip",
        "lower",
        "upper",
        "find",
        "rfind",
        "split",
        "rsplit",
        "startswith",
        "endswith",
        "replace",
        "join",
        "isalpha",
        "isdigit",
        "isalnum",
        "isspace",
        "isupper",
        "islower",
        "title",
        "capitalize",
    }
)

_DICT_METHODS: frozenset[str] = frozenset(
    {"keys", "values", "items", "get", "setdefault", "popitem"}
)

_LIST_MUTATOR_METHODS: frozenset[str] = frozenset(
    {
        "sort",
        "pop",
        "remove",
        "append",
        "extend",
        "insert",
        "reverse",
        "index",
        "count",
        "clear",
    }
)


def _unwrap_optional_annotation(annotation: str) -> tuple[str, bool]:
    """Strip Optional/Union/``X | None`` wrappers; return ``(inner, was_optional)``."""
    raw = (annotation or "").strip()
    is_opt = False
    while raw:
        pipe_parts = _split_top_level(raw, "|")
        if len(pipe_parts) >= 2:
            non_none = [
                p for p in pipe_parts if p.strip().lower() not in {"none", "nonetype"}
            ]
            if len(non_none) < len(pipe_parts) and len(non_none) == 1:
                raw = non_none[0].strip()
                is_opt = True
                continue
        opt_match = re.fullmatch(r"(?:typing\.)?Optional\[(.+)\]", raw)
        if opt_match:
            raw = opt_match.group(1).strip()
            is_opt = True
            continue
        union_match = re.fullmatch(r"(?:typing\.)?Union\[(.+)\]", raw)
        if union_match:
            u_parts = _split_top_level(union_match.group(1), ",")
            non_none = [
                p for p in u_parts if p.strip().lower() not in {"none", "nonetype"}
            ]
            if len(non_none) < len(u_parts) and len(non_none) == 1:
                raw = non_none[0].strip()
                is_opt = True
                continue
        break
    return raw, is_opt


def _is_bare_seq_annotation(annotation: str) -> tuple[bool, bool]:
    """Return ``(is_bare_sequence, is_optional)`` for bare list/Sequence/Iterable hints."""
    inner, is_opt = _unwrap_optional_annotation(annotation)
    return bool(_BARE_SEQ_RE.fullmatch(inner)), is_opt


def _get_target_body(python_source: str) -> list[ast.stmt]:
    """Return the body to inspect: the sole function's body, else the module body."""
    if not python_source or not python_source.strip():
        return []
    try:
        tree = ast.parse(textwrap.dedent(python_source))
    except SyntaxError:
        return []
    body = tree.body
    if len(body) == 1 and isinstance(
        body[0], (ast.FunctionDef, ast.AsyncFunctionDef)
    ):
        return body[0].body
    return body


def _walk_body_nodes(body: list[ast.stmt]) -> list[ast.AST]:
    """Walk body nodes in source order without descending into nested defs."""
    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(reversed(body))
    while stack:
        node = stack.pop()
        if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
        ):
            continue
        nodes.append(node)
        stack.extend(reversed(list(ast.iter_child_nodes(node))))
    return nodes


def _const_kind(node: ast.expr) -> Optional[str]:
    """Classify a literal/constructor expression as a Dafny-ish kind."""
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool):
            return "bool"
        if isinstance(node.value, str):
            return "string"
        if isinstance(node.value, float):
            return "real"
        if isinstance(node.value, int):
            return "int"
        return None
    if isinstance(node, ast.JoinedStr):
        return "string"
    if isinstance(node, (ast.List, ast.ListComp)):
        return "seq"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
        if node.func.id == "str":
            return "string"
        if node.func.id == "float":
            return "real"
        if node.func.id == "bool":
            return "bool"
        if node.func.id == "int":
            return "int"
    return None


def _infer_bare_list_elem_type(
    param_name: str,
    orig_source: str,
) -> tuple[Optional[str], Optional[str]]:
    """Infer a Dafny ``seq<T>`` for a bare sequence parameter from AST usage.

    Returns ``(dafny_seq_type, None)`` when unambiguous, or
    ``(None, reason)`` when conflicting/dict-like usage is observed.
    """
    body = _get_target_body(orig_source)
    if not body:
        return "seq<int>", None

    target_id = param_name.lstrip("*")
    nodes = _walk_body_nodes(body)

    elem_vars: set[str] = set()
    has_str = False
    has_real = False
    has_bool = False
    has_int = False
    has_nested_hard = False
    has_nested_subscript = False
    dict_conflict = False

    def _record_kind(kind: Optional[str], *, hard_nested: bool = False) -> None:
        nonlocal has_str, has_real, has_bool, has_int, has_nested_hard
        if kind == "string":
            has_str = True
        elif kind == "real":
            has_real = True
        elif kind == "bool":
            has_bool = True
        elif kind == "int":
            has_int = True
        elif kind == "seq" and hard_nested:
            has_nested_hard = True

    def _is_target_subscript(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == target_id
            and not isinstance(node.slice, ast.Slice)
            and not (
                isinstance(node.slice, ast.Constant)
                and isinstance(node.slice.value, str)
            )
        )

    def _is_elem_ref(node: ast.AST) -> bool:
        return (
            isinstance(node, ast.Name) and node.id in elem_vars
        ) or _is_target_subscript(node)

    # Pass 1: discover element/comprehension/alias variables and direct calls.
    for node in nodes:
        if isinstance(node, (ast.For, ast.AsyncFor)):
            if (
                isinstance(node.iter, ast.Name)
                and node.iter.id == target_id
                and isinstance(node.target, ast.Name)
            ):
                elem_vars.add(node.target.id)
            elif (
                isinstance(node.iter, ast.Call)
                and isinstance(node.iter.func, ast.Name)
                and node.iter.func.id == "enumerate"
                and node.iter.args
                and isinstance(node.iter.args[0], ast.Name)
                and node.iter.args[0].id == target_id
                and isinstance(node.target, ast.Tuple)
                and len(node.target.elts) == 2
                and isinstance(node.target.elts[1], ast.Name)
            ):
                elem_vars.add(node.target.elts[1].id)
        elif isinstance(node, ast.comprehension):
            if (
                isinstance(node.iter, ast.Name)
                and node.iter.id == target_id
                and isinstance(node.target, ast.Name)
            ):
                elem_vars.add(node.target.id)
            elif (
                isinstance(node.iter, ast.Call)
                and isinstance(node.iter.func, ast.Name)
                and node.iter.func.id == "enumerate"
                and node.iter.args
                and isinstance(node.iter.args[0], ast.Name)
                and node.iter.args[0].id == target_id
                and isinstance(node.target, ast.Tuple)
                and len(node.target.elts) == 2
                and isinstance(node.target.elts[1], ast.Name)
            ):
                elem_vars.add(node.target.elts[1].id)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
        ):
            if _is_target_subscript(node.value):
                elem_vars.add(node.targets[0].id)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and node.value.id == target_id
        ):
            if isinstance(node.slice, ast.Constant) and isinstance(
                node.slice.value, str
            ):
                dict_conflict = True
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if (
                isinstance(node.func.value, ast.Name)
                and node.func.value.id == target_id
            ):
                if node.func.attr in _DICT_METHODS:
                    dict_conflict = True
                elif node.func.attr in {"append", "remove", "count", "index"} and node.args:
                    _record_kind(_const_kind(node.args[0]), hard_nested=True)
                elif node.func.attr == "insert" and len(node.args) >= 2:
                    _record_kind(_const_kind(node.args[1]), hard_nested=True)
            elif node.func.attr == "join" and len(node.args) == 1:
                if (
                    isinstance(node.args[0], ast.Name)
                    and node.args[0].id == target_id
                ):
                    has_str = True

    # Pass 2: inspect operations on element references.
    for node in nodes:
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and _is_elem_ref(node.func.value):
                if node.func.attr in _STR_METHODS:
                    has_str = True
                elif node.func.attr in _DICT_METHODS:
                    dict_conflict = True
                elif node.func.attr in {"append", "extend", "pop", "sort"}:
                    has_nested_hard = True
            elif isinstance(node.func, ast.Name) and node.args:
                if node.func.id == "ord" and _is_elem_ref(node.args[0]):
                    has_str = True
                elif (
                    node.func.id == "isinstance"
                    and len(node.args) == 2
                    and _is_elem_ref(node.args[0])
                    and isinstance(node.args[1], ast.Name)
                ):
                    type_map = {
                        "str": "string",
                        "float": "real",
                        "bool": "bool",
                        "int": "int",
                        "list": "seq",
                    }
                    _record_kind(
                        type_map.get(node.args[1].id), hard_nested=True
                    )
        elif isinstance(node, ast.Subscript) and _is_elem_ref(node.value):
            if isinstance(node.slice, ast.Constant) and isinstance(
                node.slice.value, str
            ):
                dict_conflict = True
            else:
                has_nested_subscript = True
        elif isinstance(node, ast.BinOp):
            left_is = _is_elem_ref(node.left)
            right_is = _is_elem_ref(node.right)
            if left_is or right_is:
                other = node.right if left_is else node.left
                okind = _const_kind(other)
                if isinstance(node.op, ast.Div):
                    has_real = True
                elif isinstance(
                    node.op,
                    (
                        ast.FloorDiv,
                        ast.BitAnd,
                        ast.BitOr,
                        ast.BitXor,
                        ast.LShift,
                        ast.RShift,
                    ),
                ):
                    has_int = True
                elif okind is not None:
                    _record_kind(okind, hard_nested=True)
        elif isinstance(node, ast.Compare):
            left_is = _is_elem_ref(node.left)
            for op, comp in zip(node.ops, node.comparators):
                if (
                    isinstance(op, (ast.In, ast.NotIn))
                    and isinstance(comp, ast.Name)
                    and comp.id == target_id
                ):
                    _record_kind(_const_kind(node.left), hard_nested=True)
                elif left_is:
                    _record_kind(_const_kind(comp), hard_nested=True)
                elif _is_elem_ref(comp):
                    _record_kind(_const_kind(node.left), hard_nested=True)

    if dict_conflict:
        return None, "conflicting dict-like operations on bare list parameter"
    if has_str and (has_real or has_int or has_bool or has_nested_hard):
        return None, "conflicting string and non-string operations"
    if has_real and (has_bool or has_nested_hard):
        return None, "conflicting float and incompatible operations"
    if has_bool and has_nested_hard:
        return None, "conflicting bool and nested-list operations"
    if has_int and has_nested_hard:
        return None, "conflicting numeric and nested-list operations"

    if has_str:
        return "seq<string>", None
    if has_real:
        return "seq<real>", None
    if has_bool:
        return "seq<bool>", None
    if has_nested_hard or has_nested_subscript:
        return "seq<seq<int>>", None
    return "seq<int>", None


def infer_param_dafny_types(
    params: list[tuple[str, str]],
    python_source: str,
) -> list[tuple[str, str]]:
    """Infer Dafny types for unannotated/bare parameters from AST usage."""
    map_params: set[str] = set()
    seq_params: set[str] = set()
    str_params: set[str] = set()

    if python_source and python_source.strip():
        try:
            tree = ast.parse(textwrap.dedent(python_source))
        except SyntaxError:
            tree = None
        if tree is not None:
            char_colls: set[str] = set()
            loop_var_owner: dict[str, str] = {}

            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Assign)
                    and len(node.targets) == 1
                    and isinstance(node.targets[0], ast.Name)
                ):
                    val = node.value
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        char_colls.add(node.targets[0].id)
                    elif (
                        isinstance(val, (ast.Tuple, ast.List, ast.Set))
                        and val.elts
                        and all(
                            isinstance(e, ast.Constant)
                            and isinstance(e.value, str)
                            and len(e.value) == 1
                            for e in val.elts
                        )
                    ):
                        char_colls.add(node.targets[0].id)
                elif isinstance(node, (ast.For, ast.AsyncFor)) and isinstance(
                    node.iter, ast.Name
                ):
                    seq_params.add(node.iter.id)
                    if isinstance(node.target, ast.Name):
                        loop_var_owner[node.target.id] = node.iter.id
                elif isinstance(node, ast.Subscript) and isinstance(
                    node.value, ast.Name
                ):
                    if isinstance(node.slice, ast.Slice):
                        seq_params.add(node.value.id)
                    elif isinstance(node.slice, ast.Constant):
                        if isinstance(node.slice.value, str):
                            map_params.add(node.value.id)
                        elif isinstance(node.slice.value, int) and not isinstance(
                            node.slice.value, bool
                        ):
                            seq_params.add(node.value.id)
                elif isinstance(node, ast.Call):
                    if (
                        isinstance(node.func, ast.Attribute)
                        and isinstance(node.func.value, ast.Name)
                    ):
                        if node.func.attr in {"get", "keys", "items"}:
                            map_params.add(node.func.value.id)
                        elif node.func.attr in _STR_METHODS:
                            str_params.add(node.func.value.id)
                        elif node.func.attr in _LIST_MUTATOR_METHODS:
                            seq_params.add(node.func.value.id)
                    elif (
                        isinstance(node.func, ast.Name)
                        and node.func.id == "len"
                        and len(node.args) == 1
                        and isinstance(node.args[0], ast.Name)
                    ):
                        seq_params.add(node.args[0].id)
                    elif (
                        isinstance(node.func, ast.Name)
                        and node.func.id in {"min", "max", "sorted", "reversed"}
                        and node.args
                        and isinstance(node.args[0], ast.Name)
                    ):
                        seq_params.add(node.args[0].id)

            def _str_elem_owner(expr: ast.expr) -> Optional[str]:
                if (
                    isinstance(expr, ast.Subscript)
                    and isinstance(expr.value, ast.Name)
                    and not isinstance(expr.slice, ast.Slice)
                ):
                    return expr.value.id
                if isinstance(expr, ast.Name) and expr.id in loop_var_owner:
                    return loop_var_owner[expr.id]
                return None

            for node in ast.walk(tree):
                if isinstance(node, ast.Compare):
                    left_owner = _str_elem_owner(node.left)
                    for op, comp in zip(node.ops, node.comparators):
                        comp_owner = _str_elem_owner(comp)
                        if isinstance(op, (ast.Eq, ast.NotEq)):
                            if (
                                left_owner
                                and isinstance(comp, ast.Constant)
                                and isinstance(comp.value, str)
                                and len(comp.value) == 1
                            ):
                                str_params.add(left_owner)
                            elif (
                                comp_owner
                                and isinstance(node.left, ast.Constant)
                                and isinstance(node.left.value, str)
                                and len(node.left.value) == 1
                            ):
                                str_params.add(comp_owner)
                        elif isinstance(op, (ast.In, ast.NotIn)) and left_owner:
                            if (
                                isinstance(comp, ast.Constant)
                                and isinstance(comp.value, str)
                            ) or (
                                isinstance(comp, ast.Name)
                                and comp.id in char_colls
                            ):
                                str_params.add(left_owner)
                elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                    if (
                        node.func.id == "ord"
                        and len(node.args) == 1
                    ) or (node.func.id == "int" and len(node.args) == 2):
                        owner = _str_elem_owner(node.args[0])
                        if owner:
                            str_params.add(owner)

    inferred: list[tuple[str, str]] = []
    for pname, hint in params:
        cleaned_hint = (hint or "").strip()
        is_bare_seq, is_opt = _is_bare_seq_annotation(cleaned_hint)
        if is_bare_seq:
            seq_t, conflict = _infer_bare_list_elem_type(pname, python_source)
            resolved_seq = seq_t if (seq_t and conflict is None) else "seq<int>"
            inferred.append(
                (pname, f"Option<{resolved_seq}>" if is_opt else resolved_seq)
            )
            continue
        if cleaned_hint and cleaned_hint not in {"Any", "object"}:
            inferred.append((pname, cleaned_hint))
            continue
        raw_name = pname.lstrip("*")
        if raw_name in map_params:
            inferred.append((pname, "map<string, int>"))
        elif raw_name in str_params:
            inferred.append((pname, "string"))
        elif raw_name in seq_params:
            seq_t, conflict = _infer_bare_list_elem_type(pname, python_source)
            inferred.append(
                (pname, seq_t if (seq_t and conflict is None) else "seq<int>")
            )
        else:
            inferred.append((pname, "int"))
    return inferred


def compile_params_datatypes(
    params: list[tuple[str, str]],
    python_source: str,
    schema_facts: object = None,
    constants: Optional[dict[str, str]] = None,
) -> tuple[list[tuple[str, str]], str]:
    """Resolve ``(name, hint)`` params to ``(name, dafny_type)`` pairs.

    The SQL/schema-driven ``Params_*`` datatype synthesis from the original
    compiler is intentionally absent: the curated corpus contains no static
    dict-schema parameters, and such datatypes are outside the benchmark's
    monomorphic type vocabulary. Those hints use the same usage-inference
    fallback the original compiler applies when no schema spec exists.

    ``schema_facts`` and ``constants`` are accepted for call-site parity with
    the original compiler and are currently unused.
    """
    resolved: list[tuple[str, str]] = []
    datatypes: list[str] = []

    for pname, hint in params:
        cleaned_hint = (hint or "").strip()
        normalized_hint = re.sub(r"\s+", "", cleaned_hint)

        if normalized_hint in _CONVERTIBLE_DICT_HINTS:
            fallback_pair = infer_param_dafny_types(
                [(pname, "")], python_source
            )[0]
            resolved.append(fallback_pair)
        elif _is_bare_seq_annotation(cleaned_hint)[0]:
            resolved.append(
                infer_param_dafny_types([(pname, cleaned_hint)], python_source)[0]
            )
        else:
            resolved.append((pname, _python_annotation_to_dafny(cleaned_hint)))

    return resolved, "\n".join(datatypes)
