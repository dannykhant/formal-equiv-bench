"""formal-equiv-bench: three-valued equivalence benchmark (TRUE/FALSE/UNKNOWN)."""

from formal_equiv_bench.backends import (
    AlwaysFalseBackend,
    AlwaysTrueBackend,
    Backend,
    BackendResult,
    ProbeBackend,
    ProofBackend,
    StaticProofBackend,
    SyntacticDiffBackend,
)
from formal_equiv_bench.dataset import load_items, preconditions_hold, validate_items
from formal_equiv_bench.metrics import evaluate_backend, null_baseline_audit
from formal_equiv_bench.witness import (
    execute_pair,
    observables_differ,
    validate_witness,
)

__all__ = [
    "AlwaysFalseBackend",
    "AlwaysTrueBackend",
    "Backend",
    "BackendResult",
    "ProbeBackend",
    "ProofBackend",
    "StaticProofBackend",
    "SyntacticDiffBackend",
    "evaluate_backend",
    "execute_pair",
    "load_items",
    "null_baseline_audit",
    "observables_differ",
    "preconditions_hold",
    "validate_items",
    "validate_witness",
]
