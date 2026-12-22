"""``scoring`` — the six-dimension evidence model (Architecture B.9, #596 / #601).

The engine assesses a household on six dimensions — capacity, engagement, membership
use-case fit, regional attachment, member relationships and buying readiness — and a
dimension with no evidence is ``unknown`` or ``unavailable``, **excluded from the
opportunity mean** rather than scored as zero. Ranking therefore happens over what is
actually known, and how much that is stays visible on the
:class:`~mip_contracts.assessment.HouseholdAssessment` as ``completeness``, ``confidence``,
``assessed_weight`` and ``unavailable_share`` — never folded into the number. The legacy
``ScoreRow``'s own ``evidence_strength`` and ``completeness`` keep their MVP meaning as the
two axes the coverage panel and the digest already read.

Four properties are structural rather than remembered:

* :class:`~mip_contracts.domain.ScoreRow` has no recommended-action field (F7.5) and no
  eligibility field (F9.1), and ``extra="forbid"`` keeps both true at runtime.
* An UNKNOWN slot never reaches a score by any path. It produces an ``unknown``
  measurement, which the opportunity mean excludes. Missing data cannot read as negative
  (F4.5), and specifically cannot read as *no capacity* (#596 S01).
* **Opportunity is not readiness.** They are separate fields from separate measurements,
  and ``buying_readiness`` carries weight zero in the opportunity formula.
* The engine is pure: no clock, no I/O, no randomness. Same snapshot in, same row out,
  which is what lets ``backtest`` replay history through this code unmodified (C.8).

A detected member tie lifts one dimension; an undetected tie leaves that dimension unknown
and therefore excluded, which is neutral rather than a penalty. The F4.4 asymmetry survives
the move from a multiplicative boost to a stated weight.

The previous generation is importable unchanged as :class:`mip_scoring.legacy.ScoringEngine`
(``scoring-mvp-0.1.3``), so a before/after replay is two constructors, not a git checkout.
"""

from __future__ import annotations

from mip_contracts.config import Archetype, ScoringConfig

from . import legacy
from .archetype import candidate_vector, lookalike_norm, similarity
from .assessment import AssessmentEngine
from .engine import (
    LEGACY_MODEL_VERSION,
    MODEL_VERSION,
    TIER_ORDER,
    ScoringEngine,
    assessed_dimension_count,
    bucket,
    dimension_of,
    quadrant_for,
    route,
)
from .evidence import (
    EvidenceView,
    build_evidence,
    capacity_norm,
    completeness,
    evidence_strength,
    saturate,
)
from .legacy_measurements import build_legacy_measurements, group_by_candidate
from .params import DEFAULT_DIMENSIONS, DEFAULT_PARAMS, DimensionSpec, EngineParams
from .reasons import ReasonCodeRegistry
from .stages import score
from .versioning import (
    ASSESSMENT_ENGINE_SUBJECT_KEY,
    LEGACY_ASSESSMENT_ARTIFACT,
    SIXDIM_ASSESSMENT_ARTIFACT,
    AssessmentEngineArtifact,
    assessment_artifact,
    assessment_candidate,
    engine_for_version,
)


def archetypes(config: ScoringConfig | None = None) -> list[Archetype]:
    """The engine iterates the list already, so priors #2 and #3 are config appends (F4.3)."""
    return (config or ScoringConfig()).archetypes


__all__ = [
    "DEFAULT_DIMENSIONS",
    "DEFAULT_PARAMS",
    "LEGACY_MODEL_VERSION",
    "MODEL_VERSION",
    "TIER_ORDER",
    "DimensionSpec",
    "EngineParams",
    "AssessmentEngine",
    "AssessmentEngineArtifact",
    "EvidenceView",
    "ReasonCodeRegistry",
    "ScoringEngine",
    "ASSESSMENT_ENGINE_SUBJECT_KEY",
    "LEGACY_ASSESSMENT_ARTIFACT",
    "SIXDIM_ASSESSMENT_ARTIFACT",
    "archetypes",
    "assessment_artifact",
    "assessment_candidate",
    "assessed_dimension_count",
    "bucket",
    "build_evidence",
    "build_legacy_measurements",
    "candidate_vector",
    "capacity_norm",
    "completeness",
    "dimension_of",
    "evidence_strength",
    "engine_for_version",
    "group_by_candidate",
    "legacy",
    "lookalike_norm",
    "quadrant_for",
    "route",
    "saturate",
    "score",
    "similarity",
]
