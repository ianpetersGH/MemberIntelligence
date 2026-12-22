# ruff: noqa: F401, F403, F405, F811
"""The store invariant suite (Architecture E.3, MVP step 1 AC).

One suite, two implementations: ``InMemoryStore`` today and Postgres at step 1 must pass
it *identically*. That identity is the whole reason other agents may unit-test against the
fake and still trust their invariant assumptions.

An implementation under test must expose the ``store`` write APIs plus two setup helpers —
``create_household(household, label, *, applicable=None)`` and ``render_status(render_id)``.
Household creation is ``ingest``'s job in production, so step 1 either exposes those
helpers or wraps itself in a thin adapter for the suite.

The suite deliberately imports no test framework: it uses plain assertions and a local
``raises`` helper, so ``promptfoo``, CI and any runner can execute it unchanged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol

from mip_contracts.confidence import UndatedConfidencePolicy
from mip_contracts.domain import FactHalf, NewFact, Person, ResearchFlags
from mip_contracts.entry import MANUAL_SEED_SURFACED_BY, CandidateEvent
from mip_contracts.enums import (
    CallSite,
    DateStatus,
    EntryKind,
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
from mip_contracts.evaluation import EvaluationStore, WorkbenchStore
from mip_contracts.identity import IdentityHold, MergeDecision, SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, RunId
from mip_contracts.render import RenderDoc
from mip_contracts.slot_semantics import ClaimRemapRecord
from mip_contracts.store import (
    ActivationStore,
    CallLogReader,
    DeliveryReceiptStore,
    EvidencePolicyStore,
    EvidenceRecordStore,
    FeatureAdmissionStore,
    FeatureMeasurementStore,
    GraphCoreStore,
    IdentitySpineStore,
    QueueReader,
    ResearchFlagsWriter,
    ResearchRelationshipStore,
    ResearchRunStore,
    RetrievalPromotionStore,
    RunStateReader,
    ScoreReader,
    Store,
    TransactionalStore,
)
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_contracts.watch import AnchorIndexRow, RawHit, WatchEvent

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

    def append_claim_remap_record(self, record: ClaimRemapRecord) -> ClaimRemapRecord: ...

    def claim_remap_records_for(self, run_id: RunId) -> tuple[ClaimRemapRecord, ...]: ...

    def undated_confidence_policy(self) -> UndatedConfidencePolicy: ...

    def lookup(self, cache_key: str) -> Any: ...

    def create_draft(self, doc: RenderDoc) -> Any: ...

    def transition(self, render_id: Any, to: RenderStatus, by: str) -> None: ...

    def record_appearance(self, household: HouseholdId, render_id: Any, at: datetime) -> None: ...

    def fire(self, event: CandidateEvent) -> None: ...

    def set(self, dial: str, value: float | bool, reason: str) -> None: ...

    def get(self, dial: str) -> Any: ...

    def replace_anchor_index(self, rows: list[AnchorIndexRow]) -> Any: ...

    def read_anchor_index(self) -> tuple[list[AnchorIndexRow], Any]: ...

    def record_raw_hit(self, hit: RawHit, *, actor: str = "watch") -> bool: ...

    def record(self, event: WatchEvent, *, actor: str = "watch") -> Any: ...

    def events_for_digest(self) -> list[WatchEvent]: ...

    def add_person(self, person: Person) -> PersonId: ...

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None: ...

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]: ...

    def person_for_source(self, source_kind: Any, upstream_id: str) -> PersonId | None: ...

    def record_identity_hold(self, hold: IdentityHold) -> None: ...

    def open_identity_holds(self) -> list[IdentityHold]: ...

    def record_merge_decision(self, decision: MergeDecision) -> None: ...

    def merge_decisions_for(self, person_id: PersonId) -> list[MergeDecision]: ...

    def queued_candidates(self) -> list[Any]: ...

    def set_research_flags(self, household: HouseholdId, flags: ResearchFlags) -> None: ...

    def latest_run(self, household: HouseholdId, call_site: CallSite) -> Any: ...

    def get_run(self, run_id: RunId) -> Any: ...

    def run_state_rows(self) -> list[Any]: ...

    def scores_for(self, household: HouseholdId) -> list[Any]: ...

    def transaction(self) -> Any: ...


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
