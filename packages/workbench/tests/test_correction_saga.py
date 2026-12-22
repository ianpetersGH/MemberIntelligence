"""Phase 7.7 correction-saga crash, ownership, and idempotency proofs."""

from __future__ import annotations

from uuid import uuid4

import pytest

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    Disposition,
    EvaluationRunMode,
    IdentityStatus,
    RenderKind,
    ResearchClaimState,
    ResolvedBy,
    ReviewState,
    RunOutcome,
    SlotState,
    TaskKind,
)
from mip_contracts.evaluation import (
    EvaluationExecutionSnapshot,
    EvaluationJob,
    EvaluationRun,
    ResolvedRoute,
    SeedIdentity,
    unknown_evaluation_assertions,
)
from mip_contracts.ids import (
    ClaimId,
    EvaluationJobId,
    EvaluationRunId,
    FactId,
    HouseholdId,
    ModelRef,
    RenderId,
    RunId,
)
from mip_contracts.outcomes import Correction
from mip_contracts.render import RenderDoc
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing.memory_store import InMemoryStore
from mip_workbench.commands import WorkbenchCommands
from mip_workbench.learning import WorkbenchLearningService

TARGET_SLOT = "exec_or_founder_role"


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


def _evaluation_run(store: InMemoryStore, name: str, fingerprint: str) -> EvaluationRunId:
    subject_id = next(iter(store.evaluation_subjects))
    revision = next(
        revision for revision in store.seed_revisions.values() if revision.subject_id == subject_id
    )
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
    return run_id


def _fixture() -> tuple[InMemoryStore, EvaluationRunId, EvaluationRunId, str, RenderId]:
    store = InMemoryStore()
    commands = WorkbenchCommands(store=store)
    subject = commands.create_subject("correction subject")
    commands.save_revision(
        subject_id=subject.subject_id,
        identity=SeedIdentity(name="Casey", municipality="Alderbrook", age_band="adult"),
        assertions=unknown_evaluation_assertions(DEFAULT_SLOT_INVENTORY),
    )
    source = _evaluation_run(store, "source-evaluation", "1" * 64)
    other = _evaluation_run(store, "other-evaluation", "2" * 64)
    household = HouseholdId("correction-household")
    store.create_household(household, "Correction household")
    store.resolve(
        household, TARGET_SLOT, SlotState.CONFIRMED, FactId("old-fact"), ResolvedBy.research
    )
    claim_id = "source-claim"
    claim = ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=RunId("research-source"),
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim="Casey leads a company",
        source_url="https://example.test/source",
        date_status=DateStatus.undated,
        confidence=ClaimConfidence.medium,
        slot=TARGET_SLOT,
        mapped_slot=TARGET_SLOT,
    )
    research = ResearchRunRecord(
        run_id=RunId("research-source"),
        evaluation_run_id=source,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="test-v1",
        model=ModelRef("test/research"),
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        claims=[claim],
        claims_returned=1,
        claims_mapped=1,
        cache_key="correction-household|R2|test-v1|chain|current",
    )
    store.persist(research)
    other_research = research.model_copy(
        update={
            "run_id": RunId("research-other"),
            "evaluation_run_id": other,
            "cache_key": "correction-household|R2|test-v1|chain|other",
            "claims": [claim.model_copy(update={"run_id": RunId("research-other")})],
        }
    )
    store.persist(other_research)
    render_id = store.create_draft(
        RenderDoc(
            evaluation_run_id=source,
            kind=RenderKind.dossier,
            household=household,
            title="correction draft",
        )
    )
    return store, source, other, claim_id, render_id


def test_run_detail_reads_retrieval_provenance_without_a_call_site_lookup() -> None:
    store, source, _other, _claim_id, _render_id = _fixture()
    retrieval = ResearchRunRecord(
        run_id=RunId("research-retrieval"),
        evaluation_run_id=source,
        household_id=HouseholdId("correction-household"),
        call_site=CallSite.RETRIEVAL,
        prompt_version="retrieval-request-v2",
        model=None,
        gateway="parallel",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key="correction-household|RETRIEVAL|retrieval-request-v2|parallel",
    )
    store.persist(retrieval)

    detail = store.run_detail(source)

    assert detail is not None
    assert retrieval.run_id in detail.research_run_ids


class _DerivedRunService:
    def __init__(self, store: InMemoryStore, *, fail_once: BaseException | None = None) -> None:
        self.store = store
        self.fail_once = fail_once
        self.calls = 0

    def derive(self, source: EvaluationRunId, request) -> EvaluationRunId:
        self.calls += 1
        if self.fail_once is not None:
            failure, self.fail_once = self.fail_once, None
            raise failure
        detail = self.store.run_detail(source)
        assert detail is not None
        revision = self.store.seed_revision(detail.run.seed_revision_id)
        assert revision is not None
        run_id = EvaluationRunId(f"derived-{self.calls}-{uuid4()}")
        self.store.queue_evaluation(
            EvaluationRun(
                run_id=run_id,
                seed_revision_id=revision.revision_id,
                mode=EvaluationRunMode.rerender,
                snapshot=detail.run.snapshot,
                derived_from=source,
                preflight_fingerprint=f"{self.calls + 10:064x}",
                request_hash=f"{self.calls + 20:064x}",
            ),
            EvaluationJob(
                job_id=EvaluationJobId(f"job-derived-{self.calls}"), run_id=run_id, sequence=1
            ),
        )
        return run_id


def _learning(store: InMemoryStore, service: _DerivedRunService) -> WorkbenchLearningService:
    return WorkbenchLearningService(store=store, evaluation_service=service)


def _correction(render_id: RenderId, claim_id: str) -> Correction:
    return Correction(
        render_id=render_id,
        disposition=Disposition.corrected,
        claim_ref=ClaimId(claim_id),
        note="operator correction",
    )


def test_correction_refuses_claim_from_another_run() -> None:
    store, source, _other, claim_id, render_id = _fixture()
    # The same claim id is present only under the other evaluation owner in this probe.
    source_research = store.research_runs.pop(RunId("research-source"))
    store.research_runs[RunId("research-source")] = source_research.model_copy(
        update={"evaluation_run_id": EvaluationRunId("non-owner")}
    )
    learning = _learning(store, _DerivedRunService(store))
    with pytest.raises(ValueError, match="does not belong"):
        learning.correct_claim(
            source_run_id=source,
            claim_id=claim_id,
            correction=_correction(render_id, claim_id),
        )


def test_correction_refuses_render_not_owned_by_run_household() -> None:
    store, source, _other, claim_id, render_id = _fixture()
    del render_id
    foreign_household = HouseholdId("foreign-household")
    store.create_household(foreign_household, "Foreign household")
    foreign_render = store.create_draft(
        RenderDoc(
            evaluation_run_id=source,
            kind=RenderKind.dossier,
            household=foreign_household,
        )
    )
    learning = _learning(store, _DerivedRunService(store))
    with pytest.raises(ValueError, match="different households"):
        learning.correct_claim(
            source_run_id=source,
            claim_id=claim_id,
            correction=_correction(foreign_render, claim_id),
        )


def test_crash_after_intent_before_apply_is_recovered() -> None:
    store, source, _other, claim_id, render_id = _fixture()
    service = _DerivedRunService(store)
    learning = _learning(store, service)
    original = store.apply_correction_mutation
    failed = True

    def crash(intent_id: str):
        nonlocal failed
        if failed:
            failed = False
            raise RuntimeError("crash after intent")
        return original(intent_id)

    store.apply_correction_mutation = crash
    with pytest.raises(RuntimeError, match="crash after intent"):
        learning.correct_claim(
            source_run_id=source,
            claim_id=claim_id,
            correction=_correction(render_id, claim_id),
        )
    store.apply_correction_mutation = original
    recovered = learning.recover_correction_intents()
    assert len(recovered) == 1
    assert store.correction_intents_needing_recovery() == ()
    assert store.run_detail(source).corrections == tuple(recovered)


def test_crash_between_mutation_and_link_is_recovered() -> None:
    store, source, _other, claim_id, render_id = _fixture()
    service = _DerivedRunService(store, fail_once=RuntimeError("crash before link"))
    learning = _learning(store, service)
    with pytest.raises(RuntimeError, match="crash before link"):
        learning.correct_claim(
            source_run_id=source,
            claim_id=claim_id,
            correction=_correction(render_id, claim_id),
        )
    intent = next(iter(store.evaluation_correction_intents.values()))
    assert intent.state == "mutated"
    recovered = learning.recover_correction_intents()
    assert len(recovered) == 1
    assert store.correction_intents_needing_recovery() == ()
    assert len(store.run_detail(source).corrections) == 1


def test_reapplying_a_completed_intent_is_a_noop() -> None:
    store, source, _other, claim_id, render_id = _fixture()
    learning = _learning(store, _DerivedRunService(store))
    link = learning.correct_claim(
        source_run_id=source,
        claim_id=claim_id,
        correction=_correction(render_id, claim_id),
    )
    intent = next(iter(store.evaluation_correction_intents.values()))
    before = (tuple(store.evaluation_corrections), dict(store.evaluation_correction_intents))
    assert learning._apply_correction_intent(intent.intent_id) == link
    assert tuple(store.evaluation_corrections) == before[0]
    assert store.evaluation_correction_intents == before[1]


def test_cohort_creation_is_atomic_under_fault_injection() -> None:
    store, source, other, _claim_id, _render_id = _fixture()
    from mip_contracts.evaluation import EvaluationQualityCohort
    from mip_contracts.ids import EvaluationCohortId

    cohort = EvaluationQualityCohort(
        cohort_id=EvaluationCohortId("fault-cohort"), name="fault", metric_version="v1"
    )
    with pytest.raises(ValueError, match="distinct persisted runs"):
        store.create_quality_cohort(cohort, (source, other, source))
    assert store.quality_cohort(cohort.cohort_id) is None
    assert store.quality_cohort_run_ids(cohort.cohort_id) == ()


def test_cohort_with_unknown_member_run_writes_nothing() -> None:
    store, source, _other, _claim_id, _render_id = _fixture()
    from mip_contracts.evaluation import EvaluationQualityCohort
    from mip_contracts.ids import EvaluationCohortId

    cohort = EvaluationQualityCohort(
        cohort_id=EvaluationCohortId("unknown-cohort"), name="unknown", metric_version="v1"
    )
    with pytest.raises(ValueError, match="distinct persisted runs"):
        store.create_quality_cohort(cohort, (source, EvaluationRunId("missing")))
    assert store.quality_cohort(cohort.cohort_id) is None
