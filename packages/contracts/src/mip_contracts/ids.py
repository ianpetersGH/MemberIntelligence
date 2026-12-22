"""Identity aliases (Architecture C.1).

These are ``NewType`` over ``str`` so that a ``HouseholdId`` cannot silently be passed
where a ``PersonId`` is meant under a type checker, while staying trivially
JSON-serialisable for pydantic and the store.
"""

from __future__ import annotations

from decimal import Decimal
from typing import NewType, TypeAlias

PersonId = NewType("PersonId", str)
HouseholdId = NewType("HouseholdId", str)
ProfileId = NewType("ProfileId", str)
FactId = NewType("FactId", str)
DeedId = NewType("DeedId", str)
RunId = NewType("RunId", str)
ClaimId = NewType("ClaimId", str)
#: A repeatable research evidence record (ADR-0021). Distinct from ``FactId`` on purpose:
#: a fact resolves a canonical slot and a record never can.
EvidenceRecordId = NewType("EvidenceRecordId", str)
#: One persisted #618 feature measurement row (issue #618 S3).
FeatureMeasurementId = NewType("FeatureMeasurementId", str)
#: One append-only #618 feature admission ledger entry (issue #618 S3; state owned by S1).
FeatureAdmissionEventId = NewType("FeatureAdmissionEventId", str)
RenderId = NewType("RenderId", str)
EventId = NewType("EventId", str)
MatchId = NewType("MatchId", str)
HitId = NewType("HitId", str)
LeaseId = NewType("LeaseId", str)
AuditId = NewType("AuditId", str)
# Phase 6 IDs are deliberately distinct from ordinary orchestration ``RunId``.  A normal
# run id is stable for resume; an evaluation id is a new immutable experiment every time.
EvaluationSubjectId = NewType("EvaluationSubjectId", str)
SeedRevisionId = NewType("SeedRevisionId", str)
ExperimentId = NewType("ExperimentId", str)
EvaluationRunId = NewType("EvaluationRunId", str)
EvaluationJobId = NewType("EvaluationJobId", str)
EvaluationJobEventId = NewType("EvaluationJobEventId", str)
EvaluationStageEventId = NewType("EvaluationStageEventId", str)
EvaluationComparisonId = NewType("EvaluationComparisonId", str)
EvaluationCohortId = NewType("EvaluationCohortId", str)
RubricVersionId = NewType("RubricVersionId", str)
GoldenCaseId = NewType("GoldenCaseId", str)
FeedbackId = NewType("FeedbackId", str)
ProviderCallId = NewType("ProviderCallId", str)
# Retrieval evaluation IDs (issue #465 slice C4). Dedicated to the retrieval store
# surface — deliberately distinct from orchestration RunId and from ProviderCallId.
RetrievalBatchId = NewType("RetrievalBatchId", str)
RetrievalCallId = NewType("RetrievalCallId", str)
RetrievalCallEventId = NewType("RetrievalCallEventId", str)
RetrievalResultId = NewType("RetrievalResultId", str)
RetrievalQuarantineId = NewType("RetrievalQuarantineId", str)

#: Every cost in the system is money; the store persists it as NUMERIC (Tech §2).
Money: TypeAlias = Decimal

#: An opaque reference to a configured model, e.g. "anthropic/claude-sonnet-4".
ModelRef = NewType("ModelRef", str)

#: An opaque reference to a configured search backend, e.g. "brave", "provider_native".
SearchBackendRef = NewType("SearchBackendRef", str)

#: An opaque reference to a configured delivery channel, e.g. "email", "file".
ChannelRef = NewType("ChannelRef", str)

__all__ = [
    "AuditId",
    "EvaluationComparisonId",
    "EvaluationCohortId",
    "EvaluationJobId",
    "EvaluationJobEventId",
    "EvaluationRunId",
    "EvaluationStageEventId",
    "EvaluationSubjectId",
    "ExperimentId",
    "FeedbackId",
    "GoldenCaseId",
    "ChannelRef",
    "ClaimId",
    "EvidenceRecordId",
    "DeedId",
    "EventId",
    "FactId",
    "HitId",
    "HouseholdId",
    "LeaseId",
    "MatchId",
    "ModelRef",
    "Money",
    "PersonId",
    "ProfileId",
    "ProviderCallId",
    "RenderId",
    "RetrievalBatchId",
    "RetrievalCallEventId",
    "RetrievalCallId",
    "RetrievalQuarantineId",
    "RetrievalResultId",
    "RunId",
    "RubricVersionId",
    "SeedRevisionId",
    "SearchBackendRef",
]
