"""Frozen Issue #283 dossier and digest surface proofs."""

from __future__ import annotations

from datetime import UTC, date, datetime

from mip_assembler import (
    assemble_digest,
    assemble_dossier,
    build_profiled_dossier,
    check_render,
    render_html,
    render_markdown,
)
from mip_assembler.grounding import check_grounding
from mip_assembler.profiled_dossier import ProfiledDossierInputs, ProfileDossierInput
from mip_contracts.digest import (
    DigestInputs,
    HouseholdCompositionMarker,
    ScoredRecordView,
)
from mip_contracts.domain import HouseholdSnapshot, NewFact, Person, ScoreRow, Slot
from mip_contracts.enums import (
    PersonKind,
    Quadrant,
    SentenceKind,
    SignalFamily,
    SlotState,
    SourceKind,
    Tier,
)
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.ingest import DateRange
from mip_contracts.person_profile import (
    HouseholdProjection,
    PersonProfile,
    ProfileContribution,
    ProfileResearchPosture,
    ProjectedSlot,
)
from mip_contracts.render import GroundedSentence, RenderDoc, RenderSection, SlotRef
from mip_contracts.testing.memory_store import InMemoryStore

NOW = datetime(2026, 8, 14, tzinfo=UTC)
HOUSEHOLD = HouseholdId("hh-issue-283-surfaces")
ALICE = PersonId("alice-profile")
BOB = PersonId("bob-profile")


def _profile(person: PersonId, name: str, *, origin: bool = False) -> PersonProfile:
    return PersonProfile(
        profile_id=ProfileId(f"profile-{person}"),
        household_id=HOUSEHOLD,
        person_id=person,
        display_name=name,
        instantiation_basis="first_party_declaration",
        instantiation_source_ref=f"first-party:{person}",
        instantiated_at=NOW,
        is_origin_profile=origin,
    )


def _projection() -> HouseholdProjection:
    return HouseholdProjection(
        household_id=HOUSEHOLD,
        profiles=(
            ProfileContribution(
                person_id=ALICE,
                display_name="Alice Example",
                driving_slots=("capacity_band",),
                completeness=1.0,
                research_posture=ProfileResearchPosture.confirmed,
            ),
            ProfileContribution(
                person_id=BOB,
                display_name="Bob Example",
                completeness=0.0,
                research_posture=ProfileResearchPosture.thin,
            ),
        ),
        projected_slots=(
            ProjectedSlot(
                slot_name="capacity_band",
                state=SlotState.CONFIRMED,
                contributing_person_id=ALICE,
            ),
        ),
        completeness=1.0,
    )


def _snapshot() -> HouseholdSnapshot:
    return HouseholdSnapshot(
        household_id=HOUSEHOLD,
        label="Example Household",
        people=[
            Person(
                person_id=ALICE,
                household_id=HOUSEHOLD,
                full_name="Alice Example",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=BOB,
                household_id=HOUSEHOLD,
                full_name="Bob Example",
                kind=PersonKind.household_member,
            ),
        ],
        slots=[
            Slot(
                household_id=HOUSEHOLD,
                person_id=ALICE,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
            ),
            Slot(
                household_id=HOUSEHOLD,
                person_id=BOB,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.UNKNOWN,
            ),
        ],
    )


def _score(*, completeness: float = 0.2) -> ScoreRow:
    return ScoreRow(
        household_id=HOUSEHOLD,
        fit=70.0,
        evidence_strength=70.0,
        completeness=completeness,
        quadrant=Quadrant.strong,
        tier=Tier.B,
        model_version="issue-283-test",
    )


def test_the_dossier_renders_each_profile_as_a_parallel_section_with_its_own_unknowns() -> None:
    document = build_profiled_dossier(
        ProfiledDossierInputs(
            profiles=(
                ProfileDossierInput(
                    profile=_profile(ALICE, "Alice Example", origin=True), snapshot=_snapshot()
                ),
                ProfileDossierInput(profile=_profile(BOB, "Bob Example"), snapshot=_snapshot()),
            ),
            projection=_projection(),
            generated_at=NOW,
        )
    )
    sections = {section.name: section for section in document.sections}

    assert "profile:alice-profile:identity" in sections
    assert "profile:bob-profile:identity" in sections
    assert "profile:alice-profile:what_we_dont_know" in sections
    assert "profile:bob-profile:what_we_dont_know" in sections
    assert "household_projection" in sections
    # Bob's section sees his own UNKNOWN slot rather than Alice's confirmed one.
    bob_gaps = sections["profile:bob-profile:what_we_dont_know"].sentences
    # The gap sentence names the slot the way a reader is shown it (#597 S8); the internal
    # key travels on the slot ref.
    assert any("Capacity band" in sentence.text for sentence in bob_gaps)
    assert any(ref.slot == "capacity_band" for sentence in bob_gaps for ref in sentence.slot_refs)
    assert any(
        "Bob Example: quiet" in sentence.text
        for sentence in sections["household_projection"].sentences
    )


def test_the_household_projection_block_names_slots_for_a_reader_not_by_feature_key() -> None:
    """#597 S8 §7.2: an internal feature key is a readability failure wherever a reader sees it.

    The projection block printed ``projected.slot_name`` and every ``driving_slot`` key, so
    ``visit_frequency`` reached the operator's dossier on every co-primary household even
    after the gap block was fixed. Both now use the inventory's ``ui.label``.
    """

    from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

    document = build_profiled_dossier(
        ProfiledDossierInputs(
            profiles=(
                ProfileDossierInput(
                    profile=_profile(ALICE, "Alice Example", origin=True), snapshot=_snapshot()
                ),
                ProfileDossierInput(profile=_profile(BOB, "Bob Example"), snapshot=_snapshot()),
            ),
            projection=_projection(),
            generated_at=NOW,
        )
    )
    sections = {section.name: section for section in document.sections}
    text = "\n".join(sentence.text for sentence in sections["household_projection"].sentences)

    assert "Capacity band" in text
    for spec in DEFAULT_SLOT_INVENTORY:
        assert spec.slot_name not in text, f"{spec.slot_name!r} reached the projection block"


def test_profile_qualified_sections_render_and_ground_as_named_parallel_surfaces() -> None:
    document = build_profiled_dossier(
        ProfiledDossierInputs(
            profiles=(
                ProfileDossierInput(
                    profile=_profile(ALICE, "Alice Example", origin=True), snapshot=_snapshot()
                ),
                ProfileDossierInput(profile=_profile(BOB, "Bob Example"), snapshot=_snapshot()),
            ),
            projection=_projection(),
            generated_at=NOW,
        )
    )

    markdown = render_markdown(document)
    assert "## Profile — Alice Example" in markdown
    assert "## Profile — Bob Example" in markdown
    assert "## Household projection" in markdown
    assert check_render(document, markdown, _snapshot()).passed

    html = render_html(document)
    assert "Alice Example" in html
    assert "Bob Example" in html
    assert html.count('<div class="profile-kicker">Profile</div>') == 2
    assert html.count("Little on public record.") == 1


def test_profile_qualified_grounding_cannot_use_another_adults_same_named_slot() -> None:
    snapshot = _snapshot()
    document = RenderDoc(
        kind="dossier",
        household=HOUSEHOLD,
        sections=[
            RenderSection(
                name=f"profile:{BOB}:evidence:capacity",
                sentences=[
                    GroundedSentence(
                        text="Bob capacity is confirmed.",
                        kind=SentenceKind.claim,
                        slot_refs=[SlotRef(household=HOUSEHOLD, slot="capacity_band")],
                    )
                ],
            )
        ],
    )

    reasons = check_grounding(document, snapshot)

    assert any(reason.code == "sentence_ungrounded" for reason in reasons)


def test_the_public_dossier_entry_point_uses_parallel_profile_sections() -> None:
    store = InMemoryStore()
    snapshot = _snapshot()
    store.create_household(HOUSEHOLD, "Example Household", people=snapshot.people)
    store.instantiate_profile(_profile(ALICE, "Alice Example", origin=True))
    store.instantiate_profile(_profile(BOB, "Bob Example"))

    document = assemble_dossier(HOUSEHOLD, store=store, generated_at=NOW)
    names = {section.name for section in document.sections}

    assert "profile:alice-profile:identity" in names
    assert "profile:bob-profile:identity" in names
    assert "household_projection" in names


def test_dossier_fallback_populates_and_deduplicates_joint_event_provenance() -> None:
    """A dossier assembled before scoring retains its joint-evidence attribution."""

    store = InMemoryStore()
    snapshot = _snapshot()
    store.create_household(HOUSEHOLD, "Example Household", people=snapshot.people)
    store.instantiate_profile(_profile(ALICE, "Alice Example", origin=True))
    store.instantiate_profile(_profile(BOB, "Bob Example"))
    store.append(
        NewFact(
            household_id=HOUSEHOLD,
            category="joint_transaction",
            body={
                "underlying_event_key": "joint-sale",
                "joint_instrument_person_ids": [str(ALICE), str(BOB)],
            },
            source_kind=SourceKind.operator_seed,
            source_date=NOW.date(),
            confidence=0.8,
            created_by="operator",
        )
    )

    document = assemble_dossier(HOUSEHOLD, store=store, generated_at=NOW)
    projection = next(
        section for section in document.sections if section.name == "household_projection"
    )

    assert sum("joint-sale" in sentence.text for sentence in projection.sentences) == 1
    assert any(
        "household contribution; not attributed" in sentence.text
        for sentence in projection.sentences
    )


def test_the_digest_line_names_each_profiles_contribution_and_a_quiet_profile_never_subtracts() -> (
    None
):
    one_strong = ScoredRecordView(
        household=HOUSEHOLD,
        label="One Strong Household",
        score=_score(completeness=0.05),
        household_projection=_projection(),
        profile_contributions=_projection().profiles,
        composition_marker=HouseholdCompositionMarker.one_strong,
    )
    both_moderate = one_strong.model_copy(
        update={
            "label": "Both Moderate Household",
            "composition_marker": HouseholdCompositionMarker.both_moderate,
        }
    )
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 14))
    markdown = render_markdown(
        assemble_digest(
            period, inputs=DigestInputs(period=period, rated_leads=[one_strong, both_moderate])
        )
    )

    assert "one_strong" in markdown
    assert "both_moderate" in markdown
    assert "Alice Example: capacity_band" in markdown
    assert "Bob Example: quiet" in markdown
    assert "subtract" not in markdown.lower()


def test_digest_completeness_floor_uses_the_household_projection_not_a_profile_score() -> None:
    item = ScoredRecordView(
        household=HOUSEHOLD,
        label="Projected completeness household",
        score=_score(completeness=0.05),
        household_projection=_projection(),
    )
    period = DateRange(start=date(2026, 8, 10), end=date(2026, 8, 14))
    document = assemble_digest(period, inputs=DigestInputs(period=period, net_new=[item]))

    assert any(
        row.slot == str(HOUSEHOLD)
        for section in document.sections
        if section.name == "net_new"
        for row in section.rows
    )
