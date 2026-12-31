import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from formal_equiv_bench.backends import (
    AlwaysFalseBackend,
    AlwaysTrueBackend,
    ProbeBackend,
    StaticProofBackend,
    SyntacticDiffBackend,
)
from formal_equiv_bench.witness import validate_witness

CLAMP_A = """\
def clamp(x, lo, hi):
    if x < lo:
        return lo
    if x > hi:
        return hi
    return x
"""

CLAMP_B = """\
def clamp(x, lo, hi):
    return max(lo, min(x, hi))
"""

CLAMP_BUGGY = """\
def clamp(x, lo, hi):
    if x < lo:
        return lo
    if x > hi:
        return hi - 1
    return x
"""

MAX_A = """\
def max_element(xs):
    m = xs[0]
    for x in xs:
        if x > m:
            m = x
    return m
"""

MAX_B = """\
def max_element(xs):
    return max(xs)
"""

INCR_A = """\
def incr_list(xs):
    for i in range(len(xs)):
        xs[i] = xs[i] + 1
    return xs
"""

INCR_B = """\
def incr_list(xs):
    return [x + 1 for x in xs]
"""


def make_item(**overrides):
    item = {
        "id": "clamp-1",
        "task_id": "clamp",
        "entry_point": "clamp",
        "tags": ["L1"],
        "signature": {
            "params": [
                {"name": "x", "type": "int"},
                {"name": "lo", "type": "int"},
                {"name": "hi", "type": "int"},
            ],
            "return": "int",
        },
        "preconditions": ["lo <= hi"],
        "code_a": CLAMP_A,
        "code_b": CLAMP_B,
    }
    item.update(overrides)
    return item


def max_item(**overrides):
    item = make_item(
        id="max-1",
        task_id="max_element",
        entry_point="max_element",
        signature={"params": [{"name": "xs", "type": "list[int]"}], "return": "int"},
        preconditions=["len(xs) > 0"],
        code_a=MAX_A,
        code_b=MAX_B,
    )
    item.update(overrides)
    return item


def incr_item(**overrides):
    item = make_item(
        id="incr-1",
        task_id="incr_list",
        entry_point="incr_list",
        signature={"params": [{"name": "xs", "type": "list[int]"}], "return": "list[int]"},
        preconditions=[],
        code_a=INCR_A,
        code_b=INCR_B,
    )
    item.update(overrides)
    return item


# --- ProbeBackend -------------------------------------------------------------


def test_probe_false_with_valid_witness_on_bug():
    item = make_item(code_b=CLAMP_BUGGY)
    result = ProbeBackend().evaluate(item)
    assert result.verdict == "FALSE"
    assert result.witness is not None
    assert result.artifact is None and result.tokens == 0
    assert result.reason == "counterexample-found"
    # The reported witness really validates.
    item_with_witness = dict(item, witness=result.witness)
    ok, reason = validate_witness(item_with_witness)
    assert ok is True and reason == "ok"


def test_probe_unknown_on_equivalent_never_true():
    result = ProbeBackend().evaluate(make_item())
    assert result.verdict == "UNKNOWN"
    assert result.reason == "no-counterexample-in-sample"
    assert result.witness is None


def test_probe_respects_precondition_filtering():
    # Off-domain (empty list) the pair diverges via exception type, but the
    # precondition len(xs) > 0 must keep the probe from refuting it.
    result = ProbeBackend().evaluate(max_item())
    assert result.verdict == "UNKNOWN"
    assert result.witness is None


def test_probe_false_on_mutation_pair():
    result = ProbeBackend().evaluate(incr_item())
    assert result.verdict == "FALSE"
    assert result.witness is not None
    # Divergence is in args_after (mutation), returns agree.
    assert result.witness["a"]["return"] == result.witness["b"]["return"]
    assert result.witness["a"]["args_after"] != result.witness["b"]["args_after"]


def test_probe_deterministic():
    item = make_item(code_b=CLAMP_BUGGY)
    r1 = ProbeBackend().evaluate(item)
    r2 = ProbeBackend().evaluate(item)
    assert r1.witness == r2.witness


# --- Baselines ----------------------------------------------------------------


def test_always_true():
    result = AlwaysTrueBackend().evaluate(make_item())
    assert result.verdict == "TRUE"
    assert result.witness is None and result.artifact is None


def test_always_false_no_witness_when_no_counterexample():
    result = AlwaysFalseBackend(ProbeBackend()).evaluate(make_item())
    assert result.verdict == "FALSE"
    assert result.witness is None  # invalid by design (null audit)


def test_always_false_with_witness_when_counterexample_exists():
    item = make_item(code_b=CLAMP_BUGGY)
    result = AlwaysFalseBackend(ProbeBackend()).evaluate(item)
    assert result.verdict == "FALSE"
    assert result.witness is not None


def test_syntactic_diff_identical_true():
    item = make_item(code_b=CLAMP_A)
    result = SyntacticDiffBackend().evaluate(item)
    assert result.verdict == "TRUE"
    assert result.witness is None


def test_syntactic_diff_equivalent_but_different_false():
    result = SyntacticDiffBackend().evaluate(make_item())
    assert result.verdict == "FALSE"
    assert result.witness is None


def test_static_proof_unknown():
    result = StaticProofBackend().evaluate(make_item())
    assert result.verdict == "UNKNOWN"
    assert result.reason == "no-proof-backend-configured"
    assert result.artifact is None and result.witness is None
