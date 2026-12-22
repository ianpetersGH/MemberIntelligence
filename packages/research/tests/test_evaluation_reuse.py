from __future__ import annotations

import pytest

from mip_contracts.domain import Person, ResearchFlags
from mip_contracts.enums import PersonKind, RunOutcome
from mip_contracts.ids import EvaluationRunId, HouseholdId, PersonId, RunId
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_contracts.testing.memory_store import InMemoryStore
from mip_research import EvaluationResearchReuser


@pytest.mark.parametrize(
    ("fixture", "outcome", "ambiguous", "exhausted"),
    [
        ("ambiguous_common_name", RunOutcome.completed, True, False),
        ("not_found_private", RunOutcome.completed, False, False),
        ("refused_policy", RunOutcome.refused, False, True),
        ("refused_policy", RunOutcome.exhausted, False, True),
    ],
)
def test_reused_ambiguous_not_found_refused_and_exhausted_outcomes_keep_their_meaning(
    fixture: str,
    outcome: RunOutcome,
    ambiguous: bool,
    exhausted: bool,
) -> None:
    store = InMemoryStore()
    source_household = HouseholdId(f"source-{outcome.value}-{fixture}")
    target_household = HouseholdId(f"target-{outcome.value}-{fixture}")
    source_person = PersonId(f"source-person-{outcome.value}-{fixture}")
    target_person = PersonId(f"target-person-{outcome.value}-{fixture}")
    for household, person in (
        (source_household, source_person),
        (target_household, target_person),
    ):
        store.create_household(
            household,
            "isolated reuse fixture",
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name="Casey",
                    kind=PersonKind.candidate,
                )
            ],
        )
    source_run_id = RunId(f"source-run-{outcome.value}-{fixture}")
    source = GOLDEN_RESEARCH_RUNS[fixture].record.model_copy(
        update={
            "run_id": source_run_id,
            "household_id": source_household,
            "outcome": outcome,
            "claims": [],
            "claims_returned": 0,
            "claims_mapped": 0,
            "cache_key": f"reuse-source:{outcome.value}:{fixture}",
        }
    )
    store.persist(source)
    store.set_research_flags(
        source_household,
        ResearchFlags(
            research_blocked_ambiguous=ambiguous,
            research_exhausted=exhausted,
            last_run_id=source_run_id,
        ),
    )
    copied, _cost = EvaluationResearchReuser(store).reuse(
        source_household=source_household,
        source_research_run_ids=(source_run_id,),
        target_run_id=EvaluationRunId(f"target-evaluation-{outcome.value}-{fixture}"),
        target_household=target_household,
        target_person=target_person,
    )
    reused = store.get_run(copied[0])
    flags = store.snapshot(target_household).research
    assert reused is not None and reused.outcome is outcome
    assert reused.identity_status is source.identity_status
    assert flags.research_blocked_ambiguous is ambiguous
    assert flags.research_exhausted is exhausted
    assert flags.last_run_id == reused.run_id
