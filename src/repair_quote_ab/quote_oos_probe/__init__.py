"""Public facade for OOD repair fault diagnosis, free-energy scoring, and ECE calibration."""

from .contracts import (
    CalibrationReport,
    CalibrationSample,
    OosDiagnosis,
    OosPolicy,
    OosProbeInput,
)
from .service import QuoteOosProbeService, compute_ece, helmholtz_free_energy

__all__ = [
    "CalibrationReport",
    "CalibrationSample",
    "OosDiagnosis",
    "OosPolicy",
    "OosProbeInput",
    "QuoteOosProbeService",
    "compute_ece",
    "helmholtz_free_energy",
]
