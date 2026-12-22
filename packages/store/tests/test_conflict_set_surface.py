"""The run detail's retained-evidence read, against the real schema (ADR-0021 §9).

The Workbench's conflict-set surface is only as honest as the query behind it, and the
query is the part no in-memory test can check: ``research_evidence_record`` is joined to
``evaluation_run.sandbox_household_id``, the same seam the run's slot table uses, and a
join that quietly widened would put one household's contradictions under another
household's run.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_contracts.conflict_projection import conflict_sets
from mip_contracts.domain import Person
from mip_contracts.enums import (
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    EvaluationRunMode,
    PersonKind,
    ResearchClaimState,
    TaskKind,
)
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationRun,
    EvaluationSandbox,
    ResolvedRoute,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.evidence import EvidenceRecord, new_evidence_record
from mip_contracts.ids import (
    ClaimId,
    EvaluationJobId,
    EvaluationRunId,
    HouseholdId,
    ModelRef,
    PersonId,
    RunId,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_store import PostgresStore
from mip_workbench.commands import WorkbenchCommands

RESEARCH_RUN = RunId("research-conflict-pg")
PROPOSITION = "proposition-scale-at-acquisition"


def _record(household: HouseholdId, claim_id: str, claim: str, **overrides) -> EvidenceRecord:
    record = new_evidence_record(
        household_id=household,
        run_id=RESEARCH_RUN,
        claim_id=ClaimId(claim_id),
        category=ClaimCategory.career,
        claim=claim,
        source_url=f"https://example.test/{claim_id}",
        source_date=date(2026, 2, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.medium,
        candidate_slot="liquidity_event",
        attachment_reason="no_open_slot_for_category",
        recorded_at=datetime(2026, 3, 1, 12, tzinfo=UTC),
    )
    return record.model_copy(update=overrides) if overrides else record


def _run_with_sandbox(store: PostgresStore, name: str, household: HouseholdId) -> EvaluationRunId:
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject(f"{name} subject")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    run_id = EvaluationRunId(f"conflict-{name}")
    person_id = PersonId(f"person-{name}")
    store.create_household(
        household,
        f"{name} sandbox household",
        people=[
            Person(
                person_id=person_id,
                household_id=household,
                full_name="Casey Sandbox",
                kind=PersonKind.prospect,
            )
        ],
    )
    store.queue_evaluation(
        EvaluationRun(
            run_id=run_id,
            seed_revision_id=revision.revision_id,
            mode=EvaluationRunMode.full,
            snapshot=EvaluationExecutionSnapshot(
                profile="low",
                routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
                config_json="{}",
                config_hash="0" * 64,
                score_version="v1",
                code_version="test",
                schema_version="issue-250",
                cache_generation="current",
            ),
            preflight_fingerprint=f"{ord(name[0]):x}".rjust(2, "0") * 32,
        ),
        EvaluationJob(job_id=EvaluationJobId(f"job-{name}"), run_id=run_id, sequence=1),
    )
    store.attach_evaluation_sandbox(
        EvaluationSandbox(run_id=run_id, person_id=person_id, household_id=household)
    )
    return run_id


def test_run_detail_carries_only_its_own_sandbox_households_records(
    pg_store: PostgresStore,
) -> None:
    mine = HouseholdId("hh-conflict-mine")
    theirs = HouseholdId("hh-conflict-theirs")
    run_id = _run_with_sandbox(pg_store, "mine", mine)
    other_run = _run_with_sandbox(pg_store, "theirs", theirs)

    first = _record(
        mine,
        "claim-scale-15",
        "A trade profile puts the chain at 41 garages when it was acquired.",
        proposition_key=PROPOSITION,
        disputed_field="garage_count",
    )
    second = _record(
        mine,
        "claim-scale-16",
        "A retrospective puts the chain at 43 garages when it was acquired.",
        proposition_key=PROPOSITION,
        disputed_field="garage_count",
        recorded_at=datetime(2026, 3, 2, 12, tzinfo=UTC),
    )
    elsewhere = _record(
        theirs,
        "claim-elsewhere",
        "Another household's retained record, under the very same proposition key.",
        proposition_key=PROPOSITION,
    )
    for record in (first, second, elsewhere):
        pg_store.append_evidence_record(record)

    detail = pg_store.run_detail(run_id)
    assert detail is not None
    assert [record.record_id for record in detail.evidence_records] == [
        first.record_id,
        second.record_id,
    ]
    assert detail.evidence_records[0] == first, "a record must round-trip through run_detail"

    (conflict,) = conflict_sets(detail.evidence_records)
    assert conflict.proposition_key == PROPOSITION
    assert conflict.size == 2, "a shared proposition key does not join two households"
    assert conflict.disputed_fields == ("garage_count",)
    assert not conflict.is_resolved

    other_detail = pg_store.run_detail(other_run)
    assert other_detail is not None
    assert [record.record_id for record in other_detail.evidence_records] == [elsewhere.record_id]
    assert conflict_sets(other_detail.evidence_records) == ()


def test_a_run_with_no_retained_evidence_reads_back_empty(pg_store: PostgresStore) -> None:
    run_id = _run_with_sandbox(pg_store, "empty", HouseholdId("hh-conflict-empty"))
    detail = pg_store.run_detail(run_id)
    assert detail is not None
    assert detail.evidence_records == ()
