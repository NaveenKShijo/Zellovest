"""Statistical priors that parameterise the synthetic seat-telemetry generator.

Public surface:

``schema``
    Pydantic models, plausibility invariants, and the bootstrap defaults.
``registry``
    The only file-reading seam, with the documented strict/non-strict matrix.
``extract``
    Offline Cloud Run job that derives a bundle from raw benchmark datasets.
"""

from zellovest_workers.ml.priors.registry import (
    DEFAULT_PRIORS_FILENAME,
    PriorBundleError,
    PriorFailure,
    clear_priors_cache,
    default_priors_path,
    load_priors,
)
from zellovest_workers.ml.priors.schema import (
    BOOTSTRAP_KIND,
    CANONICAL_DEPARTMENTS,
    PRIORS_SCHEMA_VERSION,
    CalibrationPrior,
    DecayPrior,
    DepartmentPrior,
    PricingPrior,
    PriorBundle,
    ProvenanceEntry,
    RetentionLogitPrior,
    TenureHazardPrior,
    UsagePrior,
    UtilizationPrior,
)

__all__ = [
    "BOOTSTRAP_KIND",
    "CANONICAL_DEPARTMENTS",
    "DEFAULT_PRIORS_FILENAME",
    "PRIORS_SCHEMA_VERSION",
    "CalibrationPrior",
    "DecayPrior",
    "DepartmentPrior",
    "PricingPrior",
    "PriorBundle",
    "PriorBundleError",
    "PriorFailure",
    "ProvenanceEntry",
    "RetentionLogitPrior",
    "TenureHazardPrior",
    "UsagePrior",
    "UtilizationPrior",
    "clear_priors_cache",
    "default_priors_path",
    "load_priors",
]
