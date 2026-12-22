"""Hand review-policy evidence to the shared #622 adoption lifecycle."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

from mip_contracts.adoption import (
    AdoptionCandidate,
    CandidateQualification,
    CandidateSubjectKind,
    ReleaseClass,
    build_adoption_candidate,
)
from mip_contracts.enums import TaskKind
from mip_contracts.errors import GateInfrastructureFailure
from mip_contracts.render_review import ReviewAttempt
from mip_contracts.research import ResearchRunRecord
from mip_contracts.testing import InMemoryStore

from .adoption_service import AdoptionService
from .entrypoints import load_entrypoint


class ReviewAcceptanceResultLike(Protocol):
    policy_key: str
    primary_metric: str
    content_checksum: str

    @property
    def deterministic_qualified(self) -> bool: ...


@dataclass(frozen=True)
class ProductionResearchHoldObservation:
    """Artifacts emitted by the real research gate -> durable pending path."""

    persisted_run: ResearchRunRecord
    attempts: tuple[ReviewAttempt, ...]
    dispatched_models: tuple[str, ...]


class _AttemptRecordingGate:
    """Observe S4's real exception attempts while preserving its production behavior."""

    def __init__(self, gates: Any) -> None:
        self._gates = gates
        self.attempts: tuple[ReviewAttempt, ...] = ()

    def review_research(self, run: ResearchRunRecord, claims: Any = None) -> Any:
        try:
            return self._gates.review_research(run, claims)
        except GateInfrastructureFailure as exc:
            self.attempts = tuple(getattr(exc, "attempts", ()))
            raise


def run_production_research_hold(
    run: ResearchRunRecord,
    gates: Any,
    llm: Any,
    *,
    research_pass_entrypoint: str = "mip_research.service:ResearchPass",
) -> ProductionResearchHoldObservation:
    """Exercise S4's routed reviewer and persisted hold using a conformance store."""

    store = InMemoryStore()
    store.persist(run)
    recording_gate = _AttemptRecordingGate(gates)
    research_pass_type = load_entrypoint(research_pass_entrypoint)
    service = research_pass_type(
        household=run.household_id,
        store=store,
        llm=None,
        gates=recording_gate,
        config=gates.config,
    )
    persisted = service.apply_persisted_run(run.run_id)
    dispatched_models = tuple(
        str(model) for task, model in getattr(llm, "calls", ()) if task is TaskKind.research_review
    )
    return ProductionResearchHoldObservation(
        persisted_run=persisted,
        attempts=recording_gate.attempts,
        dispatched_models=dispatched_models,
    )


def as_adoption_candidate(result: ReviewAcceptanceResultLike) -> AdoptionCandidate:
    """Package an immutable suite result; do not manufacture an adoption decision."""

    task, separator, reviewer = result.policy_key.partition(":")
    if not separator or not task or not reviewer:
        raise ValueError("review acceptance policy_key must be '<task>:<reviewer>'")
    if result.primary_metric != "caught_factual_defects":
        raise ValueError("review-policy primary metric must be caught_factual_defects")
    return build_adoption_candidate(
        subject_kind=CandidateSubjectKind.review_policy,
        subject_key=result.policy_key,
        release_class=ReleaseClass.research_review_route,
        qualification=(
            CandidateQualification.qualified
            if result.deterministic_qualified
            else CandidateQualification.experimental
        ),
        payload_ref=result.content_checksum,
        submitted_by="#619",
        supersedes=None,
        created_at=datetime.now(UTC),
    )


def submit(
    result: ReviewAcceptanceResultLike,
    service: AdoptionService,
) -> AdoptionCandidate:
    """Submit through the single-writer service; evaluation/decision stay service-owned."""

    return service.submit(as_adoption_candidate(result))


__all__ = [
    "ProductionResearchHoldObservation",
    "ReviewAcceptanceResultLike",
    "as_adoption_candidate",
    "run_production_research_hold",
    "submit",
]
