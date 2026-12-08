"""Public facade for shifted LogSumExp conversion uplift and empty-bucket safe statistics."""

from .contracts import (
    ConversionBucketStats,
    LogitConversionSample,
    UpliftEvalResult,
)
from .service import (
    UpliftMarginEvalService,
    decimal_logsumexp_oracle,
    shifted_logsumexp,
    shifted_softmax,
)

__all__ = [
    "ConversionBucketStats",
    "LogitConversionSample",
    "UpliftEvalResult",
    "UpliftMarginEvalService",
    "decimal_logsumexp_oracle",
    "shifted_logsumexp",
    "shifted_softmax",
]
