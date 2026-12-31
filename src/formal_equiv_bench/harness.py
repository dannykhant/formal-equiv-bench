"""CLI harness: evaluate / validate / baselines (stdlib only).

Parallel modules (``dataset``, ``witness``, ``backends``) are imported
lazily via importlib so tests can inject fakes through ``sys.modules``.
When a module is absent, minimal fallbacks keep the CLI usable on
JSON/JSONL datasets; the real modules take precedence when present.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import re
import signal
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

from . import metrics

_BACKEND_CLASSES = {
    "probe": "ProbeBackend",
    "always-true": "AlwaysTrueBackend",
    "always-false": "AlwaysFalseBackend",
    "syntactic": "SyntacticDiffBackend",
    "proof": "StaticProofBackend",
}

_BANNED_RE = re.compile(
    r"(^\s*(?:import\s+(?:os|sys|subprocess|shutil|socket|urllib|pathlib)\b"
    r"|from\s+(?:os|sys|subprocess|pathlib)\s+import\b)"
    r"|\b(?:eval|exec|__import__)\s*\()",
    re.MULTILINE,
)


def _import_parallel(name):
    try:
        if __package__:
            return importlib.import_module(f".{name}", __package__)
        return importlib.import_module(name)
    except Exception:
        return None


# --- dataset loading / validation (real module preferred, fallback otherwise) ---

def _fallback_load_items(path) -> list[dict]:
    text = Path(path).read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    try:
        data = json.loads(stripped)
    except json.JSONDecodeError:
        items = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                items.append(json.loads(line))
        return items
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        return data["items"]
    return [data]


def _load_items(path) -> list[dict]:
    module = _import_parallel("dataset")
    if module is not None and hasattr(module, "load_items"):
        return list(module.load_items(str(path)))
    return _fallback_load_items(path)


def _fallback_validate_items(items) -> list[str]:
    problems = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            problems.append(f"item[{index}]: not an object")
            continue
        item_id = item.get("id", f"item[{index}]")
        for field in ("id", "code_a", "code_b"):
            if field not in item:
                problems.append(f"{item_id}: missing field {field!r}")
        for field in ("code_a", "code_b"):
            code = item.get(field)
            if isinstance(code, str) and _BANNED_RE.search(code):
                problems.append(f"{item_id}: banned construct in {field}")
        expected = item.get("expected")
        if expected is not None and expected not in ("TRUE", "FALSE"):
            problems.append(f"{item_id}: invalid expected {expected!r}")
        signature = item.get("signature")
        if signature is not None and not isinstance(signature, dict):
            problems.append(f"{item_id}: signature is not an object")
    return problems


def _validate_items(items) -> list[str]:
    module = _import_parallel("dataset")
    if module is not None and hasattr(module, "validate_items"):
        return list(module.validate_items(items))
    return _fallback_validate_items(items)


# --- backend loading + wrappers ---

def _fallback_result(verdict, witness=None, artifact=None, reason="", tokens=0,
                     latency_sec=0.0):
    return SimpleNamespace(
        verdict=verdict, witness=witness, artifact=artifact, tokens=tokens,
        reason=reason, latency_sec=latency_sec,
    )


class _FallbackProbeBackend:
    """Only used when the backends module is absent; never proves TRUE."""

    name = "probe"

    def evaluate(self, item):
        same = " ".join(str(item.get("code_a", "")).split()) == \
            " ".join(str(item.get("code_b", "")).split())
        if same:
            return _fallback_result("UNKNOWN", reason="fallback probe: identical code")
        witness_mod = _import_parallel("witness")
        if witness_mod is not None and hasattr(witness_mod, "execute_pair"):
            args = [1] * len(item.get("signature", {}).get("params", []))
            try:
                # Real signature: execute_pair(code_a, code_b, entry_point, args).
                obs_a, obs_b = witness_mod.execute_pair(
                    item.get("code_a", ""), item.get("code_b", ""),
                    item.get("entry_point", ""), args,
                )
                differ = witness_mod.observables_differ(obs_a, obs_b)
            except Exception:
                differ = False
            if differ:
                return _fallback_result(
                    "FALSE",
                    witness={"args": args, "a": obs_a, "b": obs_b},
                    reason="fallback probe: observables differ",
                )
        return _fallback_result("UNKNOWN", reason="fallback probe: no witness")


class _FallbackProofBackend:
    name = "proof"

    def evaluate(self, item):
        return _fallback_result("UNKNOWN", reason="fallback proof backend unavailable")


def _load_backend(name):
    class_name = _BACKEND_CLASSES[name]
    module = _import_parallel("backends")
    if module is not None:
        cls = getattr(module, class_name, None)
        if cls is None:
            raise RuntimeError(f"backends module has no {class_name}")
        return cls()
    if name == "always-true":
        return metrics._AlwaysTrueFallback()
    if name == "always-false":
        return metrics._AlwaysFalseFallback()
    if name == "syntactic":
        return metrics._SyntacticDiffFallback()
    if name == "probe":
        return _FallbackProbeBackend()
    return _FallbackProofBackend()


class _StripBackend:
    """Hide ground truth (expected/witness) from the backend under test."""

    def __init__(self, inner):
        self._inner = inner
        self.name = getattr(inner, "name", inner.__class__.__name__)

    def evaluate(self, item):
        clean = {k: v for k, v in item.items() if k not in ("witness", "expected")}
        return self._inner.evaluate(clean)


class _TimeoutBackend:
    """Optional per-item wall-clock timeout via SIGALRM (main thread, Unix)."""

    def __init__(self, inner, timeout_sec):
        self._inner = inner
        self._timeout = timeout_sec
        self.name = getattr(inner, "name", inner.__class__.__name__)

    def evaluate(self, item):
        if (
            self._timeout is None
            or not hasattr(signal, "SIGALRM")
            or threading.current_thread() is not threading.main_thread()
        ):
            return self._inner.evaluate(item)

        def handler(signum, frame):  # noqa: ARG001
            raise TimeoutError

        old_handler = signal.signal(signal.SIGALRM, handler)
        signal.setitimer(signal.ITIMER_REAL, float(self._timeout))
        try:
            return self._inner.evaluate(item)
        except TimeoutError:
            return _fallback_result(
                "UNKNOWN", reason=f"timeout after {self._timeout}s",
                latency_sec=float(self._timeout),
            )
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, old_handler)


# --- expected sidecar ---

def _merge_expected(items, expected_path) -> list[dict]:
    scored = [dict(item) for item in items]
    if not expected_path:
        return scored
    sidecar = {}
    for entry in _fallback_load_items(expected_path):
        if isinstance(entry, dict) and entry.get("id") is not None:
            sidecar[entry["id"]] = entry
    for item in scored:
        entry = sidecar.get(item.get("id"))
        if entry is None:
            continue
        if "expected" in entry:
            item["expected"] = entry["expected"]
        if "witness" in entry:
            # Retained on the scored copy for refuted ground-truth presence;
            # _StripBackend ensures the backend never receives it.
            item["witness"] = entry["witness"]
    return scored


# --- level filtering ---

def _level_of(item) -> str:
    """An item's level is its first tag (mirrors metrics' per-level grouping)."""
    if isinstance(item, dict):
        tags = item.get("tags")
        if isinstance(tags, (list, tuple)) and tags:
            return str(tags[0])
    return "untagged"


def _normalize_levels(values) -> list[str] | None:
    """Flatten repeated/comma-separated ``--level`` values, preserving order.

    Repeated flags accumulate rather than overwrite: ``--level L0 --level L1``
    and ``--level L0,L1`` both yield ``["L0", "L1"]``.
    """
    if not values:
        return None
    levels: list[str] = []
    for value in values:
        for part in str(value).split(","):
            part = part.strip()
            if part and part not in levels:
                levels.append(part)
    return levels or None


def _filter_by_level(items, levels) -> list[dict]:
    """Return a new list with only the requested levels; inputs unchanged."""
    if not levels:
        return list(items)
    wanted = set(levels)
    return [item for item in items if _level_of(item) in wanted]


# --- output helpers ---

def _markdown_table(headers, rows, aligns) -> str:
    """Render a Markdown table with every column padded to a uniform width."""
    widths = [
        max([len(str(header)), 3] + [len(str(row[i])) for row in rows])
        for i, header in enumerate(headers)
    ]

    def fmt(cells) -> str:
        parts = [
            str(cell).rjust(widths[i]) if aligns[i] == "right"
            else str(cell).ljust(widths[i])
            for i, cell in enumerate(cells)
        ]
        return "| " + " | ".join(parts) + " |"

    separator = [
        "-" * (width - 1) + ":" if align == "right" else ":" + "-" * (width - 1)
        for width, align in zip(widths, aligns)
    ]
    lines = [fmt(headers), "| " + " | ".join(separator) + " |"]
    lines += [fmt(row) for row in rows]
    return "\n".join(lines)


def _pct(x: float) -> str:
    return f"{x * 100:.1f}%"


def _f3(x: float) -> str:
    return f"{x:.3f}"


def _markdown_summary(report) -> str:
    counts = report["counts"]
    errors = report["soundness_errors"]
    latency = report["latency_sec"]
    total = counts["total"]
    decided = counts["verdict_true"] + counts["verdict_false"]
    precision = report.get("precision", report.get("decided_accuracy", 0.0))
    solve_rate = report.get("solve_rate", (decided / total) if total else 0.0)
    f1 = report.get("f1", 0.0)
    verif_recall = report.get("verification_recall", report.get("true_recall", 0.0))
    refut_recall = report.get("refutation_recall", report.get("false_recall", 0.0))
    abstention = report.get("abstention", report.get("unknown_rate", 0.0))

    rows = [
        ("Backend", report["backend"]),
        ("Total", total),
        ("Verified", counts["verdict_true"]),
        ("Refuted", counts["verdict_false"]),
        ("Abstained", counts["verdict_unknown"]),
        ("Solve Rate", _pct(solve_rate)),
        ("Precision", _pct(precision)),
        ("Verification Recall", _pct(verif_recall)),
        ("Refutation Recall", _pct(refut_recall)),
        ("F1", _f3(f1)),
        ("Abstention", _pct(abstention)),
        ("Median Latency (s)", f"{latency['median']:.2f}"),
        ("Total Tokens", report["total_tokens"]),
        ("Soundness (refuted->verified)", errors["false_true"]),
        ("Soundness (verified->refuted)", errors["false_false"]),
        ("Invalid Witness", errors["invalid_witness"]),
        ("Verified w/o Proof", errors["true_without_proof"]),
    ]

    def _level_stats_dict(label, stats):
        return {
            "label": label,
            "Total": stats["total"],
            "Verified": stats.get("verified", 0),
            "Refuted": stats.get("refuted", 0),
            "Abstained": stats.get("abstained", 0),
            "Solve Rate": _pct(stats.get("solve_rate", 0.0)),
            "Precision": _pct(stats.get("precision", 0.0)),
            "Verification Recall": _pct(stats.get("verification_recall", stats.get("true_recall", 0.0))),
            "Refutation Recall": _pct(stats.get("refutation_recall", stats.get("false_recall", 0.0))),
            "F1": _f3(stats.get("f1", 0.0)),
        }

    level_columns = [
        _level_stats_dict(level, stats)
        for level, stats in sorted((report.get("per_level") or {}).items())
    ]
    total_stats = {
        "total": total,
        "verified": counts["verdict_true"],
        "refuted": counts["verdict_false"],
        "abstained": counts["verdict_unknown"],
        "solve_rate": solve_rate,
        "precision": precision,
        "verification_recall": verif_recall,
        "refutation_recall": refut_recall,
        "f1": f1,
    }
    level_columns.append(_level_stats_dict("total", total_stats))

    level_metric_names = [
        "Total", "Verified", "Refuted", "Abstained",
        "Solve Rate", "Precision", "Verification Recall", "Refutation Recall", "F1",
    ]
    level_headers = ["Metric"] + [col["label"] for col in level_columns]
    level_rows = [
        [name] + [col[name] for col in level_columns]
        for name in level_metric_names
    ]
    level_aligns = ["left"] + ["right"] * len(level_columns)

    lines = [
        "# formal-equiv-bench evaluation",
        "",
        _markdown_table(["Metric", "Value"], rows, ["left", "right"]),
        "",
        "## By level",
        "",
        _markdown_table(level_headers, level_rows, level_aligns),
    ]
    return "\n".join(lines)


def _write_json(payload, out_path) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True)
    if out_path:
        path = Path(out_path)
        if path.parent and str(path.parent) not in ("", "."):
            path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text + "\n", encoding="utf-8")
    else:
        print(text)


# --- subcommands ---

def _cmd_evaluate(args) -> int:
    try:
        items = _load_items(args.dataset)
    except Exception as exc:
        print(f"error: cannot load dataset: {exc}", file=sys.stderr)
        return 2
    problems = _validate_items(items)
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 2
    try:
        scored = _merge_expected(items, args.expected)
        scored = _filter_by_level(
            scored, _normalize_levels(getattr(args, "level", None))
        )
        backend = _TimeoutBackend(_StripBackend(_load_backend(args.backend)),
                                   args.timeout)
    except Exception as exc:
        print(f"error: cannot prepare evaluation: {exc}", file=sys.stderr)
        return 2
    report = metrics.evaluate_backend(scored, backend)
    _write_json(report, args.out)
    print(_markdown_summary(report))
    return 0


def _witness_problems(items) -> list[str]:
    problems = []
    module = _import_parallel("witness")
    for item in items:
        if not isinstance(item, dict) or item.get("expected") != "FALSE":
            continue
        item_id = item.get("id", "<unknown>")
        if module is not None and hasattr(module, "validate_witness"):
            try:
                outcome = module.validate_witness(item)
            except Exception as exc:
                problems.append(f"{item_id}: witness re-validation raised {exc!r}")
                continue
            if isinstance(outcome, tuple):
                ok = bool(outcome[0]) if outcome else False
                message = str(outcome[1]) if len(outcome) > 1 else ""
            else:
                ok, message = bool(outcome), ""
            if not ok:
                problems.append(
                    f"{item_id}: witness re-validation failed"
                    + (f": {message}" if message else "")
                )
        elif not item.get("witness"):
            problems.append(f"{item_id}: refuted item has no witness")
    return problems


def _manifest_problems(items, manifest_path, dataset_path=None) -> list[str]:
    try:
        manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    except Exception as exc:
        return [f"cannot read manifest: {exc}"]
    if not isinstance(manifest, dict):
        return ["manifest: not a JSON object"]
    problems = []
    n_true = sum(1 for it in items if isinstance(it, dict)
                 and it.get("expected") == "TRUE")
    n_false = sum(1 for it in items if isinstance(it, dict)
                  and it.get("expected") == "FALSE")

    # Flat manifest shape (simple fixtures / older builds).
    for key in ("total", "count"):
        if key in manifest and manifest[key] != len(items):
            problems.append(
                f"manifest {key}={manifest[key]!r} != dataset size {len(items)}"
            )
    if "expected_true" in manifest and manifest["expected_true"] != n_true:
        problems.append("manifest expected_true mismatch")
    if "expected_false" in manifest and manifest["expected_false"] != n_false:
        problems.append("manifest expected_false mismatch")
    ids = manifest.get("ids") or manifest.get("item_ids")
    if isinstance(ids, list):
        actual = {it.get("id") for it in items if isinstance(it, dict)}
        if set(ids) != actual:
            problems.append("manifest ids mismatch dataset ids")

    # Shipped manifest shape: nested counts + per-file sha256 hashes.
    counts = manifest.get("counts")
    if isinstance(counts, dict) and dataset_path is not None:
        name = Path(dataset_path).name
        split_key = {
            "core_dev.jsonl": "dev",
            "core_test.jsonl": "test",
        }.get(name)
        if split_key and split_key in counts and counts[split_key] != len(items):
            problems.append(
                f"manifest counts.{split_key}={counts[split_key]} "
                f"!= {name} size {len(items)}"
            )
        files = manifest.get("files")
        if isinstance(files, dict) and name in files:
            try:
                actual_hash = hashlib.sha256(
                    Path(dataset_path).read_bytes()
                ).hexdigest()
            except OSError as exc:
                actual_hash = None
                problems.append(f"cannot hash {name}: {exc}")
            if actual_hash is not None and actual_hash != files[name]:
                problems.append(
                    f"manifest sha256 mismatch for {name}: "
                    "dataset changed after manifest was written"
                )
    return problems


def _cmd_validate(args) -> int:
    try:
        items = _load_items(args.dataset)
    except Exception as exc:
        print(f"problem: cannot load dataset: {exc}")
        return 1
    problems = list(_validate_items(items))
    expected_values = [
        it.get("expected") for it in items
        if isinstance(it, dict) and it.get("expected") is not None
    ]
    if expected_values:
        n_true = expected_values.count("TRUE")
        n_false = expected_values.count("FALSE")
        if n_true != n_false:
            problems.append(
                f"unbalanced dataset: verified={n_true} refuted={n_false}"
            )
    problems += _witness_problems(items)
    if args.check_leakage:
        for item in items:
            if isinstance(item, dict) and (
                item.get("expected") is not None or item.get("witness") is not None
            ):
                problems.append(
                    f"{item.get('id', '<unknown>')}: leakage: "
                    "expected/witness present (must be stripped on test splits)"
                )
    if args.manifest:
        problems += _manifest_problems(items, args.manifest, args.dataset)
    if problems:
        for problem in problems:
            print(f"problem: {problem}")
        return 1
    print(f"OK: {len(items)} items valid")
    return 0


def _cmd_baselines(args) -> int:
    try:
        items = _load_items(args.dataset)
    except Exception as exc:
        print(f"error: cannot load dataset: {exc}", file=sys.stderr)
        return 2
    problems = _validate_items(items)
    if problems:
        for problem in problems:
            print(f"error: {problem}", file=sys.stderr)
        return 2
    try:
        scored = _merge_expected(items, args.expected)
        scored = _filter_by_level(
            scored, _normalize_levels(getattr(args, "level", None))
        )
    except Exception as exc:
        print(f"error: cannot load expected sidecar: {exc}", file=sys.stderr)
        return 2
    audit = metrics.null_baseline_audit(scored)
    _write_json(audit, args.out)
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="formal-equiv-bench",
        description="Formal equivalence benchmark harness",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    evaluate = subparsers.add_parser("evaluate", help="run a backend on a dataset")
    evaluate.add_argument("--dataset", required=True)
    evaluate.add_argument(
        "--backend", default="probe", choices=sorted(_BACKEND_CLASSES)
    )
    evaluate.add_argument("--expected")
    evaluate.add_argument("--out")
    evaluate.add_argument(
        "--level", action="append", default=None, metavar="LEVEL",
        help="only score items whose first tag is LEVEL; repeatable and "
             "comma-separable (values accumulate, e.g. --level L0 --level L1)",
    )
    evaluate.add_argument("--timeout", type=float, default=None,
                          help="optional per-item wall-clock timeout in seconds")
    evaluate.set_defaults(func=_cmd_evaluate)

    validate = subparsers.add_parser("validate", help="validate a dataset file")
    validate.add_argument("--dataset", required=True)
    validate.add_argument("--manifest")
    validate.add_argument("--check-leakage", action="store_true",
                          help="fail if any item carries expected/witness")
    validate.set_defaults(func=_cmd_validate)

    baselines = subparsers.add_parser("baselines", help="run null-baseline audit")
    baselines.add_argument("--dataset", required=True)
    baselines.add_argument("--expected")
    baselines.add_argument("--out")
    baselines.add_argument(
        "--level", action="append", default=None, metavar="LEVEL",
        help="only audit items whose first tag is LEVEL; repeatable and "
             "comma-separable (values accumulate, e.g. --level L0 --level L1)",
    )
    baselines.set_defaults(func=_cmd_baselines)
    return parser


def main(argv=None) -> int:
    args = _build_parser().parse_args(argv)
    return int(args.func(args))
