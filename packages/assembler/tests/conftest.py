"""Households built the way the pipeline will build them.

The golden snapshots in ``contracts`` resolve slots without a ``fact_ref`` (they exist to
exercise scoring, which reads states and weights). A *dossier* needs the fact behind the
slot — the claim, the URL, the date and the producing model — so these fixtures walk the
golden research runs through the same path ``research.map_passed_run`` will: append a fact
carrying the run id and the source, then resolve the slot pointing at that fact.

The category -> slot table below is a fixture convenience, not a second mapper: the real one
lives in ``research`` and is driven by
:data:`~mip_contracts.slots.DEFAULT_CATEGORY_TO_SLOTS` (F3.17).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from mip_assembler import DossierInputs, build_dossier, render_markdown
from mip_contracts.domain import EntryContext, NewFact, ReasonCode, ScoreRow
from mip_contracts.enums import (
    ClaimCategory,
    DossierEmphasis,
    EntryKind,
    Quadrant,
    ResearchClaimState,
    ResolvedBy,
    SlotState,
    SourceKind,
    Tier,
)
from mip_contracts.ids import HouseholdId
from mip_contracts.render import RenderDoc
from mip_contracts.research import ResearchRunRecord
from mip_contracts.testing.golden import (
    AMBIGUOUS_RUN,
    CONFIRMED_RUN,
    HH_COMMON,
    HH_JORDAN,
    HH_PRIVATE,
    NOT_FOUND_RUN,
    NOW,
    REFUSED_RUN,
    TRUNCATED_RUN,
)
from mip_contracts.testing.memory_store import InMemoryStore

#: Sentinel so a test can ask for an *unscored* dossier by passing ``score=None``.
_DEFAULT_SCORE = object()

CATEGORY_SLOT: dict[ClaimCategory, str] = {
    ClaimCategory.career: "exec_or_founder_role",
    ClaimCategory.capacity: "capacity_band",
    ClaimCategory.regional: "regional_property_tie",
    ClaimCategory.affiliation: "club_or_membership_affiliation",
    ClaimCategory.life_stage: "household_has_children",
    ClaimCategory.public_profile: "public_profile_prominence",
}

GENERATED_AT = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)


def seed_household(
    store: InMemoryStore,
    household: HouseholdId,
    label: str,
    *,
    operator_seeded: bool = True,
) -> None:
    store.create_household(household, label)
    store.set_entry_context(
        household,
        EntryContext(
            kind=EntryKind.manual_seed,
            strength=0.5,
            surfaced_by="Manually seeded by operator",
            fired_at=NOW,
        ),
    )
    if not operator_seeded:
        return
    fact_id = store.append(
        NewFact(
            household_id=household,
            category="operator_seed",
            body={
                "slot": "second_home_owner",
                "state": "CONFIRMED",
                "note": "Closing on an Alderbrook property in June, per the operator.",
            },
            source_kind=SourceKind.operator_seed,
            source_date=NOW.date(),
            confidence=0.7,
            created_by="operator",
        )
    )
    store.resolve(
        household, "second_home_owner", SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
    )


def apply_run(store: InMemoryStore, household: HouseholdId, run: ResearchRunRecord) -> None:
    """Persist the run and land its claims as facts + resolved slots (research's path)."""
    store.persist(run)
    store.apply_research_outcome(run)
    for claim in run.claims:
        slot_name = CATEGORY_SLOT[claim.category]
        slot = store.slots.get((household, slot_name))
        if slot is None or slot.state is not SlotState.UNKNOWN:
            continue
        fact_id = store.append(
            NewFact(
                household_id=household,
                category=claim.category.value,
                body={"claim": claim.claim},
                source_kind=SourceKind.llm_research,
                source_url=claim.source_url,
                source_date=claim.source_date,
                date_status=claim.date_status,
                research_run_id=run.run_id,
                confidence=0.8,
                created_by="research",
            )
        )
        store.resolve(
            household,
            slot_name,
            SlotState.CONFIRMED
            if claim.state is ResearchClaimState.CONFIRMED
            else SlotState.CONTRADICTED,
            fact_id,
            ResolvedBy.research,
        )


def score_for(
    household: HouseholdId,
    *,
    evidence: float,
    completeness: float,
    quadrant: Quadrant = Quadrant.promising_thin,
    tier: Tier = Tier.B,
) -> ScoreRow:
    """A hand-built row. ``scoring`` is a parallel package; the dossier only reads it."""
    return ScoreRow(
        household_id=household,
        fit=evidence,
        evidence_strength=evidence,
        completeness=completeness,
        quadrant=quadrant,
        tier=tier,
        families_evidenced=3,
        reason_codes=[
            ReasonCode(code="capacity_confirmed", phrase="Public capacity indicators confirmed"),
            ReasonCode(code="thin_picture", phrase="Thin picture — worth spending more on"),
        ],
        surfaced_by="Manually seeded by operator",
        model_version="mvp-0",
        computed_at=GENERATED_AT,
    )


@pytest.fixture
def generated_at() -> datetime:
    return GENERATED_AT


@pytest.fixture
def make_score() -> Callable[..., ScoreRow]:
    return score_for


@pytest.fixture
def seed() -> Callable[..., None]:
    return seed_household


@pytest.fixture
def build_dossier_for() -> Callable[..., tuple[RenderDoc, str]]:
    """``(store, household, score=...) -> (RenderDoc, markdown)`` — the whole step-7 path
    minus the store's draft row, which the lifecycle test exercises separately."""

    def _build(
        store: InMemoryStore,
        household: HouseholdId,
        *,
        score: ScoreRow | None = _DEFAULT_SCORE,
        emphasis: DossierEmphasis = DossierEmphasis.discovery,
    ) -> tuple[RenderDoc, str]:
        snapshot = store.snapshot(household)
        if score is _DEFAULT_SCORE:
            score = score_for(household, evidence=42.0, completeness=0.27)
        doc = build_dossier(
            DossierInputs(
                snapshot=snapshot,
                score=score,
                runs=list(store.research_runs.values()),
                emphasis=emphasis,
                generated_at=GENERATED_AT,
            )
        )
        return doc, render_markdown(doc)

    return _build


@pytest.fixture
def bare_store() -> InMemoryStore:
    """Seeded, never researched."""
    store = InMemoryStore()
    seed_household(store, HH_JORDAN, "Jordan Vale Household", operator_seeded=False)
    return store


@pytest.fixture
def operator_only_store() -> InMemoryStore:
    """Seeded by the operator and never researched — the step-10 loop's household.

    Its one evidence line is an operator assertion: dated (the seed date), marked
    ``operator``, and carrying no URL, because there is no public document to link.
    """
    store = InMemoryStore()
    seed_household(store, HH_JORDAN, "Jordan Vale Household")
    return store


@pytest.fixture
def confirmed_store() -> InMemoryStore:
    """The happy path: operator seed + a CONFIRMED research run with six sourced claims."""
    store = InMemoryStore()
    seed_household(store, HH_JORDAN, "Jordan Vale Household")
    apply_run(store, HH_JORDAN, CONFIRMED_RUN.record)
    return store


@pytest.fixture
def not_found_store() -> InMemoryStore:
    """A private household. Zero facts, no flag, still in rotation (F3.12)."""
    store = InMemoryStore()
    seed_household(store, HH_PRIVATE, "Private Family", operator_seeded=False)
    apply_run(store, HH_PRIVATE, NOT_FOUND_RUN.record)
    return store


@pytest.fixture
def refused_store() -> InMemoryStore:
    store = InMemoryStore()
    seed_household(store, HH_PRIVATE, "Private Family", operator_seeded=False)
    apply_run(store, HH_PRIVATE, REFUSED_RUN.record)
    return store


@pytest.fixture
def ambiguous_store() -> InMemoryStore:
    store = InMemoryStore()
    seed_household(store, HH_COMMON, "Common Name Household", operator_seeded=False)
    apply_run(store, HH_COMMON, AMBIGUOUS_RUN.record)
    return store


@pytest.fixture
def truncated_store() -> InMemoryStore:
    store = InMemoryStore()
    seed_household(store, HH_JORDAN, "Jordan Vale Household", operator_seeded=False)
    apply_run(store, HH_JORDAN, TRUNCATED_RUN.record)
    return store
