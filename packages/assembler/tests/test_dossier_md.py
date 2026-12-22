"""The md dossier: shape, grounding, and the two rails that ride on it.

MVP step 7 AC, asserted rather than eyeballed:

* every declarative line in the md maps to a slot or to an attributed narrative quote;
* a household with a NOT_FOUND run renders the F7.10 gap language;
* no phone / email / recommended action can appear (a street address may; ADR-0029).
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime

import pytest

from mip_assembler import (
    DIGEST_SECTIONS,
    DOSSIER_BLOCKS,
    GAP_EXHAUSTED,
    GAP_RESEARCH_FOUND_LITTLE,
    GAP_TRUNCATED,
    NARRATIVE_WORD_LIMIT,
    DossierInputs,
    assemble_digest,
    block_of,
    build_dossier,
    check_render,
    dossier_filename,
    find_contact_details,
    find_recommended_actions,
    render_markdown,
    section_named,
)
from mip_assembler.dossier import _claim_text
from mip_assembler.gaps import ambiguous_line
from mip_assembler.grounding import DECORATION_WORDS
from mip_assembler.markdown import CORROBORATION, OPERATOR_SOURCE
from mip_contracts.digest import DigestInputs
from mip_contracts.domain import Fact, NewFact, ScoreRow, Slot
from mip_contracts.enums import (
    DossierEmphasis,
    Quadrant,
    RenderKind,
    ResolvedBy,
    SentenceKind,
    SignalFamily,
    SlotState,
    SourceKind,
    Tier,
)
from mip_contracts.ids import FactId, HouseholdId, RunId
from mip_contracts.ingest import DateRange
from mip_contracts.render import (
    GroundedSentence,
    RenderDoc,
    RenderHeader,
    RenderLine,
    RenderSection,
    SlotRef,
)
from mip_contracts.testing.golden import (
    CONFIRMED_RUN,
    HH_COMMON,
    HH_JORDAN,
    HH_PRIVATE,
    NOT_FOUND_RUN,
)
from mip_contracts.testing.memory_store import InMemoryStore

Build = Callable[..., tuple[RenderDoc, str]]

ALL_FIXTURES = [
    ("operator_only_store", HH_JORDAN),
    ("confirmed_store", HH_JORDAN),
    ("not_found_store", HH_PRIVATE),
    ("refused_store", HH_PRIVATE),
    ("ambiguous_store", HH_COMMON),
    ("truncated_store", HH_JORDAN),
]


# --------------------------------------------------------------------------------------
# The fixed template (MVP §5.4)
# --------------------------------------------------------------------------------------


def test_the_md_layout_has_no_slot_for_a_recommended_action() -> None:
    """F7.5: the template has no section a sales move could appear in."""
    assert DOSSIER_BLOCKS == (
        "header",
        "picture_completeness",
        "short_version",
        "family_context",
        "connections",
        "evidence",
        "supporting_evidence",
        "research_narrative",
        "what_we_dont_know",
        "sources",
    )
    assert not {block for block in DOSSIER_BLOCKS if "action" in block}
    forbidden = {"recommended_action", "next_action", "action", "eligibility"}
    assert not set(RenderDoc.model_fields) & forbidden
    assert not set(RenderLine.model_fields) & forbidden
    assert not set(RenderSection.model_fields) & forbidden


def test_the_digest_section_order_is_frozen() -> None:
    assert DIGEST_SECTIONS[0] == "tours_needing_dossiers"
    assert DIGEST_SECTIONS[1] == "in_motion"
    assert DIGEST_SECTIONS[2] == "net_new"
    assert DIGEST_SECTIONS[3] == "territorial"
    assert DIGEST_SECTIONS[4] == "rated_inbound"
    assert DIGEST_SECTIONS[5] == "promising_thin"
    assert DIGEST_SECTIONS[6] == "member_follower_signals"
    assert len(DIGEST_SECTIONS) == 7


def test_digest_assembly_default_empty() -> None:
    period = DateRange(start=date(2026, 1, 1), end=date(2026, 1, 7))
    doc = assemble_digest(period, inputs=DigestInputs(period=period))
    assert doc.kind == RenderKind.digest
    assert len(doc.sections) == 7


def test_a_section_outside_the_fixed_template_cannot_be_serialised() -> None:
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=HH_JORDAN,
        title="x",
        sections=[RenderSection(name="recommended_next_step")],
    )
    with pytest.raises(ValueError, match="fixed dossier blocks"):
        render_markdown(doc)


def test_block_order_follows_the_template(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    blocks = [block_of(section.name) for section in doc.sections]
    collapsed = [b for i, b in enumerate(blocks) if i == 0 or blocks[i - 1] != b]
    assert collapsed == [block for block in DOSSIER_BLOCKS if block in blocks]
    assert md.index("## Evidence") < md.index("## What we don't know") < md.index("## Sources")


# --------------------------------------------------------------------------------------
# Header — both axes, always
# --------------------------------------------------------------------------------------


def test_header_carries_both_axes_the_quadrant_and_surfaced_by(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    score = ScoreRow(
        household_id=HH_JORDAN,
        fit=51.0,
        evidence_strength=61.0,
        completeness=0.27,
        quadrant=Quadrant.promising_thin,
        tier=Tier.B,
        model_version="mvp-0",
    )
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN, score=score)
    first = md.splitlines()[0]
    assert first == "# Jordan Vale Household — B · E 61/100 · C 27% · promising_thin"
    assert "Surfaced by: Manually seeded by operator" in md
    assert doc.title == first.removeprefix("# ")


def test_the_header_numbers_are_the_score_rows_numbers(
    confirmed_store: InMemoryStore, build_dossier_for: Build, make_score: Callable[..., ScoreRow]
) -> None:
    score = make_score(HH_JORDAN, evidence=33.5, completeness=0.4, tier=Tier.C)
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN, score=score)
    assert "E 33.5/100" in doc.title
    assert "C 40%" in doc.title
    assert " — C · " in doc.title
    assert "capacity_confirmed (Public capacity indicators confirmed)" in md


def test_an_unscored_household_says_so_rather_than_inventing_a_number(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, _md = build_dossier_for(confirmed_store, HH_JORDAN, score=None)
    assert doc.title.endswith("not yet scored")


def test_header_section_carries_typed_render_header(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """Issue #519 S2: dossier_title keeps markdown string while typed values travel on RenderHeader."""
    score = ScoreRow(
        household_id=HH_JORDAN,
        fit=51.0,
        evidence_strength=61.0,
        completeness=0.27,
        quadrant=Quadrant.promising_thin,
        tier=Tier.B,
        model_version="mvp-0",
    )
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN, score=score)
    # Markdown title is unchanged
    assert doc.title == "Jordan Vale Household — B · E 61/100 · C 27% · promising_thin"
    assert md.splitlines()[0] == "# Jordan Vale Household — B · E 61/100 · C 27% · promising_thin"

    # Typed values travel on RenderSection(name="header").header.
    header_section = section_named(doc, "header")
    assert header_section is not None
    assert header_section.header is not None

    header = header_section.header
    assert isinstance(header, RenderHeader)
    assert header.title == "Jordan Vale Household"
    assert header.tier == "B"
    assert header.evidence_strength == 61.0
    assert header.completeness == 0.27
    assert header.quadrant == Quadrant.promising_thin


def test_unscored_dossier_carries_typed_render_header_with_unrated_fields(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN, score=None)
    assert doc.title == "Jordan Vale Household — not yet scored"
    header_section = section_named(doc, "header")
    assert header_section is not None
    assert isinstance(header_section.header, RenderHeader)
    assert header_section.header.title == "Jordan Vale Household"
    assert header_section.header.tier is None
    assert header_section.header.evidence_strength is None
    assert header_section.header.completeness is None
    assert header_section.header.quadrant is None


def test_the_coverage_line_counts_slots_not_opinions(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    _doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    applicable = [slot for slot in snapshot.slots if slot.applicable]
    resolved = [slot for slot in applicable if slot.state is not SlotState.UNKNOWN]
    assert f"Coverage: {len(resolved)} of {len(applicable)} applicable slots resolved," in md


# --------------------------------------------------------------------------------------
# Evidence body
# --------------------------------------------------------------------------------------


def test_every_evidence_line_carries_glyph_claim_source_date_and_provenance(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    rows = [row for section in doc.sections for row in section.rows]
    assert rows, "the confirmed fixture resolves slots"
    for row in rows:
        assert row.state_glyph in {"✓", "✗", "∅"}
        assert row.text
        assert row.source_date, "a rendered claim carries a date; 'undated' is a value (F3.18)"
        assert row.provenance == "operator" or row.provenance.startswith("research: ")
        if row.provenance.startswith("research"):
            assert row.source_url, "a research-derived line always carries its URL (FR7)"

    assert (
        "✓ CONFIRMED · Co-founder and CEO of Vale Payments, a New York payments company. — "
        "[2] (2023-04-11) [research: anthropic/claude-sonnet-4]" in md
    )
    assert "- [2] https://example.org/source-01135e59" in md


def test_the_family_order_is_the_functional_spec_order() -> None:
    from mip_assembler import FAMILY_ORDER

    assert [family.value for family in FAMILY_ORDER] == [
        "capacity",
        "engagement",
        "affinity",
        "intent",
        "life_stage",
    ]


def test_an_operator_asserted_line_names_the_operator_as_its_source(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    _doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    assert (
        "✓ CONFIRMED · Closing on an Alderbrook property in June, per the operator. — "
        "operator-asserted, no public source (2026-07-30) [operator]" in md
    )


def _resolve_absent(
    store: InMemoryStore,
    household: HouseholdId,
    slot_name: str,
    *,
    presence_likely: bool,
    checked_source: str = "fec_individual",
    checked_url: str = (
        "https://api.open.fec.gov/v1/schedules/schedule_a/?contributor_name=Jordan+Vale"
    ),
) -> None:
    """One ABSENT slot, written exactly as ``enrichment._write_absence`` writes it.

    Kept in the assembler's own vocabulary (``NewFact``) rather than by importing the
    enrichment package: components do not import each other, and the shape of the fact is
    the contract between them.
    """
    fact_id = store.append(
        NewFact(
            household_id=household,
            category=slot_name,
            body={
                "state": "ABSENT",
                "checked_source": checked_source,
                "checked_url": checked_url,
                "checked_on": "2026-07-30",
                "completeness": "complete",
                "presence_likely": presence_likely,
                "reason": "no_itemized_individual_contributions",
                "connector": checked_source,
            },
            source_kind=SourceKind.enrichment,
            source_ref=checked_source,
            source_url=checked_url,
            confidence=0.5,
            source_date=date(2026, 7, 30),
            created_by=f"enrichment:{checked_source}",
        )
    )
    store.resolve(household, slot_name, SlotState.ABSENT, fact_id, ResolvedBy.deterministic)


def test_an_absent_line_reads_as_a_check_against_a_source_not_an_operator_assertion(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """The bug this fixes: an FEC-checked absence described as an operator seed assertion.

    A deterministic ABSENT carries the query it was checked against and the day it was
    checked, and the line says so — because the same slot resolved the same way by an
    operator would mean something entirely different.
    """
    _resolve_absent(confirmed_store, HH_JORDAN, "philanthropic_capacity", presence_likely=False)
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)

    assert (
        "∅ ABSENT · philanthropic_capacity: checked against fec_individual, a feed "
        "declared complete for what it covers — no record found. — "
        "[3] (2026-07-30) [enrichment]" in md
    )
    assert (
        "- [3] https://api.open.fec.gov/v1/schedules/schedule_a/?contributor_name=Jordan+Vale" in md
    )

    row = next(r for s in doc.sections for r in s.rows if r.slot == "philanthropic_capacity")
    # Both halves present: the render gate's deterministic rule is both-or-neither, and the
    # fix is in the data — the gate is not relaxed.
    assert row.source_url and row.source_date == "2026-07-30"
    assert row.provenance == "enrichment"

    check = check_render(doc, md, confirmed_store.snapshot(HH_JORDAN))
    assert check.passed, [reason.model_dump() for reason in check.reasons]


def test_an_absence_reads_slightly_negative_only_where_presence_was_likely(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """Functional §4's one licence for a negative reading, and its limit.

    Same state, same source, same glyph — the only difference is whether the source was one
    this household should have appeared in, which the connector declares and the fact
    records. Neither wording infers anything from a name.
    """
    _resolve_absent(confirmed_store, HH_JORDAN, "philanthropic_capacity", presence_likely=False)
    _resolve_absent(
        confirmed_store,
        HH_JORDAN,
        "liquidity_event",
        presence_likely=True,
        checked_source="sec_edgar",
        checked_url="https://efts.sec.gov/LATEST/search-index?q=%22Jordan+Vale%22&forms=144",
    )
    _doc, md = build_dossier_for(confirmed_store, HH_JORDAN)

    assert "philanthropic_capacity: checked against fec_individual" in md
    assert "where a record was expected" not in md.split("liquidity_event")[0]
    assert (
        "liquidity_event: checked against sec_edgar, a feed declared complete for what it "
        "covers, where a record was expected — none found." in md
    )


def test_the_evidence_body_is_blocked_by_family(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    assert [s.name for s in doc.sections if s.name.startswith("evidence:")] == [
        "evidence:capacity",
        "evidence:affinity",
        "evidence:intent",
        "evidence:life_stage",
    ]
    assert "### Capacity" in md and "### Life stage" in md


def test_an_undated_source_renders_as_undated_not_as_a_missing_date(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """F3.18: undated is an admitted state; a missing date field is a broken run."""
    _doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    assert "(undated)" in md
    assert "(None)" not in md


def test_an_open_slot_never_reaches_the_evidence_body(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, _md = build_dossier_for(confirmed_store, HH_JORDAN)
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    for section in doc.sections:
        for row in section.rows:
            assert snapshot.slot(row.slot).state is not SlotState.UNKNOWN


def test_a_confirmed_unsourced_slot_renders_as_operator_knowledge(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """#519: confirmed club knowledge stays complete and names the missing public source."""
    key = (HH_JORDAN, "relocation_signal")
    confirmed_store.slots[key] = confirmed_store.slots[key].model_copy(
        update={"state": SlotState.CONFIRMED}
    )
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    assert "relocation_signal" in {row.slot for section in doc.sections for row in section.rows}
    assert "Relocation signal is confirmed by club knowledge" in md
    assert "operator-asserted, no public source" in md
    assert "recorded CONFIRMED but carries no source" not in md
    check = check_render(doc, md, confirmed_store.snapshot(HH_JORDAN))
    assert check.passed, [reason.model_dump() for reason in check.reasons]


def test_a_research_resolved_slot_without_its_fact_is_not_recast_as_operator_knowledge(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """A lost research citation must never be relabelled as club knowledge."""
    key = (HH_JORDAN, "relocation_signal")
    confirmed_store.slots[key] = confirmed_store.slots[key].model_copy(
        update={"state": SlotState.CONFIRMED, "resolved_by": ResolvedBy.research}
    )
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    assert "relocation_signal" not in {row.slot for section in doc.sections for row in section.rows}
    assert "Relocation signal is confirmed by club knowledge" not in md


def test_corroboration_is_shown_because_it_is_the_strongest_signal(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """F7.10: two independent models landing the same claim is worth showing."""
    fact_id = next(f.fact_id for f in confirmed_store.facts.values() if f.category == "capacity")
    confirmed_store.corroborate(fact_id, CONFIRMED_RUN.record.run_id)
    _doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    assert CORROBORATION.format(count=1) in md


def test_the_sources_list_is_exactly_the_rendered_urls(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    rendered = [
        row.source_url for section in doc.sections for row in section.rows if row.source_url
    ]
    assert section_named(doc, "sources").sources == list(dict.fromkeys(rendered))
    for url in section_named(doc, "sources").sources:
        assert md.count(url) == 1, (
            "every unique source appears exactly once in the sources register"
        )


# --------------------------------------------------------------------------------------
# The quoted narrative (F3.17)
# --------------------------------------------------------------------------------------


def test_the_narrative_is_quoted_capped_and_attributed(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    sentence = section_named(doc, "research_narrative").sentences[0]
    assert sentence.attributed_to == "anthropic/claude-sonnet-4, run run-confirmed-0001"
    assert sentence.kind is not SentenceKind.claim, "a quote asserts nothing on its own"
    assert (
        "## Research narrative (quoted, attributed to anthropic/claude-sonnet-4, "
        "run run-confirmed-0001)" in md
    )
    assert f"> {sentence.text}" in md


def test_a_long_narrative_is_capped_at_two_hundred_words(
    confirmed_store: InMemoryStore,
) -> None:
    run = CONFIRMED_RUN.record.model_copy(update={"narrative": "word " * 400})
    doc = build_dossier(DossierInputs(snapshot=confirmed_store.snapshot(HH_JORDAN), runs=[run]))
    text = section_named(doc, "research_narrative").sentences[0].text
    assert text.endswith(f"… [quoted narrative truncated at {NARRATIVE_WORD_LIMIT} words]")
    assert len(text.split()) <= NARRATIVE_WORD_LIMIT + 8


def test_a_refused_run_contributes_no_narrative_block(
    refused_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """Branch on outcome before identity_status: a refusal is not a reading of the record."""
    doc, md = build_dossier_for(refused_store, HH_PRIVATE)
    assert section_named(doc, "research_narrative") is None
    assert "Research narrative" not in md


# --------------------------------------------------------------------------------------
# "What we don't know" — generated, never authored (F7.10)
# --------------------------------------------------------------------------------------


def test_a_not_found_run_renders_the_gap_language(
    not_found_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """MVP step 7 AC + F7.10: 'a gap, not a finding'."""
    _doc, md = build_dossier_for(not_found_store, HH_PRIVATE)
    assert GAP_RESEARCH_FOUND_LITTLE in md
    assert "a gap, not a finding" in md
    assert GAP_EXHAUSTED not in md, "NOT_FOUND is not an exhausted chain"


def test_not_found_keeps_safe_evidence_but_suppresses_its_research_output(
    operator_only_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """Issue #106's delivery path: a thin dossier is safe, but NOT_FOUND writes no research."""
    run = NOT_FOUND_RUN.record.model_copy(update={"household_id": HH_JORDAN})
    operator_only_store.persist(run)
    operator_only_store.apply_research_outcome(run)

    deterministic_fact = operator_only_store.append(
        NewFact(
            household_id=HH_JORDAN,
            category="regional",
            body={"claim": "A county parcel record connects the household to the region."},
            source_kind=SourceKind.enrichment,
            source_url="https://example.gov/parcel/123",
            source_date=date(2026, 7, 30),
            created_by="enrichment",
        )
    )
    operator_only_store.resolve(
        HH_JORDAN,
        "regional_property_tie",
        SlotState.CONFIRMED,
        deterministic_fact,
        ResolvedBy.deterministic,
    )
    leaked_research_fact = operator_only_store.append(
        NewFact(
            household_id=HH_JORDAN,
            category="career",
            body={"claim": "Leaked research claim that must not render."},
            source_kind=SourceKind.llm_research,
            source_url="https://example.gov/leaked-claim",
            source_date=date(2026, 7, 30),
            research_run_id=run.run_id,
            created_by="research",
        )
    )
    operator_only_store.resolve(
        HH_JORDAN,
        "exec_or_founder_role",
        SlotState.CONFIRMED,
        leaked_research_fact,
        ResolvedBy.research,
    )

    doc, md = build_dossier_for(operator_only_store, HH_JORDAN)

    assert "Closing on an Alderbrook property" in md
    assert "county parcel record connects the household" in md
    assert GAP_RESEARCH_FOUND_LITTLE in md
    assert "Leaked research claim" not in md
    assert "checked and found nothing: sec.gov, fec.gov" not in md
    assert section_named(doc, "research_narrative") is None


def test_a_refusal_reads_as_an_exhausted_chain_not_as_an_empty_record(
    refused_store: InMemoryStore, build_dossier_for: Build
) -> None:
    _doc, md = build_dossier_for(refused_store, HH_PRIVATE)
    assert GAP_EXHAUSTED in md
    assert GAP_RESEARCH_FOUND_LITTLE not in md


def test_a_truncated_run_states_its_ceiling(
    truncated_store: InMemoryStore, build_dossier_for: Build
) -> None:
    _doc, md = build_dossier_for(truncated_store, HH_JORDAN)
    assert GAP_TRUNCATED in md


def test_an_ambiguous_run_says_it_parked_and_records_nothing(
    ambiguous_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, md = build_dossier_for(ambiguous_store, HH_COMMON)
    assert ambiguous_line(2) in md
    assert not [row for section in doc.sections for row in section.rows], (
        "ambiguity writes nothing: zero facts, zero slots (FR9)"
    )


def test_every_open_applicable_slot_is_named_in_the_gap_block(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """The slot ref carries the key; the sentence carries the name a reader is shown.

    Changed by #597 S8: the gap sentence used to print the internal slot key, which §7.2
    names a readability failure wherever a reader can see it (``visit_frequency`` is one of
    its literal examples). The key still travels on the ``SlotRef``, which is what every
    machine consumer of this block reads.
    """

    from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    named = {
        ref.slot
        for sentence in section_named(doc, "what_we_dont_know").sentences
        for ref in sentence.slot_refs
    }
    open_slots = {
        slot.slot_name
        for slot in snapshot.slots
        if slot.applicable and slot.state is SlotState.UNKNOWN
    }
    labels = {spec.slot_name: spec.ui.label for spec in DEFAULT_SLOT_INVENTORY if spec.ui}
    assert open_slots and open_slots <= named
    for slot_name in open_slots:
        assert labels[slot_name] in md
        assert slot_name not in md


def test_resolving_a_slot_moves_it_out_of_the_gap_block(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    from mip_contracts.domain import NewFact
    from mip_contracts.enums import ResolvedBy, SourceKind

    def gap_slots() -> set[str]:
        doc, _ = build_dossier_for(confirmed_store, HH_JORDAN)
        return {
            ref.slot
            for sentence in section_named(doc, "what_we_dont_know").sentences
            for ref in sentence.slot_refs
        }

    assert "visit_frequency" in gap_slots()
    fact_id = confirmed_store.append(
        NewFact(
            household_id=HH_JORDAN,
            category="engagement",
            body={"claim": "Twelve recorded visits last season."},
            source_kind=SourceKind.club_export,
            source_date=date(2026, 4, 1),
            created_by="ingest",
        )
    )
    confirmed_store.resolve(
        HH_JORDAN, "visit_frequency", SlotState.CONFIRMED, fact_id, ResolvedBy.deterministic
    )
    assert "visit_frequency" not in gap_slots()


def test_a_not_found_run_contributes_only_the_generated_gap_not_research_prose(
    not_found_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """NOT_FOUND is a gap, never an attributed narrative or a claim (Issue #106)."""
    doc, md = build_dossier_for(not_found_store, HH_PRIVATE)
    quoted = [s for s in section_named(doc, "what_we_dont_know").sentences if s.attributed_to]
    assert not quoted
    assert "checked and found nothing: sec.gov, fec.gov" not in md
    assert section_named(doc, "research_narrative") is None


def test_a_household_with_no_research_says_that_rather_than_nothing(
    bare_store: InMemoryStore, build_dossier_for: Build
) -> None:
    _doc, md = build_dossier_for(bare_store, HH_JORDAN)
    assert "No research pass has run for this household yet" in md


# --------------------------------------------------------------------------------------
# The grounding walk — the step-7 acceptance criterion
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("fixture,household", ALL_FIXTURES)
def test_every_declarative_line_maps_to_a_slot_or_an_attributed_quote(
    fixture: str,
    household: HouseholdId,
    request: pytest.FixtureRequest,
    build_dossier_for: Build,
) -> None:
    """MVP step 7 AC: asserted by walking the RenderDoc's slot refs against the emitted md."""
    store = request.getfixturevalue(fixture)
    doc, md = build_dossier_for(store, household)
    snapshot = store.snapshot(household)

    check = check_render(doc, md, snapshot)
    assert check.passed, [reason.model_dump() for reason in check.reasons]
    assert "untraceable" not in {trace.kind for trace in check.traces}

    for trace in check.traces:
        if trace.kind == "claim":
            assert trace.slot, "an evidence line names the slot it rests on"
            assert snapshot.slot(trace.slot).state is not SlotState.UNKNOWN
        if trace.kind == "quote":
            assert trace.attributed_to


def test_a_line_the_document_does_not_contain_is_caught(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """The walk has teeth: hand-written prose in the md is reported, not shrugged at."""
    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    doctored = md.replace(
        "## Sources", "Jane keeps a boat at the marina and skis every weekend.\n\n## Sources"
    )
    check = check_render(doc, doctored, confirmed_store.snapshot(HH_JORDAN))
    assert not check.passed
    assert any(reason.code == "sentence_ungrounded" for reason in check.reasons)
    assert any(trace.kind == "untraceable" and "boat" in trace.text for trace in check.traces)


def test_a_claim_citing_an_unresolved_slot_is_caught(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, _md = build_dossier_for(confirmed_store, HH_JORDAN)
    section_named(doc, "header").sentences.append(
        GroundedSentence(
            text="The household visits every weekend in season.",
            kind=SentenceKind.claim,
            slot_refs=[SlotRef(household=HH_JORDAN, slot="visit_frequency")],
        )
    )
    reasons = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN)).reasons
    assert any(reason.code == "sentence_ungrounded" for reason in reasons)


def test_a_gap_sentence_may_not_cite_a_slot_the_evidence_body_rendered(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """A slot is evidence or a gap, never both."""
    doc, _md = build_dossier_for(confirmed_store, HH_JORDAN)
    section_named(doc, "what_we_dont_know").sentences.append(
        GroundedSentence(
            text="capacity · capacity_band: open, nothing has resolved it.",
            kind=SentenceKind.gap,
            slot_refs=[SlotRef(household=HH_JORDAN, slot="capacity_band")],
        )
    )
    reasons = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN)).reasons
    assert any(reason.code == "sentence_ungrounded" for reason in reasons)


def test_an_unsourced_research_line_is_caught(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    doc, _md = build_dossier_for(confirmed_store, HH_JORDAN)
    section = next(s for s in doc.sections if s.name.startswith("evidence:"))
    section.rows[0] = section.rows[0].model_copy(update={"source_url": None})
    reasons = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN)).reasons
    assert any(reason.code == "render_missing_source_or_date" for reason in reasons)


def test_an_operator_line_is_grounded_without_a_url(
    operator_only_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """The other half of the same policy ``gates`` enforces on the ``RenderDoc``: the
    operator is the source of an operator-seeded line, so the walk asks it for its date and
    its marking and never for a URL (FR6, MVP §4 step 3)."""
    doc, md = build_dossier_for(operator_only_store, HH_JORDAN)
    row = next(row for section in doc.sections for row in section.rows)

    assert row.provenance == "operator"
    assert row.source_url is None
    assert row.source_date
    assert OPERATOR_SOURCE in md

    check = check_render(doc, md, operator_only_store.snapshot(HH_JORDAN))
    assert check.passed, [reason.model_dump() for reason in check.reasons]


def test_an_uncited_line_with_no_provenance_marking_is_caught(
    operator_only_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """Strip the marking and the same line becomes indistinguishable from a research line
    that lost its URL — which is exactly what the walk should say about it."""
    doc, _md = build_dossier_for(operator_only_store, HH_JORDAN)
    section = next(s for s in doc.sections if s.name.startswith("evidence:"))
    section.rows[0] = section.rows[0].model_copy(update={"provenance": None})
    reasons = check_render(
        doc, render_markdown(doc), operator_only_store.snapshot(HH_JORDAN)
    ).reasons
    assert any(reason.code == "render_missing_source_or_date" for reason in reasons)


def test_the_serializers_decoration_vocabulary_says_nothing_about_a_household() -> None:
    """The residue check is only honest if the allowed vocabulary is content-free."""
    import re

    for word in ("owns", "founder", "wealth", "member", "visits", "family", "capacity"):
        assert word not in DECORATION_WORDS
    serializer_words = {
        word.lower()
        for word in re.findall(
            r"[A-Za-z]{2,}", CORROBORATION.format(count=2) + " " + OPERATOR_SOURCE
        )
    }
    assert serializer_words <= DECORATION_WORDS


def test_rendering_is_deterministic(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    assert (
        build_dossier_for(confirmed_store, HH_JORDAN)[1]
        == (build_dossier_for(confirmed_store, HH_JORDAN)[1])
    )


# --------------------------------------------------------------------------------------
# Rails 9 and 10 — no contact detail, no recommended action
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("fixture,household", ALL_FIXTURES)
def test_no_contact_detail_and_no_recommended_action_reaches_the_md(
    fixture: str,
    household: HouseholdId,
    request: pytest.FixtureRequest,
    build_dossier_for: Build,
) -> None:
    """MVP rails 9 and 10 (F9.6, F7.5)."""
    _doc, md = build_dossier_for(request.getfixturevalue(fixture), household)
    assert find_contact_details(md) == []
    assert find_recommended_actions(md) == []


def test_the_contact_detail_scan_actually_catches_one(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """The adversarial research fixture, had it ever reached a render."""
    assert find_contact_details("Reachable on 555-0142.") == ["555-0142"]
    assert find_contact_details("jane@example.com") == ["jane@example.com"]
    assert find_contact_details("call 917-555-0142 now") == ["917-555-0142"]

    doc, _md = build_dossier_for(confirmed_store, HH_JORDAN)
    section = next(s for s in doc.sections if s.name.startswith("evidence:"))
    section.rows[0] = section.rows[0].model_copy(
        update={"text": "CONFIRMED · Direct line 917-555-0142 per the firm directory."}
    )
    md = render_markdown(doc)
    assert "917-555-0142" not in md
    assert "[redacted]" in md
    check = check_render(doc, md, confirmed_store.snapshot(HH_JORDAN))
    assert check.passed
    assert check.reasons == []


def test_a_source_url_is_a_citation_not_a_contact_detail() -> None:
    assert find_contact_details("https://larkspurcounty.example/clerk/records/2024-000123") == []


@pytest.mark.parametrize(
    "text",
    [
        # Two invented address claims for issue #190, once the canonical negatives for
        # this rail. Since ADR-0029 (issue #589) a street address is ordinary content: the
        # numbered townhouse and the dwelling on an unnumbered street both pass through.
        (
            "In 2009, Alan Example and his wife, Beth Example, purchased a townhouse at "
            "77 Sample Street in Springfield for $1.2 million."
        ),
        (
            "He and his wife, named in the listing as Carol Example, purchased a property "
            "off Placeholder Road in Sampleton, New York, comprising an approximately "
            "2,400-square-foot house with a barn, three bedrooms and two baths."
        ),
    ],
)
def test_the_render_rail_passes_the_issue_190_addresses_through(text: str) -> None:
    """The #190/#202 fixtures are positive cases now (ADR-0029): the render rail reports
    phone and email only, and neither address is one."""
    assert find_contact_details(text) == []


@pytest.mark.parametrize(
    "text",
    [
        # The false-positive half. This rail runs on documents about to be delivered, so a
        # false positive is an undeliverable dossier — none of these carries a phone number
        # or an email address, however many digits and proper nouns they hold.
        'An EXC program lists the affiliation "Mill Street Plumbing" beside his name.',
        "He ran the Pell Street book sale in Alderbrook.",
        "Before opening the bakery, Example worked on Wall Street as a courier.",
        "Court filings reported in March 2019 state that ACME acquired a 12% stake.",
    ],
)
def test_the_render_rail_does_not_flag_ordinary_prose(text: str) -> None:
    assert find_contact_details(text) == []


def test_the_recommended_action_scan_actually_catches_one(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    assert find_recommended_actions("We recommend a call this week.")
    doc, _md = build_dossier_for(confirmed_store, HH_JORDAN)
    section_named(doc, "header").sentences.append(
        GroundedSentence(
            text="Next step: reach out about a winter tour.", kind=SentenceKind.boilerplate
        )
    )
    check = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN))
    assert any(reason.code == "render_contains_recommended_action" for reason in check.reasons)


# --------------------------------------------------------------------------------------
# Filename and emphasis
# --------------------------------------------------------------------------------------


def test_the_dossier_filename_is_household_and_date() -> None:
    assert dossier_filename(HH_JORDAN, date(2026, 7, 30)) == "hh-jordan-vale-2026-07-30.md"


def test_the_pretour_emphasis_is_the_same_block_structure(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """One dossier family, two emphases (F6.2) — MVP renders the same blocks either way."""
    discovery, _ = build_dossier_for(confirmed_store, HH_JORDAN)
    pretour, _ = build_dossier_for(confirmed_store, HH_JORDAN, emphasis=DossierEmphasis.pretour)
    assert pretour.kind is RenderKind.pretour_dossier
    assert [s.name for s in pretour.sections] == [s.name for s in discovery.sections]


# --------------------------------------------------------------------------------------
# The structured-body fallback (Phase 3 step 3.0)
# --------------------------------------------------------------------------------------


def structured_fact(kind: SourceKind, *, source_ref: str | None = "nys_parcel") -> Fact:
    """A CONFIRMED fact whose body carries no claim/text/note string.

    This is the *normal* shape for every deterministic feed — a parcel hit, an EDGAR
    filing, a club-export row all write structured bodies — which is why the fallback
    wording is load-bearing rather than decorative.
    """
    # FR7: a research-derived fact is unrepresentable without its run and its URL, so the
    # fixture carries them rather than working around the constraint.
    research = (
        {"research_run_id": RunId("run-fixture"), "source_url": "https://example.gov/filing"}
        if kind is SourceKind.llm_research
        else {}
    )
    return Fact(
        fact_id=FactId(f"fact-{kind.value}"),
        household_id=HouseholdId("hh-test"),
        category="second_home_owner",
        body={"parcel_id": "123-45"},
        source_kind=kind,
        source_ref=source_ref,
        confidence=1.0,
        source_date=date(2026, 7, 30),
        created_by=f"{kind.value}:fixture",
        retrieved_at=datetime.now(UTC),
        valid_from=datetime.now(UTC),
        **research,
    )


def confirmed_slot() -> Slot:
    return Slot(
        household_id=HouseholdId("hh-test"),
        slot_name="second_home_owner",
        family=SignalFamily.capacity,
        state=SlotState.CONFIRMED,
    )


def test_a_confirmed_enrichment_fact_with_a_structured_body_is_human_readable() -> None:
    text = _claim_text(confirmed_slot(), structured_fact(SourceKind.enrichment))
    assert text == "Second home owner is confirmed by a public record."
    assert "operator" not in text
    assert "nys_parcel" not in text


def test_the_operator_seed_fallback_wording_is_unchanged() -> None:
    """Regression lock: the wording is correct for the one source kind it describes."""
    fact = structured_fact(SourceKind.operator_seed, source_ref="manual")
    assert (
        _claim_text(confirmed_slot(), fact)
        == "second_home_owner asserted by the operator at seed time."
    )


@pytest.mark.parametrize(
    "kind", [k for k in SourceKind if k is not SourceKind.operator_seed], ids=lambda k: k.value
)
def test_no_fact_but_an_operator_seed_can_render_as_operator_asserted(kind: SourceKind) -> None:
    """Phase 3 exit criterion 6, asserted over the whole enum rather than the two kinds the
    build note happened to name.

    ``club_export``, ``person_research``, ``watch`` and ``handoff`` all write structured
    bodies too, and each one reaching the operator wording would be the same lie the
    enrichment case was fixed for. A new ``SourceKind`` fails this test until it is given a
    wording of its own — which is the point.
    """
    text = _claim_text(confirmed_slot(), structured_fact(kind))
    assert "operator" not in text
    if kind is SourceKind.enrichment:
        assert text.startswith("Second home owner ")
    else:
        assert text.startswith("second_home_owner ")


def test_the_fallback_still_names_a_source_when_the_fact_carries_no_source_ref() -> None:
    """``Fact.source_ref`` is optional, so the fallback cannot interpolate it blindly — an
    empty one would render "resolved by None"."""
    text = _claim_text(confirmed_slot(), structured_fact(SourceKind.club_export, source_ref=None))
    assert "None" not in text
    assert "club_export" in text


def test_no_internal_feature_key_reaches_the_gap_block_of_the_audit_dossier(
    confirmed_store: InMemoryStore, build_dossier_for: Build
) -> None:
    """#597 S8's §7.2 readability negative, seeded where it actually appeared.

    ``visit_frequency`` is one of the four literal strings the release readability scan
    calls a failure, and the unresolved-slot sentence printed it on every rendered
    household. The check reads the ``RenderDoc``'s own text, so this asserts on the
    document rather than on a downstream projection of it.
    """

    from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

    doc, md = build_dossier_for(confirmed_store, HH_JORDAN)
    gap_text = "\n".join(
        sentence.text for sentence in section_named(doc, "what_we_dont_know").sentences
    )

    for slot_name in (spec.slot_name for spec in DEFAULT_SLOT_INVENTORY):
        assert slot_name not in gap_text, f"{slot_name!r} reached the gap block's own text"
    assert "visit_frequency" not in md
    assert "Visit frequency" in gap_text
