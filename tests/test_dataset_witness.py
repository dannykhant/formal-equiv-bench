import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

import pytest

from formal_equiv_bench.dataset import load_items, preconditions_hold, validate_items
from formal_equiv_bench.witness import execute_pair, observables_differ, validate_witness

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


def write_jsonl(tmp_path, items, name="data.jsonl"):
    path = tmp_path / name
    path.write_text(
        "".join(json.dumps(i) + "\n" for i in items), encoding="utf-8"
    )
    return path


# --- dataset: load / validate -------------------------------------------------


def test_valid_item_loads(tmp_path):
    path = write_jsonl(tmp_path, [make_item(), max_item()])
    items = load_items(path)
    assert [i["id"] for i in items] == ["clamp-1", "max-1"]
    assert validate_items(items) == []


def test_validate_items_empty_for_valid():
    assert validate_items([make_item()]) == []


def test_rejects_bad_param_type_vocab(tmp_path):
    item = make_item()
    item["signature"]["params"][0]["type"] = "int64"
    problems = validate_items([item])
    assert any("clamp-1" in p and "int64" in p for p in problems)
    with pytest.raises(ValueError, match="clamp-1"):
        load_items(write_jsonl(tmp_path, [item]))


def test_rejects_bad_return_type_vocab():
    item = make_item()
    item["signature"]["return"] = "bytes"
    problems = validate_items([item])
    assert any("bytes" in p for p in problems)


def test_rejects_missing_required_field():
    item = make_item()
    del item["code_b"]
    problems = validate_items([item])
    assert any("code_b" in p for p in problems)


def test_rejects_banned_import(tmp_path):
    item = make_item(code_a="import os\n" + CLAMP_A)
    problems = validate_items([item])
    assert any("banned import" in p and "os" in p for p in problems)
    with pytest.raises(ValueError, match="clamp-1"):
        load_items(write_jsonl(tmp_path, [item]))


def test_rejects_banned_call():
    item = make_item(code_b="def clamp(x, lo, hi):\n    return open('f')\n")
    problems = validate_items([item])
    assert any("banned call" in p and "open" in p for p in problems)


def test_rejects_unparseable_precondition():
    item = make_item(preconditions=["len(x >"])
    problems = validate_items([item])
    assert any("unparseable precondition" in p for p in problems)


def test_rejects_unknown_precondition_name():
    item = make_item(preconditions=["len(ys) > 0"])
    problems = validate_items([item])
    assert any("unknown name" in p and "ys" in p for p in problems)


def test_rejects_disallowed_precondition_node():
    item = make_item(preconditions=["x ** 2 > 0"])
    problems = validate_items([item])
    assert any("disallowed" in p for p in problems)


def test_rejects_len_call_with_wrong_arity():
    item = make_item(preconditions=["len(x, lo) > 0"])
    problems = validate_items([item])
    assert any("len" in p for p in problems)


def test_rejects_non_list_preconditions():
    item = make_item(preconditions="lo <= hi")
    problems = validate_items([item])
    assert any("preconditions" in p for p in problems)


# --- preconditions_hold -------------------------------------------------------


def test_preconditions_hold_true_false():
    item = make_item()
    assert preconditions_hold(item, [5, 0, 10]) is True
    assert preconditions_hold(item, [5, 10, 0]) is False


def test_preconditions_hold_len():
    item = max_item()
    assert preconditions_hold(item, [[1, 2]]) is True
    assert preconditions_hold(item, [[]]) is False


def test_preconditions_hold_missing_or_extra_args():
    item = make_item()
    assert preconditions_hold(item, [5, 0]) is False
    assert preconditions_hold(item, [5, 0, 10, 99]) is False
    assert preconditions_hold(item, []) is False


# --- execute_pair -------------------------------------------------------------


def test_execute_pair_ok():
    a, b = execute_pair(CLAMP_A, CLAMP_B, "clamp", [15, 0, 10])
    assert a == {"status": "ok", "return": 10, "args_after": [15, 0, 10]}
    assert b == a
    assert observables_differ(a, b) is False


def test_execute_pair_mutation_args_after():
    a, b = execute_pair(INCR_A, INCR_B, "incr_list", [[1, 2]])
    assert a["status"] == "ok" and a["return"] == [2, 3]
    assert a["args_after"] == [[2, 3]]  # mutated in place
    assert b["status"] == "ok" and b["return"] == [2, 3]
    assert b["args_after"] == [[1, 2]]  # original untouched on this side
    assert observables_differ(a, b) is True


def test_execute_pair_exc_same_type():
    code = "def f(x):\n    return 10 // x\n"
    a, b = execute_pair(code, code, "f", [0])
    assert a["status"] == "exc" and a["type"] == "ZeroDivisionError"
    assert b == a
    assert observables_differ(a, b) is False


def test_execute_pair_exc_different_types_differ():
    a, b = execute_pair(MAX_A, MAX_B, "max_element", [[]])
    assert a["status"] == "exc" and b["status"] == "exc"
    assert a["type"] == "IndexError"
    assert b["type"] == "ValueError"
    assert observables_differ(a, b) is True


def test_execute_pair_diverging_returns():
    a, b = execute_pair(CLAMP_A, CLAMP_BUGGY, "clamp", [15, 0, 10])
    assert a["return"] == 10 and b["return"] == 9
    assert observables_differ(a, b) is True


def test_execute_pair_timeout():
    code = "def f(x):\n    while True:\n        pass\n"
    a, b = execute_pair(code, code, "f", [1], timeout_sec=1)
    assert a == {"status": "exc", "type": "Timeout", "args_after": [1]}
    assert b == a


def test_execute_pair_does_not_mutate_caller_args():
    args = [[1, 2]]
    execute_pair(INCR_A, INCR_B, "incr_list", args)
    assert args == [[1, 2]]


# --- observables_differ -------------------------------------------------------


def test_differ_numeric_equality_int_float():
    a = {"status": "ok", "return": 2, "args_after": [2]}
    b = {"status": "ok", "return": 2.0, "args_after": [2.0]}
    assert observables_differ(a, b) is False


def test_differ_bool_distinct_from_int():
    a = {"status": "ok", "return": True, "args_after": []}
    b = {"status": "ok", "return": 1, "args_after": []}
    assert observables_differ(a, b) is True


def test_differ_status_differs():
    a = {"status": "ok", "return": 1, "args_after": []}
    b = {"status": "exc", "type": "ValueError", "args_after": []}
    assert observables_differ(a, b) is True


def test_differ_exc_same_type_args_after_differs():
    a = {"status": "exc", "type": "ValueError", "args_after": [1]}
    b = {"status": "exc", "type": "ValueError", "args_after": [2]}
    assert observables_differ(a, b) is True


# --- validate_witness ---------------------------------------------------------


def genuine_witness_item():
    return make_item(
        code_b=CLAMP_BUGGY,
        witness={
            "args": [15, 0, 10],
            "a": {"status": "ok", "return": 10, "args_after": [15, 0, 10]},
            "b": {"status": "ok", "return": 9, "args_after": [15, 0, 10]},
        },
    )


def test_validate_witness_accepts_genuine():
    ok, reason = validate_witness(genuine_witness_item())
    assert ok is True and reason == "ok"


def test_validate_witness_rejects_precondition_violating():
    item = max_item(
        witness={
            "args": [[]],
            "a": {"status": "exc", "type": "IndexError", "args_after": [[]]},
            "b": {"status": "exc", "type": "ValueError", "args_after": [[]]},
        }
    )
    ok, reason = validate_witness(item)
    assert ok is False and "precondition" in reason


def test_validate_witness_rejects_non_diverging():
    item = make_item(
        witness={
            "args": [5, 0, 10],
            "a": {"status": "ok", "return": 5, "args_after": [5, 0, 10]},
            "b": {"status": "ok", "return": 5, "args_after": [5, 0, 10]},
        }
    )
    ok, _ = validate_witness(item)
    assert ok is False


def test_validate_witness_rejects_missing_and_bad_length():
    assert validate_witness(make_item())[0] is False
    item = copy.deepcopy(genuine_witness_item())
    item["witness"]["args"] = [15, 0]
    assert validate_witness(item)[0] is False
