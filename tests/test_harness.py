"""CLI tests for harness.evaluate / validate / baselines.

Fake parallel modules (dataset/witness/backends) are injected via
monkeypatch.setitem(sys.modules, ...) so the tests are independent of
the real workstreams and of any data/ files. Datasets are inline temp
JSONL files.
"""

import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from formal_equiv_bench import harness  # noqa: E402


@dataclass
class BackendResult:
    verdict: str
    witness: object = None
    artifact: object = None
    tokens: int = 0
    reason: str = ""
    latency_sec: float = 0.0


def make_item(item_id, expected=None, code_a=None, code_b=None, witness=None):
    item = {
        "id": item_id,
        "task_id": "synthetic",
        "entry_point": "f",
        "tags": ["L1"],
        "signature": {"params": [{"name": "x", "type": "int"}], "return": "int"},
        "preconditions": [],
        "code_a": code_a or "def f(x):\n    return x + 1\n",
        "code_b": code_b or "def f(x):\n    return x + 1\n",
    }
    if expected is not None:
        item["expected"] = expected
    if witness is not None:
        item["witness"] = witness
    return item


OFF_BY_ONE = {"code_b": "def f(x):\n    return x + 2\n"}
VALID_WITNESS = {"inputs": {"x": 1}, "output_a": 2, "output_b": 3}


@pytest.fixture(autouse=True)
def fake_parallel_modules(monkeypatch):
    """Inject fake dataset/witness/backends modules into sys.modules."""
    seen_keys = []

    # --- fake dataset ---
    dataset = types.ModuleType("formal_equiv_bench.dataset")

    def load_items(path):
        items = []
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                items.append(json.loads(line))
        return items

    def validate_items(items):
        problems = []
        for item in items:
            code = str(item.get("code_a", "")) + str(item.get("code_b", ""))
            if "import os" in code:
                problems.append(f"{item.get('id')}: banned import os")
            for field in ("id", "code_a", "code_b"):
                if field not in item:
                    problems.append(f"{item.get('id')}: missing {field}")
        return problems

    dataset.load_items = load_items
    dataset.validate_items = validate_items
    dataset.preconditions_hold = lambda item, args: True

    # --- fake witness ---
    witness = types.ModuleType("formal_equiv_bench.witness")

    def validate_witness(item):
        w = item.get("witness")
        ok = (
            isinstance(w, dict)
            and "inputs" in w
            and w.get("output_a") != w.get("output_b")
        )
        return ok, "" if ok else "invalid witness"

    witness.validate_witness = validate_witness
    witness.observables_differ = lambda a, b: a != b

    def execute_pair(item, args=()):
        ns_a, ns_b = {}, {}
        exec(item["code_a"], {}, ns_a)
        exec(item["code_b"], {}, ns_b)
        fn_a, fn_b = ns_a[item.get("entry_point", "f")], ns_b[item.get("entry_point", "f")]
        return fn_a(*args), fn_b(*args)

    witness.execute_pair = execute_pair

    # --- fake backends ---
    backends = types.ModuleType("formal_equiv_bench.backends")

    class ProbeBackend:
        name = "probe"

        def evaluate(self, item):
            seen_keys.append(dict(item))
            norm = lambda c: " ".join(str(c).split())
            if norm(item["code_a"]) == norm(item["code_b"]):
                return BackendResult("UNKNOWN", reason="equal")
            obs_a, obs_b = execute_pair(item, (1,))
            if obs_a != obs_b:
                return BackendResult(
                    "FALSE",
                    witness={"inputs": {"x": 1}, "output_a": obs_a,
                             "output_b": obs_b},
                    reason="differ",
                )
            return BackendResult("UNKNOWN", reason="no diff found")

    class AlwaysTrueBackend:
        name = "always_true"

        def evaluate(self, item):
            return BackendResult("TRUE")

    class AlwaysFalseBackend:
        name = "always_false"

        def evaluate(self, item):
            return BackendResult("FALSE")

    class SyntacticDiffBackend:
        name = "syntactic_diff"

        def evaluate(self, item):
            norm = lambda c: " ".join(str(c).split())
            same = norm(item["code_a"]) == norm(item["code_b"])
            return BackendResult("TRUE" if same else "FALSE")

    class StaticProofBackend:
        name = "proof"

        def evaluate(self, item):
            return BackendResult("UNKNOWN", reason="no proof")

    backends.BackendResult = BackendResult
    backends.ProbeBackend = ProbeBackend
    backends.AlwaysTrueBackend = AlwaysTrueBackend
    backends.AlwaysFalseBackend = AlwaysFalseBackend
    backends.SyntacticDiffBackend = SyntacticDiffBackend
    backends.StaticProofBackend = StaticProofBackend
    backends.seen_items = seen_keys

    monkeypatch.setitem(sys.modules, "formal_equiv_bench.dataset", dataset)
    monkeypatch.setitem(sys.modules, "formal_equiv_bench.witness", witness)
    monkeypatch.setitem(sys.modules, "formal_equiv_bench.backends", backends)
    return {"dataset": dataset, "witness": witness, "backends": backends}


def write_jsonl(path, rows):
    path.write_text(
        "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
    )
    return path


def balanced_items():
    return [
        make_item("t1", "TRUE"),
        make_item("t2", "TRUE"),
        make_item("f1", "FALSE", witness=VALID_WITNESS, **OFF_BY_ONE),
        make_item("f2", "FALSE", witness=VALID_WITNESS, **OFF_BY_ONE),
    ]


def test_evaluate_probe_unknown_and_false(tmp_path, capsys):
    dataset = write_jsonl(tmp_path / "dev.jsonl", [
        make_item("eq", "TRUE"),
        make_item("diff", "FALSE", **OFF_BY_ONE),
    ])
    out = tmp_path / "report.json"
    rc = harness.main([
        "evaluate", "--dataset", str(dataset), "--backend", "probe",
        "--out", str(out), "--timeout", "5",
    ])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["backend"] == "probe"
    assert report["counts"]["verdict_unknown"] == 1
    assert report["counts"]["verdict_false"] == 1
    assert report["soundness_errors"]["invalid_witness"] == 0
    assert report["false_recall"] == 1.0
    summary = capsys.readouterr().out
    assert "| backend | probe |" in summary
    assert "unknown_rate" in summary


def test_evaluate_syntactic_true_without_proof(tmp_path):
    dataset = write_jsonl(tmp_path / "dev.jsonl", [
        make_item("t1", "TRUE"), make_item("t2", "TRUE"),
    ])
    out = tmp_path / "report.json"
    rc = harness.main([
        "evaluate", "--dataset", str(dataset), "--backend", "syntactic",
        "--out", str(out),
    ])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["counts"]["verdict_true"] == 2
    assert report["soundness_errors"]["true_without_proof"] == 2
    assert report["true_recall"] == 1.0


def test_evaluate_sidecar_expected_not_seen_by_backend(tmp_path, fake_parallel_modules):
    dataset = write_jsonl(tmp_path / "test.jsonl", [
        make_item("eq"), make_item("diff", **OFF_BY_ONE),
    ])
    sidecar = write_jsonl(tmp_path / "expected.jsonl", [
        {"id": "eq", "expected": "TRUE"},
        {"id": "diff", "expected": "FALSE", "witness": VALID_WITNESS},
    ])
    out = tmp_path / "report.json"
    rc = harness.main([
        "evaluate", "--dataset", str(dataset), "--backend", "probe",
        "--expected", str(sidecar), "--out", str(out),
    ])
    assert rc == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["counts"]["expected_true"] == 1
    assert report["counts"]["expected_false"] == 1
    assert report["false_recall"] == 1.0
    for seen in fake_parallel_modules["backends"].seen_items:
        assert "expected" not in seen
        assert "witness" not in seen


def test_evaluate_schema_error_exit_2(tmp_path, capsys):
    dataset = write_jsonl(tmp_path / "bad.jsonl", [
        make_item("bad", "TRUE", code_a="import os\ndef f(x):\n    return x\n"),
    ])
    rc = harness.main(["evaluate", "--dataset", str(dataset)])
    assert rc == 2
    assert "banned" in capsys.readouterr().err


def test_validate_ok_and_manifest(tmp_path, capsys):
    dataset = write_jsonl(tmp_path / "dev.jsonl", balanced_items())
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps(
        {"total": 4, "expected_true": 2, "expected_false": 2}
    ), encoding="utf-8")
    rc = harness.main([
        "validate", "--dataset", str(dataset), "--manifest", str(manifest),
    ])
    assert rc == 0
    assert "OK" in capsys.readouterr().out


def test_manifest_nested_counts_and_file_hash(tmp_path):
    import hashlib

    items = balanced_items()
    dataset = tmp_path / "core_dev.jsonl"
    dataset.write_text(
        "".join(json.dumps(i) + "\n" for i in items), encoding="utf-8"
    )
    digest = hashlib.sha256(dataset.read_bytes()).hexdigest()
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({
        "counts": {"core": len(items), "dev": len(items), "test": 0},
        "files": {"core_dev.jsonl": digest},
    }), encoding="utf-8")

    assert harness._manifest_problems(items, manifest, dataset) == []

    # Tampered dataset bytes -> hash mismatch.
    dataset.write_text(dataset.read_text(encoding="utf-8") + "\n", encoding="utf-8")
    problems = harness._manifest_problems(items, manifest, dataset)
    assert any("sha256 mismatch" in p for p in problems)

    # Wrong split count -> count problem (restore bytes first).
    dataset.write_bytes(dataset.read_bytes()[:-1])
    manifest.write_text(json.dumps({
        "counts": {"core": len(items), "dev": len(items) + 1, "test": 0},
        "files": {"core_dev.jsonl": digest},
    }), encoding="utf-8")
    problems = harness._manifest_problems(items, manifest, dataset)
    assert any("counts.dev" in p for p in problems)


def test_validate_bad_item_nonzero(tmp_path, capsys):
    dataset = write_jsonl(tmp_path / "bad.jsonl", [
        make_item("bad", "TRUE", code_a="import os\ndef f(x):\n    return x\n"),
    ])
    rc = harness.main(["validate", "--dataset", str(dataset)])
    assert rc == 1
    assert "banned" in capsys.readouterr().out


def test_validate_check_leakage(tmp_path):
    dataset = write_jsonl(tmp_path / "dev.jsonl", balanced_items())
    rc = harness.main([
        "validate", "--dataset", str(dataset), "--check-leakage",
    ])
    assert rc == 1


def test_baselines_command(tmp_path):
    dataset = write_jsonl(tmp_path / "dev.jsonl", balanced_items())
    out = tmp_path / "baselines.json"
    rc = harness.main([
        "baselines", "--dataset", str(dataset), "--out", str(out),
    ])
    assert rc == 0
    audit = json.loads(out.read_text(encoding="utf-8"))
    assert set(audit) == {"always_true", "always_false", "syntactic_diff"}
    for report in audit.values():
        assert "records" not in report
    assert audit["always_true"]["counts"]["verdict_true"] == 4
    assert audit["always_false"]["counts"]["verdict_false"] == 4
    # 2 identical pairs -> TRUE, 2 off-by-one pairs -> FALSE (no witness).
    assert audit["syntactic_diff"]["counts"]["verdict_true"] == 2
    assert audit["syntactic_diff"]["counts"]["verdict_false"] == 2
