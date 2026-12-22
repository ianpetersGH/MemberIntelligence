"""Evaluation sandbox materialization owned by ingest (Phase 6.1).

The workbench supplies an immutable revision; this adapter writes a *new* identity spine
for each run through the same store APIs used by ordinary ingest.  It never promotes a
sandbox row into production and never derives an ID from the seed revision.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from mip_contracts.domain import NewFact, Person
from mip_contracts.enums import DateStatus, PersonKind, ResolvedBy, SlotState, SourceKind
from mip_contracts.evaluation import EvaluationSandbox, SeedRevision
from mip_contracts.ids import EvaluationRunId, HouseholdId, PersonId


def _now() -> datetime:
    return datetime.now(tz=UTC)


class EvaluationSeedMaterializer:
    """Create run-scoped identities and preserve assertion confidence in provenance."""

    def __init__(self, *, store: Any) -> None:
        self.store = store

    def materialize(self, revision: SeedRevision, run: EvaluationRunId) -> EvaluationSandbox:
        # Random per materialization rather than a seed-derived ID is the isolation rule.
        household_id = HouseholdId(f"eval-hh-{uuid4()}")
        person_id = PersonId(f"eval-person-{uuid4()}")
        applicable = {assertion.slot for assertion in revision.assertions if assertion.applicable}
        person = Person(
            person_id=person_id,
            household_id=household_id,
            full_name=revision.identity.name,
            kind=PersonKind.candidate,
            age_band=revision.identity.age_band,
        )
        self.store.create_household(
            household_id,
            f"Evaluation sandbox — {revision.identity.name}",
            people=[person],
            applicable=applicable,
            municipality=revision.identity.municipality,
        )
        for assertion in revision.assertions:
            if not assertion.applicable:
                continue
            fact_ref = None
            if assertion.state is not SlotState.UNKNOWN:
                fact_ref = self.store.append(
                    NewFact(
                        person_id=person_id,
                        household_id=household_id,
                        category=f"evaluation.seed.{assertion.slot}",
                        source_kind=SourceKind.operator_seed,
                        body={
                            "value": (
                                assertion.value.model_dump(mode="json")
                                if assertion.value is not None
                                else None
                            ),
                            "provenance": {
                                **assertion.provenance.model_dump(mode="json"),
                                "confidence": assertion.confidence,
                                "seed_revision_id": str(revision.revision_id),
                            },
                        },
                        confidence=assertion.confidence,
                        # This is an operator assertion made at materialization time, not an
                        # undated public source.  Giving it its explicit assertion date keeps
                        # the operator's 0.60 provenance intact (the public-undated cap is a
                        # different rail).
                        source_date=_now().date(),
                        date_status=DateStatus.dated,
                        created_by="ingest:evaluation_materializer",
                    )
                )
            self.store.resolve(
                household_id,
                assertion.slot,
                assertion.state,
                fact_ref,
                ResolvedBy.deterministic,
            )
        return EvaluationSandbox(
            run_id=run,
            person_id=person_id,
            household_id=household_id,
            materialized_at=_now(),
        )


__all__ = ["EvaluationSeedMaterializer"]
