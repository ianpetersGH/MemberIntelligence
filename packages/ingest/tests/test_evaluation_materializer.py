from __future__ import annotations

from mip_contracts.enums import SlotState
from mip_contracts.evaluation import (
    BooleanAssertionValue,
    EvaluationAssertion,
    EvaluationSubject,
    SeedIdentity,
    SeedRevision,
    canonical_research_seed_json,
    seed_revision_content_hash,
)
from mip_contracts.ids import EvaluationRunId, EvaluationSubjectId, SeedRevisionId
from mip_contracts.research import ResearchSeed
from mip_contracts.testing.memory_store import InMemoryStore
from mip_ingest.evaluation import EvaluationSeedMaterializer


def _revision() -> SeedRevision:
    seed = ResearchSeed("Casey", None, "Alderbrook", "adult", None, ())
    identity = SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult")
    assertions = (
        EvaluationAssertion(
            slot="household_has_children",
            state=SlotState.CONFIRMED,
            value=BooleanAssertionValue(value=True),
            confidence=0.60,
        ),
    )
    return SeedRevision(
        revision_id=SeedRevisionId("seed"),
        subject_id=EvaluationSubjectId("subject"),
        version=1,
        identity=identity,
        assertions=assertions,
        research_seed=seed,
        research_seed_json=canonical_research_seed_json(seed),
        content_hash=seed_revision_content_hash(
            identity=identity, assertions=assertions, research_seed=seed
        ),
    )


def test_evaluation_materializer_makes_distinct_sandboxes_and_preserves_confidence() -> None:
    store = InMemoryStore()
    store.create_subject(
        EvaluationSubject(subject_id=EvaluationSubjectId("subject"), display_name="Casey")
    )
    revision = _revision()
    store.append_seed_revision(revision)
    materializer = EvaluationSeedMaterializer(store=store)
    low = materializer.materialize(revision, EvaluationRunId("low"))
    medium = materializer.materialize(revision, EvaluationRunId("medium"))
    assert low.household_id != medium.household_id
    assert low.person_id != medium.person_id
    assert store.slots[(low.household_id, "household_has_children")].state is SlotState.CONFIRMED
    assert store.facts_for(low.household_id)[0].confidence == 0.60
