#!/usr/bin/env python3
"""Build the formal-equiv-bench dataset.

Loads the vendored curated pair snapshot
(``data/sources/curated_pairs.jsonl``, 204 rows) plus the 8 built-in Tier B
smoke pairs (embedded below), resolves parameter types with the
standard-library AST helpers in ``type_resolver.py``, infers missing return
types by sampling execution in isolated subprocesses, scans for impurities
(AST), finds concrete witnesses for every FALSE row by differential sampling,
then balances classes, splits dev/test stratified by (expected, level), and
writes ``<out-dir>/core_*.jsonl`` + ``manifest.json``. Deterministic: no
timestamps in outputs.

All dataset code is executed ONLY inside `sys.executable -I -c` subprocesses
with timeouts, never in-process.
"""

from __future__ import annotations

import argparse
import ast
import copy
import hashlib
import itertools
import json
import random
import re
import subprocess
import sys
from pathlib import Path

SEED = 20261230
REPO_ROOT = Path(__file__).resolve().parents[1]

# --- Built-in Tier B smoke pairs (self-contained) ---
BUILTIN_TIER_B_SMOKE: list[dict[str, str]] = [
    {
        "id": "L0_pos_clamp",
        "level": "L0",
        "name": "L0 positive: equivalent clamp",
        "function": "clamp",
        "expected": "VERIFIED",
        "code_x": (
            "def clamp(x: int, lo: int, hi: int) -> int:\n"
            "    if x < lo:\n"
            "        return lo\n"
            "    if x > hi:\n"
            "        return hi\n"
            "    return x\n"
        ),
        "code_y": (
            "def clamp(x: int, lo: int, hi: int) -> int:\n"
            "    return lo if x < lo else (hi if x > hi else x)\n"
        ),
    },
    {
        "id": "L0_neg_clamp_off_by_one",
        "level": "L0",
        "name": "L0 negative: clamp off-by-one upper bound",
        "function": "clamp",
        "expected": "REFUTED",
        "code_x": (
            "def clamp(x: int, lo: int, hi: int) -> int:\n"
            "    if x < lo:\n"
            "        return lo\n"
            "    if x > hi:\n"
            "        return hi\n"
            "    return x\n"
        ),
        "code_y": (
            "def clamp(x: int, lo: int, hi: int) -> int:\n"
            "    if x < lo:\n"
            "        return lo\n"
            "    if x > hi:\n"
            "        return hi - 1\n"
            "    return x\n"
        ),
    },
    {
        "id": "L1_pos_sum_list",
        "level": "L1",
        "name": "L1 positive: equivalent list sum",
        "function": "sum_list",
        "expected": "VERIFIED",
        "code_x": (
            "def sum_list(nums: list[int]) -> int:\n"
            "    total = 0\n"
            "    for v in nums:\n"
            "        total += v\n"
            "    return total\n"
        ),
        "code_y": (
            "def sum_list(nums: list[int]) -> int:\n"
            "    total = 0\n"
            "    i = 0\n"
            "    while i < len(nums):\n"
            "        total = total + nums[i]\n"
            "        i += 1\n"
            "    return total\n"
        ),
    },
    {
        "id": "L1_neg_sum_list_skip_first",
        "level": "L1",
        "name": "L1 negative: list sum skips first element",
        "function": "sum_list",
        "expected": "REFUTED",
        "code_x": (
            "def sum_list(nums: list[int]) -> int:\n"
            "    total = 0\n"
            "    for v in nums:\n"
            "        total += v\n"
            "    return total\n"
        ),
        "code_y": (
            "def sum_list(nums: list[int]) -> int:\n"
            "    total = 0\n"
            "    for v in nums[1:]:\n"
            "        total += v\n"
            "    return total\n"
        ),
    },
    {
        "id": "L2_pos_count_positive",
        "level": "L2",
        "name": "L2 positive: equivalent positive element count",
        "function": "count_positive",
        "expected": "VERIFIED",
        "code_x": (
            "def count_positive(nums: list[int]) -> int:\n"
            "    c = 0\n"
            "    for n in nums:\n"
            "        if n > 0:\n"
            "            c += 1\n"
            "    return c\n"
        ),
        "code_y": (
            "def count_positive(nums: list[int]) -> int:\n"
            "    return sum(1 for n in nums if n > 0)\n"
        ),
    },
    {
        "id": "L2_neg_count_nonnegative",
        "level": "L2",
        "name": "L2 negative: includes zero in positive count",
        "function": "count_positive",
        "expected": "REFUTED",
        "code_x": (
            "def count_positive(nums: list[int]) -> int:\n"
            "    c = 0\n"
            "    for n in nums:\n"
            "        if n > 0:\n"
            "            c += 1\n"
            "    return c\n"
        ),
        "code_y": (
            "def count_positive(nums: list[int]) -> int:\n"
            "    c = 0\n"
            "    for n in nums:\n"
            "        if n >= 0:\n"
            "            c += 1\n"
            "    return c\n"
        ),
    },
    {
        "id": "L3_pos_dedup_count",
        "level": "L3",
        "name": "L3 positive: equivalent unique key count",
        "function": "unique_count",
        "expected": "VERIFIED",
        "code_x": (
            "def unique_count(items: list[int]) -> int:\n"
            "    seen = {}\n"
            "    for x in items:\n"
            "        seen[x] = True\n"
            "    return len(seen)\n"
        ),
        "code_y": (
            "def unique_count(items: list[int]) -> int:\n"
            "    return len(set(items))\n"
        ),
    },
    {
        "id": "L3_neg_dedup_count_raw",
        "level": "L3",
        "name": "L3 negative: returns raw length without deduplication",
        "function": "unique_count",
        "expected": "REFUTED",
        "code_x": (
            "def unique_count(items: list[int]) -> int:\n"
            "    seen = {}\n"
            "    for x in items:\n"
            "        seen[x] = True\n"
            "    return len(seen)\n"
        ),
        "code_y": (
            "def unique_count(items: list[int]) -> int:\n"
            "    return len(items)\n"
        ),
    },
]

# FALSE rows relabeled _pos during curation, by HumanEval number.
ADJUDICATED: dict[int, str] = {}
for _n in (42, 43, 47, 110, 120):
    ADJUDICATED[_n] = "mutation"
for _n in (56, 61, 67, 69, 117):
    ADJUDICATED[_n] = "domain"
for _n in (97, 111):
    ADJUDICATED[_n] = "genuine"

# Docstring-domain preconditions not present in the source JSONL (adjudicated):
# 114 needs a non-empty list, 20 needs at least two elements.
ADJUDICATED_PRECONDITIONS: dict[str, list[str]] = {
    "HumanEval/114": ["len(nums) > 0"],
    "HumanEval/20": ["len(numbers) >= 2"],
    "HumanEval/11": ["len(a) == len(b)"],
    "HumanEval/157": ["a > 0", "b > 0", "c > 0"],
    "HumanEval/25": ["n >= 0"],
}

# Rows whose intended domain cannot be expressed as simple preconditions
# (78: digit-only strings) are quarantined rather than emitted mislabeled.
QUARANTINE_ROWS: dict[str, str] = {
    "HumanEval/78_pos": "unformalizable-domain",
    "HumanEval/17_pos": "unformalizable-domain",
}

# --- Subprocess runner: reads one JSON spec on stdin, writes JSON results.
#     Executes dataset code with guarded imports, no print/eval/open/input,
#     and a per-call SIGALRM timeout so pathological inputs cannot hang. ---
RUNNER_SRC = r'''
import sys, json, copy, math, signal, builtins as _b
_real_import = _b.__import__
_ALLOWED = {"typing", "math", "collections", "itertools", "heapq", "bisect",
            "string", "fractions", "functools", "operator", "decimal", "re"}
def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if name.split(".")[0] not in _ALLOWED:
        raise ImportError(name)
    return _real_import(name, globals, locals, fromlist, level)
def _ns():
    drop = {"eval", "exec", "open", "input", "compile", "globals", "locals",
            "vars", "help", "breakpoint", "exit", "quit"}
    b = {k: v for k, v in vars(_b).items() if k not in drop}
    b["__import__"] = _safe_import
    b["print"] = lambda *a, **k: None
    return {"__builtins__": b, "__name__": "bench"}
class _TO(Exception):
    pass
def _alarm(h, f):
    raise _TO()
signal.signal(signal.SIGALRM, _alarm)
def _unify(ts):
    ts = [t for t in ts if t is not None]
    if not ts:
        return None
    out = ts[0]
    for t in ts[1:]:
        out = _unify2(out, t)
    return out
def _unify2(a, b):
    if a == b:
        return a
    if a is None:
        return b
    if b is None:
        return a
    if isinstance(a, str) and isinstance(b, str) and {a, b} == {"int", "float"}:
        return "float"
    if isinstance(a, list) and isinstance(b, list) and a and b and a[0] == b[0] == "list":
        return ["list", _unify2(a[1], b[1])]
    if isinstance(a, list) and isinstance(b, list) and a and b and a[0] == b[0] == "tuple" and len(a[1]) == len(b[1]):
        return ["tuple", [_unify2(x, y) for x, y in zip(a[1], b[1])]]
    if isinstance(a, list) and isinstance(b, list) and a and b and a[0] == b[0] == "tuple":
        return ["tuple_var", _unify([a[1][0] if a[1] else None, b[1][0] if b[1] else None] + list(a[1]) + list(b[1]))]
    if isinstance(a, list) and isinstance(b, list) and a and b and a[0] == b[0] == "dict":
        return ["dict", _unify2(a[1], b[1]), _unify2(a[2], b[2])]
    if isinstance(a, list) and isinstance(b, list) and a and b and a[0] == b[0] == "set":
        return ["set", _unify2(a[1], b[1])]
    return "MIXED"
def _tt(v):
    if type(v) is bool:
        return "bool"
    if type(v) is int:
        return "int"
    if type(v) is float:
        return "float"
    if type(v) is str:
        return "str"
    if v is None:
        return "None"
    if isinstance(v, list):
        return ["list", _unify([_tt(x) for x in v])]
    if isinstance(v, tuple):
        return ["tuple", [_tt(x) for x in v]]
    if isinstance(v, dict):
        return ["dict", _unify([_tt(k) for k in v]), _unify([_tt(x) for x in v.values()])]
    if isinstance(v, (set, frozenset)):
        return ["set", _unify([_tt(x) for x in v])]
    return type(v).__name__
def _enc(v):
    if v is None or isinstance(v, (bool, int, str)):
        return v
    if isinstance(v, float):
        return v if math.isfinite(v) else {"$float": repr(v)}
    if isinstance(v, (list, tuple)):
        return [_enc(x) for x in v]
    if isinstance(v, (set, frozenset)):
        items = [_enc(x) for x in v]
        items.sort(key=lambda x: json.dumps(x, sort_keys=True, default=str))
        return {"$set": items}
    if isinstance(v, dict):
        return {str(k): _enc(val) for k, val in v.items()}
    return {"$type": type(v).__name__, "repr": repr(v)}
def _strip(o):
    return {k: v for k, v in o.items() if not k.startswith("_")}
def _call(fn, args):
    a = copy.deepcopy(args)
    signal.setitimer(signal.ITIMER_REAL, 0.25)
    try:
        r = fn(*a)
        signal.setitimer(signal.ITIMER_REAL, 0)
        return {"status": "ok", "return": _enc(r), "args_after": _enc(a), "_tt": _tt(r)}
    except _TO:
        signal.setitimer(signal.ITIMER_REAL, 0)
        return {"status": "exc", "type": "TimeoutError", "args_after": _enc(a), "_tt": None}
    except BaseException as e:
        signal.setitimer(signal.ITIMER_REAL, 0)
        return {"status": "exc", "type": type(e).__name__, "args_after": _enc(a), "_tt": None}
spec = json.load(sys.stdin)
fns = []
for code in (spec["code_a"], spec["code_b"]):
    ns = _ns()
    try:
        exec(compile(code, "<bench>", "exec"), ns)
        fns.append(ns.get(spec["entry"]))
    except BaseException as e:
        fns.append(("__exec_error__", type(e).__name__))
results = []
for call in spec["calls"]:
    obs = []
    for fn in fns:
        if isinstance(fn, tuple):
            obs.append({"status": "exc", "type": fn[1], "args_after": call, "_tt": None})
        elif not callable(fn):
            obs.append({"status": "exc", "type": "NameError", "args_after": call, "_tt": None})
        else:
            obs.append(_call(fn, call))
    results.append(obs)
    if spec.get("stop_on_diff"):
        def _is_to(o):
            return o.get("status") == "exc" and o.get("type") == "TimeoutError"
        if not (_is_to(obs[0]) or _is_to(obs[1])) and json.dumps(_strip(obs[0]), sort_keys=True) != json.dumps(_strip(obs[1]), sort_keys=True):
            break
sys.stdout.write(json.dumps(results, sort_keys=True))
'''

# --- Type helpers ---

DAFNY_EXACT = {"int": "int", "real": "float", "bool": "bool", "string": "str"}

_SCALARS = {"int", "float", "bool", "str"}


def canonical_type(s):
    """Strip all whitespace: canonical form has no spaces."""
    return re.sub(r"\s+", "", s) if isinstance(s, str) else s


def is_valid_type(type_str) -> bool:
    """Recursive monomorphic vocab (mirrors dataset.is_valid_type)."""
    if not isinstance(type_str, str):
        return False
    s = canonical_type(type_str)
    if not s or s.count("[") != s.count("]"):
        return False

    def ok(t: str, depth: int) -> bool:
        if t in _SCALARS:
            return True
        if depth >= 3:
            return False
        if t.startswith("list[") and t.endswith("]"):
            inner = t[5:-1]
            return bool(inner) and ok(inner, depth + 1)
        if t.startswith("tuple[") and t.endswith("]"):
            inner = t[6:-1]
            if not inner:
                return False
            parts = split_top_level(inner)
            # split_top_level drops a trailing empty part; reject via
            # empty-segment check on the raw inner string.
            if any(p == "" for p in inner.split(",")) and "[" not in inner:
                return False
            return bool(parts) and all(ok(p, depth + 1) for p in parts)
        if t.startswith("dict[") and t.endswith("]"):
            parts = split_top_level(t[5:-1])
            return (
                len(parts) == 2
                and parts[0] == "str"
                and ok(parts[1], depth + 1)
            )
        return False

    return ok(s, 0)


def split_top_level(s: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in s:
        if ch in "<[(":
            depth += 1
        elif ch in ">])":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    return [p.strip() for p in parts]


def dafny_to_py(t: str) -> str:
    t = t.strip()
    if t.startswith("Option<") and t.endswith(">"):
        return dafny_to_py(t[len("Option<"):-1])
    if t in DAFNY_EXACT:
        return DAFNY_EXACT[t]
    if t.startswith("seq<") and t.endswith(">"):
        return f"list[{dafny_to_py(t[4:-1])}]"
    if t.startswith("map<") and t.endswith(">"):
        k, v = split_top_level(t[4:-1])
        return f"dict[{dafny_to_py(k)},{dafny_to_py(v)}]"
    if t.startswith("set<") and t.endswith(">"):
        return f"set[{dafny_to_py(t[4:-1])}]"
    raise ValueError(f"unknown-dafny-type:{t}")


def map_annotation(ann: str) -> str | None:
    """Map a Python return annotation to a schema type string, or None."""
    a = re.sub(r"\s+", "", ann.strip())
    if not a or a in {"Any", "object"}:
        return None

    def conv(s: str) -> str | None:
        s = s.strip()
        if s.startswith("Optional[") and s.endswith("]"):
            return conv(s[len("Optional["):-1])
        if s.startswith("Union[") and s.endswith("]"):
            parts = [p for p in split_top_level(s[len("Union["):-1]) if p != "NoneType"]
            return conv(parts[0]) if len(parts) == 1 else None
        for heads, wrap in (
            (("List[", "list["), "list"),
            (("Tuple[", "tuple["), "tuple"),
            (("Dict[", "dict["), "dict"),
            (("Set[", "set["), "set"),
        ):
            for h in heads:
                if s.startswith(h) and s.endswith("]"):
                    inner = s[len(h):-1]
                    parts = split_top_level(inner)
                    conv_parts = [conv(p) for p in parts]
                    if any(c is None for c in conv_parts):
                        return None
                    return f"{wrap}[{','.join(conv_parts)}]"
        if s in {"int", "float", "str", "bool"}:
            return s
        if s in {"None", "NoneType"}:
            return "None"
        return None

    try:
        return conv(a)
    except Exception:
        return None


def unify_trees(a, b):
    """Parent-side unify of runner type trees (JSON-parsed). None = unknown."""
    if a == b:
        return a
    if a is None:
        return b
    if b is None:
        return a
    if a == "MIXED" or b == "MIXED":
        return "MIXED"
    if isinstance(a, str) and isinstance(b, str) and {a, b} == {"int", "float"}:
        return "float"
    if isinstance(a, list) and isinstance(b, list) and a and b and a[0] == b[0]:
        if a[0] == "list":
            return ["list", unify_trees(a[1], b[1])]
        if a[0] == "tuple" and len(a[1]) == len(b[1]):
            return ["tuple", [unify_trees(x, y) for x, y in zip(a[1], b[1])]]
        if a[0] == "tuple":
            elems = list(a[1]) + list(b[1])
            out = elems[0]
            for e in elems[1:]:
                out = unify_trees(out, e)
            return ["tuple_var", out]
        if a[0] == "dict":
            return ["dict", unify_trees(a[1], b[1]), unify_trees(a[2], b[2])]
        if a[0] == "set":
            return ["set", unify_trees(a[1], b[1])]
    return "MIXED"


def tree_to_type_str(t) -> str | None:
    """Canonical type string for a unified sample tree, or None when the
    samples do not determine a concrete monomorphic type (all-empty
    lists, empty/variable-length tuples, sets, mixed/invalid leaves)."""
    if t is None:
        return None
    if isinstance(t, str):
        return t if t in _SCALARS else None
    if t[0] == "list":
        inner = tree_to_type_str(t[1]) if len(t) > 1 else None
        return f"list[{inner}]" if inner is not None else None
    if t[0] == "tuple":
        if not t[1]:
            return None
        parts = [tree_to_type_str(x) for x in t[1]]
        if any(p is None for p in parts):
            return None
        return "tuple[" + ",".join(parts) + "]"
    if t[0] == "tuple_var":
        return None  # tuple lengths differ across samples
    if t[0] == "dict":
        k = tree_to_type_str(t[1]) if len(t) > 1 else None
        v = tree_to_type_str(t[2]) if len(t) > 2 else None
        if k != "str" or v is None:
            return None
        return f"dict[str,{v}]"
    return None  # set / unknown trees are outside the type vocabulary


# --- Input pools / generation ---

POOLS: dict[str, list] = {
    "int": [0, 1, 2, 3, -1, -2, 5, 10],
    "float": [0.0, 1.0, 3.5, -1.5, 2.5, 0.5, -0.5, 10.0],
    "bool": [True, False],
    "str": ["", "a", "hello", "abc", "()", "( ) (( ))", "aab", "test",
            "hello world", "aaabbb"],
    "list[int]": [[], [0], [1], [1, 2, 3], [3, 1, 2], [-1, 2, -3], [5, 5, 5],
                  [1, 1, 2, 2], [10, -5, 0, 7], [2, 4, 6]],
    "list[float]": [[], [0.0], [1.5, 2.5], [-1.0, 3.0], [0.5, 0.5],
                    [2.0, 2.0, 2.0, 1.0]],
    "list[str]": [[], ["a"], ["a", "b"], ["hello", "world"], ["a", "a"],
                  ["x", "y", "z"]],
    "list[bool]": [[], [True], [True, False], [False, False], [True, True]],
    "list[list[int]]": [[], [[1]], [[1, 2], [3]], [[], [1]], [[2, 1], [5]],
                        [[0, 0], [1, 1]]],
    "list[list[str]]": [[], [["a"]], [["a", "b"], ["c"]]],
    "dict[str, int]": [{}, {"a": 1}, {"a": 1, "b": 2}, {"b": 3}],
}


def pool_for(t: str) -> list:
    if t in POOLS:
        return list(POOLS[t])
    if t.startswith("list[") and t.endswith("]"):
        inner = pool_for(t[len("list["):-1])
        out = [[], [inner[0]]]
        if len(inner) > 1:
            out.append([inner[0], inner[-1]])
        return out
    if t.startswith("dict["):
        return [{}, {"a": 1}]
    raise ValueError(f"unknown-param-type:{t}")


def dedup(seq: list) -> list:
    out: list = []
    for x in seq:
        if x not in out:
            out.append(x)
    return out


def make_inputs(types: list[str], cap: int, pools: list[list]) -> list[list]:
    prod = list(itertools.product(*pools))
    if len(prod) > cap and cap > 1:
        idxs = sorted({round(i * (len(prod) - 1) / (cap - 1)) for i in range(cap)})
        prod = [prod[i] for i in idxs]
    elif len(prod) > cap:
        prod = prod[:cap]
    return [copy.deepcopy(list(c)) for c in prod]


PRECOND_GLOBALS = {"__builtins__": {}, "len": len, "abs": abs, "min": min,
                   "max": max, "sum": sum}


def pre_ok(pres: list[str], names: list[str], args: list) -> bool:
    if not pres:
        return True
    ns = dict(zip(names, args))
    try:
        return all(bool(eval(p, PRECOND_GLOBALS, ns)) for p in pres)  # noqa: S307 - curated exprs
    except Exception:
        return False


def harvest_literals(code_a: str, code_b: str) -> tuple[list[int], list[float], list[str]]:
    ints: set[int] = set()
    floats: set[float] = set()
    strs: set[str] = set()
    quoted = re.compile(r"'([^'\n]{0,60})'|\"([^\"\n]{0,60})\"")
    numbers = re.compile(r"-?\d+")
    for code in (code_a, code_b):
        try:
            tree = ast.parse(code)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Constant) and isinstance(node.value, str)):
                continue
            v = node.value
            if len(v) <= 60 and "\n" not in v:
                strs.add(v)
            if len(v) > 60:  # docstring: pull example literals
                for m in quoted.finditer(v):
                    s = m.group(1) if m.group(1) is not None else m.group(2)
                    if s:
                        strs.add(s)
                for m in numbers.finditer(v):
                    try:
                        ints.add(int(m.group()))
                    except ValueError:
                        pass
            # int/float constants handled below via separate walk
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and type(node.value) is int:
                ints.add(node.value)
            elif isinstance(node, ast.Constant) and type(node.value) is float:
                floats.add(node.value)
    ints = sorted(i for i in ints if -50 <= i <= 500)[:32]
    floats = sorted(f for f in floats if -50.0 <= f <= 500.0)[:16]
    strs = sorted((s for s in strs if len(s) <= 60), key=lambda s: (len(s), s))[:24]
    return ints, floats, strs


STR_ATOMS = ["a", "b", "c", "x", "aa", "ab", " ", "0", "1", "(", ")",
             "hello", "test", "aeiouAEIOU", "A", "kilograms", "apples",
             ".txt", ".log", "-", "row"]


def rand_value(t: str, rng: random.Random):
    if t == "int":
        return rng.randint(-5, 20)
    if t == "float":
        return rng.choice([float(k) for k in range(-5, 21)]
                          + [k + 0.5 for k in range(-5, 20)])
    if t == "bool":
        return rng.choice([True, False])
    if t == "str":
        if rng.random() < 0.3:
            return rng.choice(POOLS["str"])
        return "".join(rng.choice(STR_ATOMS) for _ in range(rng.randint(0, 4)))
    if t == "list[int]":
        return [rng.randint(-5, 20) for _ in range(rng.randint(0, 6))]
    if t == "list[float]":
        return [rng.choice(POOLS["float"]) for _ in range(rng.randint(0, 5))]
    if t == "list[str]":
        return [rng.choice(STR_ATOMS) for _ in range(rng.randint(0, 4))]
    if t == "list[bool]":
        return [rng.choice([True, False]) for _ in range(rng.randint(0, 5))]
    if t == "list[list[int]]":
        return [[rng.randint(-5, 20) for _ in range(rng.randint(0, 4))]
                for _ in range(rng.randint(0, 3))]
    if t == "dict[str, int]":
        keys = rng.sample(["a", "b", "c"], rng.randint(0, 3))
        return {k: rng.randint(-5, 20) for k in keys}
    return copy.deepcopy(rng.choice(pool_for(t)))


# --- Subprocess execution ---

def run_batch(code_a: str, code_b: str, entry: str, calls: list,
              stop_on_diff: bool = False, timeout: float = 5) -> list | None:
    payload = json.dumps({"code_a": code_a, "code_b": code_b, "entry": entry,
                          "calls": calls, "stop_on_diff": stop_on_diff})
    try:
        p = subprocess.run([sys.executable, "-I", "-c", RUNNER_SRC],
                           input=payload, capture_output=True, text=True,
                           timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    if p.returncode != 0:
        return None
    try:
        return json.loads(p.stdout)
    except Exception:
        return None


def strip_obs(obs: dict) -> dict:
    return {k: v for k, v in obs.items() if not k.startswith("_")}


def _json_equal(x, y) -> bool:
    # Mirror witness._json_equal: bool distinct from int, int/float numeric.
    if isinstance(x, bool) or isinstance(y, bool):
        return isinstance(x, bool) and isinstance(y, bool) and x == y
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return x == y
    if isinstance(x, list) and isinstance(y, list):
        return len(x) == len(y) and all(_json_equal(u, v) for u, v in zip(x, y))
    if isinstance(x, dict) and isinstance(y, dict):
        return set(x) == set(y) and all(_json_equal(x[k], y[k]) for k in x)
    return type(x) is type(y) and x == y


def obs_differ(a: dict, b: dict) -> bool:
    a, b = strip_obs(a), strip_obs(b)
    if a.get("status") != b.get("status"):
        return True
    if a.get("status") == "ok":
        if not _json_equal(a.get("return"), b.get("return")):
            return True
    elif a.get("status") == "exc":
        if a.get("type") != b.get("type"):
            return True
    else:
        if not _json_equal(a.get("return"), b.get("return")):
            return True
        if a.get("type") != b.get("type"):
            return True
    return not _json_equal(a.get("args_after"), b.get("args_after"))


# --- Purity scan ---

BANNED_IMPORT_ROOTS = {"os", "sys", "random", "time", "datetime", "hashlib",
                       "socket", "urllib", "requests", "subprocess", "pathlib", "io"}
BANNED_CALLS = {"eval", "exec", "open", "input", "compile", "__import__"}
BANNED_ATTR_OWNERS = {"random", "time", "hashlib"}


def purity_violations(code: str) -> list[str]:
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return ["purity:syntax-error"]
    out: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".")[0]
                if root in BANNED_IMPORT_ROOTS:
                    out.append(f"purity:import-{root}")
        elif isinstance(node, ast.ImportFrom):
            root = (node.module or "").split(".")[0]
            if root in BANNED_IMPORT_ROOTS:
                out.append(f"purity:import-{root}")
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in BANNED_CALLS:
                out.append(f"purity:call-{node.func.id}")
        elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            if node.value.id in BANNED_ATTR_OWNERS:
                out.append(f"purity:attr-{node.value.id}")
    return out


# --- Row processing ---

def second_tag(row_id: str, task_id: str, expected: str) -> str:
    if expected == "TRUE":
        return "equivalent"
    if re.search(r"(^|_)neg(_|$)", row_id):
        return "mutant"
    m = re.search(r"HumanEval/(\d+)", task_id)
    if m and row_id.endswith("_pos"):
        bucket = ADJUDICATED.get(int(m.group(1)))
        if bucket:
            return f"adjudicated:{bucket}"
    return "mutant"


def find_witness(code_a, code_b, entry, types, names, pres, row_id):
    """Pool stage, harvested-literal stage, then bounded random search."""
    def try_calls(calls: list[list]) -> dict | None:
        calls = [c for c in calls if pre_ok(pres, names, c)]
        if not calls:
            return None
        res = run_batch(code_a, code_b, entry, calls, stop_on_diff=True, timeout=30)
        if not res:
            return None
        a_obs, b_obs = res[-1]
        idx = len(res) - 1
        def _is_to(o):
            return o.get("status") == "exc" and o.get("type") == "TimeoutError"
        if _is_to(a_obs) or _is_to(b_obs):
            return None  # harness timeout is not a semantic witness
        if obs_differ(a_obs, b_obs) and pre_ok(pres, names, calls[idx]):
            return {"args": calls[idx], "a": strip_obs(a_obs), "b": strip_obs(b_obs)}
        return None

    base_pools = [pool_for(t) for t in types]
    w = try_calls(make_inputs(types, 240, base_pools))
    if w is not None:
        return w

    ints, floats, strs = harvest_literals(code_a, code_b)
    aug_pools: list[list] = []
    for t in types:
        p = pool_for(t)
        if t == "int":
            p = dedup(p + [i for i in ints if i not in p][:8])
        elif t == "float":
            p = dedup(p + [float(i) for i in ints[:4]] + floats[:4])
        elif t == "str":
            p = dedup(p + [s for s in strs if s not in p][:12])
        elif t == "list[int]":
            p = dedup(p + [[i] for i in ints[:4]])
        elif t == "list[float]":
            p = dedup(p + [[float(i)] for i in ints[:3]])
        elif t == "list[str]":
            p = dedup(p + [[s] for s in strs[:3]])
        aug_pools.append(p)
    w = try_calls(make_inputs(types, 240, aug_pools))
    if w is not None:
        return w

    seed = int.from_bytes(hashlib.sha256(row_id.encode()).digest()[:8], "big")
    rng = random.Random(seed)
    samples = [[rand_value(t, rng) for t in types] for _ in range(3000)]
    samples = [s for s in samples if pre_ok(pres, names, s)]
    for i in range(0, len(samples), 200):
        w = try_calls(samples[i:i + 200])
        if w is not None:
            return w
    return None


def process_row(row: dict, helpers: tuple) -> tuple[dict | None, str | None]:
    """Return (core item, None) or (None, quarantine reason)."""
    index_module, compile_params = helpers
    row_id = row["id"]
    code_a, code_b = row["code_x"], row["code_y"]
    entry = row["function"]
    expected = "TRUE" if row["expected"] == "VERIFIED" else "FALSE"
    if row_id in QUARANTINE_ROWS:
        return None, QUARANTINE_ROWS[row_id]
    pres = list(ADJUDICATED_PRECONDITIONS.get(row.get("task_id") or "", []) or row.get("preconditions") or [])

    for code in (code_a, code_b):
        v = purity_violations(code)
        if v:
            return None, v[0]

    try:
        _, functions, _ = index_module(code_a)
        fn = functions.get(entry)
        if fn is None:
            return None, "missing-entry-point"
        _, functions_b, _ = index_module(code_b)
        if entry not in functions_b:
            return None, "missing-entry-point"
        resolved, _ = compile_params(fn.params, code_a)
        param_types = [canonical_type(dafny_to_py(t)) for _, t in resolved]
        param_names = [n for n, _ in resolved]
        if any(not is_valid_type(t) for t in param_types):
            return None, "type-mismatch"
    except ValueError as e:
        reason = str(e) if str(e).startswith("unknown-") else "type-derivation-failed"
        return None, reason
    except Exception:
        return None, "type-derivation-failed"

    declared_ret = map_annotation(fn.return_annotation or "")
    if declared_ret is not None:
        declared_ret = canonical_type(declared_ret)
        if not is_valid_type(declared_ret):
            declared_ret = None

    # Sampling: <=12 deterministic precondition-satisfying inputs.
    try:
        inputs12 = make_inputs(param_types, 12, [pool_for(t) for t in param_types])
    except ValueError as e:
        return None, str(e)
    filtered = [c for c in inputs12 if pre_ok(pres, param_names, c)]
    valid_sample = bool(filtered)
    sample_calls = filtered if valid_sample else inputs12
    results = run_batch(code_a, code_b, entry, sample_calls, timeout=5)
    if results is None:
        return None, "sampling-failed"

    both_te_ae = sum(
        1 for a_obs, b_obs in results
        if a_obs.get("status") == "exc" and b_obs.get("status") == "exc"
        and a_obs.get("type") in {"TypeError", "AttributeError"}
        and b_obs.get("type") in {"TypeError", "AttributeError"}
    )
    if results and both_te_ae / len(results) > 0.8:
        return None, "type-mismatch"

    if declared_ret is not None:
        return_type = declared_ret
    else:
        if not valid_sample:
            return None, "return-type-undetermined"
        trees = [obs.get("_tt") for pair in results for obs in pair
                 if obs.get("status") == "ok"]
        trees = [t for t in trees if t is not None]
        if not trees:
            return None, "return-type-undetermined"
        acc = trees[0]
        for t in trees[1:]:
            acc = unify_trees(acc, t)
        if acc == "MIXED":
            return None, "return-type-mixed"
        return_type = tree_to_type_str(acc)
        if return_type is None or not is_valid_type(return_type):
            return None, "return-type-undetermined"

    if expected == "FALSE":
        witness = find_witness(code_a, code_b, entry, param_types,
                               param_names, pres, row_id)
        if witness is None:
            return None, "no-witness-found"
    else:
        witness = None

    level = row["level"]
    item = {
        "id": row_id,
        "task_id": row.get("task_id") or entry,
        "entry_point": entry,
        "tags": [level, second_tag(row_id, row.get("task_id") or entry, expected)],
        "signature": {
            "params": [{"name": n, "type": t} for n, t in zip(param_names, param_types)],
            "return": return_type,
        },
        "preconditions": pres,
        "code_a": code_a,
        "code_b": code_b,
        "expected": expected,
        "witness": witness,
    }
    return item, None


# --- Main build ---

def load_candidates(source_path: Path) -> list[dict]:
    rows = []
    with open(source_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    candidates = []
    for r in rows:
        candidates.append({
            "id": r["id"], "task_id": r["task_id"], "level": r["level"],
            "function": r["function"], "code_x": r["code_x"], "code_y": r["code_y"],
            "expected": r["expected"],
            "preconditions": list(r.get("preconditions") or []),
        })
    for b in BUILTIN_TIER_B_SMOKE:
        candidates.append({
            "id": b["id"], "task_id": None, "level": b["level"],
            "function": b["function"], "code_x": b["code_x"], "code_y": b["code_y"],
            "expected": b["expected"], "preconditions": [],
        })
    return candidates


def dump_jsonl(path: Path, items: list[dict]) -> str:
    text = "".join(json.dumps(it, ensure_ascii=False, sort_keys=True) + "\n"
                   for it in items)
    path.write_text(text, encoding="utf-8")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--source",
        default=str(REPO_ROOT / "data" / "sources" / "curated_pairs.jsonl"),
        help="curated pair snapshot JSONL (default: data/sources/curated_pairs.jsonl)",
    )
    ap.add_argument(
        "--out-dir",
        default=str(REPO_ROOT / "data"),
        help="directory for core_*.jsonl and manifest.json (default: data/)",
    )
    args = ap.parse_args()

    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from type_resolver import compile_params_datatypes, index_module

    helpers = (index_module, compile_params_datatypes)

    source_path = Path(args.source).resolve()
    candidates = load_candidates(source_path)
    n_jsonl = len(candidates) - len(BUILTIN_TIER_B_SMOKE)

    survivors: list[dict] = []
    quarantined: list[dict] = []
    for i, row in enumerate(candidates):
        try:
            item, reason = process_row(row, helpers)
        except Exception as e:  # one bad row must not kill the build
            item, reason = None, f"processing-error:{type(e).__name__}"
        if item is None:
            quarantined.append({"id": row["id"], "reason": reason})
        else:
            survivors.append(item)
        if (i + 1) % 50 == 0:
            print(f"processed {i + 1}/{len(candidates)}", file=sys.stderr)

    # Balance classes.
    trues = [it for it in survivors if it["expected"] == "TRUE"]
    falses = [it for it in survivors if it["expected"] == "FALSE"]
    n_per = min(len(trues), len(falses))
    dropped: list[dict] = []
    core: list[dict] = []
    for group in (trues, falses):
        if len(group) <= n_per:
            core.extend(group)
            continue
        ids = sorted(it["id"] for it in group)
        rng = random.Random(SEED)
        rng.shuffle(ids)
        keep = set(ids[:n_per])
        for it in group:
            if it["id"] in keep:
                core.append(it)
            else:
                dropped.append({"id": it["id"], "reason": "balance"})

    # Stratified split by (expected, level).
    strata: dict[tuple[str, str], list[dict]] = {}
    for it in core:
        strata.setdefault((it["expected"], it["tags"][0]), []).append(it)
    rng = random.Random(SEED)
    dev: list[dict] = []
    test: list[dict] = []
    for key in sorted(strata):
        lst = sorted(strata[key], key=lambda x: x["id"])
        rng.shuffle(lst)
        h = len(lst) // 2
        dev.extend(lst[:h])
        test.extend(lst[h:])
    # Rebalance each expected class exactly across splits (class totals are
    # even after balance-downsampling): move lowest-id items from the larger
    # side so dev/test each hold exactly half of every class.
    for exp in ("TRUE", "FALSE"):
        total_exp = sum(1 for it in core if it["expected"] == exp)
        target_dev = total_exp // 2
        cur_dev = [it for it in dev if it["expected"] == exp]
        cur_test = [it for it in test if it["expected"] == exp]
        if len(cur_dev) > target_dev:
            move = sorted(cur_dev, key=lambda x: x["id"])[:len(cur_dev) - target_dev]
            for it in move:
                dev.remove(it)
                test.append(it)
        elif len(cur_dev) < target_dev:
            move = sorted(cur_test, key=lambda x: x["id"])[:target_dev - len(cur_dev)]
            for it in move:
                test.remove(it)
                dev.append(it)
    dev.sort(key=lambda x: x["id"])
    test_core = sorted(test, key=lambda x: x["id"])

    data_dir = Path(args.out_dir).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)

    test_items = []
    for it in test_core:
        t = {k: v for k, v in it.items() if k not in {"expected", "witness"}}
        t["tags"] = [it["tags"][0]]
        test_items.append(t)
    test_expected = [{"id": it["id"], "expected": it["expected"],
                      "witness": it["witness"]} for it in test_core]

    files = {
        "core_dev.jsonl": dump_jsonl(data_dir / "core_dev.jsonl", dev),
        "core_test.jsonl": dump_jsonl(data_dir / "core_test.jsonl", test_items),
        "core_test_expected.jsonl": dump_jsonl(data_dir / "core_test_expected.jsonl",
                                               test_expected),
    }

    def by_expected(items: list[dict]) -> dict:
        out: dict[str, int] = {}
        for it in items:
            out[it["expected"]] = out.get(it["expected"], 0) + 1
        return out

    def by_level(items: list[dict]) -> dict:
        out: dict[str, int] = {}
        for it in items:
            out[it["tags"][0]] = out.get(it["tags"][0], 0) + 1
        return out

    quarantined.sort(key=lambda x: x["id"])
    dropped.sort(key=lambda x: x["id"])
    manifest = {
        "standard_version": 1,
        "seed": SEED,
        "source": {"jsonl_rows": n_jsonl, "builtin_rows": len(BUILTIN_TIER_B_SMOKE)},
        "counts": {
            "candidates": len(candidates),
            "core": len(core),
            "dev": len(dev),
            "test": len(test_core),
            "by_expected": by_expected(core),
            "by_level": by_level(core),
            "quarantined": len(quarantined),
            "dropped_balance": len(dropped),
        },
        "files": files,
        "dropped": dropped,
        "quarantined": quarantined,
    }
    (data_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8")

    q_by_reason: dict[str, int] = {}
    for q in quarantined:
        q_by_reason[q["reason"]] = q_by_reason.get(q["reason"], 0) + 1
    summary = {
        "candidates": len(candidates),
        "quarantined_total": len(quarantined),
        "quarantined_by_reason": q_by_reason,
        "survivors_before_balance": len(survivors),
        "dropped_balance": len(dropped),
        "core": len(core),
        "core_by_expected": by_expected(core),
        "dev": len(dev),
        "dev_by_expected": by_expected(dev),
        "test": len(test_core),
        "test_by_expected": by_expected(test_core),
        "core_by_level": by_level(core),
    }
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
