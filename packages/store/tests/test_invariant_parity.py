"""The invariant suite, run against **both** implementations.

This is the MVP step-1 acceptance criterion in executable form: the suite passes
*identically* against Postgres and ``InMemoryStore``. Parametrising over the two factories
in one module — rather than testing them in separate files — is what makes a divergence
show up as a failing pair rather than as a green run in the package nobody looked at.

Postgres cases skip when no DSN is configured; ``test_ci_runs_the_postgres_leg`` fails if
CI ever loses it, so "skipped" can never quietly become the permanent state of the
Postgres half.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from datetime import date

import pytest

from mip_contracts.confidence import undated_confidence_cap
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    RenderKind,
    RenderStatus,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
)
from mip_contracts.errors import IllegalRenderTransition
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.render import ALERT_BANNER, RenderDoc, RenderLine, RenderSection
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.store import ALERT_CODE_GATE_ACTOR
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import (
    RESEARCH_RELATIONSHIP_CHECKS,
    STORE_INVARIANT_CHECKS,
    StoreFactory,
)
from mip_contracts.testing.conformance.store import (
    check_slot_correction_preserves_sticky_research_contributed as check_slot_correction,
)
from mip_gates import check_alert_render
from mip_research.mapper import plan_mapping
from mip_research.routing import mvp_research_config
from mip_research.transaction import research_transaction


def _map_corroborated_undated_claim(store: object, household: HouseholdId) -> object:
    """Use the production mapper transaction so both stores protect the elevated value."""
    store.create_household(household, "Phase 4 follow-up household")  # type: ignore[attr-defined]
    run_id = RunId(f"run-{household}")
    claim = ResearchClaim(
        claim_id=ClaimId(f"claim-{household}"),
        run_id=run_id,
        category=ClaimCategory.capacity,
        state=ResearchClaimState.CONFIRMED,
        claim="Built and sold a public software business.",
        source_url="https://www.sec.gov/Archives/edgar/data/1/2.htm",
        source_date=None,
        date_status=DateStatus.undated,
        confidence=ClaimConfidence.high,
        slot="capacity_band",
        corroborating_models=2,
    )
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v1.1",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"phase4-followup-{household}",
        claims=[claim],
        claims_returned=1,
    )
    store.persist(run)  # type: ignore[attr-defined]
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(household),  # type: ignore[attr-defined]
        facts=store.facts_for(household),  # type: ignore[attr-defined]
        config=mvp_research_config(),
    )
    with research_transaction(store):
        plan.commit(store)
    return store.facts_for(household)[0]  # type: ignore[attr-defined]


@pytest.mark.parametrize("check", STORE_INVARIANT_CHECKS, ids=lambda c: c.__name__)
def test_in_memory_store_invariant(check: Callable[[StoreFactory], None]) -> None:
    check(InMemoryStore)


@pytest.mark.parametrize("check", STORE_INVARIANT_CHECKS, ids=lambda c: c.__name__)
def test_postgres_store_invariant(
    check: Callable[[StoreFactory], None],
    pg_factory: StoreFactory,
    phase88_pg_factory: StoreFactory,
    relationship_pg_factory: StoreFactory,
) -> None:
    """The same suite, the same checks, the real database.

    If this ever passes where the in-memory case fails (or the reverse), the fake has
    stopped being a safe thing for other agents to build against — which is the whole
    reason the fake exists (Architecture E.3).
    """
    if check.__name__ == "check_phase88_feed_and_smtp_evidence_is_append_only_and_idempotent":
        check(phase88_pg_factory)
    elif check in RESEARCH_RELATIONSHIP_CHECKS:
        # ADR-0020 OP7: the research half of ``family_relationship_fact`` has its own
        # NOLOGIN writer role, so these run as a principal that holds it. That the runtime
        # ``operator`` principal cannot is the rail, not an inconvenience.
        check(relationship_pg_factory)
    else:
        check(pg_factory)


def test_every_check_is_named_once() -> None:
    """Both legs are parametrised by the same tuple, so a check added to the suite reaches
    Postgres and the fake or neither. Duplicate names would silently collapse a pair."""
    names = [check.__name__ for check in STORE_INVARIANT_CHECKS]
    assert len(names) == len(set(names))
    assert "check_unknown_is_the_default" in names, (
        "the UNKNOWN-default test rides in CI forever (Tech §1 testing row, F2.6)"
    )


def test_slot_correction_preserves_sticky_research_contributed() -> None:
    """Frozen Phase 4.0 AC name; the shared check also runs on the Postgres leg above."""
    check_slot_correction(InMemoryStore)


def test_corroboration_confidence_lift_never_defeats_the_undated_cap() -> None:
    """F3.18 is a store boundary, including the mapper's panel-confidence lift."""
    fact = _map_corroborated_undated_claim(InMemoryStore(), HouseholdId("hh-undated-memory"))
    assert fact.confidence == undated_confidence_cap(fact.category)


def test_corroboration_confidence_lift_never_defeats_the_undated_cap_in_postgres(
    pg_factory: StoreFactory,
) -> None:
    """The same mapper transaction must be capped by the Postgres writer in CI."""
    fact = _map_corroborated_undated_claim(pg_factory(), HouseholdId("hh-undated-postgres"))
    assert fact.confidence == undated_confidence_cap(fact.category)


def _persist_truncation_explanation(store: object, household: HouseholdId) -> None:
    store.create_household(household, "Phase 7.19 bounds household")  # type: ignore[attr-defined]
    run = ResearchRunRecord(
        run_id=RunId(f"run-{household}"),
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v1.1",
        identity_status=IdentityStatus.NOT_FOUND,
        outcome=RunOutcome.truncated,
        truncation_axis="token",
        truncation_mode="overran_bound",
        cache_key=f"phase719-{household}",
    )
    store.persist(run)  # type: ignore[attr-defined]
    loaded = store.lookup(run.cache_key)  # type: ignore[attr-defined]
    assert loaded is not None
    assert (loaded.truncation_axis, loaded.truncation_mode) == ("token", "overran_bound")


def test_truncation_explanation_round_trips_in_memory() -> None:
    _persist_truncation_explanation(InMemoryStore(), HouseholdId("hh-bounds-memory"))


def test_truncation_explanation_round_trips_in_postgres(pg_factory: StoreFactory) -> None:
    _persist_truncation_explanation(pg_factory(), HouseholdId("hh-bounds-postgres"))


def _persist_research_source_title(store: object, household: HouseholdId) -> None:
    store.create_household(household, "Research source title household")  # type: ignore[attr-defined]
    run_id = RunId(f"run-{household}")
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v2.4",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key=f"source-title-{household}",
        claims=[
            ResearchClaim(
                claim_id=ClaimId(f"claim-{household}"),
                run_id=run_id,
                category=ClaimCategory.capacity,
                state=ResearchClaimState.CONFIRMED,
                claim="A synthetic capacity event is on record.",
                source_url="https://records.example.test/source",
                source_title="Authoritative synthetic source title",
                source_date=date(2026, 8, 19),
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
                slot="capacity_band",
            )
        ],
        claims_returned=1,
    )
    store.persist(run)  # type: ignore[attr-defined]

    loaded = store.lookup(run.cache_key)  # type: ignore[attr-defined]
    assert loaded is not None
    assert loaded.claims[0].source_title == "Authoritative synthetic source title"


def test_research_source_title_round_trips_in_memory() -> None:
    _persist_research_source_title(InMemoryStore(), HouseholdId("hh-title-memory"))


def test_research_source_title_round_trips_in_postgres(pg_factory: StoreFactory) -> None:
    _persist_research_source_title(pg_factory(), HouseholdId("hh-title-postgres"))


def _map_panel_claim(store: object, household: HouseholdId, confidence: ClaimConfidence) -> object:
    """Map the real three-member panel shape through the mapper transaction."""
    store.create_household(household, "Phase 5 confidence-parity household")  # type: ignore[attr-defined]
    run_id = RunId(f"panel-{household}")
    claim = ResearchClaim(
        claim_id=ClaimId(f"panel-claim-{household}"),
        run_id=run_id,
        category=ClaimCategory.capacity,
        state=ResearchClaimState.CONFIRMED,
        claim="Built and sold a public software business.",
        source_url="https://www.sec.gov/Archives/edgar/data/1/2.htm",
        source_date=date(2026, 7, 1),
        date_status=DateStatus.dated,
        confidence=confidence,
        slot="capacity_band",
        corroborating_models=3,
    )
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v1.1",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"phase5-confidence-{household}",
        claims=[claim],
        claims_returned=1,
    )
    store.persist(run)  # type: ignore[attr-defined]
    plan = plan_mapping(
        run,
        snapshot=store.snapshot(household),  # type: ignore[attr-defined]
        facts=store.facts_for(household),  # type: ignore[attr-defined]
        config=mvp_research_config(),
    )
    with research_transaction(store):
        plan.commit(store)
    return store.facts_for(household)[0]  # type: ignore[attr-defined]


@pytest.mark.parametrize("factory", [InMemoryStore], ids=["memory"])
def test_panel_confidence_lift_is_point_two_and_capped_at_high_in_memory(
    factory: StoreFactory,
) -> None:
    medium = _map_panel_claim(
        factory(), HouseholdId("hh-panel-medium-memory"), ClaimConfidence.medium
    )
    high = _map_panel_claim(factory(), HouseholdId("hh-panel-high-memory"), ClaimConfidence.high)
    assert medium.confidence == 0.9 and medium.corroborating_runs == 2
    assert high.confidence == 0.9 and high.corroborating_runs == 2


def test_panel_confidence_lift_is_point_two_and_capped_at_high_in_postgres(
    pg_factory: StoreFactory,
) -> None:
    medium = _map_panel_claim(
        pg_factory(), HouseholdId("hh-panel-medium-postgres"), ClaimConfidence.medium
    )
    high = _map_panel_claim(
        pg_factory(), HouseholdId("hh-panel-high-postgres"), ClaimConfidence.high
    )
    assert medium.confidence == 0.9 and medium.corroborating_runs == 2
    assert high.confidence == 0.9 and high.corroborating_runs == 2


def _alert_doc() -> RenderDoc:
    return RenderDoc(
        kind=RenderKind.alert,
        title=ALERT_BANNER,
        sections=[
            RenderSection(
                name="incident",
                rows=[
                    RenderLine(
                        slot="incident",
                        state_glyph="!",
                        text="Public incident matches two independent anchors.",
                        source_url="https://news.example.test/incident",
                        source_date="2026-07-31",
                    )
                ],
            )
        ],
    )


def _assert_only_alert_code_gate(store: object) -> None:
    for kind in RenderKind:
        doc = _alert_doc() if kind is RenderKind.alert else RenderDoc(kind=kind)
        render_id = store.create_draft(doc)  # type: ignore[attr-defined]
        if kind is RenderKind.alert:
            assert check_alert_render(doc) == []
            store.transition(  # type: ignore[attr-defined]
                render_id,
                RenderStatus.review_passed,
                by=ALERT_CODE_GATE_ACTOR,
                code_gate_passed=True,
            )
            assert store.render_status(render_id) is RenderStatus.review_passed  # type: ignore[attr-defined]
            proof = store.alert_gate_proof(render_id)  # type: ignore[attr-defined]
            assert proof is not None and proof.passed is True
        else:
            with pytest.raises(IllegalRenderTransition):
                store.transition(  # type: ignore[attr-defined]
                    render_id,
                    RenderStatus.review_passed,
                    by=ALERT_CODE_GATE_ACTOR,
                    code_gate_passed=True,
                )


def test_only_an_alert_kind_may_take_the_code_only_gate_path() -> None:
    _assert_only_alert_code_gate(InMemoryStore())


def test_only_an_alert_kind_may_take_the_code_only_gate_path_in_postgres(
    pg_factory: StoreFactory,
) -> None:
    _assert_only_alert_code_gate(pg_factory())


@pytest.mark.postgres
@pytest.mark.skipif(
    os.environ.get("CI") != "true", reason="asserts CI configuration, not local configuration"
)
def test_ci_runs_the_postgres_leg() -> None:
    """In CI the Postgres leg is mandatory.

    Skipping is the right local behaviour and the wrong CI behaviour: an acceptance
    criterion that silently stops being checked is worse than one nobody wrote.
    """
    assert os.environ.get("MIP_PG_DSN"), (
        "CI must set MIP_PG_DSN against the Postgres 16 service container; the store AC "
        "requires the invariant suite to pass against a real database"
    )
