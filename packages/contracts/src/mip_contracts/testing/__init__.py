"""``contracts.testing`` — fakes, golden fixtures and conformance suites.

This subpackage is the reason sixteen agents can build simultaneously: every dependency
arrives here as a fake plus fixtures, and every interface arrives with a suite both sides
pass before they ever meet (Architecture F.2).

Nothing here is imported by production code paths.
"""

from __future__ import annotations

from . import conformance
from .fakes import (
    FakeAssembler,
    FakeBudgetLease,
    FakeConnector,
    FakeDelivery,
    FakeEntityResolution,
    FakeEntryDetector,
    FakeGates,
    FakeGraph,
    FakeIngestSource,
    FakeLease,
    FakeLLMService,
    FakeRawArtifactSink,
    FakeResearchConnector,
    FakeResearchService,
    FakeRetrievalProvider,
    FakeScoringEngine,
    FakeStageFn,
    RaisingNotInMVP,
)
from .golden import (
    ADVERSARIAL_RESEARCH_RUNS,
    GOLDEN,
    GOLDEN_MANUAL_SEED,
    GOLDEN_R1_RUNS,
    GOLDEN_RESEARCH_RUNS,
    GOLDEN_RESEARCH_SEED,
    GOLDEN_SNAPSHOTS,
    PASS_LINKEDIN_SOURCE,
    GoldenResearchRun,
    unknown_slots,
)
from .memory_store import InMemoryStore
from .prediction_fixtures import (
    EXPECTED_BEHAVIORAL_BASELINE_ORDER,
    EXPECTED_CONVERTED_TOP_K_YIELD,
    EXPECTED_EXCLUSION_COUNTS,
    EXPECTED_READINESS_SEPARATION,
    EXPECTED_USEFUL_TOP_K_YIELD,
    REFERENCE_HOLDOUT_ORIGIN_AT,
    REFERENCE_REGIME_BOUNDARY_AT,
    REFERENCE_SPLIT_AT,
    REFERENCE_SPLIT_GAP_DAYS,
    MutationResult,
    Mutator,
    RawFixturePayload,
    adversarial_mutations,
    raw_fitted_without_evaluation,
    reference_discovery_cohort,
    reference_inquiry_cohort,
    reference_rankings,
    reference_time_split,
)
from .retrieval_store import InMemoryRetrievalStore

__all__ = [
    "ADVERSARIAL_RESEARCH_RUNS",
    "GOLDEN",
    "GOLDEN_MANUAL_SEED",
    "GOLDEN_R1_RUNS",
    "GOLDEN_RESEARCH_RUNS",
    "GOLDEN_RESEARCH_SEED",
    "GOLDEN_SNAPSHOTS",
    "PASS_LINKEDIN_SOURCE",
    "FakeAssembler",
    "FakeBudgetLease",
    "FakeConnector",
    "FakeDelivery",
    "FakeEntityResolution",
    "FakeEntryDetector",
    "FakeGates",
    "FakeGraph",
    "FakeIngestSource",
    "FakeLLMService",
    "FakeLease",
    "FakeResearchConnector",
    "FakeResearchService",
    "FakeRetrievalProvider",
    "FakeRawArtifactSink",
    "FakeScoringEngine",
    "FakeStageFn",
    "GoldenResearchRun",
    "InMemoryStore",
    "InMemoryRetrievalStore",
    "RaisingNotInMVP",
    "EXPECTED_BEHAVIORAL_BASELINE_ORDER",
    "EXPECTED_CONVERTED_TOP_K_YIELD",
    "EXPECTED_EXCLUSION_COUNTS",
    "EXPECTED_READINESS_SEPARATION",
    "EXPECTED_USEFUL_TOP_K_YIELD",
    "Mutator",
    "MutationResult",
    "RawFixturePayload",
    "REFERENCE_HOLDOUT_ORIGIN_AT",
    "REFERENCE_REGIME_BOUNDARY_AT",
    "REFERENCE_SPLIT_AT",
    "REFERENCE_SPLIT_GAP_DAYS",
    "adversarial_mutations",
    "conformance",
    "reference_discovery_cohort",
    "reference_inquiry_cohort",
    "reference_rankings",
    "reference_time_split",
    "raw_fitted_without_evaluation",
    "unknown_slots",
]
