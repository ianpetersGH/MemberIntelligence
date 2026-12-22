"""The supporting-evidence block (ADR-0021 §9, epic #260 step 3, issues #250/#258).

The properties asserted here are the ones that decide whether rendering retained evidence
*helps* rather than quietly distorts:

* the empty state is unchanged, byte for byte, so a household with no records pays nothing;
* every rendered line carries its source URL, its source date and its temporal framing, and
  passes both the assembler's grounding walk and ``gates``' render code-validation;
* contradictions and qualifiers survive to the page instead of being averaged away;
* an ``other``-attributed record never reads as the subject's personal capacity;
* the block cannot become the loudest thing on the page, and cannot enter prose grounding.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, date, datetime
from decimal import Decimal
from html.parser import HTMLParser
from io import BytesIO

import pytest
from pypdf import PdfReader
from reportlab import rl_config

from mip_assembler import (
    DOSSIER_BLOCKS,
    SUPPORTING_EVIDENCE_CATEGORY_LIMIT,
    SUPPORTING_EVIDENCE_GLYPH,
    DossierInputs,
    assemble_dossier,
    build_dossier,
    check_render,
    render_html,
    render_markdown,
    render_pdf,
    section_named,
)
from mip_assembler.dossier import block_of
from mip_assembler.supporting_evidence import (
    ATTRIBUTION_PHRASES,
    TEMPORAL_PHRASES,
    line_text,
)
from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationDateBasis,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    EducationSourceKind,
    education_detail,
)
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
    SentenceKind,
)
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceResolutionState,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    evidence_record_id,
    new_evidence_record,
)
from mip_contracts.financial import (
    AmountKind,
    AmountPrecision,
    FinancialRecordSubtype,
    financial_detail,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.privacy import find_contact_details
from mip_contracts.regional import RegionalTieBasis, RegionalTieSubtype, regional_tie_detail
from mip_contracts.research import ResearchRunRecord
from mip_contracts.role_projection import is_established_current
from mip_contracts.roles import DateBasis, DatePrecision, RoleRecordSubtype, role_detail
from mip_contracts.testing.golden import CONFIRMED_RUN, HH_JORDAN, HH_PRIVATE
from mip_contracts.testing.memory_store import InMemoryStore
from mip_gates.assertions import RenderContext
from mip_gates.assertions import check_render as gate_check_render

Build = Callable[..., tuple[object, str]]

RUN = RunId("run-supporting-evidence")
STAMP = datetime(2026, 3, 2, 12, tzinfo=UTC)


def record(
    claim_id: str,
    claim: str,
    *,
    household: HouseholdId = HH_JORDAN,
    run_id: RunId = RUN,
    category: ClaimCategory = ClaimCategory.career,
    state: ResearchClaimState = ResearchClaimState.CONFIRMED,
    temporal_status: EvidenceTemporalStatus | None = None,
    subject_attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.other,
    source_date: date | None = date(2026, 3, 1),
    #: Audit metadata only. ``None`` for issue #256's education category, which competed
    #: for no slot because the inventory offers it none by design (#256 §2.1).
    candidate_slot: str | None = "exec_or_founder_role",
    attachment_reason: str = "no_open_slot_for_category",
    **extra: object,
) -> EvidenceRecord:
    """A record shaped like the mapper's — ``other`` attribution, pessimistic temporal."""
    base = new_evidence_record(
        household_id=household,
        run_id=run_id,
        claim_id=ClaimId(claim_id),
        category=category,
        claim=claim,
        source_url=f"https://example.org/{claim_id}",
        source_date=source_date,
        date_status=DateStatus.dated if source_date else DateStatus.undated,
        state=state,
        confidence=ClaimConfidence.medium,
        candidate_slot=candidate_slot,
        attachment_reason=attachment_reason,
        subject_attribution=subject_attribution,
        temporal_status=temporal_status,
        recorded_at=STAMP,
    )
    if not extra:
        return base
    # Re-validated rather than copied: the contract's #258 validators must hold for every
    # fixture this file builds, or the test would be proving the render over a shape the
    # store would refuse.
    return EvidenceRecord(**{**base.model_dump(), **extra})


def inputs_for(
    store: InMemoryStore,
    household: HouseholdId,
    records: list[EvidenceRecord],
) -> DossierInputs:
    return DossierInputs(
        snapshot=store.snapshot(household),
        runs=list(store.research_runs.values()),
        evidence_records=records,
        generated_at=datetime(2026, 7, 30, 12, 0, tzinfo=UTC),
    )


def context_for(store: InMemoryStore, household: HouseholdId) -> RenderContext:
    snapshot = store.snapshot(household)
    return RenderContext(
        slots=list(snapshot.slots),
        facts=list(snapshot.facts),
        identity_status=IdentityStatus.CONFIRMED,
    )


# --------------------------------------------------------------------------------------
# Empty state — the regression lock
# --------------------------------------------------------------------------------------


def test_a_household_with_no_records_renders_exactly_as_before(
    confirmed_store: InMemoryStore,
) -> None:
    """No records, no block, no cost. This is the property the whole slice is judged on."""
    before = build_dossier(inputs_for(confirmed_store, HH_JORDAN, []))
    md = render_markdown(before)

    assert not [s for s in before.sections if block_of(s.name) == "supporting_evidence"]
    assert "Supporting evidence" not in md
    assert SUPPORTING_EVIDENCE_GLYPH not in md
    assert not any(row.non_scoring_evidence for s in before.sections for row in s.rows)


def test_empty_state_output_is_byte_identical_across_all_three_formats(
    confirmed_store: InMemoryStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Supplying an empty record list is indistinguishable from not supplying one.

    The default is a mutable-free ``Field(default_factory=list)``, so this is the assertion
    that the new argument cannot change a document by existing.
    """
    # ReportLab stamps wall-clock /CreationDate and /ModDate into the PDF, so two renders
    # straddling a second boundary differ in bytes. invariant mode pins both timestamps
    # (and the document ID), making the byte comparison deterministic.
    monkeypatch.setattr(rl_config, "invariant", 1)

    snapshot = confirmed_store.snapshot(HH_JORDAN)
    runs = list(confirmed_store.research_runs.values())
    generated_at = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)

    without = build_dossier(DossierInputs(snapshot=snapshot, runs=runs, generated_at=generated_at))
    explicit_empty = build_dossier(
        DossierInputs(snapshot=snapshot, runs=runs, evidence_records=[], generated_at=generated_at)
    )

    assert without == explicit_empty
    assert render_markdown(without) == render_markdown(explicit_empty)
    assert render_html(without) == render_html(explicit_empty)
    assert render_pdf(without) == render_pdf(explicit_empty)


def test_the_block_is_purely_additive_to_the_sections_above_it(
    confirmed_store: InMemoryStore,
) -> None:
    """Adding records changes the supporting block and the source list, and nothing else.

    A record must not be able to reach into the header, the evidence body or the gap block —
    the three places where a change would move what the operator reads as graded content.
    """
    empty = build_dossier(inputs_for(confirmed_store, HH_JORDAN, []))
    loaded = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [record("c-1", "Named as an operating partner at a growth fund.")],
        )
    )

    def untouched(doc: object) -> list[object]:
        return [
            s
            for s in doc.sections  # type: ignore[attr-defined]
            if block_of(s.name) not in {"supporting_evidence", "sources"}
        ]

    assert untouched(empty) == untouched(loaded)


# --------------------------------------------------------------------------------------
# Placement and proportionality
# --------------------------------------------------------------------------------------


def test_the_block_sits_after_the_slot_judgments_and_says_it_is_not_graded(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [record("c-1", "Named as an operating partner at a growth fund.")],
        )
    )
    md = render_markdown(doc)

    assert md.index("## Evidence") < md.index("## Supporting evidence (retained, non-scoring)")
    assert md.index("## Supporting evidence (retained, non-scoring)") < md.index(
        "## What we don't know"
    )
    assert "resolve no slot" in md
    assert "count toward no completeness measure" in md
    assert "does not make this household stronger" in md

    blocks = [block_of(s.name) for s in doc.sections]
    collapsed = [b for i, b in enumerate(blocks) if i == 0 or blocks[i - 1] != b]
    assert collapsed == [block for block in DOSSIER_BLOCKS if block in blocks]


def test_records_are_grouped_under_their_own_claim_category(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record("c-1", "Named as an operating partner at a growth fund."),
                record(
                    "c-2",
                    "Listed among the founding donors of a regional land trust.",
                    category=ClaimCategory.affiliation,
                ),
            ],
        )
    )
    md = render_markdown(doc)

    assert section_named(doc, "supporting_evidence:career") is not None
    assert section_named(doc, "supporting_evidence:affiliation") is not None
    assert "### Career" in md
    assert "### Affiliation" in md


def test_a_large_public_footprint_is_capped_without_dropping_a_contested_record(
    confirmed_store: InMemoryStore,
) -> None:
    """Proportionality is about volume, never about hiding conflict (#259, #258)."""
    plain = [
        record(f"c-{index}", f"Quoted in a trade publication about market conditions {index}.")
        for index in range(SUPPORTING_EVIDENCE_CATEGORY_LIMIT + 4)
    ]
    contested = [
        record(
            "c-contested-a",
            "Described as the current chair of a member network chapter.",
            proposition_key="chapter-chair",
        ),
        record(
            "c-contested-b",
            "Described as a past chair of the same member network chapter.",
            proposition_key="chapter-chair",
        ),
    ]
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [*plain, *contested]))
    section = section_named(doc, "supporting_evidence:career")
    assert section is not None

    assert len(section.rows) == SUPPORTING_EVIDENCE_CATEGORY_LIMIT + len(contested)
    assert any("of 11 retained records shown" in s.text for s in section.sentences)

    md = render_markdown(doc)
    assert "current chair of a member network chapter" in md
    assert "past chair of the same member network chapter" in md


# --------------------------------------------------------------------------------------
# Temporal semantics, attribution honesty, contradictions
# --------------------------------------------------------------------------------------


def test_a_historical_record_never_renders_as_current(confirmed_store: InMemoryStore) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record(
                    "c-historical",
                    "Served as chief investment officer of an asset manager.",
                    temporal_status=EvidenceTemporalStatus.historical,
                )
            ],
        )
    )
    (row,) = section_named(doc, "supporting_evidence:career").rows  # type: ignore[union-attr]

    assert row.text.startswith(TEMPORAL_PHRASES[EvidenceTemporalStatus.historical])
    assert TEMPORAL_PHRASES[EvidenceTemporalStatus.current] not in row.text


def test_the_mappers_default_record_says_its_period_is_not_established(
    confirmed_store: InMemoryStore,
) -> None:
    """The mapper writes ``unknown`` for a dated source and ``undated`` for an undated one.

    Neither may read as a statement about the present: a publication date is evidence about
    a page, not about today (ADR-0021 §5).
    """
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record("c-dated", "Named in a fund's announcement of a new partner cohort."),
                record(
                    "c-undated",
                    "Profiled on an organisation's leadership page.",
                    source_date=None,
                ),
            ],
        )
    )
    texts = [row.text for row in section_named(doc, "supporting_evidence:career").rows]  # type: ignore[union-attr]

    assert any(text.startswith(TEMPORAL_PHRASES[EvidenceTemporalStatus.unknown]) for text in texts)
    assert any(text.startswith(TEMPORAL_PHRASES[EvidenceTemporalStatus.undated]) for text in texts)
    assert all(TEMPORAL_PHRASES[EvidenceTemporalStatus.current] not in text for text in texts)


def test_an_other_attributed_record_is_not_presented_as_personal_capacity(
    confirmed_store: InMemoryStore,
) -> None:
    """``other`` is what the mapper writes, and the render must not improve on it."""
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [record("c-fund", "A growth fund closed a new vehicle of substantial size.")],
        )
    )
    (row,) = section_named(doc, "supporting_evidence:career").rows  # type: ignore[union-attr]

    assert ATTRIBUTION_PHRASES[EvidenceSubjectAttribution.other] in row.text
    assert "attribution not established" in row.text
    assert ATTRIBUTION_PHRASES[EvidenceSubjectAttribution.primary_person] not in row.text


def test_a_contradiction_renders_as_a_set_and_is_never_netted_out(
    confirmed_store: InMemoryStore,
) -> None:
    """Both sides, both sources, and the disputed field named (#258)."""
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record(
                    "c-count-a",
                    "Ran 41 garages when the chain was acquired.",
                    proposition_key="garage-count",
                    disputed_field="garage_count",
                ),
                record(
                    "c-count-b",
                    "Ran 43 garages when the chain was acquired.",
                    proposition_key="garage-count",
                    disputed_field="garage_count",
                ),
            ],
        )
    )
    rows = section_named(doc, "supporting_evidence:career").rows  # type: ignore[union-attr]

    assert len(rows) == 2
    assert {row.source_url for row in rows} == {
        "https://example.org/c-count-a",
        "https://example.org/c-count-b",
    }
    for row in rows:
        assert "contested: 2 records under one proposition" in row.text
        assert "disputed field: garage_count" in row.text
        assert "resolution: unresolved" in row.text


def test_a_contradicted_claim_carries_its_contradicted_framing(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record(
                    "c-bad",
                    "Reported as having stepped down from an advisory board.",
                    state=ResearchClaimState.CONTRADICTED,
                )
            ],
        )
    )
    (row,) = section_named(doc, "supporting_evidence:career").rows  # type: ignore[union-attr]

    assert row.text.startswith(TEMPORAL_PHRASES[EvidenceTemporalStatus.contradicted])


def test_a_resolved_conflict_shows_its_rationale_and_its_decider(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record(
                    "c-res",
                    "Named as chief investment officer in a regulatory filing.",
                    proposition_key="cio-succession",
                    resolution_state=EvidenceResolutionState.human_dispositioned,
                    resolution_rationale="A dated filing outranks an undated bio page.",
                    resolution_version=1,
                    resolved_by_human="Test Operator",
                ),
                record(
                    "c-res-b",
                    "Described as chief investment officer on an undated biography page.",
                    proposition_key="cio-succession",
                ),
            ],
        )
    )
    md = render_markdown(doc)

    assert "resolution: human_dispositioned" in md
    assert "A dated filing outranks an undated bio page." in md
    assert "(decided by Test Operator)" in md


def test_a_qualifier_renders_beside_the_record_it_constrains(
    confirmed_store: InMemoryStore,
) -> None:
    """A qualifier that travels alone reads as an independent proposition (#258)."""
    target = record("c-deal", "Acquired a stake in a regional bus company.")
    qualifier = record(
        "c-terms",
        "Financial terms of the transaction were not disclosed.",
        record_kind=EvidenceRecordKind.qualifier,
        qualifies_record_id=target.record_id,
    )
    # Two intervening plain records prove the qualifier is *pulled* into place, not merely
    # left in the order the store handed it over in.
    filler = [record(f"c-filler-{i}", f"Quoted in coverage of the sector {i}.") for i in range(2)]

    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [target, *filler, qualifier]))
    rows = section_named(doc, "supporting_evidence:career").rows  # type: ignore[union-attr]
    texts = [row.text for row in rows]

    target_index = next(i for i, t in enumerate(texts) if "regional bus company" in t)
    assert "Financial terms of the transaction were not disclosed." in texts[target_index + 1]
    assert texts[target_index + 1].startswith("Qualifier · ")


def test_a_qualifier_survives_the_per_category_cap(confirmed_store: InMemoryStore) -> None:
    target = record("c-deal", "Acquired a stake in a regional bus company.")
    qualifier = record(
        "c-terms",
        "Beneficial ownership is disclaimed except to the extent of pecuniary interest.",
        record_kind=EvidenceRecordKind.qualifier,
        qualifies_record_id=target.record_id,
    )
    plain = [
        record(f"c-{index}", f"Quoted in a trade publication about market conditions {index}.")
        for index in range(SUPPORTING_EVIDENCE_CATEGORY_LIMIT + 3)
    ]
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [target, *plain, qualifier]))
    md = render_markdown(doc)

    assert "Beneficial ownership is disclaimed" in md
    # And so does the record it constrains: a qualifier printed against nothing is the
    # free-floating qualifier the contract refuses to let anyone construct (#258).
    assert "Acquired a stake in a regional bus company." in md


# --------------------------------------------------------------------------------------
# The gate, the grounding walk, and the prose layers
# --------------------------------------------------------------------------------------


def test_every_supporting_line_carries_its_source_url_and_source_date(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record("c-1", "Named as an operating partner at a growth fund."),
                record("c-2", "Profiled on an organisation's page.", source_date=None),
            ],
        )
    )
    rows = section_named(doc, "supporting_evidence:career").rows  # type: ignore[union-attr]

    for row in rows:
        assert row.source_url
        assert row.source_date
        assert row.provenance and "research" in row.provenance
        assert row.non_scoring_evidence
    assert {row.source_date for row in rows} == {"2026-03-01", "undated"}


def test_the_grounding_walk_and_the_render_gate_both_pass_over_the_block(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record("c-1", "Named as an operating partner at a growth fund."),
                record(
                    "c-2",
                    "Listed among the founding donors of a regional land trust.",
                    category=ClaimCategory.affiliation,
                ),
            ],
        )
    )
    md = render_markdown(doc)

    walk = check_render(doc, md, confirmed_store.snapshot(HH_JORDAN))
    assert walk.passed, [reason.detail for reason in walk.reasons]
    assert not [trace for trace in walk.traces if trace.kind == "untraceable"]

    assert gate_check_render(doc, context=context_for(confirmed_store, HH_JORDAN)) == []


def test_a_supporting_line_that_lost_its_url_is_rejected_by_the_grounding_walk(
    confirmed_store: InMemoryStore,
) -> None:
    """The new branch fails closed, exactly as the slot-line branch it sits beside does."""
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [record("c-1", "Named as an operating partner at a growth fund.")],
        )
    )
    section = section_named(doc, "supporting_evidence:career")
    assert section is not None
    section.rows[0].source_url = None

    walk = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN))
    assert not walk.passed
    assert any(reason.code == "render_missing_source_or_date" for reason in walk.reasons)


def test_a_supporting_line_that_named_a_canonical_slot_is_rejected(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [record("c-1", "Named as an operating partner at a growth fund.")],
        )
    )
    section = section_named(doc, "supporting_evidence:career")
    assert section is not None
    section.rows[0].slot = "exec_or_founder_role"

    walk = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN))
    assert not walk.passed
    assert any(reason.code == "sentence_ungrounded" for reason in walk.reasons)


def test_records_never_become_claim_sentences_or_ground_prose(
    confirmed_store: InMemoryStore,
) -> None:
    """Evidence lines are deterministic render content, not a prose-producer claim.

    Two halves. No ``claim`` sentence appears anywhere the block touches, so nothing here
    faces — or satisfies — the grounding walk's sentence layer. And the namespaced ``slot``
    label keeps a record's text out of ``RenderContext.evidence_text``, so a record can
    never become the corpus that makes a prose sentence about a slot look supported.
    """
    text = "Named as an operating partner at a growth fund."
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [record("c-1", text)]))

    supporting = [s for s in doc.sections if block_of(s.name) == "supporting_evidence"]
    assert supporting
    assert not [
        sentence
        for section in supporting
        for sentence in section.sentences
        if sentence.kind is SentenceKind.claim
    ]
    assert not [
        ref
        for section in supporting
        for sentence in section.sentences
        for ref in sentence.slot_refs
    ]

    context = context_for(confirmed_store, HH_JORDAN)
    for slot_name in context.slots:
        assert text not in context.evidence_text(doc, slot_name)


def test_a_not_found_run_contributes_no_supporting_evidence(
    not_found_store: InMemoryStore,
) -> None:
    """Its only dossier contribution stays the generated F7.10 gap (F7.10)."""
    run_id = next(iter(not_found_store.research_runs))
    doc = build_dossier(
        inputs_for(
            not_found_store,
            HH_PRIVATE,
            [
                record(
                    "c-1",
                    "Named in a directory entry.",
                    household=HH_PRIVATE,
                    run_id=run_id,
                )
            ],
        )
    )
    assert not [s for s in doc.sections if block_of(s.name) == "supporting_evidence"]


# --------------------------------------------------------------------------------------
# md / HTML / PDF parity, and the store read
# --------------------------------------------------------------------------------------


def _md_lines(md: str) -> set[str]:
    return {
        line.strip()
        for line in md.splitlines()
        if line.strip()
        and not line.startswith("#")
        and not line.startswith("|")
        and not line.startswith("Overall:")
        and "% current coverage" not in line
        and not line.startswith("Legend:")
        and not line.startswith("Note:")
    }


class _HtmlRenderLineParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.lines: list[str] = []
        self._in_line = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        classes = dict(attrs).get("class", "").split()
        if "render-line" in classes or "support-line" in classes:
            self._in_line = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "div" and self._in_line:
            self._in_line = False

    def handle_data(self, data: str) -> None:
        if self._in_line and (stripped := data.strip()):
            self.lines.append(stripped)


def test_the_new_content_keeps_md_html_and_pdf_claim_sets_equal(
    confirmed_store: InMemoryStore,
) -> None:
    doc = build_dossier(
        inputs_for(
            confirmed_store,
            HH_JORDAN,
            [
                record("c-1", "Named as an operating partner at a growth fund."),
                record(
                    "c-2",
                    "Listed among the founding donors of a regional land trust.",
                    category=ClaimCategory.affiliation,
                ),
            ],
        )
    )
    md = render_markdown(doc)
    md_claims = _md_lines(md)
    parser = _HtmlRenderLineParser()
    parser.feed(render_html(doc))
    html_claims = set(parser.lines)

    supporting = {line for line in md_claims if line.startswith(SUPPORTING_EVIDENCE_GLYPH)}
    assert len(supporting) == 2
    for line in supporting:
        claim = line.split(" · ")[-1].split(" — ", 1)[0]
        assert any(claim in html_line for html_line in html_claims)

    # The PDF is a page, so a long line wraps across several text lines — the parity that
    # can be asserted there is of *content*, not of line breaks, which is also why the
    # pre-existing parity fixture uses short lines. Whitespace-normalised containment is the
    # same claim without the layout artefact.
    pdf_text = " ".join(
        " ".join(page.extract_text().split()) for page in PdfReader(BytesIO(render_pdf(doc))).pages
    )
    for line in supporting:
        claim = line.split(" · ")[-1].split(" — ", 1)[0]
        assert " ".join(claim.split()) in pdf_text


def test_assemble_dossier_reads_the_records_through_the_contracts_store_protocol(
    confirmed_store: InMemoryStore,
) -> None:
    """The assembler never imports ``mip_research`` or ``mip_store`` to reach a record."""
    confirmed_store.append_evidence_record(
        record("c-store", "Named as an operating partner at a growth fund.")
    )
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store, runs=[CONFIRMED_RUN.record])

    section = section_named(doc, "supporting_evidence:career")
    assert section is not None
    assert len(section.rows) == 1
    assert "operating partner at a growth fund" in section.rows[0].text
    assert "Supporting evidence" in render_markdown(doc)


def test_retrieval_evidence_uses_the_generic_citation_and_supporting_evidence_path(
    confirmed_store: InMemoryStore,
) -> None:
    retrieval = ResearchRunRecord(
        run_id=RunId("run-retrieval-supporting-evidence"),
        household_id=HH_JORDAN,
        call_site=CallSite.RETRIEVAL,
        prompt_version="retrieval-request-v2",
        model=None,
        gateway="parallel",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key="retrieval-supporting-evidence",
    )
    evidence = record(
        "c-retrieval",
        "Named as an operating partner by a cited public source.",
        run_id=retrieval.run_id,
        attachment_reason="retrieval_supporting_evidence",
    )
    confirmed_store.persist(retrieval)
    confirmed_store.append_evidence_record(evidence)

    doc = assemble_dossier(HH_JORDAN, store=confirmed_store, runs=[retrieval])

    section = section_named(doc, "supporting_evidence:career")
    assert section is not None
    assert evidence.source_url == section.rows[0].source_url
    assert "operating partner" in section.rows[0].text
    assert section.rows[0].provenance == "retrieval · parallel"
    markdown = render_markdown(doc)
    html = render_html(doc)
    assert "[retrieval · parallel]" in markdown
    assert "retrieval · parallel" in html
    assert f"- [7] {evidence.source_url}" in markdown
    assert "retrieval observations retained after identity confirmation" in markdown
    assert gate_check_render(doc, context=context_for(confirmed_store, HH_JORDAN)) == []


def test_the_record_identity_is_the_one_the_store_derives() -> None:
    """A guard on this file's own fixtures: they are the mapper's shape, not an invention."""
    built = record("c-1", "Named as an operating partner at a growth fund.")
    assert built.record_id == evidence_record_id(HH_JORDAN, RUN, ClaimId("c-1"))
    assert built.subject_attribution is EvidenceSubjectAttribution.other
    assert built.attachment_reason == "no_open_slot_for_category"


@pytest.mark.parametrize("status", list(EvidenceTemporalStatus))
def test_every_temporal_status_has_a_rendering_phrase(status: EvidenceTemporalStatus) -> None:
    assert TEMPORAL_PHRASES[status]


@pytest.mark.parametrize("attribution", list(EvidenceSubjectAttribution))
def test_every_attribution_has_a_rendering_phrase(
    attribution: EvidenceSubjectAttribution,
) -> None:
    assert ATTRIBUTION_PHRASES[attribution]


# --------------------------------------------------------------------------------------
# Issue #252 — the role payload, rendered
# --------------------------------------------------------------------------------------


def _role_record(claim_id: str, claim: str, **extra: object) -> EvidenceRecord:
    extra.setdefault(
        "detail",
        role_detail(
            subtype=RoleRecordSubtype.nonprofit_board_seat,
            organization_name="Children's Lantern Guild",
            role_title="Director",
        ),
    )
    return record(claim_id, claim, **extra)


def test_a_record_without_a_role_payload_renders_exactly_as_it_did_before(
    confirmed_store: InMemoryStore,
) -> None:
    """#252 is additive: a pre-#252 record's line is unchanged, character for character."""
    plain = record("c-plain", "Named as an operating partner at a growth fund.")
    assert line_text(plain, {}) == line_text(plain, {}, date(2026, 7, 30))
    assert line_text(plain, {}) == " · ".join(
        [
            TEMPORAL_PHRASES[plain.temporal_status],
            ATTRIBUTION_PHRASES[plain.subject_attribution],
            plain.claim,
        ]
    )


def test_a_role_record_states_its_subtype_and_organization(
    confirmed_store: InMemoryStore,
) -> None:
    board = _role_record("c-role", "Children's Lantern Guild lists him on its Board of Directors.")
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [board]))
    section = section_named(doc, "supporting_evidence:career")
    assert section is not None
    [row] = section.rows
    assert "nonprofit board seat: Director — Children's Lantern Guild" in row.text
    # The framing still leads, so the domain shape never arrives before its qualification.
    assert row.text.index(TEMPORAL_PHRASES[board.temporal_status]) < row.text.index("Director")
    assert row.non_scoring_evidence is True


def test_a_derived_interval_says_so_and_never_borrows_the_records_voice() -> None:
    derived = _role_record(
        "c-derived",
        "A filing names his successor with effect from June 2025.",
        detail=role_detail(
            subtype=RoleRecordSubtype.executive_role,
            organization_name="Larkmoor Packaging",
            role_title="Chief Operating Officer",
            end_date=date(2025, 6, 9),
            end_precision=DatePrecision.day,
            date_basis=DateBasis.derived,
        ),
    )
    assert derived.effective_to is None, "a derivation is not the record's stated interval"
    text = line_text(derived, {})
    assert "2025-06-09 derived from the source, not stated by it" in text


def test_a_stale_current_role_renders_with_as_of_framing_and_is_not_edited(
    confirmed_store: InMemoryStore,
) -> None:
    """the operator's 2026-08-14 staleness ruling, at the only place it applies: the page."""
    stated_current = _role_record(
        "c-current",
        "The organization's page lists him as a current director.",
        temporal_status=EvidenceTemporalStatus.current,
        source_date=date(2025, 1, 6),
    )
    fresh_doc = build_dossier(
        inputs_for(confirmed_store, HH_JORDAN, [stated_current]).model_copy(
            update={"generated_at": datetime(2025, 3, 1, 12, tzinfo=UTC)}
        )
    )
    fresh_section = section_named(fresh_doc, "supporting_evidence:career")
    assert fresh_section is not None
    assert "not re-confirmed" not in fresh_section.rows[0].text

    stale_doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [stated_current]))
    stale_section = section_named(stale_doc, "supporting_evidence:career")
    assert stale_section is not None
    assert "stated as current as of 2025-01-06" in stale_section.rows[0].text
    assert "not re-confirmed within 180 days" in stale_section.rows[0].text
    # Nothing was rewritten, and nothing became negative.
    assert stated_current.temporal_status is EvidenceTemporalStatus.current
    assert is_established_current(stated_current, as_of=date(2026, 7, 30)) is False


def test_a_role_record_still_passes_the_render_gate(confirmed_store: InMemoryStore) -> None:
    board = _role_record("c-gate", "Children's Lantern Guild lists him on its Board of Directors.")
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [board]))
    walk = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN))
    assert walk.passed, [reason.detail for reason in walk.reasons]
    assert gate_check_render(doc, context=context_for(confirmed_store, HH_JORDAN)) == []


# --------------------------------------------------------------------------------------
# Issue #254 — the regional payload, rendered
# --------------------------------------------------------------------------------------


def _regional_record(claim_id: str, claim: str, **extra: object) -> EvidenceRecord:
    extra.setdefault("category", ClaimCategory.regional)
    extra.setdefault(
        "detail",
        regional_tie_detail(
            subtype=RegionalTieSubtype.owned_residential_property,
            region_label="Alderbrook, NY",
            in_target_region=True,
            tie_basis=RegionalTieBasis.public_instrument,
            parcel_identifier="150.00-1-23",
            ownership_named_holders=("Osgood Frederick", "Osgood Nell"),
        ),
    )
    return record(claim_id, claim, **extra)


def test_a_regional_tie_renders_its_municipality_and_parcel(
    confirmed_store: InMemoryStore,
) -> None:
    """#254 §2.2: municipality, region and parcel identifier — the regional record's own shape."""
    parcel = _regional_record(
        "c-regional",
        "The tentative assessment roll lists both of them as co-owners of a residence in Alderbrook.",
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [parcel]))
    section = section_named(doc, "supporting_evidence:regional")
    assert section is not None
    [row] = section.rows
    assert "owned residential property — Alderbrook, NY" in row.text
    assert "parcel 150.00-1-23" in row.text
    assert "basis: public instrument" in row.text
    # The instrument's names are printed, because ADR-0022 §3 grounds the tie on who is on
    # it, and a reader who cannot see the names cannot check that.
    assert "instrument names: Osgood Frederick, Osgood Nell" in row.text
    # Framing still leads: the domain shape never arrives before its qualification.
    assert row.text.index(TEMPORAL_PHRASES[parcel.temporal_status]) < row.text.index("Alderbrook")
    assert row.non_scoring_evidence is True
    # No phone number or email address rides into either delivered format (F9.6).
    for rendered in (render_markdown(doc), render_html(doc)):
        assert find_contact_details(rendered) == []


def test_an_out_of_region_tie_says_so_rather_than_borrowing_the_dossiers_geography(
    confirmed_store: InMemoryStore,
) -> None:
    """Four corpus rows are genuinely out of region; adjacency must not make them local."""
    cabin = _regional_record(
        "c-cedar-lake",
        "A magazine profiled a lakeside cabin where she spends her holidays.",
        detail=regional_tie_detail(
            subtype=RegionalTieSubtype.other_sourced_regional_presence,
            region_label="Cedar Lake, VT",
            in_target_region=False,
            tie_basis=RegionalTieBasis.published_profile,
        ),
    )
    text = line_text(cabin, {})
    assert "Cedar Lake, VT, outside the target region" in text
    assert "basis: published profile" in text
    # A published profile cannot even be recorded as ownership, so no render of one exists.
    assert "owned" not in text


def test_a_superseded_record_leaves_the_page_and_keeps_its_provenance(
    confirmed_store: InMemoryStore,
) -> None:
    """ADR-0020 §6.3 / ADR-0021 §6: it stops feeding renders; it is not edited or deleted."""
    sold = _regional_record("c-sold", "The 2026 roll lists the vacant parcel under both names.")
    replacement = _regional_record(
        "c-replacement",
        "The 2027 roll no longer lists the vacant parcel under either name.",
        supersedes_record_id=sold.record_id,
        resolution_state=EvidenceResolutionState.superseded,
        resolution_rationale="The 2027 roll drops the parcel; recorded as an append, not an edit.",
        resolution_version=1,
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [sold, replacement]))
    section = section_named(doc, "supporting_evidence:regional")
    assert section is not None
    assert [row.text.count("2026 roll") for row in section.rows] == [0]
    assert "2027 roll" in section.rows[0].text
    # Provenance is retained on the superseded record itself — nothing was rewritten.
    assert sold.source_url and sold.source_date and sold.detail is not None

    # And a set with no supersession renders exactly as it did before this change.
    unchanged = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [sold]))
    unchanged_section = section_named(unchanged, "supporting_evidence:regional")
    assert unchanged_section is not None
    assert len(unchanged_section.rows) == 1


def test_a_regional_record_still_passes_the_render_gate(confirmed_store: InMemoryStore) -> None:
    parcel = _regional_record(
        "c-regional-gate",
        "The tentative assessment roll lists both of them as co-owners of a residence in Alderbrook.",
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [parcel]))
    walk = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN))
    assert walk.passed, [reason.detail for reason in walk.reasons]
    assert gate_check_render(doc, context=context_for(confirmed_store, HH_JORDAN)) == []


# Issue #253 — the financial payload, rendered
# --------------------------------------------------------------------------------------


def _financial_record(claim_id: str, claim: str, **extra: object) -> EvidenceRecord:
    extra.setdefault(
        "detail",
        financial_detail(
            subtype=FinancialRecordSubtype.assets_under_management,
            entity_name="Tamarack Capital",
            amount_kind=AmountKind.firm,
            amount_precision=AmountPrecision.reported_estimate,
            amount_minor_units=31_000_000_000,
            currency="USD",
        ),
    )
    extra.setdefault("category", ClaimCategory.capacity)
    return record(claim_id, claim, **extra)


def test_a_financial_record_states_whose_amount_it_is_before_it_states_the_amount(
    confirmed_store: InMemoryStore,
) -> None:
    """#253 §2.2: the amount kind is its own clause, never folded into the attribution."""
    aum = _financial_record(
        "c-aum",
        "A trade newsletter reported the firm's assets under management at nearly $310 million.",
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [aum]))
    section = section_named(doc, "supporting_evidence:capacity")
    assert section is not None
    [row] = section.rows
    assert "assets under management — Tamarack Capital" in row.text
    assert "firm amount: reported at USD 310,000,000.00" in row.text
    # Whose evidence it is still leads, and whose amount it is arrives after the claim.
    assert row.text.index(ATTRIBUTION_PHRASES[aum.subject_attribution]) < row.text.index(
        "firm amount"
    )
    assert row.non_scoring_evidence is True


def test_a_band_renders_as_a_band_and_an_open_band_keeps_its_open_side_open() -> None:
    """#253 §0 Ground Rule 8: no midpoint, and no invented ceiling."""
    tier = _financial_record(
        "c-band",
        "Reading Lamp Project's annual report lists him in its $300-$799 supporter tier.",
        detail=financial_detail(
            subtype=FinancialRecordSubtype.donor_band,
            entity_name="Reading Lamp Project",
            amount_kind=AmountKind.personal,
            amount_precision=AmountPrecision.band,
            band_low=30_000,
            band_high=79_900,
            currency="USD",
        ),
    )
    assert "stated within USD 300.00–USD 799.00" in line_text(tier, {})

    floor = _financial_record(
        "c-floor",
        "Fernwood announced that the fund closed at over $640 million.",
        detail=financial_detail(
            subtype=FinancialRecordSubtype.capital_commitment,
            entity_name="Fernwood Harborworks Fund",
            amount_kind=AmountKind.fund,
            amount_precision=AmountPrecision.band,
            band_low=64_000_000_000,
            currency="USD",
        ),
    )
    text = line_text(floor, {})
    assert "stated at more than USD 640,000,000.00" in text
    assert "fund amount" in text


def test_a_share_count_renders_as_a_quantity_and_never_as_a_valuation() -> None:
    holding = _financial_record(
        "c-shares",
        "A 2012 registration statement listed him as beneficially owning 41,000 common shares.",
        # A bridge needs a person to bridge to, so the mapper's `other` default cannot
        # carry one: that is the record-level half of the #253 rail.
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.personal_ownership_interest,
            entity_name="Harborlight Exchange Holdings",
            amount_kind=AmountKind.personal,
            quantity=Decimal(41_000),
            quantity_unit="shares",
            personal_bridge_supported=True,
            personal_bridge_basis="listed as beneficially owning 41,000 common shares",
        ),
    )
    text = line_text(holding, {})
    assert "no amount stated by the source" in text
    assert "quantity 41000 shares, not a valuation" in text
    assert "the source states this person's own interest in the amount" in text


def test_a_qualified_amount_never_renders_unqualified(confirmed_store: InMemoryStore) -> None:
    """#253 §2.4, for a reader who reads one line rather than the whole block."""
    valuation = _financial_record(
        "c-valuation",
        "A trade newsletter reported a $58 million acquisition price, attributed to a source close to the "
        "company.",
        detail=financial_detail(
            subtype=FinancialRecordSubtype.entity_transaction,
            entity_name="Lanternbook",
            amount_kind=AmountKind.transaction,
            amount_precision=AmountPrecision.reported_estimate,
            amount_minor_units=5_800_000_000,
            currency="USD",
        ),
    )
    qualifier = _financial_record(
        "c-undisclosed",
        "The acquisition announcement said the transaction's financial terms were not disclosed.",
        record_kind=EvidenceRecordKind.qualifier,
        qualifies_record_id=valuation.record_id,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.entity_transaction, entity_name="Lanternbook"
        ),
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [valuation, qualifier]))
    section = section_named(doc, "supporting_evidence:capacity")
    assert section is not None
    qualified_row, qualifier_row = section.rows
    assert "qualified by a further record below" in qualified_row.text
    assert "reported at USD 58,000,000.00" in qualified_row.text
    assert qualifier_row.text.startswith("Qualifier")
    assert "no amount stated by the source" in qualifier_row.text
    # And the unqualified line says nothing about a qualifier it does not have.
    assert "qualified by" not in line_text(valuation, {})


def test_a_financial_record_still_passes_the_render_gate(confirmed_store: InMemoryStore) -> None:
    aum = _financial_record(
        "c-fin-gate",
        "A trade newsletter reported the firm's assets under management at $310 million.",
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [aum]))
    walk = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN))
    assert walk.passed, [reason.detail for reason in walk.reasons]
    assert gate_check_render(doc, context=context_for(confirmed_store, HH_JORDAN)) == []


# Issue #256 — the education payload, rendered
# --------------------------------------------------------------------------------------


def _education_record(claim_id: str, claim: str, **extra: object) -> EvidenceRecord:
    """An education record shaped as the contract requires: profile-attached, slotless."""
    extra.setdefault(
        "detail",
        education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="Harvard College",
            degree_or_program="BA, Geology",
            degree_level=DegreeLevel.bachelor,
            attendance_start_year=1998,
            attendance_end_year=2002,
            graduation_year=2002,
            source_kind=EducationSourceKind.firm_or_company_bio,
            identity_anchor=EducationIdentityAnchor(
                kind=EducationAnchorKind.employer, value="Tamarack Capital"
            ),
        ),
    )
    extra.setdefault("category", ClaimCategory.education)
    extra.setdefault("person_id", PersonId("person-jordan"))
    return record(
        claim_id,
        claim,
        subject_attribution=EvidenceSubjectAttribution.primary_person,
        candidate_slot=None,
        attachment_reason="category_has_no_canonical_slot",
        **extra,
    )


def test_an_education_record_states_its_schooling_its_dates_and_its_anchor(
    confirmed_store: InMemoryStore,
) -> None:
    """#256 §5.1. Three clauses, and the anchor is one of them.

    An education line that named a school and no anchor would be indistinguishable, to a
    reader, from the alumni-list match §3.2 refuses. Printing the anchor is what lets
    somebody check *which* person the schooling was tied to.
    """
    degree = _education_record(
        "c-education",
        "The firm's partner page says she studied geology at Harvard College from 1998 to 2002.",
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [degree]))
    section = section_named(doc, "supporting_evidence:education")
    assert section is not None
    (row,) = section.rows

    assert "undergraduate study — BA, Geology — Harvard College" in row.text
    assert "attended 1998–2002" in row.text
    assert "identity anchored on employer: Tamarack Capital" in row.text
    # Temporal framing still leads, and education earns no present tense from a bio's date.
    assert row.text.startswith(TEMPORAL_PHRASES[EvidenceTemporalStatus.unknown])
    assert ATTRIBUTION_PHRASES[EvidenceSubjectAttribution.primary_person] in row.text


def test_an_education_render_never_turns_a_graduation_year_into_a_span(
    confirmed_store: InMemoryStore,
) -> None:
    """Ground Rule 4 at the last place it could still be broken — the page itself."""
    anchor = EducationIdentityAnchor(kind=EducationAnchorKind.locality, value="Alderbrook, NY")
    graduation_only = _education_record(
        "c-education-grad",
        "The alumni magazine reports that she graduated in marketing in 2009.",
        detail=education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="University of Wyoming",
            school_or_division="Hollis School of Forestry",
            degree_or_program="BS, Marketing",
            degree_level=DegreeLevel.bachelor,
            graduation_year=2009,
            source_kind=EducationSourceKind.university_or_alumni_publication,
            identity_anchor=anchor,
        ),
    )
    projected = _education_record(
        "c-education-projected",
        "The alumni magazine reports that she graduated in marketing in 2009.",
        detail=education_detail(
            subtype=EducationRecordSubtype.undergraduate_study,
            institution_name="University of Wyoming",
            school_or_division="Hollis School of Forestry",
            degree_or_program="BS, Marketing",
            degree_level=DegreeLevel.bachelor,
            attendance_start_year=2005,
            attendance_end_year=2009,
            graduation_year=2009,
            date_basis=EducationDateBasis.estimated,
            source_kind=EducationSourceKind.university_or_alumni_publication,
            identity_anchor=anchor,
        ),
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [graduation_only, projected]))
    section = section_named(doc, "supporting_evidence:education")
    assert section is not None
    # Selected by content rather than by position: the block's order is deterministic but
    # it is keyed on source date and record id, and this test is about the two clauses.
    assert len(section.rows) == 2
    projected_row = next(row for row in section.rows if "estimated" in row.text)
    stated_row = next(row for row in section.rows if row is not projected_row)

    assert "graduated 2009" in stated_row.text
    assert "attended" not in stated_row.text
    # The projection says it is one, before the years rather than after them.
    assert "estimated attended 2005–2009" in projected_row.text
    assert "not stated by the source" in projected_row.text
    # The division is printed with the institution rather than instead of it.
    assert "Hollis School of Forestry, University of Wyoming" in stated_row.text


def test_an_education_record_with_no_dates_renders_no_absence(
    confirmed_store: InMemoryStore,
) -> None:
    """§5.1's framing rule. A degree with no year is an ordinary bio, not a deficient one.

    Education coverage correlates with published-bio availability, so a rendered "dates not
    established" would turn the web's habits into a visible gap in a person. There is no
    such clause, and there is no clause anywhere in the block saying education is missing.
    """
    degree_only = _education_record(
        "c-education-bare",
        "A trade-press profile describes her as an MBA graduate of Harvard Business School.",
        detail=education_detail(
            subtype=EducationRecordSubtype.graduate_study,
            institution_name="Harvard Business School",
            degree_or_program="MBA",
            degree_level=DegreeLevel.master,
            source_kind=EducationSourceKind.news_profile,
            identity_anchor=EducationIdentityAnchor(
                kind=EducationAnchorKind.spouse, value="Marcus Whitmore"
            ),
        ),
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [degree_only]))
    section = section_named(doc, "supporting_evidence:education")
    assert section is not None
    (row,) = section.rows

    assert "graduate study — MBA — Harvard Business School" in row.text
    for absence in ("attended", "graduated", "dates not", "not established", "unknown period"):
        assert absence not in row.text.lower().replace("period not established", "")
    # And no adjective anywhere: prestige reaches no render (Ground Rule 8).
    for adjective in ("prestigious", "selective", "elite", "top-ranked"):
        assert adjective not in row.text.lower()


def test_an_education_record_still_passes_the_render_gate(
    confirmed_store: InMemoryStore,
) -> None:
    degree = _education_record(
        "c-education-gate", "The firm's partner page says she studied at Harvard College."
    )
    doc = build_dossier(inputs_for(confirmed_store, HH_JORDAN, [degree]))
    walk = check_render(doc, render_markdown(doc), confirmed_store.snapshot(HH_JORDAN))
    assert walk.passed, [reason.detail for reason in walk.reasons]
    assert gate_check_render(doc, context=context_for(confirmed_store, HH_JORDAN)) == []
