# ruff: noqa: F401, F403, F405, F811
"""Facts conformance checks for the split store surface."""

from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_unknown_is_the_default(factory: StoreFactory) -> None:
    """**The UNKNOWN-default test.** Rides in CI forever (Tech §1 testing row).

    F2.6 names slot-state lapse "the most likely bug in the whole system": every applicable
    slot exists from record creation, in state UNKNOWN, never implicitly zero or false.
    """
    store, household = _seeded(factory)
    snapshot = store.snapshot(household)
    assert snapshot.slots, "a freshly created household must have its slot rows already"
    for slot in snapshot.slots:
        assert slot.state is SlotState.UNKNOWN, (
            f"slot {slot.slot_name!r} was created in state {slot.state} — UNKNOWN is the "
            "default at creation, never implicit zero (F2.6)"
        )
        assert slot.resolved_by is None
        assert slot.research_contributed is False


def check_research_never_resolves_absent(factory: StoreFactory) -> None:
    """FR8 / Core rail 1, at the store layer."""
    store, household = _seeded(factory)
    with raises(ResearchAbsentForbidden, "the web is never a complete source"):
        store.resolve(household, "capacity_band", SlotState.ABSENT, None, ResolvedBy.research)
    assert store.snapshot(household).slot("capacity_band").state is SlotState.UNKNOWN


def check_deterministic_absent_is_allowed(factory: StoreFactory) -> None:
    """ABSENT is legal — but only from a source declared complete (Functional §4)."""
    store, household = _seeded(factory)
    store.resolve(household, "capacity_band", SlotState.ABSENT, None, ResolvedBy.deterministic)
    assert store.snapshot(household).slot("capacity_band").state is SlotState.ABSENT


def check_research_contributed_is_sticky(factory: StoreFactory) -> None:
    """Tech §2: any research contribution, in any order, excludes the slot from the
    research-free variant. The variant excludes on ``research_contributed``, not
    ``resolved_by``."""
    store, household = _seeded(factory)
    store.resolve(household, "capacity_band", SlotState.CONFIRMED, None, ResolvedBy.research)
    slot = store.snapshot(household).slot("capacity_band")
    assert slot.research_contributed is True
    assert slot.resolved_by is ResolvedBy.research


def check_slot_transitions_are_monotone(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    store.resolve(household, "capacity_band", SlotState.CONFIRMED, None, ResolvedBy.deterministic)
    with raises(MonotonicSlotViolation):
        store.resolve(
            household, "capacity_band", SlotState.CONTRADICTED, None, ResolvedBy.deterministic
        )


def check_facts_supersede_never_overwrite(factory: StoreFactory) -> None:
    """Facts accrete. The superseded row is retained with its validity dates (F6.1, Tech §2)."""
    store, household = _seeded(factory)
    first = store.append(
        NewFact(
            household_id=household,
            category="capacity_band",
            body={"band": 2},
            source_kind=SourceKind.operator_seed,
            source_date=datetime(2026, 1, 1, tzinfo=UTC).date(),
            created_by="operator",
        )
    )
    second = store.append(
        NewFact(
            household_id=household,
            category="capacity_band",
            body={"band": 3},
            source_kind=SourceKind.operator_seed,
            source_date=datetime(2026, 6, 1, tzinfo=UTC).date(),
            created_by="operator",
        )
    )
    assert first != second
    live = [fact.fact_id for fact in store.facts_for(household)]
    assert live == [second], "only the current row is live; the prior row is closed, not deleted"
    history = [
        fact.fact_id for fact in store.facts_for(household, as_of=datetime(2026, 3, 1, tzinfo=UTC))
    ]
    assert history == [first], (
        "point-in-time reconstruction is a query over supersession history (Tech §7)"
    )


def check_valid_from_is_the_source_date(factory: StoreFactory) -> None:
    """F3.18: the source's publication date governs, never the fetch date."""
    store, household = _seeded(factory)
    fact_id = store.append(
        NewFact(
            household_id=household,
            category="liquidity_event",
            body={"claim": "acquired"},
            source_kind=SourceKind.enrichment,
            source_date=datetime(2019, 5, 4, tzinfo=UTC).date(),
            created_by="enrichment",
        )
    )
    assert (
        _fact_by_id(store, household, fact_id).valid_from.date()
        == datetime(2019, 5, 4, tzinfo=UTC).date()
    )


def check_undated_confidence_is_capped(factory: StoreFactory) -> None:
    """E22: each undated proposition class keeps its distinct confidence ceiling."""
    store, household = _seeded(factory)
    expected = {
        "education": 0.85,
        "capacity_band": 0.70,
        "recent_life_milestone": 0.50,
    }
    for category, cap in expected.items():
        fact_id = store.append(
            NewFact(
                household_id=household,
                category=category,
                body={"claim": f"undated {category}"},
                source_kind=SourceKind.enrichment,
                source_date=None,
                date_status=DateStatus.undated,
                confidence=0.95,
                created_by="enrichment",
            )
        )
        assert _fact_by_id(store, household, fact_id).confidence == cap


def check_llm_research_requires_provenance(factory: StoreFactory) -> None:
    """Tech §2 CHECK: ``source_kind='llm_research'`` needs a run id AND a source URL (FR7)."""
    with raises(ValueError):
        NewFact(
            household_id=HH,
            category="capacity_band",
            body={},
            source_kind=SourceKind.llm_research,
            source_date=datetime(2026, 1, 1, tzinfo=UTC).date(),
            created_by="research",
        )


def check_dnt_facts_are_readable(factory: StoreFactory) -> None:
    """The retired enum member remains readable and no longer constructs a veto."""
    fact = NewFact(
        household_id=HH,
        category="life_event",
        body={},
        sensitivity=Sensitivity.dnt,
        source_kind=SourceKind.watch,
        source_date=datetime(2026, 1, 1, tzinfo=UTC).date(),
        created_by="watch",
    )
    assert fact.sensitivity is Sensitivity.dnt


def check_the_resolving_fact_and_the_resolver_describe_one_event(factory: StoreFactory) -> None:
    """A slot's ``fact_ref`` and its ``resolved_by`` must name the same resolution.

    Re-resolving to the state a slot already holds is legal and wanted — it flips
    ``research_contributed`` sticky-TRUE (Tech §2, F4.9). What it must not do is repoint the
    slot at the later fact while leaving the earlier resolver's name on it: the slot would
    then claim deterministic provenance and cite a research fact, and the research-free
    scoring variant would read it as deterministic evidence it is not.
    """
    store, household = _seeded(factory)
    first = store.append(
        NewFact(
            household_id=household,
            half=FactHalf.inside,
            category="capacity_band",
            body={"claim": "deterministic first"},
            source_kind=SourceKind.enrichment,
            source_ref="fixture_feed",
            confidence=0.9,
            source_date=date(2026, 1, 1),
            created_by="enrichment:fixture_feed",
        )
    )
    store.resolve(household, "capacity_band", SlotState.CONFIRMED, first, ResolvedBy.deterministic)

    # A real persisted run: an llm_research fact carries its producing run as provenance and
    # the store enforces that with a foreign key (FR7).
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"household_id": household}
    )
    store.persist(run)
    second = store.append(
        NewFact(
            household_id=household,
            half=FactHalf.inside,
            category="capacity_band",
            body={"claim": "research agrees later"},
            source_kind=SourceKind.llm_research,
            source_url="https://www.sec.gov/Archives/edgar/data/1/2.htm",
            confidence=0.7,
            source_date=date(2026, 2, 2),
            research_run_id=run.run_id,
            created_by="research",
        )
    )
    store.resolve(household, "capacity_band", SlotState.CONFIRMED, second, ResolvedBy.research)

    slot = next(s for s in store.snapshot(household).slots if s.slot_name == "capacity_band")
    assert slot.resolved_by is ResolvedBy.deterministic, slot.resolved_by
    assert slot.fact_ref == first, "the resolving fact is the one that resolved it"
    assert slot.research_contributed is True, "research touched the slot; that is recorded"


def check_slot_correction_preserves_sticky_research_contributed(factory: StoreFactory) -> None:
    """Phase 4.0: correction closes evidence and vacates the slot without laundering it."""
    store, household = _seeded(factory)
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={"household_id": household}
    )
    store.persist(run)
    fact_id = store.append(
        NewFact(
            household_id=household,
            half=FactHalf.inside,
            category="capacity_band",
            body={"claim": "misfiled research fixture"},
            source_kind=SourceKind.llm_research,
            source_url="https://www.sec.gov/Archives/edgar/data/1/2.htm",
            confidence=0.8,
            source_date=date(2026, 1, 1),
            research_run_id=run.run_id,
            created_by="research",
        )
    )
    store.resolve(household, "capacity_band", SlotState.CONFIRMED, fact_id, ResolvedBy.research)

    store.correct(household, "capacity_band", reason="synthetic misfile")

    slot = store.snapshot(household).slot("capacity_band")
    assert slot.state is SlotState.UNKNOWN
    assert slot.fact_ref is None
    assert slot.resolved_by is None
    assert slot.research_contributed is True
    history = store.fact_history(household)  # type: ignore[attr-defined]
    corrected_fact = next(fact for fact in history if fact.fact_id == fact_id)
    assert corrected_fact.valid_to is not None
    audit = store.audit() if callable(getattr(store, "audit", None)) else store.audit
    assert any(
        row.object_kind in {"slot", "slot_correction"}
        and row.object_id == f"{household}:capacity_band"
        and row.action.startswith("correct:")
        for row in audit
    )


def check_household_facts_for_release_contract(factory: StoreFactory) -> None:
    """Read model answers household facts without error and reports correct initial facts."""
    store, household = _seeded(factory)
    results = store.household_facts_for_release(household)
    assert len(results) == 1
    hf = results[0]
    assert hf.household_id == household
    assert hf.profile_count >= 1
    assert isinstance(hf.profile_count, int)
    assert isinstance(hf.research_runs_count, int)
    assert isinstance(hf.evidence_count, int)
    assert isinstance(hf.undated_count, int)
    assert isinstance(hf.property_address_present, bool)
    assert isinstance(hf.typed_contact_fields, tuple)
    assert isinstance(hf.relationship_records_count, int)
    assert isinstance(hf.education_records_count, int)
    assert isinstance(hf.conflict_count, int)
    assert isinstance(hf.correction_count, int)


__all__ = [
    "check_unknown_is_the_default",
    "check_research_never_resolves_absent",
    "check_deterministic_absent_is_allowed",
    "check_research_contributed_is_sticky",
    "check_slot_transitions_are_monotone",
    "check_facts_supersede_never_overwrite",
    "check_valid_from_is_the_source_date",
    "check_undated_confidence_is_capped",
    "check_llm_research_requires_provenance",
    "check_dnt_facts_are_readable",
    "check_the_resolving_fact_and_the_resolver_describe_one_event",
    "check_slot_correction_preserves_sticky_research_contributed",
    "check_household_facts_for_release_contract",
]
