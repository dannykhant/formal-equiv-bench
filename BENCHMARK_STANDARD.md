# Benchmark Standard

This document is the normative standard for formal-equiv-bench: how
verdicts are defined, what evidence they require, how items are typed,
and how results must be reported. Pinned parameters are collected at the
end.

## 1. Three-valued verdict logic (SV-COMP style)

Following SV-COMP practice, every backend decision is **three-valued**:

- `TRUE` — the two programs are equivalent on all inputs satisfying the
  preconditions.
- `FALSE` — there exists an input satisfying the preconditions on which
  the programs observably differ.
- `UNKNOWN` — the backend makes no claim (timeout, insufficient evidence,
  or a method, such as probing, that cannot prove equivalence).

Rules:

1. `UNKNOWN` is never a soundness error, but it is not free: it lowers
   recall and is reported via `unknown_rate`.
2. A wrong decided verdict is a **soundness error** and must be counted
   separately from ordinary misses:
   - `false_true`: verdict `TRUE` where the expected verdict is `FALSE`.
   - `false_false`: verdict `FALSE` where the expected verdict is `TRUE`.
3. Soundness errors are reported even when accuracy looks good; a
   benchmark report that hides them is non-conformant.
4. Null baselines (always-TRUE, always-FALSE, syntactic-diff) must be run
   and reported alongside any real backend so that trivial strategies
   cannot masquerade as performance.

## 2. Witness and proof standards

1. Every `FALSE` verdict must be accompanied by a **witness**: a concrete
   input (satisfying the preconditions) on which the two programs produce
   observably different outputs. The harness/metrics layer re-validates
   the witness (`witness.validate_witness` on the item carrying the
   backend's witness) by re-executing the pair and comparing observables.
2. A `FALSE` verdict whose witness is missing or fails validation is an
   **`invalid_witness`** error. It still counts as a FALSE *verdict* in
   raw counts, but it does **not** count toward the `false_recall`
   numerator or toward correct decisions in `decided_accuracy`.
3. `TRUE` verdicts from proof-style backends must carry a checkable proof
   **artifact**. TRUE verdicts without one are counted as
   `true_without_proof` (alias `unsupported_true`). For probe-style
   backends this is informational (they never emit TRUE); the harness
   provides the hook at which a proof checker validates the artifact.
4. Witnesses and artifacts are evidence, not ground truth: ground truth
   is the expected verdict stored with the item (dev split) or in the
   sidecar file (test split), never the backend's own witness.

## 3. Typing, preconditions, and determinism

1. Every item declares a typed signature:
   `signature: {params: [{name, type}...], return}`. Literal input pools
   are generated per parameter type.
2. Every item carries `preconditions`; both ground-truth adjudication and
   witness validation check `dataset.preconditions_hold(item, args)`
   before executing. A witness whose inputs violate the preconditions is
   invalid.
3. Determinism: literal pools are drawn deterministically keyed by
   `sha256(id)` of the item, so re-runs and cross-machine runs exercise
   the same inputs for the same item.
4. Execution is sandboxed to the two code snippets under test: banned
   constructs (imports of OS/process modules, `eval`/`exec`, file and
   network access) are rejected by dataset validation.
5. Timeouts bound every execution: the probe backend applies a per-item
   wall-clock timeout (default 5 s per `execute_pair` call); the harness
   optionally enforces `--timeout` per item via SIGALRM, mapping expiry
   to `UNKNOWN`.

## 4. Reporting, licensing, and splits

1. **Full disclosure (ACM-style reporting).** Every evaluation report
   includes: total/expected/verdict counts, soundness errors
   (`false_true`, `false_false`, `invalid_witness`, `true_without_proof`),
   `true_recall`, `false_recall`, `unknown_rate`, `decided_accuracy`,
   median/p95 latency, total tokens, per-level (first-tag) breakdowns,
   and per-item records. Denominators of zero yield `0.0`, never NaN.
2. **Splits and leakage.** Dev items carry `expected` (and a ground-truth
   `witness` for FALSE items) inline. Test items must have both stripped;
   labels live only in the sidecar JSONL (`{id, expected, witness}`),
   merged by the harness for scoring *after* the backend runs — the
   harness strips `expected`/`witness` before calling the backend.
   `validate --check-leakage` fails any file that still carries them.
   Splits are balanced TRUE/FALSE whenever expected labels are present.
3. **Licensing.** This repo's code is MIT-licensed (© Formal Equivalence
   Benchmark Contributors). The dataset derives from OpenAI HumanEval;
   the upstream MIT notice ("Copyright (c) OpenAI") is reproduced in
   `LICENSE` alongside this repo's MIT text, and derivative items must
   keep that attribution.
4. **Reproducibility.** Reports are JSON (machine-readable) plus a
   Markdown summary; the pinned parameters below must be recorded with
   any published numbers.

## Pinned parameters

| Parameter | Value |
|---|---|
| Python | `>= 3.11` (tested with system `python3`) |
| Split seed | `20261230` |
| Probe per-item timeout | 5 s wall-clock per `execute_pair` (harness `--timeout` optional) |
| Literal pools | deterministic by `sha256(id)` |
| Balance | TRUE count == FALSE count when labels present |

## Compliance map

| Requirement | Where / how satisfied in this repo | Known limitation |
|---|---|---|
| Three-valued, SV-COMP-style verdicts | `BackendResult.verdict ∈ {TRUE, FALSE, UNKNOWN}`; `metrics.evaluate_backend` counts each (§1) | — |
| Soundness errors surfaced separately | `soundness_errors.false_true / false_false` in every report | — |
| FALSE requires a validated witness | `metrics` re-validates via `witness.validate_witness`; invalid witnesses excluded from `false_recall` (§2) | Validation strength depends on the witness module's execution semantics |
| TRUE (proof) requires an artifact | `true_without_proof` counted for all backends; harness strips labels so TRUE cannot be copied from ground truth | Artifact *checking* is a harness hook for proof backends; the probe backend never emits TRUE at all |
| Ground-truth TRUE is trustworthy | Expected labels established by adjudication + execution at dataset build time | Ground-truth TRUE is **not** proof-established; equivalence beyond tested inputs rests on adjudication |
| Typed signatures + preconditions | Item schema `signature.params[].{name,type}`, `preconditions`; `dataset.preconditions_hold` gates execution/validation (§3) | Precondition expressiveness is limited to the dataset module's checker |
| Determinism | Literal pools keyed by `sha256(id)`; split seed `20261230` pinned (§3, pins) | Backend-internal randomness (if any) is the backend's responsibility |
| Timeouts | Probe timeout 5 s per `execute_pair`; harness `--timeout` SIGALRM wrapper → `UNKNOWN` (§3) | SIGALRM enforcement is Unix/main-thread only; elsewhere the backend's own timeout applies |
| No label leakage on test splits | Held-out labels in a separate sidecar file; harness strips `expected`/`witness` before backend calls; `validate --check-leakage` (§4) | A backend could still be tuned on dev-split patterns; test-split secrecy is procedural |
| Balanced splits | `validate` fails when TRUE ≠ FALSE counts among labelled items (§4) | Balance is checked only when labels are present |
| Full-disclosure reporting | `metrics.evaluate_backend` report dict: counts, errors, recalls, unknown rate, decided accuracy, median/p95 latency, tokens, per-level, records (§4) | Token counts are whatever the backend reports; no independent metering |
| Null baselines reported | `metrics.null_baseline_audit` + `baselines` CLI (always-true/-false/syntactic, records stripped) | — |
| Licensing / attribution | `LICENSE`: repo MIT (Formal Equivalence Benchmark Contributors) + verbatim OpenAI HumanEval MIT notice (§4) | Dataset items retain upstream obligations via that notice |
| Reproducible environment | `pyproject.toml`: Python `>=3.11`, zero runtime dependencies, pytest config pinned to `src/` | Tested with system `python3`; no CI matrix in this repo |
