"""``store`` — persistence and invariants (Architecture B.2).

**Depth: REAL** (MVP step 1). :mod:`mip_store.migrations` ships the five-migration chain
starting at ``0001_baseline.sql`` — the full Tech §2 DDL: every table, the CHECK constraints,
the ``dnt`` trigger, the UNKNOWN column default plus insert trigger, ``cache_key`` uniqueness,
the render state machine, automatic ``audit`` rows on folio writes, and the least-privilege
role set with ``operator`` and ``render_ro`` at its base. Pre-reset migration numbers cited in
historical records resolve at the git tag ``pre-baseline-reset``. :class:`~mip_store.postgres.PostgresStore` implements the Architecture C.2
write APIs on top of it.

The rule this package exists to hold: **every invariant exists twice** — a typed pre-check
in the write API, so callers get an error naming the rule they broke, and a constraint or
trigger in the database, so the rule still holds for anything that bypasses the API. The
two halves are tested separately (``test_postgres_invariants`` drives the API,
``test_postgres_bypass`` drives raw SQL past it).

``PostgresStore`` and ``InMemoryStore`` (in ``mip_contracts.testing``) are held to the
*same* invariant suite — ``mip_contracts.testing.conformance.STORE_INVARIANT_CHECKS`` —
because every other component unit-tests against the fake and must be able to trust it
(Architecture E.3).

Getting a store::

    from mip_store import open_store
    store = open_store()                       # DSN from MIP_PG_DSN
    store = open_store("postgresql://…")       # or explicit
    store = open_store(migrate=False)          # schema already current

``StubStore`` remains for components that legitimately have no database: reads answer,
writes refuse.
"""

from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.domain import (
    DialValue,
    EnrichCacheRow,
    Fact,
    GraphEdge,
    HouseholdSnapshot,
    NewFact,
    RunStateRow,
    ScoreRow,
    Slot,
)
from mip_contracts.entity_resolution import PersistedRouteEvidence
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import RenderStatus, ResolvedBy, SlotState
from mip_contracts.errors import NotInMVP
from mip_contracts.identity import (
    IdentityHold,
    IdentityRepairResult,
    MergeDecision,
    SourceRecordRef,
)
from mip_contracts.ids import DeedId, EventId, FactId, HouseholdId, PersonId, RenderId, RunId
from mip_contracts.ingest import DateRange, TerritorialDeedRecord
from mip_contracts.outcomes import Correction, OutcomeEvent, OutreachLogEntry, RejectionRecord
from mip_contracts.render import RenderDoc, RenderGateProof, RenderPeriod
from mip_contracts.research import ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_contracts.store import HouseholdFacts
from mip_contracts.watch import (
    AnchorIndexRow,
    IndexStamp,
    Match,
    RawHit,
    WatchEvent,
    WatchOperatorItem,
)

from .errors import CONSTRAINT_TO_ERROR, SQLSTATE_TO_ERROR, StoreNotConfigured, translate
from .migrations import apply_migrations, discover
from .postgres import (
    DOCUMENTED_DIVERGENCES,
    DSN_ENV_VAR,
    MIGRATE_DSN_ENV_VAR,
    NOT_IN_MVP_SURFACES,
    PostgresStore,
    resolve_dsn,
    resolve_migrate_dsn,
)
from .retrieval_postgres import (
    PostgresRetrievalStore,
    RetrievalStoreConflict,
    RetrievalStoreNotConfigured,
    harden_retrieval_runtime_grants,
    open_retrieval_store,
)

#: Where the schema lives. Named so nobody invents a second home for it.
MIGRATIONS_PACKAGE = "mip_store.migrations"

_ARRIVES = "a configured Postgres (see mip_store.open_store)"


def open_store(
    dsn: str | None = None,
    *,
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
    migrate: bool = True,
    migrate_dsn: str | None = None,
    actor: str = "store",
) -> PostgresStore:
    """The composition root every other component calls.

    Refuses to start rather than falling back to something that looks like a store and
    isn't: a silent in-memory fallback is how a night's writes quietly go nowhere.
    """
    return PostgresStore.connect(
        dsn,
        inventory=inventory,
        migrate=migrate,
        migrate_dsn=migrate_dsn,
        actor=actor,
    )


class StubStore:
    """A contract-conformant no-op store, for callers with no database.

    Reads answer with empty-but-correctly-shaped values; domain writes raise
    :class:`~mip_contracts.errors.NotInMVP`. Phase 4.5's watch substrate and Phase 4.6's
    explicitly required in-process DialStore are narrow exceptions. A stub store that
    accepted folio writes would let a
    caller believe a row landed — precisely the class of bug the single-writer discipline
    exists to prevent.
    """

    def __init__(self, *, inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY) -> None:
        self.inventory = inventory
        # Phase 4.6 explicitly promotes DialStore in all three stores. This is the one
        # durable-looking write a StubStore accepts; its lifetime is intentionally local.
        self._dials: dict[str, DialValue] = {}
        self._anchors: list[AnchorIndexRow] = []
        self._stamp: IndexStamp | None = None
        self._hits: dict[str, RawHit] = {}
        self._matches: dict[str, Match] = {}
        self._events: list[WatchEvent] = []
        self._route_evidence: dict[tuple[str, str, str, str, str], PersistedRouteEvidence] = {}
        self.health_events: list[dict[str, object]] = []

    # -- reads: empty is an answer -------------------------------------------------------

    def snapshot(self, household: HouseholdId, as_of: datetime | None = None) -> HouseholdSnapshot:
        return HouseholdSnapshot(
            household_id=household,
            label=str(household),
            as_of=as_of,
            slots=[
                Slot(
                    household_id=household,
                    slot_name=spec.slot_name,
                    family=spec.family,
                    value_weight=spec.value_weight,
                )
                for spec in self.inventory
            ],
        )

    def facts_for(self, household: HouseholdId, as_of: datetime | None = None) -> list[Fact]:
        return []

    def facts_for_person(self, person: PersonId) -> list[Fact]:
        return []

    def household_facts_for_release(
        self, household: HouseholdId | None = None
    ) -> list[HouseholdFacts]:
        return []

    def list_households(self) -> list[HouseholdId]:
        return []

    def lookup(self, cache_key: str) -> ResearchRunRecord | None:
        return None

    def reserve_panel_slot(self, week_key: str, max_count: int) -> bool:
        raise NotInMVP("store.ResearchRunStore.reserve_panel_slot", "Phase 4.4")

    def get_run(self, run_id: RunId) -> ResearchRunRecord | None:
        return None

    def research_runs_for_household(self, household: HouseholdId) -> tuple[ResearchRunRecord, ...]:
        return ()

    def get(self, dial: str) -> DialValue | None:
        return self._dials.get(dial)

    def list_dials(self) -> list[DialValue]:
        return [self._dials[name] for name in sorted(self._dials)]

    def record_health_event(
        self,
        *,
        component: str,
        event_type: str,
        source: str,
        error_type: str,
        at: datetime,
    ) -> None:
        self.health_events.append(
            {
                "component": component,
                "event_type": event_type,
                "source": source,
                "error_type": error_type,
                "at": at,
            }
        )

    def subscribed_households(self) -> list[HouseholdId]:
        return []

    def outreach_for(self, render_id: RenderId) -> list[OutreachLogEntry]:
        return []

    def recent_digest_ranked_row_counts(self, limit: int) -> list[int]:
        return []

    def rejection_records(self, since: datetime | None = None) -> list[RejectionRecord]:
        return []

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], IndexStamp | None]:
        return list(self._anchors), self._stamp

    def events_for_digest(self) -> list[WatchEvent]:
        return list(self._events)

    def possible_matches(self) -> list[Match]:
        return [row for row in self._matches.values() if row.state.value == "possible"]

    def operator_bucket(self) -> list[WatchOperatorItem]:
        items: list[WatchOperatorItem] = []
        for match in self.possible_matches():
            hit = self._hits.get(str(match.hit_id))
            items.append(
                WatchOperatorItem(
                    match=match,
                    seen_at=(hit.fetched_at or hit.published_at) if hit is not None else None,
                )
            )
        return items

    def run_state_rows(self) -> list[RunStateRow]:
        return []

    def read_enrich_cache(
        self, household: HouseholdId, field_name: str, source: str
    ) -> EnrichCacheRow | None:
        return None

    def read_territorial_deeds(self, since: datetime | None = None) -> list[TerritorialDeedRecord]:
        return []

    def record_route_evidence(self, evidence: list[PersistedRouteEvidence]) -> None:
        for row in evidence:
            key = (
                row.entity_name.casefold(),
                row.route,
                row.address_join_key,
                row.origin_kind,
                row.origin_ref,
            )
            self._route_evidence[key] = row

    def route_evidence_for(self, entity_name: str, route: str) -> list[PersistedRouteEvidence]:
        identity = entity_name.casefold()
        return [
            row
            for key, row in self._route_evidence.items()
            if key[0] == identity and key[1] == route
        ]

    # Phase 7.4 identity reads answer empty; identity writes refuse instead of claiming a
    # source record or decision survived without the durable store.
    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]:
        del person_id
        return []

    def person_for_source(self, source_kind: object, upstream_id: str) -> PersonId | None:
        del source_kind, upstream_id
        return None

    def open_identity_holds(self) -> list[IdentityHold]:
        return []

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]:
        del person_id
        return []

    def person_by_id(self, person_id: PersonId) -> object | None:
        del person_id
        return None

    def people_for_name_municipality(self, name: str, municipality: str) -> list[object]:
        del name, municipality
        return []

    # -- writes: a design error without a database ---------------------------------------

    def write_enrich_cache(self, row: EnrichCacheRow) -> None:
        raise NotInMVP("store.EnrichCacheStore.write_enrich_cache", _ARRIVES)

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None:
        del person_id, ref
        raise NotInMVP("store.IdentitySpineStore.record_source_ref", _ARRIVES)

    def record_identity_hold(self, hold: IdentityHold) -> None:
        del hold
        raise NotInMVP("store.IdentitySpineStore.record_identity_hold", _ARRIVES)

    def record_merge_decision(self, decision: MergeDecision) -> None:
        del decision
        raise NotInMVP("store.IdentitySpineStore.record_merge_decision", _ARRIVES)

    def add_person(self, person: object) -> PersonId:
        del person
        raise NotInMVP("store.IdentitySpineStore.add_person", _ARRIVES)

    def update_person_from_source(self, person: object) -> None:
        del person
        raise NotInMVP("store.IdentitySpineStore.update_person_from_source", _ARRIVES)

    def fill_person_identity_blanks(self, person: object) -> None:
        del person
        raise NotInMVP("store.IdentitySpineStore.fill_person_identity_blanks", _ARRIVES)

    def link_fact_source_refs(self, fact_id: FactId, refs: list[SourceRecordRef]) -> None:
        del fact_id, refs
        raise NotInMVP("store.IdentitySpineStore.link_fact_source_refs", _ARRIVES)

    def record_research_identity_subject(self, person_id: PersonId, subject: str) -> None:
        del person_id, subject
        raise NotInMVP("store.IdentitySpineStore.record_research_identity_subject", _ARRIVES)

    def repair_merge(
        self,
        person_a: PersonId,
        person_b: PersonId,
        *,
        reason: str,
        operator: str,
        apply: bool = False,
    ) -> IdentityRepairResult:
        del person_a, person_b, reason, operator, apply
        raise NotInMVP("store.IdentitySpineStore.repair_merge", _ARRIVES)

    def repair_split(
        self,
        person_id: PersonId,
        refs: list[SourceRecordRef],
        *,
        reason: str,
        operator: str,
        new_person_id: PersonId,
        new_household_id: HouseholdId,
        apply: bool = False,
    ) -> IdentityRepairResult:
        del person_id, refs, reason, operator, new_person_id, new_household_id, apply
        raise NotInMVP("store.IdentitySpineStore.repair_split", _ARRIVES)

    def write_territorial_deed(self, record: TerritorialDeedRecord) -> DeedId:
        raise NotInMVP("store.TerritorialDeedStore.write_territorial_deed", _ARRIVES)

    def update_household_geo(
        self, household: HouseholdId, *, municipality: str, geo_anchors: dict[str, object]
    ) -> None:
        raise NotInMVP("store.TerritorialDeedStore.update_household_geo", _ARRIVES)

    def append(self, fact: NewFact) -> FactId:
        raise NotInMVP("store.FactWriter.append", _ARRIVES)

    def corroborate(self, fact_id: FactId, run_id: RunId) -> None:
        raise NotInMVP("store.FactWriter.corroborate", _ARRIVES)

    def initialize(self, household: HouseholdId, slots: list[Slot]) -> None:
        raise NotInMVP("store.SlotResolver.initialize", _ARRIVES)

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None:
        raise NotInMVP("store.SlotResolver.resolve", _ARRIVES)

    def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None:
        raise NotInMVP("store.SlotResolver.correct", _ARRIVES)

    def fire(self, event: CandidateEvent) -> None:
        raise NotInMVP("store.QueueWriter.fire", _ARRIVES)

    def persist(self, run: ResearchRunRecord) -> RunId:
        raise NotInMVP("store.ResearchRunStore.persist", _ARRIVES)

    def create_draft(self, doc: RenderDoc, *, actor: str = "assembler") -> RenderId:
        del actor
        raise NotInMVP("store.RenderStore.create_draft", _ARRIVES)

    def transition(
        self,
        render_id: RenderId,
        to: RenderStatus,
        by: str,
        *,
        code_gate_passed: bool = False,
    ) -> None:
        del code_gate_passed
        raise NotInMVP("store.RenderStore.transition", _ARRIVES)

    def render_doc(self, render_id: RenderId) -> RenderDoc:
        raise KeyError(render_id)

    def delivered_digest(self, period: DateRange | RenderPeriod | str) -> RenderId | None:
        del period
        return None

    def record_render_rejection(self, render_id: RenderId, reasons: list[str]) -> None:
        raise NotInMVP("store.RenderStore.record_render_rejection", _ARRIVES)

    def alert_gate_proof(self, render_id: RenderId) -> RenderGateProof | None:
        del render_id
        return None

    def record_appearance(self, household: HouseholdId, render_id: RenderId, at: datetime) -> None:
        raise NotInMVP("store.OutcomeStore.record_appearance", _ARRIVES)

    def record_outcome(self, event: OutcomeEvent) -> None:
        raise NotInMVP("store.OutcomeStore.record_outcome", _ARRIVES)

    def record_outreach(self, correction: Correction) -> str:
        raise NotInMVP("store.OutcomeStore.record_outreach", _ARRIVES)

    def set(self, dial: str, value: float | bool, reason: str) -> None:
        if not reason.strip():
            raise ValueError("dial writes require a non-empty reason (F8.7)")
        self._dials[dial] = DialValue(
            dial=dial,
            value=value,
            reason=reason,
            set_at=datetime.now(tz=UTC),
        )

    def record(self, event: WatchEvent) -> EventId:
        event_id = event.event_id or EventId(f"event-{len(self._events) + 1:06d}")
        self._events.append(event.model_copy(update={"event_id": event_id}))
        return event_id

    def record_raw_hit(self, hit: RawHit) -> bool:
        if any(row.dedupe_hash == hit.dedupe_hash for row in self._hits.values()):
            return False
        self._hits[str(hit.hit_id)] = hit
        return True

    def record_match(self, match: Match) -> None:
        self._matches[str(match.match_id)] = match

    def replace_edges(self, edges: list[GraphEdge]) -> None:
        raise NotInMVP("store.GraphStore.replace_edges", _ARRIVES)

    def record_score(self, row: ScoreRow) -> None:
        raise NotInMVP("store.ScoreStore.record_score", _ARRIVES)

    def replace_anchor_index(self, rows: list[AnchorIndexRow]) -> IndexStamp:
        from datetime import UTC

        self._anchors = list(rows)
        # ASSUMPTION(Phase 4.5): the frozen row/write contract has person ids, not households.
        self._stamp = IndexStamp(
            built_at=datetime.now(tz=UTC),
            folio_count=len({row.person_id for row in rows}),
            anchor_count=len(rows),
        )
        return self._stamp


__all__ = [
    "CONSTRAINT_TO_ERROR",
    "DOCUMENTED_DIVERGENCES",
    "DSN_ENV_VAR",
    "MIGRATE_DSN_ENV_VAR",
    "MIGRATIONS_PACKAGE",
    "NOT_IN_MVP_SURFACES",
    "PostgresRetrievalStore",
    "SQLSTATE_TO_ERROR",
    "PostgresStore",
    "RetrievalStoreConflict",
    "RetrievalStoreNotConfigured",
    "StoreNotConfigured",
    "StubStore",
    "apply_migrations",
    "discover",
    "harden_retrieval_runtime_grants",
    "open_store",
    "open_retrieval_store",
    "resolve_dsn",
    "resolve_migrate_dsn",
    "translate",
]
