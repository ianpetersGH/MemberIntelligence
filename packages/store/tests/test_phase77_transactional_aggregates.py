"""Phase 7.7 store parity, exact feedback targets, and adversarial ownership tests."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    EvaluationRunMode,
    FeedbackLabel,
    FeedbackScope,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
    TaskKind,
)
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationQualityCohort,
    EvaluationRun,
    FeedbackRecord,
    ResolvedRoute,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import (
    ClaimId,
    EvaluationCohortId,
    EvaluationJobId,
    EvaluationRunId,
    FeedbackId,
    ModelRef,
    RunId,
)
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench.commands import WorkbenchCommands


def _snapshot() -> EvaluationExecutionSnapshot:
    return EvaluationExecutionSnapshot(
        profile="low",
        routes=(ResolvedRoute(task=TaskKind.research_r1, chain=(ModelRef("test/r1"),)),),
        config_json="{}",
        config_hash="0" * 64,
        score_version="v1",
        code_version="test",
        schema_version="phase7.7",
        cache_generation="current",
    )


def _memory_eval_store() -> tuple[InMemoryStore, EvaluationRunId, EvaluationRunId]:
    store = InMemoryStore()
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("feedback subject")
    revision = commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(store.inventory),
    )
    run_ids = []
    for name, fingerprint in (("feedback-source", "1" * 64), ("feedback-other", "2" * 64)):
        run_id = EvaluationRunId(name)
        store.queue_evaluation(
            EvaluationRun(
                run_id=run_id,
                seed_revision_id=revision.revision_id,
                mode=EvaluationRunMode.full,
                snapshot=_snapshot(),
                preflight_fingerprint=fingerprint,
            ),
            EvaluationJob(job_id=EvaluationJobId(f"job-{name}"), run_id=run_id, sequence=1),
        )
        run_ids.append(run_id)
    return store, run_ids[0], run_ids[1]


def _feedback(*, scope: FeedbackScope, run_id=None, comparison_id=None, claim_id=None, stage=None):
    return FeedbackRecord(
        feedback_id=FeedbackId(f"feedback-{scope.value}"),
        scope=scope,
        label=FeedbackLabel.accurate,
        rubric_version="phase7.7-v1",
        run_id=run_id,
        comparison_id=comparison_id,
        claim_id=claim_id,
        stage=stage,
    )


def test_each_scope_rejects_fields_of_other_scopes() -> None:
    run_id = EvaluationRunId("run")
    comparison_id = "comparison"
    cases = (
        (FeedbackScope.comparison, {"comparison_id": comparison_id, "run_id": run_id}),
        (FeedbackScope.run, {"run_id": run_id, "comparison_id": comparison_id}),
        (FeedbackScope.claim, {"run_id": run_id, "claim_id": "claim", "stage": "stage"}),
        (FeedbackScope.stage, {"run_id": run_id, "stage": "stage", "claim_id": "claim"}),
        (FeedbackScope.section, {"run_id": run_id, "stage": "stage"}),
    )
    for scope, fields in cases:
        with pytest.raises((ValidationError, ValueError)):
            _feedback(scope=scope, **fields)

    with pytest.raises(ValidationError):
        FeedbackRecord(
            feedback_id=FeedbackId("feedback-forged"),
            scope=FeedbackScope.run,
            label=FeedbackLabel.accurate,
            rubric_version="phase7.7-v1",
            run_id=run_id,
            forged_field="not accepted",
        )


def test_comparison_scope_requires_comparison_id_and_no_run_id() -> None:
    with pytest.raises(ValueError, match="comparison feedback"):
        _feedback(scope=FeedbackScope.comparison)
    with pytest.raises(ValueError, match="comparison feedback"):
        _feedback(
            scope=FeedbackScope.comparison,
            comparison_id="comparison",
            run_id=EvaluationRunId("forbidden-run"),
        )


def _persist_claim_owned_by_other(store: InMemoryStore, other: EvaluationRunId) -> str:
    claim_id = "foreign-claim"
    claim = ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=RunId("foreign-research"),
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim="foreign claim",
        source_url="https://example.test/foreign",
        date_status=DateStatus.undated,
        confidence=ClaimConfidence.medium,
        slot="exec_or_founder_role",
        mapped_slot="exec_or_founder_role",
    )
    store.persist(
        ResearchRunRecord(
            run_id=RunId("foreign-research"),
            evaluation_run_id=other,
            household_id="foreign-household",
            call_site=CallSite.R2,
            prompt_version="test-v1",
            model=ModelRef("test/research"),
            identity_status=IdentityStatus.CONFIRMED,
            outcome=RunOutcome.completed,
            claims=[claim],
            claims_returned=1,
            claims_mapped=1,
            cache_key="foreign-household|R2|test-v1|foreign",
        )
    )
    return claim_id


@pytest.mark.parametrize(
    "store_kind", ("memory", pytest.param("postgres", marks=pytest.mark.postgres))
)
def test_feedback_for_claim_not_in_run_is_refused_by_both_stores(
    store_kind: str, request, tmp_path
) -> None:
    if store_kind == "memory":
        store, source, other = _memory_eval_store()
        claim_id = _persist_claim_owned_by_other(store, other)
    else:
        pg_store = request.getfixturevalue("pg_store")
        from test_evaluation_modes import _scenario

        details = _scenario(pg_store, tmp_path)
        source = details[EvaluationRunMode.full].run.run_id
        claim_id = str(details[EvaluationRunMode.replicate].research_claims[0]["claim_id"])
        store = pg_store
    with pytest.raises(ValueError, match="claim target does not belong"):
        store.append_feedback(
            _feedback(scope=FeedbackScope.claim, run_id=source, claim_id=claim_id)
        )
    assert store.run_detail(source) is not None


@pytest.mark.parametrize(
    "store_kind", ("memory", pytest.param("postgres", marks=pytest.mark.postgres))
)
def test_store_conformance_keeps_cohort_validation_atomic(store_kind: str, request) -> None:
    if store_kind == "memory":
        store, source, _other = _memory_eval_store()
    else:
        store = request.getfixturevalue("pg_store")
        commands = WorkbenchCommands(store=store)
        subject = commands.create_subject("cohort subject")
        revision = commands.save_revision(
            subject_id=subject.subject_id,
            identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
            assertions=unknown_evaluation_assertions(store.inventory),
        )
        source = EvaluationRunId("cohort-source")
        store.queue_evaluation(
            EvaluationRun(
                run_id=source,
                seed_revision_id=revision.revision_id,
                mode=EvaluationRunMode.full,
                snapshot=_snapshot(),
                preflight_fingerprint="6" * 64,
            ),
            EvaluationJob(job_id=EvaluationJobId("job-cohort-source"), run_id=source, sequence=1),
        )
    cohort = EvaluationQualityCohort(
        cohort_id=EvaluationCohortId("atomic-cohort"), name="atomic", metric_version="v1"
    )
    with pytest.raises(ValueError, match="persisted runs"):
        store.create_quality_cohort(cohort, (source, EvaluationRunId("missing")))
    assert store.quality_cohort(cohort.cohort_id) is None
    assert store.quality_cohort_run_ids(cohort.cohort_id) == ()
