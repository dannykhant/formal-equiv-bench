import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import type_resolver as tr  # noqa: E402
import build_dataset as bd  # noqa: E402


def test_index_module_extracts_top_level_params_and_return():
    code = (
        "from typing import List\n\n"
        "def f(xs: List[int], n: int = 0) -> str:\n"
        "    return ''\n"
    )
    lines, funcs, names = tr.index_module(code)
    assert names == ["f"]
    assert isinstance(lines, list)
    fn = funcs["f"]
    assert fn.params == [("xs", "List[int]"), ("n", "int")]
    assert fn.return_annotation == "str"


def test_index_module_keys_class_methods_and_strips_self():
    code = (
        "class C:\n"
        "    def m(self, a: int, *args, k: str = 'x', **kw):\n"
        "        return a\n"
    )
    _, funcs, _ = tr.index_module(code)
    assert "C.m" in funcs
    assert funcs["C.m"].params == [
        ("a", "int"), ("*args", ""), ("k", "str"), ("**kw", "")
    ]


@pytest.mark.parametrize(("hint", "dafny"), [
    ("int", "int"),
    ("str", "string"),
    ("float", "real"),
    ("List[int]", "seq<int>"),
    ("list[int]", "seq<int>"),
    ("list[float]", "seq<real>"),
])
def test_explicit_annotation_mapping(hint, dafny):
    assert tr._python_annotation_to_dafny(hint) == dafny


def _compile(hint, code, name="p"):
    out, datatypes = tr.compile_params_datatypes([(name, hint)], code)
    return out[0][1], datatypes


def test_unannotated_scalar_defaults_int():
    t, dt = _compile("", "def f(n):\n    return n + 1\n", "n")
    assert t == "int" and dt == ""


def test_unannotated_string_method_infers_string():
    t, _ = _compile("", "def f(s):\n    return s.upper()\n", "s")
    assert t == "string"


def test_unannotated_for_loop_infers_int_sequence():
    code = "def f(xs):\n    for x in xs:\n        pass\n"
    t, _ = _compile("", code, "xs")
    assert t == "seq<int>"


def test_bare_list_hint_infers_int_sequence():
    code = "def f(xs: list):\n    for x in xs:\n        pass\n"
    t, _ = _compile("list", code, "xs")
    assert t == "seq<int>"


def test_nested_subscript_infers_nested_sequence():
    t, _ = _compile("", "def f(m):\n    return m[0][0]\n", "m")
    assert t == "seq<seq<int>>"


def test_element_string_methods_infer_string_sequence():
    code = "def f(xs):\n    for x in xs:\n        x.upper()\n"
    t, _ = _compile("", code, "xs")
    assert t == "seq<string>"


def test_scalar_division_does_not_infer_float():
    # Characterization of the reference heuristic: scalar BinOp arithmetic
    # does not feed the parameter signal sets, so both default to int.
    out, _ = tr.compile_params_datatypes(
        [("a", ""), ("b", "")], "def f(a, b):\n    return a / b\n"
    )
    assert out == [("a", "int"), ("b", "int")]


def test_class_varargs_compile_to_default_int():
    code = (
        "class C:\n"
        "    def m(self, a: int, *args, k: str = 'x', **kw):\n"
        "        return a\n"
    )
    _, funcs, _ = tr.index_module(code)
    out, _ = tr.compile_params_datatypes(funcs["C.m"].params, code)
    assert out == [
        ("a", "int"), ("*args", "int"), ("k", "string"), ("**kw", "int")
    ]


def test_empty_hint_dict_key_usage_resolves_map_without_params_datatype():
    # The static dict-schema datatype synthesis branch is intentionally not
    # ported: dict usage resolves to the builder's map type and never emits a
    # Params_* datatype, which the builder's Dafny->JSON conversion rejects.
    code = "def f(d):\n    return d['k']\n"
    out, datatypes = tr.compile_params_datatypes([("d", "")], code)
    assert datatypes == ""
    assert out == [("d", "map<string, int>")]
    assert not out[0][1].startswith("Params_")
    # The resolved type must survive the builder's Dafny -> schema conversion.
    assert bd.dafny_to_py(out[0][1]) == "dict[str,int]"


def test_dict_get_usage_also_uses_map_fallback():
    code = "def f(d):\n    return d.get('k', 0)\n"
    out, datatypes = tr.compile_params_datatypes([("d", "")], code)
    assert datatypes == ""
    assert out == [("d", "map<string, int>")]
