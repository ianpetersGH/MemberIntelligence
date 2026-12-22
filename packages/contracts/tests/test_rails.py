"""The named rails (MVP §3).

Each MVP shortcut is exactly where one of these rules would die, so each is shipped as a
named test *before* the behaviour it guards. These are structural: they assert the shape of
the types, not the behaviour of code that does not exist yet.
"""

from __future__ import annotations

import dataclasses
from datetime import UTC, datetime

import pytest

from mip_contracts.config import (
    AppConfig,
    ManualSeedFile,
    ManualSeedPerson,
    ReviewPolicyConfig,
    RoutingEntry,
    RoutingTable,
)
from mip_contracts.domain import ScoreRow, Slot, TieSummary
from mip_contracts.entity_resolution import Resolution, RouteEvidence
from mip_contracts.enums import (
    EntityTier,
    IdentityStatus,
    ResearchClaimState,
    ResolvedBy,
    Sensitivity,
    SlotState,
    TaskKind,
)
from mip_contracts.errors import ResearchAbsentForbidden, ReviewPolicyUnqualified
from mip_contracts.ids import HouseholdId, ModelRef, PersonId, RunId
from mip_contracts.render import RenderDoc, RenderSection
from mip_contracts.research import (
    RESEARCH_COMPLETENESS,
    EntityHypothesis,
    ResearchSeed,
)
from mip_contracts.research import ResearchConnector as ResearchConnectorProtocol
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_contracts.testing import GOLDEN_MANUAL_SEED, GOLDEN_RESEARCH_RUNS, InMemoryStore

HH = HouseholdId("hh-rails")


# --- Rail 1 · Research never resolves ABSENT (FR8, Core rail 1) -------------------------


def test_rail_research_claim_state_enum_contains_only_confirmed_and_contradicted() -> None:
    """ABSENT is unrepresentable at the type level, not merely forbidden."""
    assert set(ResearchClaimState) == {
        ResearchClaimState.CONFIRMED,
        ResearchClaimState.CONTRADICTED,
    }
    assert not hasattr(ResearchClaimState, "ABSENT")
    assert "ABSENT" not in {member.value for member in ResearchClaimState}


def test_rail_slot_model_rejects_research_absent() -> None:
    with pytest.raises(ValueError, match="never resolve ABSENT"):
        Slot(
            household_id=HH,
            slot_name="capacity_band",
            family=DEFAULT_SLOT_INVENTORY[0].family,
            state=SlotState.ABSENT,
            resolved_by=ResolvedBy.research,
        )


def test_rail_store_rejects_research_absent() -> None:
    store = InMemoryStore()
    store.create_household(HH, "Rails Household")
    with pytest.raises(ResearchAbsentForbidden):
        store.resolve(HH, "capacity_band", SlotState.ABSENT, None, ResolvedBy.research)


# --- Rail 2 · Ambiguity halts; NOT_FOUND does not (FR9, F3.12) --------------------------


def test_rail_ambiguous_parks_and_not_found_does_not() -> None:
    store = InMemoryStore()
    for name, expect_parked in (
        ("ambiguous_common_name", True),
        ("not_found_private", False),
    ):
        run = GOLDEN_RESEARCH_RUNS[name].record
        store.create_household(run.household_id, name)
        store.apply_research_outcome(run)
        flags = store.snapshot(run.household_id).research
        assert flags.research_blocked_ambiguous is expect_parked, (
            "parking a household for being hard to find is the never-ABSENT failure "
            "wearing a different hat (F3.12)"
        )


def test_rail_ambiguous_and_not_found_runs_carry_zero_claims() -> None:
    for name in ("ambiguous_common_name", "not_found_private"):
        run = GOLDEN_RESEARCH_RUNS[name].record
        assert run.identity_status is not IdentityStatus.CONFIRMED
        assert run.claims == [], "a run that is not CONFIRMED writes zero facts and zero slots"


def test_rail_refusal_is_operational_not_evidential() -> None:
    """A refusal is not a NOT_FOUND finding: branch on ``outcome`` first (F3.13)."""
    run = GOLDEN_RESEARCH_RUNS["refused_policy"].record
    assert run.outcome.value == "refused"
    assert run.refusal_reason
    assert run.searches_used == 0
    assert run.claims == []


# --- Rail 3 · Review policies are declared and qualified (X26) -------------------------


def test_rail_review_policy_refuses_undeclared_same_model() -> None:
    with pytest.raises(ReviewPolicyUnqualified, match="missing for configured reviewer"):
        AppConfig(
            routing=RoutingTable(
                entries=[
                    RoutingEntry(task=TaskKind.research_r2, chain=[ModelRef("vendor/model-a")]),
                    RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("vendor/model-a")]),
                ]
            ),
            review=ReviewPolicyConfig(policies=()),
        )


def test_rail_routing_table_accepts_distinct_reviewer_and_producer() -> None:
    table = RoutingTable(
        entries=[
            RoutingEntry(task=TaskKind.research_r2, chain=[ModelRef("vendor/model-a")]),
            RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("vendor/model-b")]),
        ]
    )
    assert table.chain_for(TaskKind.research_review) == [ModelRef("vendor/model-b")]


# --- Rail 4 · Every claim carries URL + date state (F3.18, F8.2a) ----------------------


def test_rail_a_dated_claim_without_a_date_is_a_broken_run() -> None:
    from mip_contracts.research import ResearchClaim

    with pytest.raises(ValueError, match="missing date field is a broken run"):
        ResearchClaim(
            claim_id="c1",  # type: ignore[arg-type]
            run_id=RunId("r1"),
            category=DEFAULT_SLOT_INVENTORY[0].research_categories[0],
            state=ResearchClaimState.CONFIRMED,
            claim="x",
            source_url="https://example.gov/x",
            source_date=None,
            date_status="dated",  # type: ignore[arg-type]
            confidence="high",  # type: ignore[arg-type]
        )


# --- Rail 6 · The typed ResearchSeed is the only thing that leaves the box (F9.10) ------


def test_rail_research_seed_is_a_frozen_dataclass_with_typed_extensions() -> None:
    assert dataclasses.is_dataclass(ResearchSeed)
    assert ResearchSeed.__dataclass_params__.frozen is True
    assert ResearchSeed.field_names() == (
        "name",
        "spouse_name",
        "municipality",
        "age_band",
        "occupation_hint",
        "disambiguators",
        "street_address",
        "birth_date",
        "birth_date_precision",
        "contact_anchors",
        "aliases",
        "attributed_context",
    )


def test_rail_research_seed_carries_a_street_address_only_as_a_typed_anchor() -> None:
    """ADR-0029: the address is a named, optional field — not a bag entry."""
    seed = ResearchSeed(
        name="Jane Doe",
        spouse_name=None,
        municipality="Alderbrook, NY",
        age_band="40s",
        occupation_hint=None,
        street_address="  638 Juniper Meadow   Road ",
    )
    assert seed.street_address == "638 Juniper Meadow Road"
    with pytest.raises(ValueError, match="street_address"):
        ResearchSeed(
            name="Jane Doe",
            spouse_name=None,
            municipality="Alderbrook, NY",
            age_band="40s",
            occupation_hint=None,
            street_address="   ",
        )


def test_rail_research_seed_has_no_behavioural_field() -> None:
    """Not because the prompt forbids it — because there is no field for it."""
    forbidden = {
        "postal_code",
        "zip",
        "spend",
        "visits",
        "scans",
        "folio",
        "dob",
        "date_of_birth",
        "notes",
    }
    assert not (set(ResearchSeed.field_names()) & forbidden)


def test_rail_the_inlet_collects_more_than_the_seed_can_carry() -> None:
    """The narrowing is structural. (``research.build_seed`` performs it; its own suite
    asserts the behaviour. Here we assert there is nowhere for the extra to go.)"""
    assert GOLDEN_MANUAL_SEED.notes, "the fixture must actually exercise a vaulted note"

    carried = set(ResearchSeed.field_names())
    collected = set(ManualSeedFile.model_fields) | set(ManualSeedPerson.model_fields)
    left_behind = collected - carried
    assert {"facts", "notes", "kind", "person"} <= left_behind, (
        "operator facts and vaulted notes must not have a route out of the box"
    )


def test_rail_manual_seed_rejects_a_street_address_in_municipality() -> None:
    """A field-shape check: the address is welcome, in its own field."""
    with pytest.raises(ValueError):
        ManualSeedPerson(name="Jane Doe", municipality="638 Juniper Meadow Rd", age_band="40s")
    person = ManualSeedPerson(
        name="Jane Doe",
        municipality="Alderbrook, NY",
        age_band="40s",
        street_address="638 Juniper Meadow Rd",
    )
    assert person.street_address == "638 Juniper Meadow Rd"


def test_rail_disambiguators_are_a_closed_enum() -> None:
    with pytest.raises(ValueError):
        ManualSeedPerson(
            name="Jane Doe",
            municipality="Brooklyn, NY",
            age_band="40s",
            disambiguators=["lives_at_638_juniper_meadow"],  # type: ignore[list-item]
        )


# --- Rail 8 · UNKNOWN is the default at creation (F2.6) --------------------------------


def test_rail_slot_state_defaults_to_unknown_on_the_model() -> None:
    slot = Slot(household_id=HH, slot_name="capacity_band", family=DEFAULT_SLOT_INVENTORY[0].family)
    assert slot.state is SlotState.UNKNOWN
    assert Slot.model_fields["state"].default is SlotState.UNKNOWN


def test_rail_unknown_is_the_default_in_the_store() -> None:
    """**The UNKNOWN-default test.** Asserted here against ``InMemoryStore``; the Postgres
    side of the same suite arrives at step 1 and must pass identically."""
    from mip_contracts.testing.conformance import check_unknown_is_the_default

    check_unknown_is_the_default(InMemoryStore)


# --- Rail 10 · No recommended sales action, no eligibility (F7.5, F9.1) ----------------


def test_rail_score_row_has_no_recommended_action_field() -> None:
    fields = set(ScoreRow.model_fields)
    assert not fields & {
        "recommended_action",
        "recommendation",
        "next_action",
        "suggested_action",
        "action",
    }


def test_rail_score_row_has_no_eligibility_field() -> None:
    fields = set(ScoreRow.model_fields)
    assert not fields & {"eligibility", "eligible", "approved", "decision"}


def test_rail_score_row_forbids_smuggling_one_in_at_runtime() -> None:
    with pytest.raises(ValueError):
        ScoreRow(
            household_id=HH,
            fit=10.0,
            evidence_strength=10.0,
            completeness=0.1,
            quadrant="unknown",  # type: ignore[arg-type]
            tier="C",  # type: ignore[arg-type]
            model_version="test",
            recommended_action="call them",  # type: ignore[call-arg]
        )


def test_rail_render_doc_has_no_action_section() -> None:
    fields = set(RenderDoc.model_fields) | set(RenderSection.model_fields)
    assert not fields & {"recommended_action", "next_step", "call_to_action"}


# --- Structural rails on the remaining contract types ----------------------------------


def test_rail_entity_hypothesis_has_no_claim_source_or_state_field() -> None:
    """A hypothesis structurally cannot become evidence (F3.8, Core rail 3)."""
    assert set(EntityHypothesis.model_fields) == {
        "entity_name",
        "hypothesized_link",
        "rationale",
    }
    with pytest.raises(ValueError):
        EntityHypothesis(
            entity_name="Hemlock Ridge Holdings LLC",
            hypothesized_link="surname",
            rationale="name semantics",
            source_url="https://example.com",  # type: ignore[call-arg]
        )


def test_rail_tie_summary_has_no_relationship_type_field() -> None:
    fields = set(TieSummary.model_fields)
    assert not fields & {"relationship", "relationship_type", "relation"}
    with pytest.raises(ValueError):
        TieSummary(
            member_id=PersonId("member-1"),
            kind="copresence",  # type: ignore[arg-type]
            normalized_weight=0.5,
            evidence={"co_scans": 3},  # type: ignore[arg-type]
            relationship_type="friend",  # type: ignore[call-arg]
        )


def test_rail_research_completeness_is_a_constant_not_a_field() -> None:
    """``ResearchConnector.completeness`` is a constant, never "complete" (F9 map, FR8).
    The implementation-side half of this rail lives in ``research``'s own suite."""
    assert RESEARCH_COMPLETENESS == "unestablished"
    annotation = ResearchConnectorProtocol.__annotations__["completeness"]
    assert "unestablished" in str(annotation)
    assert "complete" not in str(annotation).replace("unestablished", "")


def test_rail_resolution_binds_a_household_only_when_confirmed() -> None:
    assert Resolution(tier=EntityTier.unresolved).household is None
    with pytest.raises(ValueError, match="only tier=confirmed"):
        Resolution(tier=EntityTier.probable, household=HH)
    with pytest.raises(ValueError, match="independent corroborations"):
        Resolution(
            tier=EntityTier.confirmed,
            household=HH,
            corroborations=[RouteEvidence(route="parcel_tax_mailing_address", detail="one")],
        )
    ok = Resolution(
        tier=EntityTier.confirmed,
        household=HH,
        corroborations=[
            RouteEvidence(route="parcel_tax_mailing_address", detail="one"),
            RouteEvidence(route="dos_service_of_process", detail="two"),
        ],
    )
    assert ok.household == HH


def test_rail_dnt_is_readable_and_llm_provenance_remains_required() -> None:
    from mip_contracts.testing.conformance import (
        check_llm_research_requires_provenance,
    )

    assert Sensitivity.dnt.value == "dnt"
    check_llm_research_requires_provenance(InMemoryStore)


def test_rail_render_state_machine_blocks_delivery_from_draft() -> None:
    from mip_contracts.testing.conformance import check_render_state_machine

    check_render_state_machine(InMemoryStore)


def test_rail_grounded_claim_sentence_must_cite_a_slot() -> None:
    from mip_contracts.render import GroundedSentence

    with pytest.raises(ValueError, match="must cite at least one slot"):
        GroundedSentence(text="They sold the company.", kind="claim")  # type: ignore[arg-type]


def test_now_is_stable() -> None:
    """Guard against a fixture accidentally depending on wall-clock time."""
    from mip_contracts.testing.golden import NOW

    assert NOW == datetime(2026, 7, 30, 12, 0, 0, tzinfo=UTC)


def test_rail_seed_hashes_are_stable_for_a_seed_with_no_address() -> None:
    """ADR-0029 added ``street_address``; persisted seed hashes predate it.

    The #235 fixture checksums and every evaluation seed-revision ``content_hash`` were
    computed over the six-field dict. A seed with no address must still produce that dict,
    or every stored revision fails to verify on read. A seed with an address is a different
    seed and may hash differently.
    """
    seed = ResearchSeed(
        name="Jane Doe",
        spouse_name=None,
        municipality="Alderbrook, NY",
        age_band="40s",
        occupation_hint=None,
    )
    assert set(seed.canonical_dict()) == {
        "name",
        "spouse_name",
        "municipality",
        "age_band",
        "occupation_hint",
        "disambiguators",
    }
    with_address = dataclasses.replace(seed, street_address="638 Juniper Meadow Road")
    assert with_address.canonical_dict()["street_address"] == "638 Juniper Meadow Road"
