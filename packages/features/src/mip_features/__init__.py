"""Named-feature machinery: assembly, one-event credit, admission, and ablation.

Builders consume already-grounded contract inputs and emit named feature measurements.
"""

from .ablation import AblationReport, ablate
from .admission import AdmissionResult, admitted_measurements, sync_registry_admissions
from .builder import (
    BuilderInputs,
    DimensionMeasurement,
    FeatureBuilder,
    InstitutionCharacteristicsSource,
    MeasurementSet,
    Uncertainty,
)
from .connections import ConnectionBuilder
from .dedup import SharedEvent, assign_events, shared_events
from .education import EducationBuilder
from .engagement import EngagementBuilder, EngagementEventContract
from .family import FamilyBuilder
from .financial import (
    AFFILIATED_ENTITY_SCALE,
    FINANCIAL_BUILDERS,
    FINANCIAL_FEATURE_KEYS,
    OWNED_PROPERTY_ASSESSED_VALUE,
    PERSONAL_CAPACITY_ESTIMATE,
    FinancialBuilder,
)
from .life_stage import (
    LIFE_STAGE_CONTEXT,
    AgeObservation,
    LifeStageBuilder,
    age_observation_from_band,
    age_observation_from_verified_birth_date,
    age_observations_from_records,
)
from .regional import RegionalBuilder

#: The complete production builder registry.  Keep this as one tuple: the composition
#: root loads it by entry point, and the feature stage is the sole place that executes it.
DEFAULT_BUILDERS = (
    FinancialBuilder(),
    FamilyBuilder(),
    LifeStageBuilder(),
    EducationBuilder(),
    ConnectionBuilder(),
    RegionalBuilder(),
    EngagementBuilder(),
)

__all__ = [
    "AblationReport",
    "AFFILIATED_ENTITY_SCALE",
    "AdmissionResult",
    "BuilderInputs",
    "DEFAULT_BUILDERS",
    "DimensionMeasurement",
    "EngagementBuilder",
    "EngagementEventContract",
    "AgeObservation",
    "FINANCIAL_FEATURE_KEYS",
    "FINANCIAL_BUILDERS",
    "FeatureBuilder",
    "FinancialBuilder",
    "InstitutionCharacteristicsSource",
    "LIFE_STAGE_CONTEXT",
    "LifeStageBuilder",
    "MeasurementSet",
    "OWNED_PROPERTY_ASSESSED_VALUE",
    "PERSONAL_CAPACITY_ESTIMATE",
    "SharedEvent",
    "Uncertainty",
    "ablate",
    "age_observation_from_band",
    "age_observation_from_verified_birth_date",
    "age_observations_from_records",
    "admitted_measurements",
    "assign_events",
    "shared_events",
    "sync_registry_admissions",
]
