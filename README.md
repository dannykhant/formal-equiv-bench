# formal-equiv-bench

A standalone benchmark for deciding whether two Python code pairs are
semantically equivalent. Backends return a three-valued verdict
(`TRUE` / `FALSE` / `UNKNOWN`); FALSE verdicts must carry a validated
witness and TRUE verdicts from proof-style backends should carry a proof
artifact. See [BENCHMARK_STANDARD.md](BENCHMARK_STANDARD.md) for the full
standard and [LICENSE](LICENSE) for licensing.

## Layout

```
src/formal_equiv_bench/
  dataset.py     item loading/validation, preconditions
  witness.py     witness validation/execution (sandboxed subprocess)
  backends.py    probe / always-true / always-false / syntactic / proof backends
  metrics.py     full-disclosure scoring (soundness errors, recalls, latency)
  harness.py     CLI: evaluate / validate / baselines
  __main__.py    python -m formal_equiv_bench
data/            core_dev.jsonl (labelled), core_test.jsonl + core_test_expected.jsonl
                 (held-out; labels stripped), manifest.json (hashes, dropped/quarantined)
data/sources/    curated_pairs.jsonl (vendored raw curated input used to rebuild data/)
schema/          task.schema.json (JSON Schema for items)
tests/           pytest suite (synthetic items; no data/ files needed)
scripts/build_dataset.py   deterministic dataset construction from the vendored
                 curated snapshot (data/sources/curated_pairs.jsonl)
scripts/type_resolver.py   stdlib-only AST parameter/type inference for the builder
```

## Quickstart

Requires Python >= 3.11. The package has no runtime dependencies. The
commands below use [uv](https://docs.astral.sh/uv/); plain `pip` works too
(`pip install -e ".[test]"`).

```sh
# Run the test suite (uv provisions the environment and the test extra)
uv run --extra test pytest

# Validate structure, TRUE/FALSE balance, FALSE witnesses, and manifest hashes
uv run formal-equiv-bench validate \
  --dataset data/core_dev.jsonl --manifest data/manifest.json

# Evaluate the probe backend on the dev split
uv run formal-equiv-bench evaluate \
  --dataset data/core_dev.jsonl --backend probe --out results/probe.json

# Evaluate on the held-out test split (labels live only in the sidecar file;
# the harness strips expected/witness before calling any backend)
uv run formal-equiv-bench evaluate \
  --dataset data/core_test.jsonl --backend probe \
  --expected data/core_test_expected.jsonl --out results/probe-test.json

# Null-baseline audit (always-true / always-false / syntactic-diff)
uv run formal-equiv-bench baselines \
  --dataset data/core_dev.jsonl --out results/baselines.json

# Regenerate the dataset from the vendored curated snapshot (stdlib only;
# writes data/*.jsonl + manifest.json; add --out-dir DIR to write elsewhere)
uv run python scripts/build_dataset.py
```

`uv run formal-equiv-bench ...` uses the project's console script; after
`uv sync` or `pip install .` the `formal-equiv-bench` command is also on PATH
directly.

The released `data/*.jsonl` files are hash-pinned by `data/manifest.json`.
The builder is deterministic and was verified to regenerate them byte-for-byte
on CPython 3.11, 3.12, and 3.14. To check a rebuild without touching the
released files, run
`uv run python scripts/build_dataset.py --out-dir results/rebuild-check` and
compare the generated files with `data/`.

`evaluate` and `baselines` accept a repeatable `--level LEVEL` filter
(first tag per item; repeated and comma-separated values accumulate rather
than overwrite, e.g. `--level L0 --level L1`).
`evaluate` writes the machine-readable JSON report to `--out` (or stdout)
and prints a human-readable Markdown summary table to stdout.
Bad-schema datasets exit with code 2; `validate` exits 1 if any problem
is found.

## Verdict semantics

| Verdict | Meaning | Required evidence |
|---|---|---|
| `TRUE` | Pairs are equivalent (proof-style backends) | Proof `artifact` (counted as `true_without_proof` when absent) |
| `FALSE` | Pairs differ | Validating `witness` (re-executed; preconditions must hold) |
| `UNKNOWN` | No decision | — (never a soundness error, lowers recall) |

## Metrics glossary

- **Soundness errors**: `false_true` (TRUE on a FALSE pair) and
  `false_false` (FALSE on a TRUE pair) — the errors that matter most.
- **`invalid_witness`**: FALSE verdicts whose witness is missing or fails
  re-validation. They do not count toward `false_recall`.
- **`true_without_proof`**: TRUE verdicts with no artifact. Informational
  for probe backends (which never emit TRUE); a red flag for proof backends.
- **`true_recall` / `false_recall`**: share of expected-TRUE pairs verdicted
  TRUE / expected-FALSE pairs verdicted FALSE *with a valid witness*.
- **`unknown_rate`**: share of UNKNOWN verdicts.
- **`decided_accuracy`**: correct share among decided (non-UNKNOWN) verdicts.
- **Latency/tokens**: median and p95 of per-item `latency_sec`; total tokens.
- **`per_level`**: the above recalls/unknown rate split by first tag.

## Limitations

- The probe backend never proves equivalence: identical behavior on its
  inputs yields `UNKNOWN`, not `TRUE`. Only a proof backend with a checked
  artifact can soundly claim `TRUE`.
- Ground-truth TRUE labels are established by adjudication plus execution,
  not by formal proof (see the compliance map in BENCHMARK_STANDARD.md).
- `evaluate` strips `expected`/`witness` before calling a backend, but
  backends must still not be tuned on the test split.

## License

MIT — this repo's code is © 2026 Formal Equivalence Benchmark Contributors.
The dataset derives from OpenAI HumanEval, whose MIT attribution notice
("Copyright (c) OpenAI") is included in [LICENSE](LICENSE).
