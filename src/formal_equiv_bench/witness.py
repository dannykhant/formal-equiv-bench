"""Sandboxed execution of code pairs and witness validation.

Observable = {"status": "ok", "return": <json>, "args_after": [...]}
           | {"status": "exc", "type": str, "args_after": [...]}
Timeouts are reported as {"status": "exc", "type": "Timeout", ...} on both
sides and treated as inconclusive by callers.
"""

from __future__ import annotations

import copy
import json
import subprocess
import sys
from typing import Any

# Runner executed in ONE isolated subprocess as: [sys.executable, "-I", "-c", _RUNNER]
# Reads {"code_a", "code_b", "entry_point", "args", "timeout_sec"} from stdin,
# writes {"a": observable, "b": observable} to stdout.
_RUNNER = r"""
import __future__
import builtins as _builtins
import copy as _copy
import json as _json
import math as _math
import sys as _sys

_real_import = _builtins.__import__
_ALLOWED_IMPORTS = {"math", "typing", "collections", "itertools", "string"}


def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0 or name.split(".")[0] not in _ALLOWED_IMPORTS:
        raise ImportError(name)
    return _real_import(name, globals, locals, fromlist, level)


_safe_builtins = {
    "abs": abs, "all": all, "any": any, "bin": bin, "bool": bool, "chr": chr,
    "format": format, "repr": repr,
    "dict": dict, "divmod": divmod, "enumerate": enumerate,
    "filter": filter, "float": float, "frozenset": frozenset,
    "hex": hex, "int": int, "isinstance": isinstance, "len": len,
    "list": list, "map": map, "max": max, "min": min, "oct": oct,
    "ord": ord, "pow": pow, "range": range, "reversed": reversed,
    "round": round, "set": set, "slice": slice, "sorted": sorted,
    "str": str, "sum": sum, "tuple": tuple, "zip": zip,
    "True": True, "False": False, "None": None,
    "__import__": _safe_import,
    "Exception": Exception, "ValueError": ValueError,
    "TypeError": TypeError, "IndexError": IndexError,
    "KeyError": KeyError, "ZeroDivisionError": ZeroDivisionError,
    "ArithmeticError": ArithmeticError, "RuntimeError": RuntimeError,
    "StopIteration": StopIteration, "AssertionError": AssertionError,
    "OverflowError": OverflowError, "AttributeError": AttributeError,
    "NameError": NameError, "ImportError": ImportError,
    "MemoryError": MemoryError, "RecursionError": RecursionError,
}


def _norm(value):
    try:
        return _json.loads(_json.dumps(value))
    except Exception:
        return {"repr": repr(value)}


def _norm_args(args):
    try:
        return _json.loads(_json.dumps(args))
    except Exception:
        return [_norm(a) for a in args]


def _run_one(code, entry_point, args):
    ns = {"__builtins__": _safe_builtins, "__name__": "__bench__"}
    try:
        compiled = compile(code, "<bench-code>", "exec",
                           __future__.annotations.compiler_flag)
        exec(compiled, ns)
    except BaseException as exc:
        return {"status": "exc", "type": type(exc).__name__,
                "args_after": _norm_args(_copy.deepcopy(args))}
    func = ns.get(entry_point)
    if not callable(func):
        return {"status": "exc", "type": "NameError",
                "args_after": _norm_args(_copy.deepcopy(args))}
    args_copy = _copy.deepcopy(args)
    try:
        ret = func(*args_copy)
    except BaseException as exc:
        return {"status": "exc", "type": type(exc).__name__,
                "args_after": _norm_args(args_copy)}
    return {"status": "ok", "return": _norm(ret),
            "args_after": _norm_args(args_copy)}


def _main():
    payload = _json.loads(_sys.stdin.read())
    timeout_sec = payload.get("timeout_sec", 5)
    try:
        import resource as _resource
        cpu = int(_math.ceil(timeout_sec))
        _resource.setrlimit(_resource.RLIMIT_CPU, (cpu, cpu + 1))
    except Exception:
        pass
    try:
        import resource as _resource
        _resource.setrlimit(_resource.RLIMIT_AS,
                            (512 * 1024 * 1024, 512 * 1024 * 1024))
    except Exception:
        pass
    args = payload.get("args") or []
    obs_a = _run_one(payload.get("code_a", ""), payload.get("entry_point", ""), args)
    obs_b = _run_one(payload.get("code_b", ""), payload.get("entry_point", ""), args)
    _sys.stdout.write(_json.dumps({"a": obs_a, "b": obs_b}))


_main()
"""


def execute_pair(
    code_a: str,
    code_b: str,
    entry_point: str,
    args: Any,
    timeout_sec: float = 5,
) -> tuple[dict, dict]:
    """Run both code bodies on independent deepcopies of ``args``.

    Runs ONE isolated subprocess. On wall timeout both observables are
    {"status": "exc", "type": "Timeout", "args_after": <args>}.
    """
    args_list = list(args) if isinstance(args, (list, tuple)) else args
    payload = json.dumps(
        {
            "code_a": code_a,
            "code_b": code_b,
            "entry_point": entry_point,
            "args": args_list,
            "timeout_sec": timeout_sec,
        }
    )
    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _RUNNER],
            input=payload,
            capture_output=True,
            text=True,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired:
        return (
            {"status": "exc", "type": "Timeout", "args_after": copy.deepcopy(args_list)},
            {"status": "exc", "type": "Timeout", "args_after": copy.deepcopy(args_list)},
        )
    if proc.returncode != 0:
        return (
            {"status": "exc", "type": "RunnerError", "args_after": copy.deepcopy(args_list)},
            {"status": "exc", "type": "RunnerError", "args_after": copy.deepcopy(args_list)},
        )
    try:
        data = json.loads(proc.stdout)
        return data["a"], data["b"]
    except Exception:
        return (
            {"status": "exc", "type": "RunnerError", "args_after": copy.deepcopy(args_list)},
            {"status": "exc", "type": "RunnerError", "args_after": copy.deepcopy(args_list)},
        )


def _json_equal(x: Any, y: Any) -> bool:
    # bool is distinct from int (True != 1 here), int/float compare numerically.
    if isinstance(x, bool) or isinstance(y, bool):
        return isinstance(x, bool) and isinstance(y, bool) and x == y
    if isinstance(x, (int, float)) and isinstance(y, (int, float)):
        return x == y
    if isinstance(x, list) and isinstance(y, list):
        return len(x) == len(y) and all(_json_equal(a, b) for a, b in zip(x, y))
    if isinstance(x, dict) and isinstance(y, dict):
        return set(x.keys()) == set(y.keys()) and all(
            _json_equal(x[k], y[k]) for k in x
        )
    return type(x) is type(y) and x == y


def observables_differ(a: dict, b: dict) -> bool:
    """Strict observable comparison (see module docstring)."""
    if not isinstance(a, dict) or not isinstance(b, dict):
        return a != b
    if a.get("status") != b.get("status"):
        return True
    if a.get("status") == "ok":
        if not _json_equal(a.get("return"), b.get("return")):
            return True
    elif a.get("status") == "exc":
        if a.get("type") != b.get("type"):
            return True
    else:
        # Unknown status: fall back to deep equality of relevant fields.
        if not _json_equal(a.get("return"), b.get("return")):
            return True
        if a.get("type") != b.get("type"):
            return True
    return not _json_equal(a.get("args_after"), b.get("args_after"))


def validate_witness(item: dict) -> tuple[bool, str]:
    """Re-execute the item's witness; (True, "ok") iff it genuinely diverges."""
    witness = item.get("witness") if isinstance(item, dict) else None
    if not witness or not isinstance(witness, dict):
        return False, "missing-witness"
    args = witness.get("args")
    try:
        params = item["signature"]["params"]
    except (KeyError, TypeError):
        return False, "missing-signature"
    if not isinstance(args, (list, tuple)) or len(args) != len(params):
        return False, "args-length-mismatch"
    if not _preconditions_hold(item, args):
        return False, "preconditions-violated"
    obs_a, obs_b = execute_pair(
        item.get("code_a", ""),
        item.get("code_b", ""),
        item.get("entry_point", ""),
        args,
    )
    if _is_timeout(obs_a) or _is_timeout(obs_b):
        return False, "timeout"
    if observables_differ(obs_a, obs_b):
        return True, "ok"
    return False, "observables-do-not-differ"


def _is_timeout(obs: Any) -> bool:
    return (
        isinstance(obs, dict)
        and obs.get("status") == "exc"
        and obs.get("type") == "Timeout"
    )


def _preconditions_hold(item: dict, args: Any) -> bool:
    # Local import avoids a module cycle (dataset does not import witness).
    from .dataset import preconditions_hold

    return preconditions_hold(item, args)
