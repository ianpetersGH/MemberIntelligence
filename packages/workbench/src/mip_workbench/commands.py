"""Workbench-owned immutable subject/seed commands."""

from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

from mip_contracts.evaluation import (
    EvaluationAssertion,
    EvaluationExperiment,
    EvaluationSubject,
    SeedIdentity,
    SeedRevision,
    canonical_research_seed_json,
    seed_revision_content_hash,
    validate_evaluation_assertions,
)
from mip_contracts.ids import EvaluationSubjectId, ExperimentId, SeedRevisionId
from mip_contracts.research import ResearchSeed
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec


def _now() -> datetime:
    return datetime.now(tz=UTC)


class WorkbenchCommands:
    """Creates revisions only; editing is always a new version, never an update."""

    def __init__(
        self,
        *,
        store: object,
        inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
    ) -> None:
        self.store = store
        self.inventory = inventory

    def for_store(self, store: object) -> WorkbenchCommands:
        return WorkbenchCommands(store=store, inventory=self.inventory)

    def create_subject(self, display_name: str) -> EvaluationSubject:
        subject = EvaluationSubject(
            subject_id=EvaluationSubjectId(str(uuid4())),
            display_name=display_name,
            created_at=_now(),
        )
        self.store.create_subject(subject)  # type: ignore[attr-defined]
        return subject

    def save_revision(
        self,
        *,
        subject_id: EvaluationSubjectId,
        identity: SeedIdentity,
        assertions: tuple[EvaluationAssertion, ...],
        candidate_effect_id: str | None = None,
        created_by: str = "operator",
    ) -> SeedRevision:
        version = self.store.next_seed_revision_version(subject_id)  # type: ignore[attr-defined]
        prior = self.store.seed_revisions_for_subject(subject_id)  # type: ignore[attr-defined]
        validate_evaluation_assertions(assertions, self.inventory)
        if candidate_effect_id is not None and not candidate_effect_id.strip():
            raise ValueError("candidate effect ID cannot be blank")
        seed = ResearchSeed(
            name=identity.name,
            spouse_name=identity.spouse_name,
            municipality=identity.municipality,
            age_band=identity.age_band,
            occupation_hint=identity.occupation_hint,
            disambiguators=identity.disambiguators,
            street_address=identity.street_address,
        )
        seed_json = canonical_research_seed_json(seed)
        revision = SeedRevision(
            revision_id=SeedRevisionId(str(uuid4())),
            subject_id=subject_id,
            version=version,
            identity=identity,
            assertions=assertions,
            research_seed=seed,
            research_seed_json=seed_json,
            content_hash=seed_revision_content_hash(
                identity=identity,
                assertions=assertions,
                research_seed=seed,
                candidate_effect_id=candidate_effect_id,
            ),
            candidate_effect_id=candidate_effect_id,
            supersedes_seed_revision_id=prior[-1].revision_id if prior else None,
            created_at=_now(),
            created_by=created_by,
        )
        # Candidate-bound revisions are revalidated by the store in the same
        # transaction/critical section as the append. A separate preflight here
        # would leave an authorization race between validation and seed creation.
        self.store.append_seed_revision(revision)  # type: ignore[attr-defined]
        return revision

    def create_experiment(
        self,
        *,
        subject_id: EvaluationSubjectId,
        title: str,
        hypothesis: str = "",
        notes: str = "",
        comparison_controls: tuple[str, ...] = (),
    ) -> EvaluationExperiment:
        experiment = EvaluationExperiment(
            experiment_id=ExperimentId(str(uuid4())),
            subject_id=subject_id,
            title=title,
            hypothesis=hypothesis,
            notes=notes,
            comparison_controls=comparison_controls,
            created_at=_now(),
        )
        self.store.create_experiment(experiment)  # type: ignore[attr-defined]
        return experiment


__all__ = ["WorkbenchCommands"]
