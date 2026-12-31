"""Synthetic tests for metrics.evaluate_backend / null_baseline_audit.

Uses canned fake backends returning duck-typed results. Imports the real
BackendResult when the backends module is present; otherwise defines a
local stub with the contract fields (metrics must not isinstance-check).
"""

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from formal_equiv_bench import metrics  # noqa: E402

try:
    from formal_equiv_bench.backends import BackendResult
except Exception:  # parallel workstream absent: local duck-typed stub
    @dataclass
    class BackendResult:  # type: ignore[no-redef]
        verdict: str
        witness: object = None
        artifact: object = None
        tokens: int = 0
        reason: str = ""
        latency_sec: float = 0.0


def make_item(item_id, expected, tags=("L1",)):
    return {
        "id": item_id,
        "task_id": "synthetic",
        "entry_point": "f",
        "tags": list(tags),
        "signature": {"params": [{"name": "x", "type": "int"}], "return": "int"},
        "preconditions": [],
        "code_a": "def f(x):\n    return x + 1\n",
        "code_b": "def f(x):\n    return x + 1\n",
        "expected": expected,
    }


def fake_validate(item):
    witness = item.get("witness")
    ok = isinstance(witness, dict) and witness.get("ok") is True
    return ok, "" if ok else "witness not ok"


class FakeBackend:
    name = "fake"

    def __init__(self, results_by_id):
        self._results = results_by_id

    def evaluate(self, item):
        return self._results[item["id"]]


def result(verdict, witness=None, artifact=None, tokens=0, latency_sec=0.0):
    return BackendResult(
        verdict=verdict, witness=witness, artifact=artifact, tokens=tokens,
        reason="", latency_sec=latency_sec,
    )


def _scenario():
    valid_witness = {"inputs": {"x": 1}, "ok": True}
    items = [
        make_item("t1", "TRUE", ("L1",)),
        make_item("t2", "TRUE", ("L1",)),
        make_item("t3", "TRUE", ("L2",)),
        make_item("f1", "FALSE", ("L1",)),
        make_item("f2", "FALSE", ("L1",)),
        make_item("f3", "FALSE", ("L2",)),
        make_item("f4", "FALSE", ("L2",)),
    ]
    backend = FakeBackend({
        "t1": result("TRUE", artifact={"proof": 1}, tokens=10, latency_sec=0.1),
        "t2": result("TRUE", artifact=None, tokens=5, latency_sec=0.2),
        "t3": result("FALSE", witness=valid_witness, tokens=1, latency_sec=0.3),
        "f1": result("FALSE", witness=valid_witness, tokens=2, latency_sec=0.4),
        "f2": result("FALSE", witness={"inputs": {"x": 1}, "ok": False},
                     tokens=3, latency_sec=0.5),
        "f3": result("UNKNOWN", tokens=0, latency_sec=0.6),
        "f4": result("TRUE", artifact=None, tokens=7, latency_sec=0.7),
    })
    return items, backend


def test_full_report_counts_and_soundness():
    items, backend = _scenario()
    report = metrics.evaluate_backend(
        items, backend, validate_witness_fn=fake_validate
    )

    assert report["backend"] == "fake"
    assert report["counts"] == {
        "total": 7, "expected_true": 3, "expected_false": 4,
        "verdict_true": 3, "verdict_false": 3, "verdict_unknown": 1,
    }
    errors = report["soundness_errors"]
    assert errors["false_true"] == 1          # f4
    assert errors["false_false"] == 1         # t3
    assert errors["invalid_witness"] == 1     # f2
    assert errors["true_without_proof"] == 2  # t2, f4
    assert errors["unsupported_true"] == 2

    # f2 (invalid witness) must not count toward false_recall: only f1 does.
    assert report["false_recall"] == 0.25
    assert report["true_recall"] == 2 / 3
    assert report["unknown_rate"] == 1 / 7
    # Decided: t1,t2,t3,f1,f2,f4 (6); correct decided: t1,t2,f1 (3).
    assert report["decided_accuracy"] == 0.5
    assert report["total_tokens"] == 10 + 5 + 1 + 2 + 3 + 0 + 7


def test_latency_median_and_p95():
    items, backend = _scenario()
    report = metrics.evaluate_backend(
        items, backend, validate_witness_fn=fake_validate
    )
    # Latencies 0.1..0.7: median 0.4; p95 ceil-index = last element.
    assert report["latency_sec"]["median"] == 0.4
    assert report["latency_sec"]["p95"] == 0.7


def test_per_level_and_records():
    items, backend = _scenario()
    report = metrics.evaluate_backend(
        items, backend, validate_witness_fn=fake_validate
    )
    per_level = report["per_level"]
    assert per_level["L1"] == {
        "total": 4,
        "verified": 2,
        "refuted": 2,
        "abstained": 0,
        "true_recall": 1.0,
        "false_recall": 0.5,
        "unknown_rate": 0.0,
        "precision": 0.75,
        "solve_rate": 1.0,
        "f1": 2 * 0.75 * 1.0 / (0.75 + 1.0),
        "verification_recall": 1.0,
        "refutation_recall": 0.5,
        "abstention": 0.0,
    }
    assert per_level["L2"]["total"] == 3
    assert per_level["L2"]["true_recall"] == 0.0
    assert per_level["L2"]["false_recall"] == 0.0
    assert per_level["L2"]["unknown_rate"] == 1 / 3

    records = {r["id"]: r for r in report["records"]}
    assert records["t1"]["classification"] == "correct"
    assert records["t1"]["witness_valid"] is None
    assert records["t2"]["true_without_proof"] is True
    assert records["t3"]["classification"] == "soundness_error"
    assert records["t3"]["soundness_error"] is True
    assert records["f1"]["witness_valid"] is True
    assert records["f2"]["classification"] == "invalid_witness"
    assert records["f2"]["invalid_witness"] is True
    assert records["f2"]["correct"] is False
    assert records["f3"]["classification"] == "unknown"
    assert records["f4"]["classification"] == "soundness_error"
    assert records["f4"]["latency_sec"] == 0.7


def test_missing_witness_false_counts_invalid():
    items = [make_item("f1", "FALSE")]
    backend = FakeBackend({"f1": result("FALSE", witness=None)})
    report = metrics.evaluate_backend(
        items, backend, validate_witness_fn=fake_validate
    )
    assert report["soundness_errors"]["invalid_witness"] == 1
    assert report["false_recall"] == 0.0
    assert report["records"][0]["witness_valid"] is False


def test_empty_items():
    report = metrics.evaluate_backend([], FakeBackend({}))
    assert report["counts"]["total"] == 0
    assert report["true_recall"] == 0.0
    assert report["false_recall"] == 0.0
    assert report["unknown_rate"] == 0.0
    assert report["decided_accuracy"] == 0.0
    assert report["latency_sec"] == {"median": 0.0, "p95": 0.0}
    assert report["records"] == []
    assert report["per_level"] == {}


def test_null_baseline_audit_strips_records():
    items = [
        make_item("t1", "TRUE"), make_item("t2", "TRUE"),
        make_item("f1", "FALSE"), make_item("f2", "FALSE"),
    ]
    audit = metrics.null_baseline_audit(items, validate_witness_fn=fake_validate)
    assert set(audit) == {"always_true", "always_false", "syntactic_diff"}
    for report in audit.values():
        assert "records" not in report
    total = audit["always_true"]["counts"]["total"]
    assert audit["always_true"]["counts"]["verdict_true"] == total
    assert audit["always_true"]["true_recall"] == 1.0
    assert audit["always_true"]["false_recall"] == 0.0
    assert audit["always_false"]["counts"]["verdict_false"] == total
    # All items share identical code strings, so syntactic-diff says TRUE.
    assert audit["syntactic_diff"]["counts"]["verdict_true"] == total
