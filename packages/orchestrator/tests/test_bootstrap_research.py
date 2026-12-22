"""Issue #369's immutable, attended, resumable first-batch lane."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from mip_contracts.bootstrap_research import BootstrapAttemptOutcome, BootstrapBatchKind
from mip_contracts.domain import Person
from mip_contracts.enums import (
    CallSite,
    IdentityStatus,
    PersonKind,
    ReviewState,
    RunOutcome,
)
from mip_contracts.errors import ConfigError
from mip_contracts.ids import Money, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchRunRecord
from mip_contracts.source_chassis import canonical_json
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.bootstrap_research import (
    _batch_checksum,
    batch_readiness,
    batch_status,
    build_selection,
    load_batch,
    plan_batch,
    run_batch,
)
from mip_orchestrator.budget import BudgetBook
from mip_orchestrator.cli.bootstrap_research import _require_local_subscription

NOW = datetime(2026, 8, 23, 20, tzinfo=UTC)


def test_bootstrap_run_requires_explicit_local_subscription_execution() -> None:
    with pytest.raises(ConfigError, match="--llm-execution local"):
        _require_local_subscription(SimpleNamespace(llm_execution=None))
    with pytest.raises(ConfigError, match="remote metered execution is refused"):
        _require_local_subscription(SimpleNamespace(llm_execution="remote"))

    _require_local_subscription(SimpleNamespace(llm_execution="local"))


def _manifest(count: int = 5):
    households = []
    for index in range(1, count + 1):
        profile = SimpleNamespace(
            source_profile_key=f"source-{index}:primary",
            person_id=f"person-{index}",
            profile_id=f"profile-{index}",
            display_name=f"Public Person {index}",
        )
        households.append(
            SimpleNamespace(
                household_id=f"household-{index}",
                seasonal_membership=False,
                new_member=index == 1,
                business_owner=index % 2 == 0,
                profiles=(profile,),
            )
        )
    return SimpleNamespace(
        review_status="approved",
        manifest_checksum="a" * 64,
        source_content_checksum="b" * 64,
        households=tuple(households),
    )


def _batch_and_store(count: int = 5):
    manifest = _manifest(count=count)
    blank = build_selection(manifest)
    selected = blank.model_copy(
        update={
            "candidates": tuple(
                row.model_copy(update={"selected": True, "selection_reason": "public pilot"})
                for row in blank.candidates
            )
        }
    )
    batch = plan_batch(
        manifest,
        selected,
        planned_by="operator@example.test",
        decision_ref="pilot-review:2026-08-23",
        size=count,
    )
    store = InMemoryStore()
    for row in batch.profiles:
        store.create_household(
            row.household_id,
            "Private label",
            people=[
                Person(
                    person_id=row.person_id,
                    household_id=row.household_id,
                    full_name="Private Name",
                    kind=PersonKind.member,
                )
            ],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=row.profile_id,
                household_id=row.household_id,
                person_id=row.person_id,
                display_name="Private Name",
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref="roster:test",
                instantiated_at=NOW,
            )
        )
    composition = SimpleNamespace(
        store=store,
        config=object(),
        llm=object(),
        gates=object(),
        budgets=object(),
    )
    return batch, store, composition


def test_pre_s2_initial_batch_checksum_rehydrates_before_execution_validation() -> None:
    batch, _store, composition = _batch_and_store()
    legacy_document = batch.model_dump(mode="json", exclude={"batch_id", "batch_checksum"})
    legacy_document.pop("reason")
    legacy_document.pop("generation")
    for profile in legacy_document["profiles"]:
        profile.pop("anchor_digest")
    checksum = hashlib.sha256(canonical_json(legacy_document).encode()).hexdigest()
    legacy_document["batch_id"] = f"bootstrap-batch-{checksum[:24]}"
    legacy_document["batch_checksum"] = checksum

    loaded = load_batch(json.dumps(legacy_document).encode())
    dispatched = False

    def dispatch(**_kwargs):
        nonlocal dispatched
        dispatched = True
        return _result(_kwargs["profile"])

    run_batch(composition, loaded, executor=dispatch)
    assert dispatched
    assert all(profile.anchor_digest is None for profile in loaded.profiles)


def test_s2_transitional_explicit_null_initial_batch_checksum_still_rehydrates() -> None:
    batch, _store, _composition = _batch_and_store()
    transitional_document = batch.model_dump(mode="json", exclude={"batch_id", "batch_checksum"})
    transitional_document.pop("reason")
    transitional_document.pop("generation")
    assert all(profile["anchor_digest"] is None for profile in transitional_document["profiles"])
    checksum = hashlib.sha256(canonical_json(transitional_document).encode()).hexdigest()
    transitional_document["batch_id"] = f"bootstrap-batch-{checksum[:24]}"
    transitional_document["batch_checksum"] = checksum

    loaded = load_batch(json.dumps(transitional_document).encode())

    assert loaded.batch_checksum == checksum
    assert all(profile.anchor_digest is None for profile in loaded.profiles)


def test_rerun_anchor_digest_mutation_remains_checksum_bound() -> None:
    initial, _store, _composition = _batch_and_store()
    rerun_profiles = tuple(
        profile.model_copy(update={"anchor_digest": f"{index:012x}"})
        for index, profile in enumerate(initial.profiles, start=1)
    )
    provisional = initial.model_copy(
        update={
            "batch_id": "bootstrap-batch-" + "0" * 24,
            "batch_checksum": "0" * 64,
            "kind": BootstrapBatchKind.rerun,
            "profiles": rerun_profiles,
        }
    )
    checksum = _batch_checksum(provisional)
    rerun = provisional.model_copy(
        update={
            "batch_id": f"bootstrap-batch-{checksum[:24]}",
            "batch_checksum": checksum,
        }
    )
    assert load_batch(rerun.model_dump_json().encode()) == rerun

    mutated_profiles = (
        rerun.profiles[0].model_copy(update={"anchor_digest": "f" * 12}),
        *rerun.profiles[1:],
    )
    mutated = rerun.model_copy(update={"profiles": mutated_profiles})
    with pytest.raises(ValueError, match="invalid bootstrap research batch"):
        load_batch(mutated.model_dump_json().encode())


def _result(profile: PersonProfile, *, cached: bool = False):
    def run(site: CallSite):
        return ResearchRunRecord(
            run_id=RunId(f"run-{profile.profile_id}-{site.value}"),
            household_id=profile.household_id,
            person_id=profile.person_id,
            profile_id=profile.profile_id,
            call_site=site,
            prompt_version="test-v1",
            identity_status=IdentityStatus.CONFIRMED,
            outcome=RunOutcome.completed,
            review_state=ReviewState.passed,
            cost=Money("0.50"),
            cache_key=f"{profile.profile_id}:{site.value}",
            completed_at=NOW - timedelta(seconds=1) if cached else NOW,
        )

    return SimpleNamespace(
        r1=run(CallSite.R1),
        r2=run(CallSite.R2),
        r1_cached=cached,
        r2_cached=cached,
        marginal_spend=Money(0) if cached else Money("1.00"),
    )


def test_selection_seals_only_opaque_ids_and_is_deterministic() -> None:
    batch, _store, _composition = _batch_and_store()
    replay, _other_store, _other_composition = _batch_and_store()

    assert batch == replay
    assert len(batch.profiles) == 5
    assert "Public Person" not in batch.model_dump_json()


@pytest.mark.parametrize("size", (0, 11))
def test_initial_batch_rejects_sizes_outside_one_through_ten(size: int) -> None:
    manifest = _manifest(count=max(size, 1))
    selection = build_selection(manifest)

    with pytest.raises(
        ValueError, match="initial bootstrap research batch size must be between 1 and 10"
    ):
        plan_batch(
            manifest,
            selection,
            planned_by="operator@example.test",
            decision_ref="tail-review:2026-09-03",
            size=size,
        )


def test_three_profile_initial_batch_plans_is_ready_and_runs() -> None:
    batch, store, composition = _batch_and_store(count=3)
    manifest = _manifest(count=3)
    receipt = SimpleNamespace(
        status="complete",
        manifest_checksum=manifest.manifest_checksum,
        source_content_checksum=manifest.source_content_checksum,
    )

    readiness = batch_readiness(store, manifest, receipt, batch)
    status = run_batch(
        composition,
        batch,
        executor=lambda *, profile, **_kwargs: _result(profile),
        now=lambda: NOW,
    )

    assert readiness.ready is True
    assert readiness.checks["batch_size_is_supported"] is True
    assert (status.completed, status.pending) == (3, 0)
    assert status.outcomes == {"confirmed": 3}
    assert status.ready_for_expansion is False


def test_legacy_rerun_size_rule_is_unchanged() -> None:
    manifest = _manifest(count=3)
    selection = build_selection(manifest)

    with pytest.raises(ValueError, match="bootstrap research batch size must be exactly 5 or 10"):
        plan_batch(
            manifest,
            selection,
            planned_by="operator@example.test",
            decision_ref="rerun-review:2026-09-03",
            size=3,
            kind=BootstrapBatchKind.rerun,
        )


def test_readiness_accepts_the_supported_ten_profile_expansion_batch() -> None:
    manifest = _manifest(count=10)
    blank = build_selection(manifest)
    selected = blank.model_copy(
        update={
            "candidates": tuple(
                row.model_copy(update={"selected": True, "selection_reason": "reviewed ramp"})
                for row in blank.candidates
            )
        }
    )
    batch = plan_batch(
        manifest,
        selected,
        planned_by="operator@example.test",
        decision_ref="ramp-review:2026-09-03",
        size=10,
    )
    store = InMemoryStore()
    for row in batch.profiles:
        store.create_household(
            row.household_id,
            "Private label",
            people=[
                Person(
                    person_id=row.person_id,
                    household_id=row.household_id,
                    full_name="Private Name",
                    kind=PersonKind.member,
                )
            ],
        )
        store.instantiate_profile(
            PersonProfile(
                profile_id=row.profile_id,
                household_id=row.household_id,
                person_id=row.person_id,
                display_name="Private Name",
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref="roster:test",
                instantiated_at=NOW,
            )
        )
    receipt = SimpleNamespace(
        status="complete",
        manifest_checksum=manifest.manifest_checksum,
        source_content_checksum=manifest.source_content_checksum,
    )

    readiness = batch_readiness(store, manifest, receipt, batch)

    assert readiness.ready is True
    assert readiness.checks["batch_size_is_supported"] is True
    assert len(batch.profiles) == 10


def test_batch_is_sequential_checkpointed_and_resumes_without_replaying_successes() -> None:
    batch, store, composition = _batch_and_store()
    calls: list[ProfileId] = []

    def execute(*, profile, **_kwargs):
        calls.append(profile.profile_id)
        return _result(profile)

    first = run_batch(
        composition,
        batch,
        max_profiles=2,
        executor=execute,
        now=lambda: NOW,
    )
    assert (first.completed, first.pending, len(calls)) == (2, 3, 2)

    final = run_batch(
        composition,
        batch,
        executor=execute,
        now=lambda: NOW,
    )
    assert (final.completed, final.pending, len(calls)) == (5, 0, 5)
    assert final.outcomes == {"confirmed": 5}
    assert final.marginal_spend == Money("5.00")
    assert final.ready_for_expansion is True
    assert len(store.bootstrap_research_attempts(batch.batch_id)) == 5


def test_failed_row_stops_the_batch_and_requires_explicit_retry() -> None:
    batch, store, composition = _batch_and_store()
    fail_profile = batch.profiles[1].profile_id
    should_fail = True

    def execute(*, profile, **_kwargs):
        nonlocal should_fail
        if profile.profile_id == fail_profile and should_fail:
            raise RuntimeError("sensitive provider detail is deliberately discarded")
        return _result(profile, cached=profile.profile_id == fail_profile)

    failed = run_batch(
        composition,
        batch,
        executor=execute,
        now=lambda: NOW,
    )
    assert failed.outcomes == {"confirmed": 1, "failed": 1}
    attempts = store.bootstrap_research_attempts(batch.batch_id)
    assert attempts[-1].result is not None
    assert attempts[-1].result.failure_type == "RuntimeError"

    unchanged = run_batch(
        composition,
        batch,
        executor=execute,
        now=lambda: NOW,
    )
    assert unchanged == failed

    should_fail = False
    resumed = run_batch(
        composition,
        batch,
        retry_failed=True,
        executor=execute,
        now=lambda: NOW,
    )
    assert resumed.outcomes == {"cached": 1, "confirmed": 4}
    retried = [
        attempt
        for attempt in store.bootstrap_research_attempts(batch.batch_id)
        if attempt.profile_id == fail_profile
    ]
    assert [attempt.attempt_number for attempt in retried] == [1, 2]
    assert retried[0].result.outcome is BootstrapAttemptOutcome.failed
    assert retried[1].result.outcome is BootstrapAttemptOutcome.cached
    assert batch_status(store, batch) == resumed


def test_resume_recovers_spend_persisted_before_the_attempt_checkpoint() -> None:
    batch, store, composition = _batch_and_store()
    first = batch.profiles[0]
    store.register_bootstrap_research_batch(batch)
    store.start_bootstrap_research_attempt(batch.batch_id, first.profile_id, started_at=NOW)

    def execute(*, profile, **_kwargs):
        result = _result(profile, cached=True)
        return SimpleNamespace(
            **{
                **result.__dict__,
                "r1": result.r1.model_copy(update={"completed_at": NOW + timedelta(seconds=1)}),
                "r2": result.r2.model_copy(update={"completed_at": NOW + timedelta(seconds=1)}),
            }
        )

    status = run_batch(
        composition,
        batch,
        max_profiles=1,
        executor=execute,
        now=lambda: NOW + timedelta(seconds=2),
    )

    assert status.outcomes == {"confirmed": 1}
    assert status.marginal_spend == Money("1.00")
    assert store.bootstrap_research_spend(since=NOW.replace(day=1, hour=0)) == {
        first.household_id: Money("1.00")
    }

    fresh_budgets = BudgetBook()
    fresh_process = SimpleNamespace(
        store=store,
        config=object(),
        llm=object(),
        gates=object(),
        budgets=fresh_budgets,
    )
    run_batch(
        fresh_process,
        batch,
        max_profiles=1,
        executor=lambda *, profile, **_kwargs: _result(profile),
        now=lambda: NOW + timedelta(seconds=3),
    )
    assert fresh_budgets.stage_spend == {"research_deep": Money("1.00")}
