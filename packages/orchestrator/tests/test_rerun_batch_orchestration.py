"""Slice S2.3: Rerun batch planning, locking, anchor state validation, and execution."""

from __future__ import annotations

import concurrent.futures
import copy
import hashlib
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from mip_contracts.bootstrap_research import (
    BootstrapAttemptOutcome,
    BootstrapBatchKind,
    RerunReason,
)
from mip_contracts.domain import Person, ResearchFlags
from mip_contracts.enums import (
    CallSite,
    IdentityStatus,
    PersonKind,
    ReviewState,
    RunOutcome,
    TaskKind,
)
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
    ProfileSupersession,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.research_anchor import (
    AnchorClass,
    AnchorOrigin,
    ResearchAnchor,
    anchor_digest,
    effective_anchors,
)
from mip_contracts.source_chassis import canonical_json
from mip_contracts.testing import FakeLLMService
from mip_contracts.testing.golden import GOLDEN_R1_RUNS, GOLDEN_RESEARCH_RUNS
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.bootstrap_research import (
    plan_rerun_batch,
    run_batch,
)
from mip_orchestrator.budget import BudgetBook


def _now() -> datetime:
    return datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC)


def _setup_parked_profile(
    store: InMemoryStore,
    *,
    household_id: str = "hh-parked-1",
    person_id: str = "person-1",
    profile_id: str = "prof-parked-1",
    display_name: str = "Jordan Parked",
    posture: ProfileResearchPosture = ProfileResearchPosture.ambiguous,
    r2_status: IdentityStatus = IdentityStatus.AMBIGUOUS,
    last_attempt_at: datetime | None = None,
    with_new_anchor: bool = True,
    anchor_value: str = "Brackett, NY",
    anchor_class: AnchorClass = AnchorClass.municipality,
) -> PersonProfile:
    hh = HouseholdId(household_id)
    p = PersonId(person_id)
    prof = ProfileId(profile_id)

    store.create_household(
        hh,
        "Jordan Household",
        people=[
            Person(
                person_id=p,
                household_id=hh,
                full_name=display_name,
                kind=PersonKind.member,
            )
        ],
    )
    store.instantiate_profile(
        PersonProfile(
            profile_id=prof,
            household_id=hh,
            person_id=p,
            display_name=display_name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="test-setup",
            instantiated_at=_now() - timedelta(days=30),
        )
    )

    attempt_time = last_attempt_at or (_now() - timedelta(days=5))
    store.record_profile_research_posture(
        str(prof),
        posture,
        attempted_at=attempt_time,
        next_refresh_due_at=attempt_time + timedelta(days=180),
    )

    # Prior R1 and R2 runs
    cands = ["Candidate 1", "Candidate 2"] if r2_status is IdentityStatus.AMBIGUOUS else []
    r1_run = ResearchRunRecord(
        run_id=RunId(f"run-r1-{profile_id}"),
        household_id=hh,
        call_site=CallSite.R1,
        identity_status=r2_status,
        ambiguous_candidates=cands,
        prompt_version="12-v2.2",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"{hh}|{prof}|R1",
        claims=(),
        searches_used=1,
        tokens_in=100,
        tokens_out=100,
        cost=Decimal("0.05"),
        completed_at=attempt_time,
        profile_id=prof,
        person_id=p,
    )
    store.persist(r1_run)

    r2_run = ResearchRunRecord(
        run_id=RunId(f"run-r2-{profile_id}"),
        household_id=hh,
        call_site=CallSite.R2,
        identity_status=r2_status,
        ambiguous_candidates=cands,
        prompt_version="12-v2.2",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"{hh}|{prof}|R2",
        claims=(),
        searches_used=2,
        tokens_in=200,
        tokens_out=200,
        cost=Decimal("0.10"),
        completed_at=attempt_time,
        profile_id=prof,
        person_id=p,
    )
    store.persist(r2_run)

    if with_new_anchor:
        store.append_research_anchor(
            ResearchAnchor(
                household_id=hh,
                person_id=p,
                profile_id=prof,
                anchor_class=anchor_class,
                anchor_value=anchor_value,
                origin=AnchorOrigin.operator,
                origin_ref="ref-operator-hint",
                recorded_by="operator@example.test",
                recorded_at=attempt_time + timedelta(days=1),
            )
        )

    return store.profile(prof)  # type: ignore[return-value]


# --- 1. plan_rerun_batch Refusal Guards & Reachability --------------------


def test_plan_rerun_batch_refuses_empty_and_oversized() -> None:
    store = InMemoryStore()
    with pytest.raises(ValueError, match="rerun batch size must be between 1 and 50"):
        plan_rerun_batch(store, [], planned_by="op", decision_ref="ref")

    too_many = [f"prof-{i}" for i in range(51)]
    with pytest.raises(ValueError, match="rerun batch size must be between 1 and 50"):
        plan_rerun_batch(store, too_many, planned_by="op", decision_ref="ref")


def test_plan_rerun_batch_refuses_duplicates_and_empty_operator() -> None:
    store = InMemoryStore()
    with pytest.raises(ValueError, match="duplicate profiles"):
        plan_rerun_batch(store, ["prof-1", "prof-1"], planned_by="op", decision_ref="ref")

    with pytest.raises(ValueError, match="requires operator and decision reference"):
        plan_rerun_batch(store, ["prof-1"], planned_by="   ", decision_ref="ref")

    with pytest.raises(ValueError, match="requires operator and decision reference"):
        plan_rerun_batch(store, ["prof-1"], planned_by="op", decision_ref="  ")


def test_plan_rerun_batch_refuses_nonexistent_and_superseded_profiles() -> None:
    store = InMemoryStore()
    with pytest.raises(ValueError, match="does not exist"):
        plan_rerun_batch(store, ["prof-missing"], planned_by="op", decision_ref="ref")

    prof = _setup_parked_profile(store, profile_id="prof-sup-1")
    successor = _setup_parked_profile(
        store, household_id="hh-sup-2", person_id="p-sup-2", profile_id="prof-sup-2"
    )
    store.supersede_profile(
        ProfileSupersession(
            superseded_profile_id=prof.profile_id,
            successor_profile_id=successor.profile_id,
            repair_kind="merge",
            operator="op",
            reason="test supersession",
            disposition_ref="ref",
            repaired_at=_now(),
        )
    )

    with pytest.raises(ValueError, match="superseded"):
        plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")


def test_plan_rerun_batch_refuses_confirmed_or_unparked_profiles() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(
        store, profile_id="prof-conf-1", posture=ProfileResearchPosture.confirmed
    )
    with pytest.raises(ValueError, match="must be ambiguous or thin"):
        plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")


def test_plan_rerun_batch_refuses_profiles_with_confirmed_latest_r2() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(
        store, profile_id="prof-r2conf", r2_status=IdentityStatus.CONFIRMED
    )
    with pytest.raises(ValueError, match="latest R2 run is not AMBIGUOUS or NOT_FOUND"):
        plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")


def test_plan_rerun_batch_refuses_profiles_without_new_anchor() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(store, profile_id="prof-no-anchor", with_new_anchor=False)
    with pytest.raises(ValueError, match="has no effective anchors"):
        plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")

    # Anchor recorded BEFORE last attempt
    store.append_research_anchor(
        ResearchAnchor(
            household_id=prof.household_id,
            person_id=prof.person_id,
            profile_id=prof.profile_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Brackett, NY",
            origin=AnchorOrigin.operator,
            origin_ref="ref-old",
            recorded_by="op",
            recorded_at=prof.last_research_attempt_at - timedelta(days=1),  # type: ignore[operator]
        )
    )
    with pytest.raises(ValueError, match="has no effective anchor recorded after last attempt"):
        plan_rerun_batch(
            store,
            [prof.profile_id],
            planned_by="op",
            decision_ref="ref",
            reason=RerunReason.new_anchor,
        )
    # The typed public contract must remain safe for an unvalidated library caller too:
    # a raw string must be normalized before the new-anchor guard is chosen.
    with pytest.raises(ValueError, match="has no effective anchor recorded after last attempt"):
        plan_rerun_batch(
            store,
            [prof.profile_id],
            planned_by="op",
            decision_ref="ref",
            reason="new_anchor",  # type: ignore[arg-type]
        )


def test_deliberate_rerun_without_a_new_anchor_is_durable_and_idempotent() -> None:
    store = InMemoryStore()
    profile = _setup_parked_profile(store, profile_id="prof-deliberate", with_new_anchor=False)
    # The profile still has an effective anchor, but it predates the last attempt.
    store.append_research_anchor(
        ResearchAnchor(
            household_id=profile.household_id,
            person_id=profile.person_id,
            profile_id=profile.profile_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Brackett, NY",
            origin=AnchorOrigin.operator,
            origin_ref="ref-old",
            recorded_by="op",
            recorded_at=profile.last_research_attempt_at - timedelta(days=1),  # type: ignore[operator]
        )
    )
    first = plan_rerun_batch(
        store,
        [profile.profile_id],
        planned_by="op",
        decision_ref="decision:deliberate",
        reason=RerunReason.deliberate,
    )
    replay = plan_rerun_batch(
        store,
        [profile.profile_id],
        planned_by="op",
        decision_ref="decision:deliberate",
        reason=RerunReason.deliberate,
    )
    assert replay.batch_id == first.batch_id
    assert first.reason is RerunReason.deliberate
    assert first.generation == 0

    composition = SimpleNamespace(
        store=store, config=SimpleNamespace(), llm=None, gates=None, budgets=BudgetBook()
    )
    calls: list[ProfileId] = []

    def executor(**kwargs):
        calls.append(kwargs["profile"].profile_id)
        r1 = store.latest_profile_run(profile.profile_id, CallSite.R1)
        r2 = store.latest_profile_run(profile.profile_id, CallSite.R2)
        assert r1 is not None and r2 is not None
        return SimpleNamespace(
            r1=r1,
            r2=r2,
            r1_cached=False,
            r2_cached=False,
            marginal_spend=Money(0),
        )

    run_batch(composition, first, executor=executor)
    run_batch(composition, replay, executor=executor)
    assert calls == [profile.profile_id]

    next_generation = plan_rerun_batch(
        store,
        [profile.profile_id],
        planned_by="op",
        decision_ref="decision:deliberate",
        reason=RerunReason.deliberate,
        generation=1,
    )
    assert next_generation.batch_id != first.batch_id
    run_batch(composition, next_generation, executor=executor)
    assert calls == [profile.profile_id, profile.profile_id]


@pytest.mark.parametrize("reason", [RerunReason.freshness, RerunReason.material_change])
def test_non_anchor_rerun_reasons_waive_only_the_new_anchor_requirement(
    reason: RerunReason,
) -> None:
    store = InMemoryStore()
    profile = _setup_parked_profile(store, profile_id=f"prof-{reason.value}", with_new_anchor=False)
    store.append_research_anchor(
        ResearchAnchor(
            household_id=profile.household_id,
            person_id=profile.person_id,
            profile_id=profile.profile_id,
            anchor_class=AnchorClass.municipality,
            anchor_value="Brackett, NY",
            origin=AnchorOrigin.operator,
            origin_ref="ref-old",
            recorded_by="op",
            recorded_at=profile.last_research_attempt_at - timedelta(days=1),  # type: ignore[operator]
        )
    )
    batch = plan_rerun_batch(
        store,
        [profile.profile_id],
        planned_by="op",
        decision_ref=f"decision:{reason.value}",
        reason=reason,
    )
    assert batch.reason is reason


def test_plan_rerun_batch_refuses_in_flight_attempt() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(store, profile_id="prof-inflight")

    # Create dummy batch and start attempt with no result
    dummy_batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")
    store.register_bootstrap_research_batch(dummy_batch)
    store.start_bootstrap_research_attempt(dummy_batch.batch_id, prof.profile_id, started_at=_now())

    # Now attempting to plan another batch with this profile must refuse
    with pytest.raises(ValueError, match="in-flight bootstrap research attempt"):
        plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")


# --- 2. plan_rerun_batch Success & Checksum Seals -------------------------


def test_plan_rerun_batch_produces_deterministic_sealed_batch() -> None:
    store = InMemoryStore()
    p1 = _setup_parked_profile(store, household_id="hh-1", person_id="p-1", profile_id="prof-1")
    p2 = _setup_parked_profile(store, household_id="hh-2", person_id="p-2", profile_id="prof-2")

    batch = plan_rerun_batch(
        store,
        [p1.profile_id, p2.profile_id],
        planned_by="operator@example.test",
        decision_ref="ref-429-test",
    )

    assert batch.kind is BootstrapBatchKind.rerun
    assert len(batch.profiles) == 2
    assert batch.profiles[0].profile_id == p1.profile_id
    assert batch.profiles[1].profile_id == p2.profile_id

    # Checksums
    sorted_ids = sorted([str(p1.profile_id), str(p2.profile_id)])
    assert (
        batch.source_manifest_checksum
        == hashlib.sha256(canonical_json(sorted_ids).encode()).hexdigest()
    )

    d1 = anchor_digest(effective_anchors(store.research_anchors_for_profile(p1.profile_id)))
    d2 = anchor_digest(effective_anchors(store.research_anchors_for_profile(p2.profile_id)))
    assert batch.profiles[0].anchor_digest == d1
    assert batch.profiles[1].anchor_digest == d2
    sorted_pairs = sorted([(str(p1.profile_id), d1), (str(p2.profile_id), d2)])
    assert (
        batch.source_content_checksum
        == hashlib.sha256(canonical_json(sorted_pairs).encode()).hexdigest()
    )


# --- 3. Batch Locking & Re-entrancy ---------------------------------------


def test_batch_lock_is_reentrant_and_blocks_concurrent_execution() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(store, profile_id="prof-lock-test")
    batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")

    # 1. Re-entrancy within same thread
    with store.lock_bootstrap_batch(batch.batch_id), store.lock_bootstrap_batch(batch.batch_id):
        pass  # Does not deadlock

    # 2. Transaction rollback does not corrupt locks
    with store.identity_transaction(), store.lock_bootstrap_batch(batch.batch_id):
        pass

    # 3. Blocks concurrent thread
    acquired = []
    barrier = concurrent.futures.ThreadPoolExecutor(max_workers=2)

    def worker(name: str) -> None:
        with store.lock_bootstrap_batch(batch.batch_id):
            acquired.append((name, _now()))

    with store.lock_bootstrap_batch(batch.batch_id):
        future = barrier.submit(worker, "thread-2")
        # Ensure thread-2 is blocked while lock is held
        assert len(acquired) == 0

    future.result(timeout=2.0)
    assert len(acquired) == 1
    assert acquired[0][0] == "thread-2"
    barrier.shutdown()


# --- 4. Anchor State Changed Guard ---------------------------------------


def test_run_batch_refuses_when_anchor_state_changed_after_planning() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(store, profile_id="prof-anchor-chg")
    batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")

    # Now append another anchor for prof after planning
    store.append_research_anchor(
        ResearchAnchor(
            household_id=prof.household_id,
            person_id=prof.person_id,
            profile_id=prof.profile_id,
            anchor_class=AnchorClass.occupation_hint,
            anchor_value="Software Engineer",
            origin=AnchorOrigin.operator,
            origin_ref="ref-late-hint",
            recorded_by="op",
            recorded_at=_now(),
        )
    )

    composition = SimpleNamespace(
        store=store,
        config=SimpleNamespace(),
        llm=None,
        gates=None,
        budgets=BudgetBook(),
    )

    # The whole batch is refused before an attempt is created or any spend can occur.
    with pytest.raises(ValueError, match=f"anchor state changed.*{prof.profile_id}"):
        run_batch(
            composition,
            batch,
        )

    assert store.bootstrap_research_attempts(batch.batch_id) == ()

    # A freshly planned batch carries a different source_content_checksum
    fresh_batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")
    assert fresh_batch.source_content_checksum != batch.source_content_checksum


def test_run_batch_marks_only_profile_that_changes_between_attempts() -> None:
    store = InMemoryStore()
    p1 = _setup_parked_profile(
        store, household_id="hh-mid-1", person_id="p-mid-1", profile_id="prof-mid-1"
    )
    p2 = _setup_parked_profile(
        store, household_id="hh-mid-2", person_id="p-mid-2", profile_id="prof-mid-2"
    )
    batch = plan_rerun_batch(
        store,
        [p1.profile_id, p2.profile_id],
        planned_by="op",
        decision_ref="ref-mid-batch",
    )
    composition = SimpleNamespace(
        store=store,
        config=SimpleNamespace(),
        llm=None,
        gates=None,
        budgets=BudgetBook(),
    )

    def executor(**kwargs):
        profile = kwargs["profile"]
        assert profile.profile_id == p1.profile_id
        store.append_research_anchor(
            ResearchAnchor(
                household_id=p2.household_id,
                person_id=p2.person_id,
                profile_id=p2.profile_id,
                anchor_class=AnchorClass.occupation_hint,
                anchor_value="Software Engineer",
                origin=AnchorOrigin.operator,
                origin_ref="ref-mid-change",
                recorded_by="op",
                recorded_at=_now(),
            )
        )
        prior_r1 = store.latest_profile_run(p1.profile_id, CallSite.R1)
        prior_r2 = store.latest_profile_run(p1.profile_id, CallSite.R2)
        assert prior_r1 is not None and prior_r2 is not None
        return SimpleNamespace(
            r1=prior_r1.model_copy(
                update={
                    "run_id": RunId("run-mid-new-r1"),
                    "identity_status": IdentityStatus.CONFIRMED,
                    "review_state": ReviewState.passed,
                    "review_reasons": (),
                    "completed_at": _now(),
                }
            ),
            r2=prior_r2.model_copy(
                update={
                    "run_id": RunId("run-mid-new-r2"),
                    "identity_status": IdentityStatus.CONFIRMED,
                    "review_state": ReviewState.passed,
                    "review_reasons": (),
                    "completed_at": _now(),
                }
            ),
            r1_cached=False,
            r2_cached=False,
            marginal_spend=Money("0.20"),
        )

    status = run_batch(
        composition,
        batch,
        executor=executor,
    )

    attempts = store.bootstrap_research_attempts(batch.batch_id)
    assert len(attempts) == 2
    assert attempts[0].profile_id == p1.profile_id
    assert attempts[0].result is not None
    assert attempts[0].result.outcome is BootstrapAttemptOutcome.confirmed
    assert attempts[1].profile_id == p2.profile_id
    assert attempts[1].result is not None
    assert attempts[1].result.failure_type == "anchor_state_changed"
    assert status.outcomes == {"confirmed": 1, "failed": 1}


def test_run_batch_rechecks_sealed_anchors_inside_the_paid_executor() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(store, profile_id="prof-paid-boundary")
    batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")
    llm = FakeLLMService()
    composition = SimpleNamespace(
        store=store,
        config=SimpleNamespace(),
        llm=llm,
        gates=None,
        budgets=BudgetBook(),
    )

    from mip_research.bootstrap_batch import run_bootstrap_profile

    def mutate_after_batch_check(**kwargs):
        store.append_research_anchor(
            ResearchAnchor(
                household_id=prof.household_id,
                person_id=prof.person_id,
                profile_id=prof.profile_id,
                anchor_class=AnchorClass.occupation_hint,
                anchor_value="Software Engineer",
                origin=AnchorOrigin.operator,
                origin_ref="ref-raced-hint",
                recorded_by="op",
                recorded_at=_now(),
            )
        )
        return run_bootstrap_profile(**kwargs)

    status = run_batch(
        composition,
        batch,
        executor=mutate_after_batch_check,
    )

    (attempt,) = store.bootstrap_research_attempts(batch.batch_id)
    assert attempt.result is not None
    assert attempt.result.failure_type == "anchor_state_changed"
    assert status.outcomes == {"failed": 1}
    assert llm.calls == []


# --- 5. run_bootstrap_profile Resumes & Lineage ---------------------------


def test_run_bootstrap_profile_confirmed_resume_clears_refresh_and_records_lineage() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(store, profile_id="prof-resume-conf")
    store.set_research_flags(
        prof.household_id,
        ResearchFlags(research_blocked_ambiguous=True, last_run_id=RunId("run-parked")),
    )
    facts_before = len(store.facts_for(prof.household_id))
    evidence_before = len(store.evidence_records_for(prof.household_id))

    from mip_research import mvp_research_config
    from mip_research.bootstrap_batch import run_bootstrap_profile

    config = mvp_research_config()
    llm = FakeLLMService(
        responses={
            TaskKind.research_r1: copy.deepcopy(GOLDEN_R1_RUNS["r1_substantial"].payload),
            TaskKind.research_r2: copy.deepcopy(
                GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload
            ),
        }
    )

    class FakeGates:
        def review_research(self, run, _seed):
            return SimpleNamespace(
                passed=True, reasons=(), state=ReviewState.passed, quarantines=()
            )

        def review_render(self, *args, **kwargs):
            return SimpleNamespace(passed=True, advisory=())

    budgets = BudgetBook()
    result = run_bootstrap_profile(
        store=store,
        config=config,
        llm=llm,
        gates=FakeGates(),
        budgets=budgets,
        profile=prof,
        now=_now(),
    )

    assert result.r2.identity_status is IdentityStatus.CONFIRMED
    assert result.r2.parent_run_id == RunId("run-r2-prof-resume-conf")
    assert result.r1.parent_run_id == RunId("run-r1-prof-resume-conf")
    assert "|profile:prof-resume-conf|anchors:" in result.r1.cache_key
    assert "|profile:prof-resume-conf|anchors:" in result.r2.cache_key

    # Posture updated to confirmed, next_refresh_due_at cleared to None
    updated_prof = store.profile(prof.profile_id)
    assert updated_prof is not None
    assert updated_prof.research_posture is ProfileResearchPosture.confirmed
    assert updated_prof.next_refresh_due_at is None
    assert (
        len(store.facts_for(prof.household_id)) > facts_before
        or len(store.evidence_records_for(prof.household_id)) > evidence_before
    )
    assert store.snapshot(prof.household_id).research.research_blocked_ambiguous is False


def test_run_bootstrap_profile_ambiguous_resume_advances_refresh_180_days() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(store, profile_id="prof-resume-amb")

    from mip_research import mvp_research_config
    from mip_research.bootstrap_batch import run_bootstrap_profile

    config = mvp_research_config()
    llm = FakeLLMService(
        responses={
            TaskKind.research_r1: copy.deepcopy(GOLDEN_R1_RUNS["r1_ambiguous"].payload),
            TaskKind.research_r2: copy.deepcopy(
                GOLDEN_RESEARCH_RUNS["ambiguous_common_name"].payload
            ),
        }
    )
    facts_before = dict(store.facts)
    slots_before = dict(store.slots)
    evidence_before = store.evidence_records_for(prof.household_id)

    result = run_bootstrap_profile(
        store=store,
        config=config,
        llm=llm,
        gates=SimpleNamespace(
            review_research=lambda *a: SimpleNamespace(
                passed=True, reasons=(), state=ReviewState.passed, quarantines=()
            ),
            review_render=lambda *a, **kw: SimpleNamespace(passed=True, advisory=()),
        ),
        budgets=BudgetBook(),
        profile=prof,
        now=_now(),
    )

    # Posture stays ambiguous, next_refresh_due_at moves 180 days out
    updated_prof = store.profile(prof.profile_id)
    assert updated_prof is not None
    assert updated_prof.research_posture is ProfileResearchPosture.ambiguous
    assert updated_prof.next_refresh_due_at is not None
    assert updated_prof.next_refresh_due_at.date() == (_now() + timedelta(days=180)).date()
    assert result.r2.identity_status is IdentityStatus.AMBIGUOUS
    assert result.r2.ambiguous_candidates
    assert not result.r2.claims
    assert store.facts == facts_before
    assert store.slots == slots_before
    assert store.evidence_records_for(prof.household_id) == evidence_before


def test_run_due_profile_refreshes_picks_up_anchors() -> None:
    store = InMemoryStore()
    prof = _setup_parked_profile(
        store,
        profile_id="prof-due-anchor",
        last_attempt_at=_now() - timedelta(days=200),
        anchor_value="Cooperstown, NY",
    )
    store.record_profile_research_posture(
        str(prof.profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=_now() - timedelta(days=200),
        next_refresh_due_at=_now() - timedelta(days=1),  # DUE NOW!
    )

    from mip_research import mvp_research_config
    from mip_research.stages import run_due_profile_refreshes

    config = mvp_research_config()
    seen_seeds = []

    class CapturingPass:
        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs
            self.last_cache_hit = False

        def research(self, seed, call_site, ttl_window):
            seen_seeds.append(seed)
            return ResearchRunRecord(
                run_id=RunId("run-due-1"),
                household_id=prof.household_id,
                call_site=call_site,
                identity_status=IdentityStatus.CONFIRMED,
                prompt_version="12-v2.2",
                outcome=RunOutcome.completed,
                review_state=ReviewState.passed,
                cache_key=f"{prof.household_id}|{prof.profile_id}|{call_site.value}",
                claims=(),
                searches_used=1,
                tokens_in=10,
                tokens_out=10,
                cost=Decimal("0.01"),
                completed_at=_now(),
                profile_id=prof.profile_id,
                person_id=prof.person_id,
            )

    import mip_research.stages as stages_module

    orig_pass = stages_module.ResearchPass
    stages_module.ResearchPass = CapturingPass  # type: ignore[misc]
    try:
        budgets = BudgetBook()
        report = run_due_profile_refreshes(
            store=store,
            config=config,
            llm=object(),
            gates=object(),
            budgets=budgets,
            now=_now(),
        )
        assert len(report.attempts) == 1
        assert len(seen_seeds) >= 1
        assert seen_seeds[0].municipality == "Cooperstown, NY"
    finally:
        stages_module.ResearchPass = orig_pass
