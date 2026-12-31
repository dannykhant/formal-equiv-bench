"""Backend protocol and implementations.

Verdict is one of "TRUE" / "FALSE" / "UNKNOWN". A FALSE verdict is only
backed by a witness (re-executable counterexample inputs + observables);
TRUE should only be returned with a machine-checkable proof artifact
(see ProofBackend). Probe-based backends therefore never return TRUE.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import itertools
import random
import time
from dataclasses import dataclass
from typing import Literal, Protocol

from .dataset import preconditions_hold
from .witness import execute_pair, observables_differ

Verdict = Literal["TRUE", "FALSE", "UNKNOWN"]


@dataclass(frozen=True)
class BackendResult:
    verdict: Verdict
    witness: dict | None = None
    artifact: str | None = None
    tokens: int = 0
    reason: str = ""
    latency_sec: float = 0.0


class Backend(Protocol):
    name: str

    def evaluate(self, item: dict) -> BackendResult: ...


class ProofBackend(Protocol):
    """Extension point for proof-producing backends.

    Subclasses MUST return verdict "TRUE" only together with ``artifact``
    set to a path/handle of a machine-checkable proof that the harness can
    re-check independently. Returning TRUE without an artifact is invalid.
    """

    name: str

    def evaluate(self, item: dict) -> BackendResult: ...


# Deterministic literal pools by type.
_TYPE_POOLS: dict[str, list] = {
    "int": [0, 1, 2, -1, -3, 5],
    "float": [0.0, 1.5, -2.5],
    "bool": [True, False],
    "str": ["", "a", "ab", "a1", "<>", "()", "aa"],
    "list[int]": [[], [0], [0, 0], [1, 2], [-1, 2], [2, -1]],
    "list[float]": [[], [1.0, 2.5]],
    "list[str]": [[], ["a"]],
    "list[bool]": [[], [True, False]],
    "dict[str,int]": [{}, {"a": 1}],
    "list[list[int]]": [[], [[1, 2], [3]], [[0]], [[1], []]],
}

_SCALAR_DEFAULTS = {"int": 0, "float": 1.5, "bool": True, "str": "a"}
_SCALAR_ALTERNATES = {"int": 1, "float": 0.0, "bool": False, "str": "ab"}


def _split_top_level(s: str) -> list[str]:
    parts, depth, cur = [], 0, ""
    for ch in s:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
        if ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    parts.append(cur)
    return parts


def _default_for_type(type_str: str, alternate: bool = False):
    t = "".join(type_str.split())
    if t in _SCALAR_DEFAULTS:
        return (_SCALAR_ALTERNATES if alternate else _SCALAR_DEFAULTS)[t]
    if t.startswith("list[") and t.endswith("]"):
        return [] if not alternate else [_default_for_type(t[5:-1], alternate=True)]
    if t.startswith("tuple[") and t.endswith("]"):
        return tuple(
            _default_for_type(p, alternate=alternate)
            for p in _split_top_level(t[6:-1])
        )
    if t.startswith("dict[") and t.endswith("]"):
        parts = _split_top_level(t[5:-1])
        if len(parts) == 2 and parts[0] == "str":
            return {} if not alternate else {"a": _default_for_type(parts[1], True)}
        return {}
    return None


def _pool_for_type(type_str) -> list:
    """Pool for a param type; exact existing pools take precedence."""
    if not isinstance(type_str, str):
        return [None]
    t = "".join(type_str.split())
    if t in _TYPE_POOLS:
        return _TYPE_POOLS[t]
    if t.startswith("tuple[") and t.endswith("]"):
        parts = _split_top_level(t[6:-1])
        if parts and all(parts):
            return [
                tuple(_default_for_type(p) for p in parts),
                tuple(_default_for_type(p, alternate=True) for p in parts),
            ]
        return [None]
    if t.startswith("list[") and t.endswith("]"):
        inner = t[5:-1]
        if inner.startswith("list[") and inner.endswith("]"):
            elem = inner[5:-1]
            a = _default_for_type(elem)
            b = _default_for_type(elem, alternate=True)
            return [[], [[a, b], [a]], [[a]], [[a], []]]
        return [[], [_default_for_type(inner)]]
    if t.startswith("dict[") and t.endswith("]"):
        parts = _split_top_level(t[5:-1])
        if len(parts) == 2 and parts[0] == "str":
            return [{}, {"a": _default_for_type(parts[1])}]
        return [{}]
    return [None]


class ProbeBackend:
    """Deterministic input sampling; refutes by counterexample or abstains."""

    name = "probe"

    def __init__(self, timeout_sec: float = 5, max_inputs: int = 24):
        self.timeout_sec = timeout_sec
        self.max_inputs = max_inputs

    def evaluate(self, item: dict) -> BackendResult:
        start = time.perf_counter()
        try:
            params = item["signature"]["params"]
            entry_point = item["entry_point"]
            code_a = item["code_a"]
            code_b = item["code_b"]
        except (KeyError, TypeError):
            return BackendResult(
                verdict="UNKNOWN",
                reason="malformed-item",
                latency_sec=time.perf_counter() - start,
            )

        pools = [_pool_for_type(p.get("type")) for p in params]
        product = list(itertools.product(*pools)) if pools else [()]
        seed = int(
            hashlib.sha256(str(item.get("id", "")).encode("utf-8")).hexdigest()[:8],
            16,
        )
        random.Random(seed).shuffle(product)
        candidates = product[: self.max_inputs]

        for candidate in candidates:
            # Deepcopy so mutation by one side cannot corrupt pooled values.
            args = copy.deepcopy(list(candidate))
            if not preconditions_hold(item, args):
                continue
            pre_call_args = copy.deepcopy(args)
            obs_a, obs_b = execute_pair(
                code_a, code_b, entry_point, args, timeout_sec=self.timeout_sec
            )
            if _is_timeout(obs_a) or _is_timeout(obs_b):
                continue  # inconclusive input
            if observables_differ(obs_a, obs_b):
                witness = {"args": pre_call_args, "a": obs_a, "b": obs_b}
                return BackendResult(
                    verdict="FALSE",
                    witness=witness,
                    reason="counterexample-found",
                    latency_sec=time.perf_counter() - start,
                )
        return BackendResult(
            verdict="UNKNOWN",
            reason="no-counterexample-in-sample",
            latency_sec=time.perf_counter() - start,
        )


def _is_timeout(obs: object) -> bool:
    return (
        isinstance(obs, dict)
        and obs.get("status") == "exc"
        and obs.get("type") == "Timeout"
    )


class AlwaysTrueBackend:
    """Null baseline: always TRUE (no artifact/witness)."""

    name = "always-true"

    def evaluate(self, item: dict) -> BackendResult:
        return BackendResult(verdict="TRUE", reason="always-true")


class AlwaysFalseBackend:
    """Null baseline: always FALSE.

    Witness is attached only if the probe finds a genuine counterexample;
    otherwise witness=None (invalid under harness rules -- intended, this
    is a null-audit baseline).
    """

    name = "always-false"

    def __init__(self, probe: ProbeBackend | None = None):
        self.probe = probe if probe is not None else ProbeBackend()

    def evaluate(self, item: dict) -> BackendResult:
        result = self.probe.evaluate(item)
        if result.witness is not None:
            return BackendResult(
                verdict="FALSE",
                witness=result.witness,
                reason=result.reason or "always-false",
                latency_sec=result.latency_sec,
            )
        return BackendResult(
            verdict="FALSE",
            witness=None,
            reason="always-false",
            latency_sec=result.latency_sec,
        )


class SyntacticDiffBackend:
    """TRUE iff the ASTs of code_a and code_b are identical, else FALSE."""

    name = "syntactic-diff"

    def evaluate(self, item: dict) -> BackendResult:
        code_a = item.get("code_a", "")
        code_b = item.get("code_b", "")
        try:
            dump_a = ast.dump(ast.parse(code_a))
            dump_b = ast.dump(ast.parse(code_b))
        except SyntaxError:
            identical = code_a == code_b
            return BackendResult(
                verdict="TRUE" if identical else "FALSE",
                reason="syntactic-identical" if identical else "syntactic-diff",
            )
        identical = dump_a == dump_b
        return BackendResult(
            verdict="TRUE" if identical else "FALSE",
            reason="syntactic-identical" if identical else "syntactic-diff",
        )


class StaticProofBackend:
    """Placeholder proof backend: no proof checker configured."""

    name = "static-proof"

    def evaluate(self, item: dict) -> BackendResult:
        return BackendResult(
            verdict="UNKNOWN", reason="no-proof-backend-configured"
        )
