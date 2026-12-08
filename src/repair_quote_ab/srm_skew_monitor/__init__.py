"""Public facade for SRM chi-squared monitoring and single-pass Welford rework variance tracking."""

from .contracts import (
    SrmReport,
    TrafficCountBucket,
    VariantResidual,
    WelfordSeriesReport,
)
from .service import SrmSkewMonitorService, WelfordAccumulator, chi2_survival_pvalue

__all__ = [
    "SrmReport",
    "SrmSkewMonitorService",
    "TrafficCountBucket",
    "VariantResidual",
    "WelfordAccumulator",
    "WelfordSeriesReport",
    "chi2_survival_pvalue",
]
