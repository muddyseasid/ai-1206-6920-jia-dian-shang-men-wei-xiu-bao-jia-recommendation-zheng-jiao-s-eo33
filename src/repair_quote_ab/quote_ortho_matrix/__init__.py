"""Public facade for orthogonal experiment layer arbitration and half-open UTC window validation."""

from .contracts import (
    ArbitrationDecision,
    ArbitrationInput,
    ExperimentRule,
    MatrixConflictRecord,
    TimeWindowOverlap,
)
from .service import QuoteOrthoMatrixService

__all__ = [
    "ArbitrationDecision",
    "ArbitrationInput",
    "ExperimentRule",
    "MatrixConflictRecord",
    "QuoteOrthoMatrixService",
    "TimeWindowOverlap",
]
