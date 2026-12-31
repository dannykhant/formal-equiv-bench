"""Full-disclosure evaluation metrics for formal equivalence backends.

Semantics (see BENCHMARK_STANDARD.md):

- A FALSE verdict is only *credited* (counts toward ``false_recall`` and
  toward correct decisions in ``decided_accuracy``) when its witness
  validates. A FALSE with a missing/invalid witness is counted under
  ``soundness_errors["invalid_witness"]`` and does **not** count toward
  the ``false_recall`` numerator.
- A TRUE verdict with ``artifact is None`` is counted under
  ``soundness_errors["true_without_proof"]`` (alias key
  ``unsupported_true``). This is informational for probe-style backends
  (which never emit TRUE); for proof-style backends a TRUE should carry
  a checkable artifact.
- Backends are duck-typed: results are read via ``getattr`` fields
  (``verdict``, ``witness``, ``artifact``, ``tokens``, ``latency_sec``);
  no ``isinstance`` check against the real ``BackendResult`` is made.
"""

from __future__ import annotations

import ast
import importlib
import math
import statistics
from collections import defaultdict
from types import SimpleNamespace


def _get(obj, name, default=None):
    return getattr(obj, name, default) if obj is not None else default


def _verdict_of(result) -> str:
    verdict = _get(result, "verdict", "UNKNOWN")
    return str(verdict).upper() if verdict else "UNKNOWN"


def _resolve_validate(validate_witness_fn):
    """Return the witness validator: explicit arg, else witness module, else None."""
    if validate_witness_fn is not None:
        return validate_witness_fn
    try:
        if __package__:
            module = importlib.import_module(".witness", __package__)
        else:  # pragma: no cover - loaded as a top-level module
            module = importlib.import_module("witness")
    except Exception:
        return None
    return getattr(module, "validate_witness", None)


def _witness_valid(item, result, validate_fn):
    """True/False for FALSE verdicts; None for other verdicts (not applicable)."""
    if _verdict_of(result) != "FALSE":
        return None
    witness_obj = _get(result, "witness")
    if witness_obj is None:
        return False
    if validate_fn is None:
        # Witness module unavailable: presence is the only check possible.
        return True
    try:
        outcome = validate_fn({**item, "witness": witness_obj})
    except Exception:
        return False
    if isinstance(outcome, tuple):
        return bool(outcome[0]) if outcome else False
    return bool(outcome)


def _latency_of(result) -> float:
    try:
        return float(_get(result, "latency_sec", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _tokens_of(result) -> int:
    try:
        return int(_get(result, "tokens", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _tag0(item) -> str:
    tags = item.get("tags") if isinstance(item, dict) else None
    if isinstance(tags, (list, tuple)) and tags:
        return str(tags[0])
    return "untagged"


def _p95(latencies) -> float:
    if not latencies:
        return 0.0
    ordered = sorted(latencies)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


# --- Fallback null backends (used only when the backends module is absent) ---

def _fallback_result(verdict, witness=None, artifact=None, reason=""):
    return SimpleNamespace(
        verdict=verdict, witness=witness, artifact=artifact,
        tokens=0, reason=reason, latency_sec=0.0,
    )


def _norm_code(code) -> str:
    text = str(code or "")
    try:
        return ast.dump(ast.parse(text))
    except Exception:
        return " ".join(text.split())


class _AlwaysTrueFallback:
    name = "always_true"

    def evaluate(self, item):
        return _fallback_result("TRUE", reason="fallback always-true")


class _AlwaysFalseFallback:
    name = "always_false"

    def evaluate(self, item):
        return _fallback_result("FALSE", reason="fallback always-false")


class _SyntacticDiffFallback:
    name = "syntactic_diff"

    def evaluate(self, item):
        same = _norm_code(item.get("code_a", "")) == _norm_code(item.get("code_b", ""))
        return _fallback_result(
            "TRUE" if same else "FALSE",
            reason="fallback syntactic-diff",
        )


def evaluate_backend(items, backend, *, expected_of=lambda it: it["expected"],
                     validate_witness_fn=None) -> dict:
    """Run ``backend`` over ``items`` and return the full-disclosure report.

    ``expected_of(item)`` yields ``"TRUE"``/``"FALSE"`` (or ``None`` when
    unscored). ``validate_witness_fn`` defaults to
    ``witness.validate_witness`` when that module is importable.
    """
    items = list(items)
    validate_fn = _resolve_validate(validate_witness_fn)
    backend_name = _get(backend, "name", backend.__class__.__name__)

    counts = {
        "total": 0, "expected_true": 0, "expected_false": 0,
        "verdict_true": 0, "verdict_false": 0, "verdict_unknown": 0,
    }
    false_true = false_false = invalid_witness = true_without_proof = 0
    true_hits = false_hits = 0
    decided = decided_correct = 0
    latencies: list[float] = []
    total_tokens = 0
    records = []
    per_level_rows: dict[str, list[tuple]] = defaultdict(list)

    for item in items:
        try:
            expected_raw = expected_of(item)
        except Exception:
            expected_raw = None
        expected = str(expected_raw).upper() if expected_raw is not None else None

        result = backend.evaluate(item)
        verdict = _verdict_of(result)
        witness_valid = _witness_valid(item, result, validate_fn)
        latency = _latency_of(result)
        tokens = _tokens_of(result)
        artifact = _get(result, "artifact")
        is_true_without_proof = verdict == "TRUE" and artifact is None

        invalid = verdict == "FALSE" and witness_valid is False
        soundness_error = False
        correct = False
        if invalid:
            classification = "invalid_witness"
            invalid_witness += 1
        elif verdict == "UNKNOWN":
            classification = "unknown"
        elif expected is not None and verdict == expected:
            correct = True
            classification = "correct"
        elif expected is not None:
            soundness_error = True
            classification = "soundness_error"
        else:
            classification = "unscored"

        counts["total"] += 1
        if expected == "TRUE":
            counts["expected_true"] += 1
        elif expected == "FALSE":
            counts["expected_false"] += 1
        if verdict == "TRUE":
            counts["verdict_true"] += 1
        elif verdict == "FALSE":
            counts["verdict_false"] += 1
        else:
            counts["verdict_unknown"] += 1

        if verdict == "TRUE" and expected == "FALSE":
            false_true += 1
        if verdict == "FALSE" and expected == "TRUE":
            false_false += 1
        if is_true_without_proof:
            true_without_proof += 1
        if verdict == "TRUE" and expected == "TRUE":
            true_hits += 1
        if verdict == "FALSE" and expected == "FALSE" and witness_valid:
            false_hits += 1
        if verdict != "UNKNOWN":
            decided += 1
            if correct:
                decided_correct += 1

        latencies.append(latency)
        total_tokens += tokens
        per_level_rows[_tag0(item)].append((expected, verdict, witness_valid))
        records.append({
            "id": item.get("id") if isinstance(item, dict) else None,
            "expected": expected,
            "verdict": verdict,
            "correct": correct,
            "soundness_error": soundness_error,
            "invalid_witness": invalid,
            "classification": classification,
            "witness_valid": witness_valid,
            "latency_sec": latency,
            "tokens": tokens,
            "has_artifact": artifact is not None,
            "true_without_proof": is_true_without_proof,
        })

    total = counts["total"]
    exp_true, exp_false = counts["expected_true"], counts["expected_false"]

    def _level_stats(rows):
        t_total = len(rows)
        t_true = sum(1 for e, v, _w in rows if e == "TRUE")
        t_false = sum(1 for e, v, _w in rows if e == "FALSE")
        t_hits = sum(1 for e, v, _w in rows if e == "TRUE" and v == "TRUE")
        f_hits = sum(
            1 for e, v, w in rows
            if e == "FALSE" and v == "FALSE" and w
        )
        unknowns = sum(1 for _e, v, _w in rows if v == "UNKNOWN")
        decided_n = t_total - unknowns
        # correct decided: TRUE->TRUE, or FALSE->FALSE with valid witness
        decided_correct_n = sum(
            1 for e, v, w in rows
            if (v == "TRUE" and e == "TRUE") or (v == "FALSE" and e == "FALSE" and w)
        )
        precision_v = (decided_correct_n / decided_n) if decided_n else 0.0
        solve_rate_v = (decided_n / t_total) if t_total else 0.0
        f1_v = (2 * precision_v * solve_rate_v / (precision_v + solve_rate_v)) if (precision_v + solve_rate_v) else 0.0
        true_recall_v = (t_hits / t_true) if t_true else 0.0
        false_recall_v = (f_hits / t_false) if t_false else 0.0
        unknown_rate_v = (unknowns / t_total) if t_total else 0.0
        return {
            "total": t_total,
            "verified": sum(1 for _e, v, _w in rows if v == "TRUE"),
            "refuted": sum(1 for _e, v, _w in rows if v == "FALSE"),
            "abstained": unknowns,
            "true_recall": true_recall_v,
            "false_recall": false_recall_v,
            "unknown_rate": unknown_rate_v,
            "precision": precision_v,
            "solve_rate": solve_rate_v,
            "f1": f1_v,
            "verification_recall": true_recall_v,
            "refutation_recall": false_recall_v,
            "abstention": unknown_rate_v,
        }

    precision = (decided_correct / decided) if decided else 0.0
    solve_rate = (decided / total) if total else 0.0
    f1 = (2 * precision * solve_rate / (precision + solve_rate)) if (precision + solve_rate) else 0.0
    true_recall = (true_hits / exp_true) if exp_true else 0.0
    false_recall = (false_hits / exp_false) if exp_false else 0.0
    unknown_rate = (counts["verdict_unknown"] / total) if total else 0.0

    return {
        "backend": backend_name,
        "counts": counts,
        "soundness_errors": {
            "false_true": false_true,
            "false_false": false_false,
            "invalid_witness": invalid_witness,
            "true_without_proof": true_without_proof,
            "unsupported_true": true_without_proof,
        },
        # canonical names
        "true_recall": true_recall,
        "false_recall": false_recall,
        "unknown_rate": unknown_rate,
        "decided_accuracy": precision,
        # display-friendly aliases (same semantics)
        "precision": precision,
        "solve_rate": solve_rate,
        "f1": f1,
        "verification_recall": true_recall,
        "refutation_recall": false_recall,
        "abstention": unknown_rate,
        "latency_sec": {
            "median": float(statistics.median(latencies)) if latencies else 0.0,
            "p95": _p95(latencies),
        },
        "total_tokens": total_tokens,
        "per_level": {
            tag: _level_stats(per_level_rows[tag])
            for tag in sorted(per_level_rows)
        },
        "records": records,
    }


def null_baseline_audit(items, *, expected_of=lambda it: it["expected"],
                        validate_witness_fn=None) -> dict:
    """Run the three null baselines; reports have ``records`` stripped."""
    items = list(items)
    try:
        if __package__:
            backends = importlib.import_module(".backends", __package__)
        else:  # pragma: no cover
            backends = importlib.import_module("backends")
        classes = (
            backends.AlwaysTrueBackend,
            backends.AlwaysFalseBackend,
            backends.SyntacticDiffBackend,
        )
    except Exception:
        classes = (_AlwaysTrueFallback, _AlwaysFalseFallback, _SyntacticDiffFallback)

    audit = {}
    for key, cls in zip(
        ("always_true", "always_false", "syntactic_diff"), classes
    ):
        report = evaluate_backend(
            items, cls(), expected_of=expected_of,
            validate_witness_fn=validate_witness_fn,
        )
        report.pop("records", None)
        audit[key] = report
    return audit
