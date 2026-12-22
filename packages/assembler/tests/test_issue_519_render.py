"""Acceptance coverage for the client dossier reading model (issue #519)."""

from __future__ import annotations

import ast
import json
import re
from dataclasses import asdict
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path
from urllib.parse import urlparse

from pypdf import PdfReader
from test_issue_400_hybrid_layouts import _quiet_second_profile_doc, _rich_single_profile_doc

from mip_assembler import check_render, render_html, render_markdown, render_pdf
from mip_assembler.dossier import DossierInputs, build_dossier, connector_sentence_table
from mip_assembler.html import (
    _DOMAIN_SOURCE_TITLES,
    _EXCLUDED_REASON_CODES,
    _POSITIVE_REASON_CODES,
    _QUADRANT_LABELS,
    _REASON_LABELS,
    HybridDossierView,
    _fact_gap_ledger,
    prepare_hybrid_dossier_view,
    source_title,
)
from mip_assembler.markdown import AUDIT_RENDER_NOTE
from mip_contracts.affiliation import OverlapClass
from mip_contracts.birth_date import BirthDatePrecision, VerifiedBirthDate
from mip_contracts.config import DEFAULT_REASON_CODES, EMITTABLE_REASON_CODES
from mip_contracts.connection_projection import (
    ConnectionAvailability,
    ConnectionEvidenceRef,
    ConnectionKind,
    ConnectionKindSummary,
    ConnectionStatus,
    HouseholdConnections,
    InstitutionalPathDetail,
    NamedConnection,
    RelationshipDetail,
)
from mip_contracts.contact import ContactSourceKind
from mip_contracts.domain import Fact, HouseholdSnapshot, Person, ScoreRow, Slot
from mip_contracts.enums import (
    PersonKind,
    Quadrant,
    RenderKind,
    SentenceKind,
    SlotState,
    SourceKind,
    Tier,
)
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.ids import FactId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.notes import (
    NoteContext,
    NoteContextSet,
    NoteLifecycle,
    NoteSubject,
    NoteSubjectKind,
)
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipOrigin,
    RelationshipType,
)
from mip_contracts.render import (
    FACTUAL_FALLBACK_NOTICE,
    GroundedSentence,
    RenderAssessment,
    RenderContact,
    RenderDoc,
    RenderHeader,
    RenderLine,
    RenderSection,
    ReviewStatus,
    SlotRef,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY
from mip_enrichment.connectors.fec import (
    FecCapacityBandConnector,
    FecIndividualContributionsConnector,
)
from mip_orchestrator.composition import build_connector_registry
from mip_orchestrator.config_io import load_config

ROOT = Path(__file__).parents[3]
SYNTHETIC_HOUSEHOLD = HouseholdId("hh-issue-519-review")
FIXTURES = Path(__file__).with_name("fixtures")


def _pdf_text(doc: RenderDoc) -> str:
    return "\n".join(
        page.extract_text() or "" for page in PdfReader(BytesIO(render_pdf(doc))).pages
    )


def _assessment(name: str) -> RenderAssessment:
    return RenderAssessment.model_validate(json.loads((FIXTURES / name).read_text()))


def test_slice_1_title_quadrant_and_chips_are_client_language() -> None:
    view = prepare_hybrid_dossier_view(_rich_single_profile_doc())

    assert view.title == "Avery North Household"
    assert view.quadrant == "Strong"
    assert view.reason_chips == ("Capacity confirmed",)
    assert all("_" not in chip for chip in view.reason_chips)


def test_slice_1_source_register_uses_titles() -> None:
    view = prepare_hybrid_dossier_view(_rich_single_profile_doc())

    assert view.sources[0].marker == "[1]"
    assert view.sources[0].title == "Synthetic company record"
    registered_domain, registered_title = next(iter(_DOMAIN_SOURCE_TITLES.items()))
    registered_url = "https:" + f"//{registered_domain}/synthetic-record"
    assert source_title(registered_url) == registered_title
    assert source_title(registered_url, "Supplied research title") == "Supplied research title"
    assert (
        source_title("https://records.example.test/opaque/41", "Supplied research title")
        == "Supplied research title"
    )
    assert source_title("https://unknown.example.test/first/path") == "unknown.example.test"
    assert source_title("https://unknown.example.test/a-different/path") == "unknown.example.test"


def test_supplied_research_title_survives_fact_to_source_register() -> None:
    fact_id = FactId("fact-issue-519-research-title")
    fact = Fact(
        fact_id=fact_id,
        household_id=SYNTHETIC_HOUSEHOLD,
        category="capacity_band",
        body={
            "claim": "A synthetic capacity fact is on record.",
            "source_title": "Supplied research title",
        },
        source_kind=SourceKind.llm_research,
        source_url="https://unknown.example.test/opaque/41",
        confidence=1.0,
        source_date=date(2026, 8, 19),
        research_run_id=RunId("run-issue-519-title"),
        created_by="synthetic-review-fixture",
        valid_from=datetime(2026, 8, 20, tzinfo=UTC),
        retrieved_at=datetime(2026, 8, 20, tzinfo=UTC),
    )
    slot = Slot(
        household_id=SYNTHETIC_HOUSEHOLD,
        slot_name="capacity_band",
        family=DEFAULT_SLOT_INVENTORY[0].family,
        state=SlotState.CONFIRMED,
        fact_ref=fact_id,
    )
    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(
                household_id=SYNTHETIC_HOUSEHOLD,
                label="Synthetic Household",
                slots=[slot],
                facts=[fact],
            ),
            generated_at=datetime(2026, 8, 20, tzinfo=UTC),
        )
    )

    assert prepare_hybrid_dossier_view(doc).sources[0].title == "Supplied research title"


def test_reason_and_quadrant_client_labels_classify_the_complete_registries() -> None:
    default_codes = {spec.code for spec in DEFAULT_REASON_CODES}

    assert default_codes == EMITTABLE_REASON_CODES
    assert frozenset(_REASON_LABELS) == _POSITIVE_REASON_CODES
    assert _POSITIVE_REASON_CODES.isdisjoint(_EXCLUDED_REASON_CODES)
    assert _POSITIVE_REASON_CODES | _EXCLUDED_REASON_CODES == EMITTABLE_REASON_CODES
    assert set(_QUADRANT_LABELS) == set(Quadrant)
    assert all(label.strip() for label in (*_REASON_LABELS.values(), *_QUADRANT_LABELS.values()))


def test_every_registered_connector_slot_renders_a_truthful_human_sentence() -> None:
    _, runtime, _ = load_config(ROOT / "config.yaml")
    registry = build_connector_registry(runtime)
    # FEC ships off by default; its wording must still hold for anyone who turns it on.
    registry["fec_individual"] = FecIndividualContributionsConnector()
    registry["fec_giving_band"] = FecCapacityBandConnector()
    sentences = connector_sentence_table(registry)
    expected_pairs = {
        (connector.source_id, slot)
        for connector in registry.values()
        for slot in connector.provides
    }
    actual_pairs = {
        (source_id, slot) for source_id, by_slot in sentences.items() for slot in by_slot
    }
    inventory = {spec.slot_name: spec for spec in DEFAULT_SLOT_INVENTORY}
    rendered: dict[tuple[str, str], str] = {}

    assert actual_pairs == expected_pairs
    for index, (source_id, slot_name) in enumerate(sorted(expected_pairs), start=1):
        fact_id = FactId(f"fact-issue-519-{index}")
        fact = Fact(
            fact_id=fact_id,
            household_id=SYNTHETIC_HOUSEHOLD,
            category=slot_name,
            body={"value": {"confirmed": True}},
            source_kind=SourceKind.enrichment,
            source_ref=source_id,
            source_url=f"https://records.example.test/source/{index}",
            confidence=1.0,
            source_date=date(2026, 8, 19),
            created_by="synthetic-review-fixture",
            valid_from=datetime(2026, 8, 20, tzinfo=UTC),
            retrieved_at=datetime(2026, 8, 20, tzinfo=UTC),
        )
        slot = Slot(
            household_id=SYNTHETIC_HOUSEHOLD,
            slot_name=slot_name,
            family=inventory[slot_name].family,
            state=SlotState.CONFIRMED,
            fact_ref=fact_id,
        )
        doc = build_dossier(
            DossierInputs(
                snapshot=HouseholdSnapshot(
                    household_id=SYNTHETIC_HOUSEHOLD,
                    label="Synthetic Household",
                    slots=[slot],
                    facts=[fact],
                ),
                connector_sentences=sentences,
                generated_at=datetime(2026, 8, 20, tzinfo=UTC),
            )
        )
        claim = prepare_hybrid_dossier_view(doc).profiles[0].evidence[0].lines[0].claim
        rendered[(source_id, slot_name)] = claim

        assert claim.endswith(".")
        assert " resolved by " not in claim.lower()
        assert source_id not in claim
        assert slot_name not in claim

    fec_claim = rendered[("fec_individual", "philanthropic_capacity")]
    assert fec_claim == "Federal records show individual political contributions."
    assert "no record" not in fec_claim.lower()


def test_slice_1_client_evidence_meta_hides_provider_identity() -> None:
    doc = _rich_single_profile_doc()
    research = doc.sections[3].rows[0]
    doc.sections[3].rows[0] = research.model_copy(
        update={"provenance": "research: codex/gpt-5.6-sol"}
    )

    view = prepare_hybrid_dossier_view(doc)
    line = view.profiles[0].evidence[0].lines[0]
    assert line.method == "research"
    assert "codex" not in line.provenance


def test_issue_519_test_source_literals_are_synthetic() -> None:
    urls = re.findall(r"https?://[^\"\s]+", Path(__file__).read_text())

    assert urls
    assert all((urlparse(url).hostname or "").endswith(".test") for url in urls)


def test_independent_enrichment_events_with_the_same_source_and_date_stay_separate() -> None:
    """A citation/date/method tuple is provenance, not source-event identity."""

    shared = {
        "state_glyph": "✓",
        "source_url": "https://records.example.test/query",
        "source_date": "2026-08-19",
        "provenance": "enrichment",
    }
    doc = RenderDoc(
        kind=RenderKind.dossier,
        title="Synthetic Household",
        sections=[
            RenderSection(
                name="evidence:capacity",
                rows=[
                    RenderLine(
                        slot="capacity_band",
                        text="CONFIRMED · A synthetic capacity fact is on record.",
                        source_event_id="synthetic-event-a",
                        **shared,
                    )
                ],
            ),
            RenderSection(
                name="evidence:affinity",
                rows=[
                    RenderLine(
                        slot="member_social_tie",
                        text="CONFIRMED · A separate synthetic affinity fact is on record.",
                        source_event_id="synthetic-event-b",
                        **shared,
                    )
                ],
            ),
        ],
    )

    lines = prepare_hybrid_dossier_view(doc).profiles[0].evidence[0].lines
    assert [line.claim for line in lines] == [
        "A synthetic capacity fact is on record.",
        "A separate synthetic affinity fact is on record.",
    ]


def test_slots_linked_to_the_same_source_event_group_once() -> None:
    doc = RenderDoc(
        kind=RenderKind.dossier,
        title="Synthetic Household",
        sections=[
            RenderSection(
                name="evidence:affinity",
                rows=[
                    RenderLine(
                        slot="regional_property_tie",
                        text="CONFIRMED · A synthetic regional property tie is on record.",
                        state_glyph="✓",
                        source_url="https://records.example.test/query",
                        source_date="2026-08-19",
                        source_event_id="synthetic-event-1",
                        provenance="enrichment",
                    ),
                    RenderLine(
                        slot="second_home_owner",
                        text="CONFIRMED · A synthetic second-home indicator is on record.",
                        state_glyph="✓",
                        source_url="https://records.example.test/query",
                        source_date="2026-08-19",
                        source_event_id="synthetic-event-1",
                        provenance="enrichment",
                    ),
                ],
            )
        ],
    )

    lines = prepare_hybrid_dossier_view(doc).profiles[0].evidence[0].lines
    assert len(lines) == 1


def test_quiet_profile_with_supporting_records_is_not_called_little_on_public_record() -> None:
    doc = _quiet_second_profile_doc()
    doc.sections.append(
        RenderSection(
            name="profile:bob:supporting_evidence:career",
            sentences=[
                GroundedSentence(
                    text="Bob Vale has a retained, non-scoring synthetic career record.",
                    kind=SentenceKind.boilerplate,
                )
            ],
        )
    )

    html = render_html(doc)

    assert "Bob Vale has a retained, non-scoring synthetic career record." in html
    assert "Little on public record." not in html


def test_profiled_quoted_narratives_keep_each_persons_name() -> None:
    doc = _quiet_second_profile_doc()
    doc.sections.extend(
        [
            RenderSection(
                name="profile:alice:research_narrative",
                sentences=[
                    GroundedSentence(
                        text="Alice North has a synthetic quoted narrative.",
                        kind=SentenceKind.boilerplate,
                        attributed_to="synthetic fixture model",
                    )
                ],
            ),
            RenderSection(
                name="profile:bob:research_narrative",
                sentences=[
                    GroundedSentence(
                        text="Bob Vale has a separate synthetic quoted narrative.",
                        kind=SentenceKind.boilerplate,
                        attributed_to="synthetic fixture model",
                    )
                ],
            ),
        ]
    )

    html = render_html(doc)

    assert "Research narrative · Alice North - quoted, not evidence" in html
    assert "Research narrative · Bob Vale - quoted, not evidence" in html


def test_slice_2_fallback_is_a_deterministic_thesis_not_an_apology() -> None:
    doc = _rich_single_profile_doc()
    doc.sections = [section for section in doc.sections if section.name != "short_version"]
    view = prepare_hybrid_dossier_view(doc)

    assert view.thesis == ("Capacity is clear; member social ties remain open.",)
    assert "short version" not in view.thesis[0].lower()


def test_slice_2_client_rolls_gaps_up_and_keeps_markdown_as_audit() -> None:
    doc = _rich_single_profile_doc()
    html = render_html(doc)
    markdown = render_markdown(doc)

    assert "Affinity: member social tie remains open." in html
    assert "member_social_tie: open" not in html
    assert AUDIT_RENDER_NOTE in markdown
    assert "member_social_tie: open" in markdown


def test_slice_2_narrative_is_condensed_without_run_or_provider_identity() -> None:
    doc = _rich_single_profile_doc()
    doc.sections[4].sentences[0].attributed_to = "codex/gpt-5.6-sol, run run-secret"
    html = render_html(doc)

    assert "Research narrative · Quoted, not evidence" in html
    assert "Condensed from the run's own words." in html
    assert "gpt-5.6" not in html
    assert "run-secret" not in html


def test_s3_assessment_panel_replaces_client_coverage_rail_and_stat_tiles() -> None:
    doc = _rich_single_profile_doc().model_copy(
        update={"assessment": _assessment("assessment_rich.json")}
    )
    html = render_html(doc)

    assert "Assessment picture" in html
    assert "Opportunity" in html
    assert "Readiness" in html
    assert "Evidence picture" in html
    assert "Picture" not in html
    assert "coverage-bar" not in html
    assert "Slot inventory appendix" not in html
    assert "capacity_band" not in html


def test_s3_six_dimensions_are_ordered_and_missing_is_not_zero() -> None:
    rich = render_html(
        _rich_single_profile_doc().model_copy(
            update={"assessment": _assessment("assessment_rich.json")}
        )
    )
    unknown = render_html(
        _rich_single_profile_doc().model_copy(
            update={"assessment": _assessment("assessment_unknown.json")}
        )
    )

    titles = (
        "Capacity",
        "Engagement",
        "Membership use-case fit",
        "Regional attachment/access",
        "Member relationships",
        "Buying readiness",
    )
    assert [rich.index(title) for title in titles] == sorted(rich.index(title) for title in titles)
    assert rich.count("Measurement kind: Provisional heuristic") == 1
    assert rich.count("Weights version: sixdim-provisional-1") == 1
    assert (
        '<div class="assessment-metric-label">Opportunity</div><div '
        'class="assessment-metric-value">72</div>'
    ) in rich
    assert "Ranked lane 68" in rich
    assert '<div class="assessment-metric-label">Readiness</div>' in rich
    assert "state-confirmed_low" in rich
    assert "state-unknown" in rich
    assert "state-unavailable" in rich
    assert "Club systems not connected." in rich
    assert "Completeness · confidence 70% · unavailable 16.7%" in rich
    assert "Unassessed" in unknown
    assert ">0<" not in unknown
    assert unknown.count('aria-label="') >= 7


def test_s3_assessment_fixtures_render_to_pdf() -> None:
    for fixture in ("assessment_rich.json", "assessment_unknown.json"):
        doc = _rich_single_profile_doc().model_copy(update={"assessment": _assessment(fixture)})
        pdf = render_pdf(doc)

        assert pdf
        assert len(PdfReader(BytesIO(pdf)).pages) >= 1


def test_s3_build_dossier_carries_the_composition_root_assessment_unchanged() -> None:
    assessment = _assessment("assessment_rich.json")
    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(
                household_id=SYNTHETIC_HOUSEHOLD,
                label="Synthetic Assessment Household",
            ),
            assessment=assessment,
        )
    )

    assert doc.assessment == assessment


def test_slice_3_thin_and_profiled_fixtures_stay_within_page_budget() -> None:
    thin_pages = len(PdfReader(BytesIO(render_pdf(_rich_single_profile_doc()))).pages)
    rich_pages = len(PdfReader(BytesIO(render_pdf(_quiet_second_profile_doc()))).pages)

    assert thin_pages == 1
    assert rich_pages <= 2


def _overflow_rich_doc(*, rows: int) -> RenderDoc:
    """Explicit adversary: long, independently identified evidence rows."""

    doc = _rich_single_profile_doc().model_copy(deep=True)
    evidence = next(section for section in doc.sections if section.name == "evidence:capacity")
    evidence.rows = [
        RenderLine(
            slot=f"capacity_band_{index}",
            text=(
                "CONFIRMED · Synthetic operating record "
                f"{index} documents a distinct capacity-relevant business fact with dated context."
            ),
            state_glyph="✓",
            source_url=f"https://records.example.test/overflow/{index}",
            source_title=f"Synthetic record {index}",
            source_date="2026-08-19",
            provenance="research",
            source_event_id=f"overflow-event-{index}",
        )
        for index in range(rows)
    ]
    return doc


def _evidence_ids(view: HybridDossierView) -> set[str]:
    profiles = view.profiles
    return {
        line.evidence_id
        for profile in profiles
        for family in profile.evidence
        for line in family.lines
    }


def test_s5_page_budget_is_lossless_and_shared_by_html_and_pdf() -> None:
    thin = _rich_single_profile_doc()
    rich = _overflow_rich_doc(rows=9).model_copy(
        update={"assessment": _assessment("assessment_rich.json")}
    )
    co_primary = _quiet_second_profile_doc().model_copy(
        update={"assessment": _assessment("assessment_rich.json")}
    )

    assert len(PdfReader(BytesIO(render_pdf(thin))).pages) <= 1
    assert len(PdfReader(BytesIO(render_pdf(rich))).pages) <= 2
    assert len(PdfReader(BytesIO(render_pdf(co_primary))).pages) <= 2

    # The panel is indivisible in the printed reading model: its heading and
    # every rendered dimension must be on one PDF page, not merely protected
    # by a CSS declaration that the PDF engine could ignore.
    rich_pages = PdfReader(BytesIO(render_pdf(rich))).pages
    panel_pages = [
        index
        for index, page in enumerate(rich_pages)
        if "Assessment picture" in (page.extract_text() or "")
    ]
    assert len(panel_pages) == 1
    panel_text = rich_pages[panel_pages[0]].extract_text() or ""
    assert rich.assessment is not None
    assert all(dimension.title in panel_text for dimension in rich.assessment.dimensions)

    unbudgeted = prepare_hybrid_dossier_view(rich, apply_page_budget=False)
    budgeted = prepare_hybrid_dossier_view(rich)
    body_ids = _evidence_ids(budgeted)
    overflow_ids = {
        line.evidence_id for section in budgeted.further_evidence for line in section.lines
    }
    assert budgeted.further_evidence
    assert body_ids | overflow_ids == _evidence_ids(unbudgeted)
    assert body_ids.isdisjoint(overflow_ids)

    html = render_html(rich)
    pdf_text = _pdf_text(rich)
    assert "Further evidence" in html
    assert "Further evidence" in pdf_text
    for section in budgeted.further_evidence:
        for line in section.lines:
            assert line.claim in html
            assert line.claim in pdf_text


def test_s5_budget_boundary_keeps_a_row_that_exactly_fits() -> None:
    view = prepare_hybrid_dossier_view(_overflow_rich_doc(rows=8))

    assert not view.further_evidence


def test_slice_4_client_suppresses_gap_that_negates_a_resolved_slot() -> None:
    doc = _rich_single_profile_doc()
    contradictory = GroundedSentence(
        text="Capacity band was not established in public research.",
        kind=SentenceKind.gap,
        attributed_to="codex/gpt-5.6-sol, run run-old",
    )
    doc.sections[5].sentences.append(contradictory)

    assert contradictory.text in render_markdown(doc)
    assert contradictory.text not in render_html(doc)


def test_slice_4_quiet_profile_is_one_line_without_a_client_coverage_rail() -> None:
    html = render_html(_quiet_second_profile_doc())

    assert html.count("Little on public record.") == 1
    assert "capacity · capacity_band: open for this profile." not in html
    assert "Household picture" not in html


def test_s2_header_renders_identical_text_for_scored_and_unscored_fixture() -> None:
    snapshot = HouseholdSnapshot(
        household_id=SYNTHETIC_HOUSEHOLD,
        label="Synthetic Review Household",
    )
    score = ScoreRow(
        household_id=SYNTHETIC_HOUSEHOLD,
        fit=50.0,
        evidence_strength=75.0,
        completeness=0.5,
        quadrant=Quadrant.strong,
        tier=Tier.A,
        model_version="test-1",
    )
    now = datetime(2026, 8, 20, tzinfo=UTC)
    doc_scored = build_dossier(DossierInputs(snapshot=snapshot, score=score, generated_at=now))
    doc_unscored = build_dossier(DossierInputs(snapshot=snapshot, score=None, generated_at=now))

    view_scored = prepare_hybrid_dossier_view(doc_scored)
    view_unscored = prepare_hybrid_dossier_view(doc_unscored)

    scored_header = next(
        section.header for section in doc_scored.sections if section.name == "header"
    )
    unscored_header = next(
        section.header for section in doc_unscored.sections if section.name == "header"
    )
    assert isinstance(scored_header, RenderHeader)
    assert isinstance(unscored_header, RenderHeader)

    # Header title text is identical between scored and unscored fixtures
    assert view_scored.title == "Synthetic Review Household"
    assert view_unscored.title == "Synthetic Review Household"
    assert f"<h1>{view_scored.title}</h1>" == f"<h1>{view_unscored.title}</h1>"

    html_scored = render_html(doc_scored)
    html_unscored = render_html(doc_unscored)
    assert "<h1>Synthetic Review Household</h1>" in html_scored
    assert "<h1>Synthetic Review Household</h1>" in html_unscored
    assert "not yet scored" not in html_unscored


def test_s2_hand_edited_title_does_not_change_displayed_tier() -> None:
    """Mutation check: hand-edited doc.title no longer alters the displayed tier."""
    doc = _rich_single_profile_doc()
    view_original = prepare_hybrid_dossier_view(doc)
    assert view_original.tier == "A"
    assert "Tier A" in render_html(doc)

    # Mutate title string to look like a scored Tier C document
    doc.title = "Avery North Household — C · E 12/100 · C 10% · quiet"

    view_mutated = prepare_hybrid_dossier_view(doc)
    # Tier is read from typed RenderHeader, not doc.title regex
    assert view_mutated.tier == "A"
    assert view_mutated.tier != "C"
    html_mutated = render_html(doc)
    assert "Tier A" in html_mutated
    assert "Tier C" not in html_mutated


def test_s2_gap_and_confirmed_statement_cannot_both_appear_property() -> None:
    """Property test over 15 slots × 4 states: confirmed statement and gap cannot both appear."""
    states = (SlotState.CONFIRMED, SlotState.UNKNOWN, SlotState.ABSENT, SlotState.CONTRADICTED)
    assert len(DEFAULT_SLOT_INVENTORY) == 15

    for spec in DEFAULT_SLOT_INVENTORY:
        for state in states:
            slot = Slot(
                household_id=SYNTHETIC_HOUSEHOLD,
                slot_name=spec.slot_name,
                family=spec.family,
                state=state,
            )
            gap_sentences = [
                GroundedSentence(
                    text=f"{spec.family.value} · {spec.slot_name}: open, nothing has resolved it.",
                    kind=SentenceKind.gap,
                ),
                GroundedSentence(
                    text=f"{spec.slot_name} was not established in public research.",
                    kind=SentenceKind.gap,
                    slot_refs=[SlotRef(household=SYNTHETIC_HOUSEHOLD, slot=spec.slot_name)],
                ),
                GroundedSentence(
                    text=f"{spec.ui.label} is open and unresolved.",
                    kind=SentenceKind.gap,
                ),
            ]
            statements, gaps = _fact_gap_ledger(
                gap_sentences,
                statements=[slot],
            )
            has_statement = any(
                spec.slot_name in s.text or (spec.ui.label and spec.ui.label in s.text)
                for s in statements
            )
            has_gap = any(
                spec.slot_name in g.text
                or (spec.ui.label and spec.ui.label.lower() in g.text.lower())
                for g in gaps
            )

            # Core invariant: statement and gap for the same slot can NEVER both appear
            assert not (has_statement and has_gap), (
                f"Slot {spec.slot_name} in state {state} appeared in both statements and gaps: "
                f"statements={[s.text for s in statements]}, gaps={[g.text for g in gaps]}"
            )

            if state is SlotState.CONFIRMED:
                assert has_statement, f"Confirmed slot {spec.slot_name} must appear in statements"
                assert not has_gap, f"Confirmed slot {spec.slot_name} must not appear in gaps"


def _connection_table(*connections: NamedConnection) -> HouseholdConnections:
    return HouseholdConnections(
        household_id=SYNTHETIC_HOUSEHOLD,
        as_of=datetime(2026, 9, 10, tzinfo=UTC),
        by_kind=tuple(
            ConnectionKindSummary(
                kind=kind,
                availability=(
                    ConnectionAvailability.populated
                    if any(connection.kind is kind for connection in connections)
                    else ConnectionAvailability.no_evidence
                ),
                count=sum(connection.kind is kind for connection in connections),
                connections=tuple(
                    connection for connection in connections if connection.kind is kind
                ),
            )
            for kind in ConnectionKind
        ),
    )


def _s4_connections() -> tuple[NamedConnection, NamedConnection]:
    confirmed = NamedConnection(
        household_id=SYNTHETIC_HOUSEHOLD,
        counterpart_person_id=PersonId("member-morgan-vale"),
        counterpart_household_id=HouseholdId("member-household-morgan-vale"),
        counterpart_display_name="Morgan Vale",
        kind=ConnectionKind.declared_relationship,
        status=ConnectionStatus.declared,
        relation_label="Sibling",
        detail=RelationshipDetail(
            kind=ConnectionKind.declared_relationship,
            relationship_type=RelationshipType.SIBLING,
            confidence=RelationshipConfidence.confirmed,
            origin=RelationshipOrigin.first_party,
        ),
        evidence=(
            ConnectionEvidenceRef(
                evidence_id="relationship-morgan-vale",
                evidence_kind="relationship_fact",
                source_label="Club household record",
                source_ref="https://records.example.test/member/morgan",
                source_date=date(2026, 9, 1),
            ),
        ),
        strength=0.5,
        strength_band="strong",
        as_of=datetime(2026, 9, 10, tzinfo=UTC),
    )
    possible = NamedConnection(
        household_id=SYNTHETIC_HOUSEHOLD,
        counterpart_person_id=PersonId("member-jordan-vale"),
        counterpart_household_id=HouseholdId("member-household-jordan-vale"),
        counterpart_display_name="Jordan Vale",
        kind=ConnectionKind.institutional_path,
        status=ConnectionStatus.possible,
        detail=InstitutionalPathDetail(
            organization_name="Alpine Foundation",
            organization_kind="nonprofit",
            overlap_class=OverlapClass.possible_overlap,
            explanation="Both records name Alpine Foundation; timing could overlap.",
            path_id="affiliation-path-jordan-vale",
        ),
        evidence=(
            ConnectionEvidenceRef(
                evidence_id="affiliation-path-jordan-vale",
                evidence_kind="affiliation_path",
                source_label="Public board records",
                source_ref="https://records.example.test/member/jordan",
                source_date=date(2021, 4, 2),
            ),
        ),
        strength=0.3,
        strength_band="moderate",
        as_of=datetime(2026, 9, 10, tzinfo=UTC),
    )
    return confirmed, possible


def test_s4_connections_keep_status_identity_date_and_truthful_empty_state() -> None:
    confirmed, possible = _s4_connections()
    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(
                household_id=SYNTHETIC_HOUSEHOLD,
                label="Synthetic Review Household",
            ),
            connections=_connection_table(confirmed, possible),
            generated_at=datetime(2026, 9, 10, tzinfo=UTC),
        )
    )

    html = render_html(doc)
    markdown = render_markdown(doc)
    pdf_text = _pdf_text(doc)

    assert "Confirmed personal tie" in html and "Confirmed personal tie" in pdf_text
    assert "Possible institutional path" in html and "Possible institutional path" in pdf_text
    assert "2021-04-02" in html and "2021-04-02" in pdf_text
    assert "Jordan Vale" in html and "Morgan Vale" in html
    assert "counterpart_person_id=member-morgan-vale" in markdown
    assert "counterpart_person_id=member-jordan-vale" in markdown
    assert "Possible institutional path" in html and "Confirmed personal tie" in html

    empty_doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(
                household_id=SYNTHETIC_HOUSEHOLD,
                label="Synthetic Review Household",
            ),
            connections=_connection_table(),
            generated_at=datetime(2026, 9, 10, tzinfo=UTC),
        )
    )
    assert "No recorded member ties." in render_html(empty_doc)


def test_s4_contacts_render_only_when_typed_sourced_and_dated() -> None:
    contacts = (
        RenderContact(
            kind="phone",
            value="202-555-0142",
            label="office",
            attribution=EvidenceSubjectAttribution.primary_person,
            source_title="Firm directory",
            source_date=date(2026, 9, 1),
            person_display="Dana Vale",
        ),
        RenderContact(
            kind="email",
            value="dana@example.test",
            label="work",
            attribution=EvidenceSubjectAttribution.primary_person,
            source_title="Company biography",
            source_date=date(2026, 8, 31),
            person_display="Dana Vale",
        ),
        RenderContact(
            kind="phone",
            value="212-555-0199",
            label="missing-date",
            attribution=EvidenceSubjectAttribution.other,
            source_title="Uncorroborated directory",
            source_date=None,
            person_display="Unknown owner",
        ),
        RenderContact(
            kind="phone",
            value="646-555-0110",
            label="missing-source",
            attribution=EvidenceSubjectAttribution.other,
            source_title=None,
            source_date=date(2026, 9, 1),
            person_display="Unknown owner",
        ),
    )
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=SYNTHETIC_HOUSEHOLD,
        title="Synthetic Review Household",
        contacts=contacts,
    )

    html = render_html(doc)
    markdown = render_markdown(doc)
    pdf_text = _pdf_text(doc)

    assert html.count("Contact details") == 1
    assert "202-555-0142" in html and "dana@example.test" in html
    assert "202-555-0142" in pdf_text and "dana@example.test" in pdf_text
    assert "Firm directory (2026-09-01)" in html
    assert "Company biography (2026-08-31)" in html
    for incomplete in ("212-555-0199", "646-555-0110"):
        assert incomplete not in html
        assert incomplete not in markdown
        assert incomplete not in pdf_text
    assert check_render(
        doc,
        markdown,
        HouseholdSnapshot(
            household_id=SYNTHETIC_HOUSEHOLD,
            label="Synthetic Review Household",
        ),
    ).passed


def test_s4_production_dossier_consumes_contact_and_birth_date_projections() -> None:
    person_id = PersonId("person-dana-production")
    retrieved = datetime(2026, 9, 1, tzinfo=UTC)

    def fact(category: str, body: dict[str, object], source_ref: str) -> Fact:
        return Fact(
            fact_id=FactId(f"fact-{category.replace('.', '-')}-s4"),
            person_id=person_id,
            household_id=SYNTHETIC_HOUSEHOLD,
            category=category,
            body=body,
            source_kind=SourceKind.operator_seed,
            source_ref=source_ref,
            confidence=1.0,
            source_date=date(2026, 8, 31),
            created_by="synthetic-review-fixture",
            valid_from=retrieved,
            retrieved_at=retrieved,
        )

    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(
                household_id=SYNTHETIC_HOUSEHOLD,
                label="Synthetic Review Household",
                people=[
                    Person(
                        person_id=person_id,
                        household_id=SYNTHETIC_HOUSEHOLD,
                        full_name="Dana Vale",
                        kind=PersonKind.candidate,
                    )
                ],
                facts=[
                    fact(
                        "identity.phone",
                        {"value": "202-555-0142", "label": "office"},
                        "club-roster-2026",
                    ),
                    fact(
                        "identity.birth_date",
                        {
                            "value": "1980-04-03",
                            "precision": "exact",
                            "verified_by": "roster-import",
                        },
                        "club-roster-2026",
                    ),
                ],
            ),
            generated_at=retrieved,
        )
    )

    assert [contact.value for contact in doc.contacts] == ["202-555-0142"]
    assert [row.birth_date.isoformat() for row in doc.verified_birth_dates] == ["1980-04-03"]
    assert "202-555-0142" in render_html(doc)
    assert "1980-04-03" not in render_html(doc)
    assert "1980-04-03" in render_markdown(doc)


def test_s4_exact_birth_date_is_audit_only() -> None:
    exact_date = "1980-04-03"
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=SYNTHETIC_HOUSEHOLD,
        title="Synthetic Review Household",
        verified_birth_dates=(
            VerifiedBirthDate(
                person_id=PersonId("person-dana-vale"),
                household_id=SYNTHETIC_HOUSEHOLD,
                birth_date=date.fromisoformat(exact_date),
                precision=BirthDatePrecision.exact,
                verified_by="roster-import",
                source_kind=ContactSourceKind.roster,
                source_ref="roster:2026",
                source_url=None,
                source_date=date(2026, 8, 31),
                recorded_at=datetime(2026, 9, 1, tzinfo=UTC),
            ),
        ),
    )

    assert exact_date in render_markdown(doc)
    assert exact_date not in render_html(doc)
    first_page = PdfReader(BytesIO(render_pdf(doc))).pages[0].extract_text() or ""
    assert exact_date not in first_page


def _s4_note_section(*, text: str, provenance: str) -> RenderSection:
    return RenderSection(
        name="supporting_evidence:sourced_staff_note",
        rows=[
            RenderLine(
                slot="supporting_evidence:sourced_staff_note:note-s4-000001",
                state_glyph="»",
                text=text,
                source_url="vault://note-source/s4-000001",
                source_title="Staff note — A. Rivera",
                source_date="2026-09",
                source_event_id="staff-note-event-s4",
                provenance=provenance,
                non_scoring_evidence=True,
            )
        ],
    )


def test_s4_staff_context_keeps_time_source_hearsay_dispute_and_supersession() -> None:
    note = _s4_note_section(
        text=(
            "Source-stated time: asserted=2026-09 (month precision); observed=2026 "
            "(year precision) · owner=person person-dana-vale · author=A. Rivera (known) · "
            "source=operator · kind=preference · support=hearsay · lifecycle=superseded · "
            "The note says verified, but its source remains disputed. · context only; "
            "raises no verified coverage"
        ),
        provenance="staff_note:context_only:hearsay:superseded:disputed_lineage",
    )
    baseline = RenderDoc(
        kind=RenderKind.dossier,
        title="Synthetic Review Household",
        assessment=_assessment("assessment_rich.json"),
    )
    with_note = baseline.model_copy(update={"sections": [note]})

    view = prepare_hybrid_dossier_view(with_note)
    html = render_html(with_note)
    pdf_text = _pdf_text(with_note)

    assert len(view.staff_context) == 1
    assert "Staff context" in html
    assert "A. Rivera" in html and "Operator" in html
    assert "Asserted 2026-09" in html and "observed 2026" in html
    assert "Hearsay" in html and "Superseded" in html and "disputed" in html
    assert "Unqualified staff assertion" in html
    assert "The note says verified" in html
    assert "The note says verified" in pdf_text
    assert asdict(prepare_hybrid_dossier_view(baseline).assessment) == asdict(view.assessment)


def test_s4_note_for_a_different_person_never_attaches() -> None:
    from test_note_briefing import NOW as NOTE_NOW
    from test_note_briefing import _entry

    wrong_subject = NoteSubject(
        kind=NoteSubjectKind.person,
        household_id=SYNTHETIC_HOUSEHOLD,
        person_id=PersonId("person-wrong-owner"),
        effective_profile_id=ProfileId("profile-wrong-owner"),
        effective_owner_version=1,
    )
    current_subject = NoteSubject(
        kind=NoteSubjectKind.person,
        household_id=SYNTHETIC_HOUSEHOLD,
        person_id=PersonId("person-current-owner"),
        effective_profile_id=ProfileId("profile-current-owner"),
        effective_owner_version=1,
    )
    wrong_note = _entry(
        row=519,
        statement="This belongs to the other person only.",
        subject=wrong_subject,
    ).note
    context = NoteContextSet(
        subject=wrong_subject,
        as_of=NOTE_NOW,
        notes=(
            NoteContext(
                note=wrong_note,
                effective_lifecycle=NoteLifecycle.active,
                projected_at=NOTE_NOW,
            ),
        ),
    )
    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(
                household_id=SYNTHETIC_HOUSEHOLD,
                label="Synthetic Review Household",
            ),
            note_contexts=(context,),
            current_note_subjects=(current_subject,),
            generated_at=NOTE_NOW,
        )
    )

    assert "This belongs to the other person only" not in render_html(doc)


def test_s4_factual_fallback_notice_is_exact_once_and_other_states_are_silent() -> None:
    factual = RenderDoc(
        kind=RenderKind.dossier,
        household=SYNTHETIC_HOUSEHOLD,
        title="Synthetic Review Household",
        sections=[
            RenderSection(
                name="supporting_evidence:public_profile",
                rows=[
                    RenderLine(
                        slot="supporting_evidence:public_profile:factual",
                        state_glyph="»",
                        text="Recorded as current · A dated public record is retained as factual context.",
                        source_url="https://records.example.test/fallback",
                        source_date="2026-09-01",
                        provenance="research",
                        non_scoring_evidence=True,
                    )
                ],
            )
        ],
        review_status=ReviewStatus(
            state="factual_fallback",
            notice=FACTUAL_FALLBACK_NOTICE,
            reviewer_class="deterministic",
        ),
    )
    html = render_html(factual)
    markdown = render_markdown(factual)
    pdf_text = _pdf_text(factual)

    assert html.count(FACTUAL_FALLBACK_NOTICE) == 1
    assert pdf_text.count(FACTUAL_FALLBACK_NOTICE) == 1
    assert "The public picture remains thin; specifics remain open." not in html
    assert "sorry" not in html.lower() and "apolog" not in html.lower()
    assert "codex" not in html.lower() and "gpt" not in html.lower()
    assert check_render(
        factual,
        markdown,
        HouseholdSnapshot(
            household_id=SYNTHETIC_HOUSEHOLD,
            label="Synthetic Review Household",
        ),
    ).passed

    for status in (
        None,
        ReviewStatus(state="full", reviewer_class="remote_model"),
        ReviewStatus(state="alternate", reviewer_class="local_model"),
    ):
        doc = factual.model_copy(update={"review_status": status})
        rendered = render_html(doc)
        assert FACTUAL_FALLBACK_NOTICE not in rendered
        assert "remote_model" not in rendered and "local_model" not in rendered


def test_s4_view_builders_are_reachable_only_from_prepare_hybrid_dossier_view() -> None:
    module = ast.parse((ROOT / "packages/assembler/src/mip_assembler/html.py").read_text())
    expected = {"_connections_view", "_contacts_view", "_notes_view", "_review_notice"}
    callers = {name: [] for name in expected}

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.stack.append(node.name)
            self.generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            if isinstance(node.func, ast.Name) and node.func.id in callers and self.stack:
                callers[node.func.id].append(self.stack[-1])
            self.generic_visit(node)

    Visitor().visit(module)

    assert callers == {name: ["prepare_hybrid_dossier_view"] for name in expected}
