# ruff: noqa: E402, F401, F403, F405, F811
"""Compatibility facade for the domain-grouped store invariant suite."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any, Protocol

from mip_contracts.domain import FactHalf, NewFact, Person
from mip_contracts.entry import MANUAL_SEED_SURFACED_BY, CandidateEvent
from mip_contracts.enums import (
    DateStatus,
    EntryKind,
    EventKind,
    MonitorRoute,
    PersonKind,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    RunOutcome,
    Sensitivity,
    SlotState,
    SourceKind,
)
from mip_contracts.errors import (
    AppearanceImmutable,
    CacheKeyConflict,
    IllegalRenderTransition,
    MonotonicSlotViolation,
    ResearchAbsentForbidden,
    SourceRecordImmutable,
)
from mip_contracts.identity import IdentityHold, MergeDecision, SourceRecordRef
from mip_contracts.ids import HitId, HouseholdId, MatchId, PersonId, RunId
from mip_contracts.render import RenderDoc
from mip_contracts.retention import ArtifactClass, DisposalReason, RetentionDecision
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_contracts.watch import (
    AnchorIndexRow,
    FeedCertificationPack,
    FeedTimingSample,
    Match,
    MonitorCycleReceipt,
    MonitorSubjectResultCheckpoint,
    MonitorSubjectSchedule,
    RawHit,
    RecordedFeedObservation,
    SmtpDrillAttempt,
    SmtpDrillResult,
    WatchEvent,
    WatchOperatorItem,
    recorded_observation_checksum,
    recorded_observation_id,
    smtp_drill_request_fingerprint,
)

HH = HouseholdId("hh-conformance")


@contextmanager
def raises(expected: type[BaseException], hint: str = "") -> Iterator[None]:
    """A dependency-free ``pytest.raises``."""
    try:
        yield
    except expected:
        return
    except BaseException as exc:  # noqa: BLE001 - re-raised below with context
        raise AssertionError(
            f"expected {expected.__name__} but got {type(exc).__name__}: {exc}. {hint}"
        ) from exc
    raise AssertionError(f"expected {expected.__name__} and nothing was raised. {hint}")


class StoreUnderTest(Protocol):
    """The surface the invariant suite drives."""

    def create_household(
        self,
        household: HouseholdId,
        label: str,
        *,
        people: list[Person] | None = ...,
        applicable: set[str] | None = ...,
    ) -> HouseholdId: ...

    def render_status(self, render_id: Any) -> RenderStatus: ...

    def snapshot(self, household: HouseholdId, as_of: datetime | None = ...) -> Any: ...

    def facts_for(self, household: HouseholdId, as_of: datetime | None = ...) -> list[Any]: ...

    def research_runs_for_household(self, household: HouseholdId) -> tuple[Any, ...]: ...

    def append(self, fact: NewFact) -> Any: ...

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: Any,
        resolved_by: ResolvedBy,
    ) -> None: ...

    def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None: ...

    def persist(self, run: Any) -> RunId: ...

    def lookup(self, cache_key: str) -> Any: ...

    def create_draft(self, doc: RenderDoc) -> Any: ...

    def transition(self, render_id: Any, to: RenderStatus, by: str) -> None: ...

    def record_appearance(self, household: HouseholdId, render_id: Any, at: datetime) -> None: ...

    def fire(self, event: CandidateEvent) -> None: ...

    def set(self, dial: str, value: float | bool, reason: str) -> None: ...

    def get(self, dial: str) -> Any: ...

    def replace_anchor_index(self, rows: list[AnchorIndexRow]) -> Any: ...

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], Any]: ...

    def add_person(self, person: Person) -> PersonId: ...

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None: ...

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]: ...

    def person_for_source(self, source_kind: Any, upstream_id: str) -> PersonId | None: ...

    def link_fact_source_refs(self, fact_id: Any, refs: list[SourceRecordRef]) -> None: ...

    def record_identity_hold(self, hold: IdentityHold) -> None: ...

    def open_identity_holds(self) -> list[IdentityHold]: ...

    def record_merge_decision(self, decision: MergeDecision) -> None: ...

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]: ...

    def record_research_identity_subject(self, person_id: PersonId, subject: str) -> None: ...

    def repair_merge(
        self,
        person_a: PersonId,
        person_b: PersonId,
        *,
        reason: str,
        operator: str,
        apply: bool = ...,
    ) -> Any: ...

    def repair_split(
        self,
        person_id: PersonId,
        refs: list[SourceRecordRef],
        *,
        reason: str,
        operator: str,
        new_person_id: PersonId,
        new_household_id: HouseholdId,
        apply: bool = ...,
    ) -> Any: ...

    def claim_delivery(
        self,
        delivery_key: str,
        *,
        render_id: Any,
        channel: str,
        event_id: Any,
        now: datetime,
        lease_seconds: int,
    ) -> Any: ...

    def record_raw_hit(self, hit: RawHit, *, actor: str = "watch") -> bool: ...

    def transaction(self) -> Any: ...

    def retention_candidates(self, *, now: datetime) -> Any: ...

    def append_retention_decisions(
        self, decisions: tuple[RetentionDecision, ...]
    ) -> tuple[RetentionDecision, ...]: ...

    def retention_decisions(
        self, subject_kind: Any = ..., subject_id: str | None = ...
    ) -> tuple[RetentionDecision, ...]: ...

    def retention_decision(
        self, subject_kind: Any, subject_id: str
    ) -> RetentionDecision | None: ...

    def backfill_retention_classifications(
        self, *, operation_key: str, decided_at: datetime, decided_by: str
    ) -> Any: ...

    def apply_expired_raw_hits(self, *, now: datetime) -> tuple[int, int]: ...

    def record_match(self, match: Match, *, actor: str = "watch") -> None: ...

    def possible_matches(self) -> list[Match]: ...

    def operator_bucket(self) -> list[WatchOperatorItem]: ...

    def record(self, event: WatchEvent, *, actor: str = "watch") -> Any: ...

    def events_for_digest(self) -> list[WatchEvent]: ...

    def record_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = ...
    ) -> MonitorCycleReceipt: ...

    def complete_monitor_cycle(
        self, receipt: MonitorCycleReceipt, *, actor: str = ...
    ) -> MonitorCycleReceipt: ...

    def monitor_cycles(self, limit: int) -> tuple[MonitorCycleReceipt, ...]: ...

    def checkpoint_monitor_subject(
        self,
        checkpoint: MonitorSubjectResultCheckpoint,
        schedule: MonitorSubjectSchedule,
        *,
        actor: str = ...,
    ) -> MonitorSubjectResultCheckpoint: ...

    def monitor_subject_results(
        self, cycle_id: str
    ) -> tuple[MonitorSubjectResultCheckpoint, ...]: ...

    def upsert_monitor_schedule(
        self, schedule: MonitorSubjectSchedule, *, actor: str = ...
    ) -> MonitorSubjectSchedule: ...

    def monitor_schedule(self, feed_id: str) -> tuple[MonitorSubjectSchedule, ...]: ...

    def monitor_due(
        self, feed_id: str, now: datetime, limit: int
    ) -> tuple[MonitorSubjectSchedule, ...]: ...


StoreFactory = Callable[[], StoreUnderTest]


def _seeded(factory: StoreFactory) -> tuple[StoreUnderTest, HouseholdId]:
    store = factory()
    store.create_household(HH, "Conformance Household")
    return store, HH


def _fact_by_id(store: StoreUnderTest, household: HouseholdId, fact_id: Any) -> Any:
    for fact in store.facts_for(household):
        if fact.fact_id == fact_id:
            return fact
    raise AssertionError(f"fact {fact_id!r} is not live for {household!r}")


# --------------------------------------------------------------------------------------
# The named invariants
# --------------------------------------------------------------------------------------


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
    """An explicitly undated source is admitted at capped confidence (F3.18)."""
    store, household = _seeded(factory)
    fact_id = store.append(
        NewFact(
            household_id=household,
            category="recent_life_milestone",
            body={"claim": "award"},
            source_kind=SourceKind.enrichment,
            source_date=None,
            date_status=DateStatus.undated,
            confidence=0.95,
            created_by="enrichment",
        )
    )
    assert _fact_by_id(store, household, fact_id).confidence < 0.95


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


def check_render_state_machine(factory: StoreFactory) -> None:
    """Nothing ships from draft; nothing surfaces without ``review_passed`` (Tech §6)."""
    store, household = _seeded(factory)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    with raises(IllegalRenderTransition):
        store.transition(render_id, RenderStatus.delivered, by="delivery")
    store.transition(render_id, RenderStatus.review_pending, by="assembler")
    store.transition(render_id, RenderStatus.review_passed, by="gates")
    store.transition(render_id, RenderStatus.delivered, by="delivery")
    assert store.render_status(render_id) is RenderStatus.delivered


def check_every_research_run_persists(factory: StoreFactory) -> None:
    """Refusals and ambiguities are completeness information and prompt-tuning signal, not
    failures to discard (Tech §3). All five golden outcomes round-trip."""
    store, _ = _seeded(factory)
    for name in (
        "confirmed_substantial",
        "ambiguous_common_name",
        "not_found_private",
        "truncated_partial",
        "refused_policy",
    ):
        run = GOLDEN_RESEARCH_RUNS[name].record
        assert store.persist(run) == run.run_id
        assert store.lookup(run.cache_key) is not None, "cache lookup precedes any call (F3.15)"


def check_research_exhaustion_cause_round_trips(factory: StoreFactory) -> None:
    """Phase 7.2's cache-policy field and transient-key retirement agree in both stores."""
    store, _ = _seeded(factory)
    base = GOLDEN_RESEARCH_RUNS["refused_policy"].record
    transient = base.model_copy(
        update={
            "run_id": RunId("run-transient-exhaustion"),
            "outcome": RunOutcome.exhausted,
            "exhaustion_cause": "mixed",
            "cache_key": "conformance-transient-cache-key",
        }
    )
    store.persist(transient)
    observed = store.lookup(transient.cache_key)
    assert observed is not None and observed.exhaustion_cause == "mixed"

    retired = transient.model_copy(
        update={"cache_key": f"{transient.cache_key}|transient-exhaustion:{transient.run_id}"}
    )
    store.persist(retired)
    assert store.lookup(transient.cache_key) is None
    assert store.lookup(retired.cache_key) == retired

    legacy = base.model_copy(
        update={
            "run_id": RunId("run-legacy-exhaustion"),
            "outcome": RunOutcome.exhausted,
            "exhaustion_cause": None,
            "cache_key": "conformance-legacy-cache-key",
        }
    )
    store.persist(legacy)
    legacy_observed = store.lookup(legacy.cache_key)
    assert legacy_observed is not None and legacy_observed.exhaustion_cause is None


def check_structured_research_reasons_round_trip(factory: StoreFactory) -> None:
    """Issue #174: both stores retain the gate's actionable attribution fields."""
    store, _ = _seeded(factory)
    base = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    claim_id = base.claims[0].claim_id
    rejected = base.model_copy(
        update={
            "cache_key": "conformance-structured-rejection",
            "review_reasons": [
                {
                    "code": "narrative_assertion_unbacked",
                    "detail": "adversarial reviewer: claim 0 does not support the narrative",
                    "claim_id": claim_id,
                    "sentence_idx": 2,
                }
            ],
        }
    )
    store.persist(rejected)
    observed = store.lookup(rejected.cache_key)
    assert observed is not None
    assert [reason.model_dump() for reason in observed.review_reasons] == [
        {
            "code": "narrative_assertion_unbacked",
            "detail": "adversarial reviewer: claim 0 does not support the narrative",
            "claim_id": claim_id,
            "sentence_idx": 2,
        }
    ]


def check_cache_key_is_unique(factory: StoreFactory) -> None:
    """F3.15: the same input inside the window returns the cached row rather than re-rolling."""
    store, _ = _seeded(factory)
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    store.persist(run)
    with raises(CacheKeyConflict):
        store.persist(run.model_copy(update={"run_id": RunId("run-clash")}))


def check_appearances_are_append_only(factory: StoreFactory) -> None:
    """FR5: the attribution record is timestamps, not advocacy."""
    store, household = _seeded(factory)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    at = datetime.now(tz=UTC)
    store.record_appearance(household, render_id, at)
    with raises(AppearanceImmutable):
        store.record_appearance(household, render_id, at + timedelta(minutes=1))


def check_digest_appearance_records_multiple_households(factory: StoreFactory) -> None:
    """FR5 / F7.1: a digest delivery records appearance timestamps for all households."""
    store, hh1 = _seeded(factory)
    hh2 = HouseholdId("hh-conformance-2")
    store.create_household(hh2, "Test Household 2")
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    at = datetime.now(tz=UTC)
    store.record_appearance(hh1, render_id, at)
    store.record_appearance(hh2, render_id, at)
    with raises(AppearanceImmutable):
        store.record_appearance(hh1, render_id, at + timedelta(minutes=1))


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


def check_queue_writes_carry_surfaced_by(factory: StoreFactory) -> None:
    """The entry reason rides to the dossier header (Functional §2)."""
    store, household = _seeded(factory)
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.manual_seed,
            strength=0.5,
            fired_at=datetime.now(tz=UTC),
            surfaced_by=MANUAL_SEED_SURFACED_BY,
        )
    )
    assert store.queue[-1].surfaced_by == MANUAL_SEED_SURFACED_BY


def check_dial_writes_round_trip_with_reason(factory: StoreFactory) -> None:
    """Phase 4.6: both store implementations carry value, reason, and timestamp."""
    store, _ = _seeded(factory)
    store.set("surfacing_bar", 0.15, "thin output window")
    row = store.get("surfacing_bar")
    assert row is not None
    assert row.value == 0.15
    assert row.reason == "thin output window"
    assert row.set_at is not None
    with raises(ValueError):
        store.set("surfacing_bar", 0.10, "")


def check_the_same_entry_inside_its_cooldown_does_not_refire(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    for offset in (0, 1):
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.territorial,
                strength=0.65,
                evidence_ref=f"deed-{offset}",
                fired_at=fired + timedelta(days=offset),
                cooldown_until=fired + timedelta(days=90 + offset),
                surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
            )
        )
    territorial = [row for row in store.queue if row.entry is EntryKind.territorial]
    assert len(territorial) == 1


def check_a_stronger_different_entry_overrides_the_cooldown(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.territorial,
            strength=0.65,
            evidence_ref="deed-stronger-1",
            fired_at=fired,
            cooldown_until=fired + timedelta(days=90),
            surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
        )
    )
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.inbound_lead,
            strength=0.95,
            evidence_ref="crm-stronger-1",
            fired_at=fired + timedelta(days=1),
            cooldown_until=fired + timedelta(days=31),
            surfaced_by="Inbound lead",
        )
    )
    assert [row.entry for row in store.queue[-2:]] == [
        EntryKind.territorial,
        EntryKind.inbound_lead,
    ]


def check_manual_seed_bypasses_an_active_detector_cooldown(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.territorial,
            strength=0.95,
            evidence_ref="deed-before-manual",
            fired_at=fired,
            cooldown_until=fired + timedelta(days=90),
            surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
        )
    )
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.manual_seed,
            strength=0.1,
            fired_at=fired + timedelta(days=1),
            surfaced_by=MANUAL_SEED_SURFACED_BY,
        )
    )
    assert [row.entry for row in store.queue[-2:]] == [
        EntryKind.territorial,
        EntryKind.manual_seed,
    ]


def check_weaker_or_equal_different_entries_do_not_override_cooldown(
    factory: StoreFactory,
) -> None:
    for strength in (0.65, 0.64):
        store, household = _seeded(factory)
        fired = datetime(2026, 7, 1, tzinfo=UTC)
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.territorial,
                strength=0.65,
                evidence_ref=f"deed-baseline-{strength}",
                fired_at=fired,
                cooldown_until=fired + timedelta(days=90),
                surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
            )
        )
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.inbound_lead,
                strength=strength,
                evidence_ref=f"crm-weaker-{strength}",
                fired_at=fired + timedelta(days=1),
                cooldown_until=fired + timedelta(days=31),
                surfaced_by="Inbound lead",
            )
        )
        assert [row.entry for row in store.queue] == [EntryKind.territorial]


def check_evidence_replay_after_cooldown_never_duplicates(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    for at in (fired, fired + timedelta(days=91)):
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.territorial,
                strength=0.65,
                evidence_ref="deed-stable-evidence",
                fired_at=at,
                cooldown_until=at + timedelta(days=90),
                surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
            )
        )
    assert len(store.queue) == 1


def check_anchor_index_replacement_round_trips(factory: StoreFactory) -> None:
    """Phase 4.5: both stores replace the index and preserve anchor dates."""
    store = factory()
    person = Person(
        person_id=PersonId("person-anchor-conformance"),
        household_id=HH,
        full_name="Synthetic Anchor",
        kind=PersonKind.member,
    )
    store.create_household(HH, "Conformance Household", people=[person])
    row = AnchorIndexRow(
        person_id=person.person_id,
        anchor_kind="employer",
        value_normalized="synthetic labs",
        as_of=date(2026, 1, 2),
        confirmed_at=date(2026, 1, 3),
    )
    stamp = store.replace_anchor_index([row])
    rows, read_stamp = store.read_anchor_index()
    assert rows == [row]
    assert read_stamp == stamp
    assert stamp.anchor_count == stamp.folio_count == 1


def check_monitor_cycle_receipts_and_schedule_round_trip(factory: StoreFactory) -> None:
    """Both stores retain monitor accounting and respect ordered backoff-aware due work."""
    store, household = _seeded(factory)
    second_household = HouseholdId("hh-monitor-conformance-2")
    store.create_household(second_household, "Second monitor household")
    started = datetime(2026, 9, 10, 9, tzinfo=UTC)
    receipt = MonitorCycleReceipt(
        cycle_id="monitor-cycle-conformance",
        feed_id="current-provider-monitor",
        route=MonitorRoute.R4,
        policy_version="incumbent-2026-09",
        capability_state="active",
        started_at=started,
        subjects_due=2,
        subjects_probed=0,
        probes_failed=0,
        observations=0,
        raw_hits_new=0,
        raw_hits_duplicate=0,
        repeats=0,
        refused_subject_binding=0,
        unmatched=0,
        events_ordinary=0,
        events_urgent=0,
    )
    assert store.record_monitor_cycle(receipt) == receipt
    first_due = MonitorSubjectSchedule(
        feed_id=receipt.feed_id,
        household_id=household,
        next_due_at=started,
        consecutive_failures=0,
        eligibility="eligible",
        updated_at=started,
        last_cycle_id=receipt.cycle_id,
    )
    checkpoint = MonitorSubjectResultCheckpoint(
        cycle_id=receipt.cycle_id,
        feed_id=receipt.feed_id,
        household_id=household,
        completed_at=started + timedelta(minutes=1),
        probe_succeeded=True,
        observations=2,
        raw_hits_new=1,
        raw_hits_duplicate=1,
        repeats=0,
        refused_subject_binding=0,
        unmatched=0,
        events_ordinary=1,
        events_urgent=0,
        cost=Decimal("0.125000"),
        run_ids=(RunId("monitor-run-1"),),
    )
    assert store.checkpoint_monitor_subject(checkpoint, first_due) == checkpoint
    assert store.monitor_subject_results(receipt.cycle_id) == (checkpoint,)
    assert first_due in store.monitor_schedule(receipt.feed_id)
    with raises(ValueError, "a subject result checkpoint must be immutable"):
        store.checkpoint_monitor_subject(
            checkpoint.model_copy(update={"cost": Decimal("9.000000")}), first_due
        )
    completed = receipt.model_copy(
        update={
            "completed_at": started + timedelta(minutes=5),
            "subjects_probed": 2,
            "observations": 3,
            "raw_hits_new": 2,
            "raw_hits_duplicate": 1,
            "events_ordinary": 1,
            "cost": Decimal("0.125000"),
            "failure_classes": {"credential_unavailable": 1},
            "run_ids": (RunId("monitor-run-1"),),
        }
    )
    assert store.complete_monitor_cycle(completed) == completed
    assert store.monitor_cycles(1) == (completed,)
    with raises(ValueError, "a completed monitor cycle must never be completed twice"):
        store.complete_monitor_cycle(completed)

    backed_off = MonitorSubjectSchedule(
        feed_id=receipt.feed_id,
        household_id=second_household,
        next_due_at=started - timedelta(minutes=1),
        consecutive_failures=1,
        backoff_until=started + timedelta(hours=1),
        eligibility="eligible",
        updated_at=started,
    )
    assert store.upsert_monitor_schedule(backed_off) == backed_off
    assert store.monitor_schedule(receipt.feed_id) == (backed_off, first_due)
    assert store.monitor_due(receipt.feed_id, started, limit=10) == (first_due,)
    assert store.monitor_due(receipt.feed_id, started + timedelta(hours=1), limit=1) == (
        backed_off,
    )


def check_monitor_subject_ingestion_is_atomic(factory: StoreFactory) -> None:
    """A crash between any monitor ingestion write leaves no dedupe tombstone behind."""

    store, household = _seeded(factory)
    person = Person(
        person_id=PersonId("person-monitor-atomic"),
        household_id=household,
        full_name="Monitor Atomic",
        kind=PersonKind.member,
    )
    store.add_person(person)
    started = datetime(2026, 9, 10, 9, tzinfo=UTC)
    receipt = MonitorCycleReceipt(
        cycle_id="monitor-cycle-atomic",
        feed_id="current-provider-monitor",
        route=MonitorRoute.R4,
        policy_version="incumbent-2026-09",
        capability_state="active",
        started_at=started,
        subjects_due=1,
        subjects_probed=0,
        probes_failed=0,
        observations=0,
        raw_hits_new=0,
        raw_hits_duplicate=0,
        repeats=0,
        refused_subject_binding=0,
        unmatched=0,
        events_ordinary=0,
        events_urgent=0,
    )
    store.record_monitor_cycle(receipt)
    hit = RawHit(
        hit_id=HitId("hit-monitor-atomic"),
        feed_id=receipt.feed_id,
        url="https://example.test/monitor-atomic",
        title="Monitor Atomic appointed",
        fetched_at=started,
        dedupe_hash="monitor-atomic-dedupe",
    )
    match = Match(
        match_id=MatchId("match-monitor-atomic"),
        hit_id=hit.hit_id,
        person_id=person.person_id,
        household_id=household,
        score=1.0,
    )
    event = WatchEvent(
        person_id=person.person_id,
        match_id=match.match_id,
        kind=EventKind.milestone,
        occurred_at=started,
        summary="Monitor Atomic appointed",
    )
    schedule = MonitorSubjectSchedule(
        feed_id=receipt.feed_id,
        household_id=household,
        last_probe_at=started,
        next_due_at=started + timedelta(days=14),
        consecutive_failures=0,
        last_cycle_id=receipt.cycle_id,
        eligibility="eligible",
        updated_at=started,
    )
    checkpoint = MonitorSubjectResultCheckpoint(
        cycle_id=receipt.cycle_id,
        feed_id=receipt.feed_id,
        household_id=household,
        completed_at=started,
        probe_succeeded=True,
        observations=1,
        raw_hits_new=1,
        raw_hits_duplicate=0,
        repeats=0,
        refused_subject_binding=0,
        unmatched=0,
        events_ordinary=1,
        events_urgent=0,
    )

    for interruption in ("raw hit", "match", "event", "checkpoint"):
        with (
            raises(RuntimeError, f"simulated crash after monitor {interruption}"),
            store.transaction(),
        ):
            assert store.record_raw_hit(hit) is True
            if interruption == "raw hit":
                raise RuntimeError(interruption)
            store.record_match(match)
            if interruption == "match":
                raise RuntimeError(interruption)
            store.record(event)
            if interruption == "event":
                raise RuntimeError(interruption)
            store.checkpoint_monitor_subject(checkpoint, schedule)
            raise RuntimeError(interruption)
        assert store.possible_matches() == []
        assert store.events_for_digest() == []
        assert store.monitor_subject_results(receipt.cycle_id) == ()
        with raises(RuntimeError, "raw-hit dedupe must also roll back"), store.transaction():
            assert store.record_raw_hit(hit) is True
            raise RuntimeError("verify raw-hit rollback")


def check_identity_source_records_and_decisions_round_trip(factory: StoreFactory) -> None:
    """Phase 7.4: source linkage is immutable and attach evidence survives both stores."""
    store, household = _seeded(factory)
    person = Person(
        person_id=PersonId("person-identity-conformance"),
        household_id=household,
        full_name="Identity Example",
        kind="candidate",  # type: ignore[arg-type] -- Pydantic validates frozen enum strings
    )
    store.add_person(person)
    ref = SourceRecordRef(
        source_kind="manual_seed",  # type: ignore[arg-type] -- frozen enum accepts its wire value
        upstream_id="conformance-source",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="a" * 64,
    )
    store.record_source_ref(person.person_id, ref)
    store.record_source_ref(
        person.person_id,
        ref.model_copy(update={"observed_at": datetime(2026, 8, 5, tzinfo=UTC)}),
    )
    assert store.person_for_source(ref.source_kind, ref.upstream_id) == person.person_id
    assert store.source_refs_for(person.person_id) == [ref]
    changed = ref.model_copy(update={"payload_fingerprint": "b" * 64})
    with raises(SourceRecordImmutable, "the source link cannot be silently overwritten"):
        store.record_source_ref(person.person_id, changed)
    assert store.source_refs_for(person.person_id) == [ref]
    decision = MergeDecision(
        person_id=person.person_id,
        attached_source=changed,
        method="exact_source_id",  # type: ignore[arg-type]
        compared_fields={"age_band": ("40s", "50s")},
        decided_at=datetime(2026, 8, 5, tzinfo=UTC),
        decided_by="system",
    )
    store.record_merge_decision(decision)
    later = decision.model_copy(
        update={
            "attached_source": changed.model_copy(update={"payload_fingerprint": "c" * 64}),
        }
    )
    store.record_merge_decision(later)
    assert store.merge_decisions_for(person.person_id) == [decision, later]


def check_identity_holds_round_trip(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    existing = Person(
        person_id=PersonId("person-identity-existing"),
        household_id=household,
        full_name="Casey A. Example",
        kind="candidate",  # type: ignore[arg-type]
    )
    incoming = Person(
        person_id=PersonId("person-identity-incoming"),
        household_id=household,
        full_name="Casey B. Example",
        kind="candidate",  # type: ignore[arg-type]
    )
    store.add_person(existing)
    store.add_person(incoming)
    hold = IdentityHold(
        hold_id="hold-conformance",
        existing_person_id=existing.person_id,
        incoming_person_id=incoming.person_id,
        conflicting_fields={"middle_name_or_initial": ("a", "b")},
        created_at=datetime(2026, 8, 4, tzinfo=UTC),
    )
    store.record_identity_hold(hold)
    assert store.open_identity_holds() == [hold]


from .assessments import ASSESSMENT_PERSISTENCE_CHECKS
from .evidence import (
    EVIDENCE_RECORD_CHECKS,
    check_contradicted_evidence_stays_visible_and_negative,
    check_evidence_append_is_idempotent_and_append_only,
    check_evidence_record_ordering_is_deterministic,
    check_evidence_records_filter_by_category,
    check_evidence_records_never_resolve_a_slot,
    check_evidence_records_repeat_under_one_category,
    check_evidence_records_round_trip_every_field,
)
from .facade import check_promoted_store_protocols
from .facts import (
    check_deterministic_absent_is_allowed,
    check_dnt_facts_are_readable,
    check_facts_supersede_never_overwrite,
    check_household_facts_for_release_contract,
    check_llm_research_requires_provenance,
    check_research_contributed_is_sticky,
    check_research_never_resolves_absent,
    check_slot_correction_preserves_sticky_research_contributed,
    check_slot_transitions_are_monotone,
    check_the_resolving_fact_and_the_resolver_describe_one_event,
    check_undated_confidence_is_capped,
    check_unknown_is_the_default,
    check_valid_from_is_the_source_date,
)
from .features import FEATURE_PERSISTENCE_CHECKS
from .identity import (
    check_identity_holds_round_trip,
    check_identity_source_records_and_decisions_round_trip,
)
from .outcomes import (
    check_appearances_are_append_only,
    check_digest_appearance_records_multiple_households,
)
from .queue import (
    check_a_stronger_different_entry_overrides_the_cooldown,
    check_evidence_replay_after_cooldown_never_duplicates,
    check_manual_seed_bypasses_an_active_detector_cooldown,
    check_queue_writes_carry_surfaced_by,
    check_the_same_entry_inside_its_cooldown_does_not_refire,
    check_weaker_or_equal_different_entries_do_not_override_cooldown,
)
from .relationships import (
    RESEARCH_RELATIONSHIP_CHECKS,
    check_a_supersession_must_name_an_edge_on_file,
    check_relationship_edge_ordering_is_deterministic,
    check_relationship_edges_are_scoped_to_their_household,
    check_relationship_edges_never_resolve_a_slot,
    check_research_relationship_append_is_idempotent_and_append_only,
    check_research_relationships_do_not_reach_the_first_party_read,
    check_research_relationships_round_trip,
    check_superseded_relationships_leave_the_default_read,
    check_undated_research_relationships_round_trip,
)
from .remaps import REMAP_RECORD_CHECKS
from .renders import check_render_state_machine
from .research import (
    check_cache_key_is_unique,
    check_call_log_attribution_never_crosses_populations,
    check_every_research_run_persists,
    check_household_research_run_history_is_complete,
    check_research_exhaustion_cause_round_trips,
    check_structured_research_reasons_round_trip,
)
from .watch import (
    check_anchor_index_replacement_round_trips,
    check_dial_writes_round_trip_with_reason,
    check_retired_dnt_class_does_not_block_raw_hits_or_events,
)


def check_identity_repair_overlays_preserve_source_lineage(factory: StoreFactory) -> None:
    """Both stores must repair effective identity without mutating Phase 7.4 source rows."""
    store, first_household = _seeded(factory)
    second_household = HouseholdId("hh-identity-repair-second")
    first = Person(
        person_id=PersonId("person-identity-repair-a"),
        household_id=first_household,
        full_name="Alex Repair",
        kind="candidate",  # type: ignore[arg-type]
    )
    second = Person(
        person_id=PersonId("person-identity-repair-b"),
        household_id=second_household,
        full_name="Alex Repair",
        kind="candidate",  # type: ignore[arg-type]
    )
    store.add_person(first)
    store.create_household(second_household, "Second", people=[second])
    ref = SourceRecordRef(
        source_kind="manual_seed",  # type: ignore[arg-type]
        upstream_id="identity-repair-source",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="d" * 64,
    )
    store.record_source_ref(second.person_id, ref)
    fact_id = store.append(
        NewFact(
            household_id=second_household,
            person_id=second.person_id,
            category="capacity_band",
            body={"claim": "move with identity repair"},
            source_kind=SourceKind.operator_seed,
            source_ref="identity-repair-source",
            confidence=0.9,
            source_date=date(2026, 8, 4),
            date_status=DateStatus.dated,
            created_by="conformance",
        )
    )
    store.link_fact_source_refs(fact_id, [ref])
    store.resolve(
        second_household,
        "capacity_band",
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.deterministic,
    )
    preview = store.repair_merge(
        first.person_id, second.person_id, reason="duplicate", operator="tester"
    )
    assert not preview.applied and preview.moved_sources == ("manual_seed:identity-repair-source",)
    applied = store.repair_merge(
        first.person_id, second.person_id, reason="duplicate", operator="tester", apply=True
    )
    assert applied.applied
    assert store.person_for_source(ref.source_kind, ref.upstream_id) == first.person_id
    assert store.source_refs_for(second.person_id) == []
    assert store.snapshot(first_household).slot("capacity_band").fact_ref == fact_id
    old_slot = store.snapshot(second_household).slot("capacity_band")
    assert old_slot.state is SlotState.UNKNOWN and old_slot.fact_ref is None
    assert store.facts_for(second_household) == []
    with raises(ValueError, "only the exact B→A repeat may use a tombstoned person"):
        store.repair_merge(second.person_id, first.person_id, reason="chain", operator="tester")
    with raises(ValueError, "a tombstoned source cannot be split"):
        store.repair_split(
            second.person_id,
            [ref],
            reason="unsafe",
            operator="tester",
            new_person_id=PersonId("person-identity-repair-unsafe"),
            new_household_id=HouseholdId("hh-identity-repair-unsafe"),
        )
    assert store.repair_merge(
        first.person_id, second.person_id, reason="duplicate", operator="tester", apply=True
    ).idempotent
    split_household = HouseholdId("hh-identity-repair-split")
    split_person = PersonId("person-identity-repair-split")
    split = store.repair_split(
        first.person_id,
        [ref],
        reason="wrong attachment",
        operator="tester",
        new_person_id=split_person,
        new_household_id=split_household,
        apply=True,
    )
    assert split.applied
    assert store.person_for_source(ref.source_kind, ref.upstream_id) == split_person
    assert store.snapshot(split_household).slot("capacity_band").fact_ref == fact_id
    source_after_split = store.snapshot(first_household).slot("capacity_band")
    assert source_after_split.state is SlotState.UNKNOWN and source_after_split.fact_ref is None


def check_merge_refuses_ambiguous_research_identity_history(factory: StoreFactory) -> None:
    """An older confirmed subject cannot be hidden by appending a newer one."""
    store, first_household = _seeded(factory)
    second_household = HouseholdId("hh-ambiguous-subject-second")
    first = Person(
        person_id=PersonId("person-ambiguous-subject-a"),
        household_id=first_household,
        full_name="Alex Subject",
        kind=PersonKind.candidate,
    )
    second = Person(
        person_id=PersonId("person-ambiguous-subject-b"),
        household_id=second_household,
        full_name="Alex Subject",
        kind=PersonKind.candidate,
    )
    store.add_person(first)
    store.create_household(second_household, "Second", people=[second])
    store.record_research_identity_subject(first.person_id, "subject:alex")
    store.record_research_identity_subject(first.person_id, "subject:alex-earlier-conflict")
    store.record_research_identity_subject(second.person_id, "subject:alex")

    report = store.repair_merge(
        first.person_id, second.person_id, reason="duplicate", operator="tester", apply=True
    )

    assert report.refusal == "refused: research-confirmed identities point at distinct subjects"


def check_split_allows_an_empty_compatible_named_household(factory: StoreFactory) -> None:
    """An explicitly named, empty household is safe to reuse without overwriting it."""
    store, source_household = _seeded(factory)
    source_person = Person(
        person_id=PersonId("person-empty-household-source"),
        household_id=source_household,
        full_name="Empty Household Source",
        kind=PersonKind.candidate,
    )
    destination_household = HouseholdId("hh-empty-household-destination")
    destination_person = PersonId("person-empty-household-destination")
    store.add_person(source_person)
    store.create_household(destination_household, "Explicitly empty")
    ref = SourceRecordRef(
        source_kind="manual_seed",  # type: ignore[arg-type]
        upstream_id="empty-household-source",
        observed_at=datetime(2026, 8, 4, tzinfo=UTC),
        payload_fingerprint="c" * 64,
    )
    store.record_source_ref(source_person.person_id, ref)

    result = store.repair_split(
        source_person.person_id,
        [ref],
        reason="incorrect attachment",
        operator="tester",
        new_person_id=destination_person,
        new_household_id=destination_household,
        apply=True,
    )

    assert result.applied
    assert store.person_for_source(ref.source_kind, ref.upstream_id) == destination_person


def check_age_does_not_create_retention_candidates(factory: StoreFactory) -> None:
    """A 400-day unmatched raw hit remains useful history on every store."""

    store = factory()
    now = datetime(2026, 8, 4, tzinfo=UTC)
    raw_hit = RawHit(
        hit_id=HitId("hit-retention-400-day-conformance"),
        feed_id="retention-conformance",
        url="https://example.test/retention/400-day-history",
        title="Useful unmatched history",
        fetched_at=now - timedelta(days=400),
        dedupe_hash="a" * 64,
    )
    assert store.record_raw_hit(raw_hit)

    candidates = store.retention_candidates(now=now)
    assert (candidates.raw_hits, candidates.dnt_hits) == (0, 0)
    assert candidates.vault_references == ()
    assert store.apply_expired_raw_hits(now=now) == (0, 0)
    assert store.record_raw_hit(raw_hit) is False


def check_identity_tombstones_preserve_queue_and_watch_resolution(factory: StoreFactory) -> None:
    """Direct queue/watch calls resolve tombstoned people and refuse unknown people."""
    store, household = _seeded(factory)
    person = Person(
        person_id=PersonId("person-watch-alias"),
        household_id=household,
        full_name="Alias Watch",
        kind=PersonKind.candidate,
    )
    store.add_person(person)
    now = datetime(2026, 8, 4, tzinfo=UTC)
    raw_hit = RawHit(
        hit_id=HitId("hit-watch-alias"),
        feed_id="conformance",
        url="https://example.test/watch-alias",
        title="Ordinary public item",
        fetched_at=now,
        dedupe_hash="f" * 64,
    )
    legacy_match = Match(
        match_id=MatchId("match-watch-alias"),
        hit_id=raw_hit.hit_id,
        person_id=person.person_id,
        household_id=household,
        score=1.0,
    )
    legacy_event = WatchEvent(
        person_id=person.person_id,
        match_id=legacy_match.match_id,
        kind=EventKind.milestone,
        occurred_at=now,
        summary="Legacy item",
    )
    assert store.record_raw_hit(raw_hit)
    assert store.held_raw_hits() == ()
    held = raw_hit.model_copy(
        update={"hit_id": HitId("hit-watch-held"), "dedupe_hash": "d" * 64, "dnt_class": True}
    )
    assert store.record_raw_hit(held)
    assert store.held_raw_hits() == (held,)
    held_read = store.held_raw_hits()[0]
    held_read.title = "mutated reader copy"
    assert store.held_raw_hits() == (held,)
    store.record_match(legacy_match)
    assert store.matches_for_hit(raw_hit.hit_id) == (legacy_match,)
    store.record(legacy_event)

    # The legacy rows retain B as their provenance person after B is tombstoned into A.
    # Every direct store path below must consult B's *effective* household rather than the
    # stale household carried by its old queue/match/event row.
    canonical_household = HouseholdId("hh-watch-canonical")
    canonical = Person(
        person_id=PersonId("person-watch-canonical"),
        household_id=canonical_household,
        full_name="Canonical Watch",
        kind=PersonKind.candidate,
    )
    store.create_household(canonical_household, "Canonical", people=[canonical])
    source_ref = SourceRecordRef(
        source_kind="manual_seed",  # type: ignore[arg-type]
        upstream_id="watch-alias-source",
        observed_at=now,
        payload_fingerprint="e" * 64,
    )
    store.record_source_ref(person.person_id, source_ref)
    assert store.repair_merge(
        canonical.person_id, person.person_id, reason="duplicate", operator="tester", apply=True
    ).applied

    store.fire(
        CandidateEvent(
            household=household,
            person=person.person_id,
            kind=EntryKind.manual_seed,
            strength=1.0,
            fired_at=now,
            surfaced_by=MANUAL_SEED_SURFACED_BY,
        )
    )
    assert getattr(store, "queue")
    assert store.possible_matches()
    assert store.operator_bucket()
    assert store.events_for_digest()
    store.record_match(legacy_match.model_copy(update={"match_id": MatchId("allowed-match")}))
    store.record(legacy_event.model_copy(update={"summary": "Allowed item"}))
    with raises(PermissionError, "unresolved match people must fail closed"):
        store.record_match(
            legacy_match.model_copy(update={"person_id": PersonId("missing-person")})
        )


def check_phase88_feed_and_smtp_evidence_is_append_only_and_idempotent(
    factory: StoreFactory,
) -> None:
    store: Any = factory()
    now = datetime(2026, 8, 8, 12, tzinfo=UTC)
    pack = FeedCertificationPack(
        certification_id="cert-conformance",
        feed_id="feed-conformance",
        capability_kind="incident_feed",
        scope="recorded_fixture",
        revision=1,
        capture_provenance_ref="fixture:conformance",
        capture_sha256="a" * 64,
        automated_access="fixture_only",
        permitted_use_ref="fixture:test-only",
        transport="recorded",
        latency_semantics="fixture timestamps",
        event_identity_fields=("event_id",),
        revision_identity_fields=("revision_id",),
        correction_semantics="single parent",
        deletion_semantics="tombstone",
        outage_semantics="recorded failure",
        reviewed_by="conformance",
        review_evidence_ref="test:phase88",
        reviewed_at=now,
    )
    store.append_feed_certification(pack)
    store.append_feed_certification(pack)
    assert store.feed_certifications(pack.feed_id) == [pack]
    raw_observation: dict[str, object] = {
        "replay_id": "replay-conformance",
        "feed_id": pack.feed_id,
        "upstream_event_id": "event",
        "upstream_revision_id": "revision",
        "operation": "upsert",
        "supersedes_revision_id": None,
        "published_at": now,
        "available_at": now + timedelta(seconds=1),
        "captured_at": now + timedelta(seconds=2),
        "source_url": "https://fixture.example.test/event",
        "title": "fixture",
        "body_snippet": "bounded",
        "incident_location": None,
        "dnt_class": False,
    }
    raw_observation["observation_id"] = recorded_observation_id(raw_observation)
    raw_observation["content_sha256"] = recorded_observation_checksum(raw_observation)
    observation = RecordedFeedObservation.model_validate(raw_observation)
    assert store.append_recorded_feed_observation(observation)
    assert store.recorded_feed_observations(observation.replay_id) == [observation]
    assert store.recorded_feed_revisions(observation.feed_id) == [observation]
    sample = FeedTimingSample(
        sample_id="timing-conformance",
        feed_id=pack.feed_id,
        upstream_event_id="event",
        upstream_revision_id="revision",
        scope="recorded_fixture",
        stage="matching",
        started_at=now,
        completed_at=now + timedelta(seconds=2),
        duration_seconds=2,
        evidence_ref="test:phase88",
    )
    assert store.append_feed_timing_sample(sample)
    assert not store.append_feed_timing_sample(sample)
    request_key_sha256 = "b" * 64
    payload_sha256 = "c" * 64
    send_claim_token = "conformance-claim"
    send_claim_sha256 = hashlib.sha256(send_claim_token.encode()).hexdigest()
    attempt = SmtpDrillAttempt(
        drill_id="drill-conformance",
        request_key_sha256=request_key_sha256,
        request_fingerprint=smtp_drill_request_fingerprint(
            request_key_sha256=request_key_sha256,
            operator="conformance-operator",
            recipient="club@example.test",
            payload_sha256=payload_sha256,
        ),
        operator="conformance-operator",
        recipient="club@example.test",
        payload_sha256=payload_sha256,
        attempted_at=now,
        send_claim_sha256=send_claim_sha256,
        send_lease_expires_at=now + timedelta(minutes=5),
    )
    result = SmtpDrillResult(
        result_id="drill-result-conformance",
        drill_id=attempt.drill_id,
        status="accepted",
        completed_at=now + timedelta(seconds=1),
        transport_message_id="<conformance@example.test>",
        completed_by="conformance-operator",
        evidence_ref="test:phase88:accepted",
        evidence_checksum="d" * 64,
        completion_kind="sender",
    )
    assert store.begin_smtp_drill(attempt) == attempt
    assert store.begin_smtp_drill(attempt) == attempt
    assert store.smtp_drill_results() == [(attempt, None)]
    with raises(PermissionError, "sender completion needs the active plaintext capability"):
        store.finish_smtp_drill(result, send_claim_token=send_claim_token)
    reconciliation = result.model_copy(
        update={
            "result_id": "drill-result-invalid-reconciliation-claim",
            "completion_kind": "reconciliation",
            "attended_takeover": True,
        }
    )
    with raises(PermissionError, "reconciliation cannot borrow a sender capability"):
        store.finish_smtp_drill(reconciliation, send_claim_token=send_claim_token)
    with store.smtp_drill_send_operation(attempt.drill_id, send_claim_token):
        assert store.finish_smtp_drill(result, send_claim_token=send_claim_token) == result
    assert store.smtp_drill_results() == [(attempt, result)]


def check_retention_classification_history_is_durable_and_idempotent(
    factory: StoreFactory,
) -> None:
    store = factory()
    at = datetime(2026, 9, 8, 12, tzinfo=UTC)
    hit = RawHit(
        hit_id=HitId("hit-retention-conformance"),
        feed_id="retention-conformance",
        url="https://example.test/retention",
        title="durable history",
        body_snippet="retained source occurrence",
        published_at=at,
        fetched_at=at,
        dedupe_hash="9" * 64,
    )
    assert store.record_raw_hit(hit)
    retained = RetentionDecision(
        subject_kind="raw_hit",
        subject_id=str(hit.hit_id),
        artifact_class=ArtifactClass.useful_history,
        live_reference_count=0,
        decided_at=at,
        decided_by="conformance",
    )
    disposal = RetentionDecision(
        subject_kind="raw_hit",
        subject_id=str(hit.hit_id),
        artifact_class=ArtifactClass.disposable,
        disposal_reason=DisposalReason.demonstrably_disposable,
        disposal_basis_ref="conformance:verified-disposable",
        live_reference_count=0,
        decided_at=at + timedelta(seconds=1),
        decided_by="conformance",
    )
    assert store.append_retention_decisions((retained, disposal)) == (retained, disposal)
    assert store.retention_decisions("raw_hit", str(hit.hit_id)) == (retained, disposal)
    assert store.retention_decision("raw_hit", str(hit.hit_id)) == disposal
    first = store.backfill_retention_classifications(
        operation_key="retention-conformance-v1",
        decided_at=at + timedelta(seconds=2),
        decided_by="conformance",
    )
    second = store.backfill_retention_classifications(
        operation_key="retention-conformance-v1",
        decided_at=at + timedelta(seconds=3),
        decided_by="different-retry",
    )
    assert second == first


#: Every named check in the suite, so a caller can parametrise over them and see each one
#: named in its CI output.
STORE_INVARIANT_CHECKS: tuple[Callable[[StoreFactory], None], ...] = (
    check_unknown_is_the_default,
    check_research_never_resolves_absent,
    check_deterministic_absent_is_allowed,
    check_research_contributed_is_sticky,
    check_slot_transitions_are_monotone,
    check_facts_supersede_never_overwrite,
    check_valid_from_is_the_source_date,
    check_undated_confidence_is_capped,
    check_llm_research_requires_provenance,
    check_dnt_facts_are_readable,
    check_retired_dnt_class_does_not_block_raw_hits_or_events,
    check_render_state_machine,
    check_every_research_run_persists,
    check_household_research_run_history_is_complete,
    check_research_exhaustion_cause_round_trips,
    check_structured_research_reasons_round_trip,
    check_cache_key_is_unique,
    check_call_log_attribution_never_crosses_populations,
    check_appearances_are_append_only,
    check_digest_appearance_records_multiple_households,
    check_the_resolving_fact_and_the_resolver_describe_one_event,
    check_slot_correction_preserves_sticky_research_contributed,
    check_household_facts_for_release_contract,
    check_queue_writes_carry_surfaced_by,
    check_dial_writes_round_trip_with_reason,
    check_the_same_entry_inside_its_cooldown_does_not_refire,
    check_a_stronger_different_entry_overrides_the_cooldown,
    check_manual_seed_bypasses_an_active_detector_cooldown,
    check_weaker_or_equal_different_entries_do_not_override_cooldown,
    check_evidence_replay_after_cooldown_never_duplicates,
    check_anchor_index_replacement_round_trips,
    check_monitor_cycle_receipts_and_schedule_round_trip,
    check_monitor_subject_ingestion_is_atomic,
    check_identity_source_records_and_decisions_round_trip,
    check_identity_holds_round_trip,
    check_identity_repair_overlays_preserve_source_lineage,
    check_merge_refuses_ambiguous_research_identity_history,
    check_split_allows_an_empty_compatible_named_household,
    check_age_does_not_create_retention_candidates,
    check_retention_classification_history_is_durable_and_idempotent,
    check_identity_tombstones_preserve_queue_and_watch_resolution,
    check_phase88_feed_and_smtp_evidence_is_append_only_and_idempotent,
    check_promoted_store_protocols,
    # ADR-0021: the repeatable-evidence layer rides the same suite as the slots it sits
    # beside, so the fake and Postgres can never disagree about it.
    *EVIDENCE_RECORD_CHECKS,
    # ADR-0020 OP7: the widened relationship table rides the same suite, so the fake and
    # Postgres cannot disagree about which origin a reader sees.
    *RESEARCH_RELATIONSHIP_CHECKS,
    # E22/E27: policy reads and append-only remaps have one contract on both stores.
    *REMAP_RECORD_CHECKS,
    # Issue #618 S3: the six-dimension named-feature persistence layer rides the same
    # suite, so the fake and Postgres can never disagree about an as-of read or the
    # admission ledger's compare-and-set discipline.
    *FEATURE_PERSISTENCE_CHECKS,
    # Issue #596 S2: versioned legacy rows and immutable assessment history share one
    # store contract on both implementations.
    *ASSESSMENT_PERSISTENCE_CHECKS,
)


def check_store_invariants(factory: StoreFactory) -> None:
    """Run the whole suite against one implementation."""
    for check in STORE_INVARIANT_CHECKS:
        check(factory)


__all__ = [
    "EVIDENCE_RECORD_CHECKS",
    "RESEARCH_RELATIONSHIP_CHECKS",
    "STORE_INVARIANT_CHECKS",
    "StoreFactory",
    "StoreUnderTest",
    "check_a_supersession_must_name_an_edge_on_file",
    "check_age_does_not_create_retention_candidates",
    "check_contradicted_evidence_stays_visible_and_negative",
    "check_evidence_append_is_idempotent_and_append_only",
    "check_evidence_record_ordering_is_deterministic",
    "check_evidence_records_filter_by_category",
    "check_evidence_records_never_resolve_a_slot",
    "check_evidence_records_repeat_under_one_category",
    "check_evidence_records_round_trip_every_field",
    "check_relationship_edge_ordering_is_deterministic",
    "check_relationship_edges_are_scoped_to_their_household",
    "check_relationship_edges_never_resolve_a_slot",
    "check_research_relationship_append_is_idempotent_and_append_only",
    "check_research_relationships_do_not_reach_the_first_party_read",
    "check_research_relationships_round_trip",
    "check_undated_research_relationships_round_trip",
    "check_superseded_relationships_leave_the_default_read",
    "check_appearances_are_append_only",
    "check_anchor_index_replacement_round_trips",
    "check_cache_key_is_unique",
    "check_deterministic_absent_is_allowed",
    "check_dial_writes_round_trip_with_reason",
    "check_digest_appearance_records_multiple_households",
    "check_dnt_facts_are_readable",
    "check_every_research_run_persists",
    "check_household_research_run_history_is_complete",
    "check_facts_supersede_never_overwrite",
    "check_identity_holds_round_trip",
    "check_identity_repair_overlays_preserve_source_lineage",
    "check_merge_refuses_ambiguous_research_identity_history",
    "check_split_allows_an_empty_compatible_named_household",
    "check_identity_tombstones_preserve_queue_and_watch_resolution",
    "check_identity_source_records_and_decisions_round_trip",
    "check_monitor_cycle_receipts_and_schedule_round_trip",
    "check_monitor_subject_ingestion_is_atomic",
    "check_promoted_store_protocols",
    "check_phase88_feed_and_smtp_evidence_is_append_only_and_idempotent",
    "check_llm_research_requires_provenance",
    "check_queue_writes_carry_surfaced_by",
    "check_manual_seed_bypasses_an_active_detector_cooldown",
    "check_weaker_or_equal_different_entries_do_not_override_cooldown",
    "check_evidence_replay_after_cooldown_never_duplicates",
    "check_the_same_entry_inside_its_cooldown_does_not_refire",
    "check_a_stronger_different_entry_overrides_the_cooldown",
    "check_the_resolving_fact_and_the_resolver_describe_one_event",
    "check_slot_correction_preserves_sticky_research_contributed",
    "check_household_facts_for_release_contract",
    "check_render_state_machine",
    "check_research_exhaustion_cause_round_trips",
    "check_structured_research_reasons_round_trip",
    "check_research_contributed_is_sticky",
    "check_retention_classification_history_is_durable_and_idempotent",
    "check_research_never_resolves_absent",
    "check_slot_transitions_are_monotone",
    "check_store_invariants",
    "check_undated_confidence_is_capped",
    "check_unknown_is_the_default",
    "check_valid_from_is_the_source_date",
    "raises",
]
