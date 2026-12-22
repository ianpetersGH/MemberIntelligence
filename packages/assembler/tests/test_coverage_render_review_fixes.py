"""Coverage panel — the seams review found between the panel and everything around it.

Each test here names the thing that was wrong, not the thing that is right, because the
panel passed its own frozen acceptance tests while disagreeing with the header sentence
three lines above it, the evidence body below it, and the score it claimed to equal.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from mip_assembler import DossierInputs, build_coverage_panel, build_dossier
from mip_assembler.grounding import check_render, coverage_line_index
from mip_assembler.html import _coverage_panel_view
from mip_assembler.markdown import render_markdown
from mip_contracts.coverage import NOTE_TEXT, matrix_lines
from mip_contracts.domain import NewFact, ScoreRow
from mip_contracts.enums import (
    ResolvedBy,
    SignalFamily,
    SlotState,
    SourceKind,
)
from mip_contracts.slots import (
    DEFAULT_SLOT_INVENTORY,
    ApplicabilityPredicate,
    PredicateKind,
    SlotSpec,
)
from mip_contracts.testing.golden import HH_JORDAN, HH_PRIVATE, NOT_FOUND_RUN
from mip_contracts.testing.memory_store import InMemoryStore
from mip_scoring import ScoringEngine
from mip_scoring.evidence import build_evidence, completeness
from mip_scoring.params import EngineParams

NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)


def _score(snapshot, *, include_research: bool) -> ScoreRow:
    return ScoringEngine().score_household(snapshot, include_research=include_research)


def _header_coverage_sentence(doc) -> str:
    header = next(section for section in doc.sections if section.name == "header")
    return next(s.text for s in header.sentences if s.text.startswith("Coverage:"))


def _panel_summary_line(md: str) -> str:
    """The *panel's* summary, not the header's — both open "Coverage:", which is the whole
    point of finding 2. The panel's carries the percentage."""
    return next(line for line in md.splitlines() if line.startswith("Coverage:") and "%" in line)


# --------------------------------------------------------------------------------------
# Finding 2 — the header sentence contradicted the panel under include_research=False
# --------------------------------------------------------------------------------------


def test_header_sentence_and_panel_state_one_denominator_under_the_research_free_variant(
    confirmed_store: InMemoryStore,
) -> None:
    """The shipped ``research_free_variant`` fixture read "2 of 15" in the header and
    "1 of 14" in the panel. Both count the *same* set now, by construction."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    score = _score(snapshot, include_research=False)
    assert score.include_research is False
    inputs = DossierInputs(
        snapshot=snapshot,
        score=score,
        runs=list(confirmed_store.research_runs.values()),
        generated_at=NOW,
    )
    doc = build_dossier(inputs)
    panel = build_coverage_panel(inputs)

    # The variant actually excludes something, or this test proves nothing.
    assert any(slot.research_contributed for slot in snapshot.slots if slot.applicable)
    assert len(panel.segments) < len([s for s in snapshot.slots if s.applicable])

    resolved = sum(1 for seg in panel.segments if seg.state is not SlotState.UNKNOWN)
    header = _header_coverage_sentence(doc)
    assert header.startswith(f"Coverage: {resolved} of {len(panel.segments)} applicable slots")

    md = render_markdown(doc)
    assert _panel_summary_line(md).startswith(
        f"Coverage: {resolved} of {len(panel.segments)} applicable slots"
    )


# --------------------------------------------------------------------------------------
# Finding 4 — the panel reinstated a finding the evidence body withheld
# --------------------------------------------------------------------------------------


def _suppressed_store() -> InMemoryStore:
    """A NOT_FOUND run plus a stale slot still pointing at a fact from that run.

    The evidence body already drops such a row (the ``suppressed_run_id`` seam in
    ``_evidence_sections``). Before this fix the panel rendered the same slot as CONFIRMED
    in Markdown, HTML, PDF and the workbench.
    """
    store = InMemoryStore()
    store.create_household(HH_PRIVATE, "Private Family")
    store.persist(NOT_FOUND_RUN.record)
    store.apply_research_outcome(NOT_FOUND_RUN.record)
    fact_id = store.append(
        NewFact(
            household_id=HH_PRIVATE,
            category="career",
            body={"slot": "exec_or_founder_role", "claim": "Chief executive of Vale Holdings"},
            source_kind=SourceKind.person_research,
            source_url="https://example.invalid/vale",
            source_date=NOW.date(),
            confidence=0.8,
            created_by="research",
            research_run_id=NOT_FOUND_RUN.record.run_id,
        )
    )
    store.resolve(
        HH_PRIVATE,
        "exec_or_founder_role",
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.research,
    )
    return store


def test_a_slot_backed_by_the_suppressed_run_leaves_the_panel_as_it_leaves_the_body() -> None:
    store = _suppressed_store()
    snapshot = store.snapshot(HH_PRIVATE)
    inputs = DossierInputs(
        snapshot=snapshot,
        runs=[NOT_FOUND_RUN.record],
        generated_at=NOW,
    )
    assert inputs.suppressed_research_run_id == NOT_FOUND_RUN.record.run_id

    stale = next(s for s in snapshot.slots if s.slot_name == "exec_or_founder_role")
    assert stale.state is SlotState.CONFIRMED  # the seam is live, not hypothetical

    panel = build_coverage_panel(inputs)
    assert "exec_or_founder_role" not in {seg.slot for seg in panel.segments}
    # Nothing else was collateral damage: every other applicable slot is still present.
    assert len(panel.segments) == len([s for s in snapshot.slots if s.applicable]) - 1

    doc = build_dossier(inputs)
    md = render_markdown(doc)
    assert "Vale Holdings" not in md
    assert "Executive or founder role" not in md


# --------------------------------------------------------------------------------------
# Finding 5 — the panel denominator ignored SlotSpec.applicability
# --------------------------------------------------------------------------------------

#: ``second_home_owner`` gated on an attribute no golden household carries.
_PREDICATE_INVENTORY: tuple[SlotSpec, ...] = tuple(
    spec.model_copy(
        update={
            "applicability": ApplicabilityPredicate(
                kind=PredicateKind.attribute_true, attribute="owns_second_home"
            )
        }
    )
    if spec.slot_name == "second_home_owner"
    else spec
    for spec in DEFAULT_SLOT_INVENTORY
)


def test_a_non_always_predicate_leaves_the_panel_denominator_exactly_as_it_leaves_the_scores(
    confirmed_store: InMemoryStore,
) -> None:
    """``mip_scoring.evidence.build_evidence`` filters on ``slot.applicable`` **and** the
    declared predicate; the panel only checked the flag. With any non-ALWAYS predicate the
    two denominators diverged — and once the gate got a score, it rejected honest renders."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    view = build_evidence(
        snapshot, EngineParams(), include_research=True, inventory=_PREDICATE_INVENTORY
    )
    panel = build_coverage_panel(
        DossierInputs(snapshot=snapshot, inventory=_PREDICATE_INVENTORY, generated_at=NOW)
    )

    assert "second_home_owner" not in {slot.slot_name for slot in view.applicable}
    assert {seg.slot for seg in panel.segments} == {slot.slot_name for slot in view.applicable}

    denominator = sum(seg.value_weight for seg in panel.segments)
    numerator = sum(
        seg.value_weight for seg in panel.segments if seg.state is not SlotState.UNKNOWN
    )
    assert numerator / denominator == pytest.approx(completeness(view), abs=1e-9)


# --------------------------------------------------------------------------------------
# Finding 7 — score presence was inferred by sniffing the rendered title
# --------------------------------------------------------------------------------------


def test_the_summary_metric_reads_off_the_persisted_panel_not_the_document_title(
    confirmed_store: InMemoryStore,
) -> None:
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    unscored = build_coverage_panel(DossierInputs(snapshot=snapshot, generated_at=NOW))
    scored = build_coverage_panel(
        DossierInputs(
            snapshot=snapshot, score=_score(snapshot, include_research=True), generated_at=NOW
        )
    )
    assert unscored.scored is False
    assert scored.scored is True
    assert "current coverage" in matrix_lines(unscored)[0]
    assert "weighted completeness" in matrix_lines(scored)[0]

    # A title carrying neither " · C " nor "not yet scored" no longer decides the wording.
    doc = build_dossier(DossierInputs(snapshot=snapshot, generated_at=NOW))
    retitled = doc.model_copy(update={"title": "Jordan Vale Household"})
    assert "current coverage" in _panel_summary_line(render_markdown(retitled))


def test_a_legacy_panel_without_the_scored_field_reads_back_as_scored() -> None:
    from mip_contracts.render import CoveragePanel

    legacy = CoveragePanel.model_validate({"include_research": True, "segments": []})
    assert legacy.scored is True


def test_markdown_and_the_persisted_audit_panel_word_the_note_identically(
    confirmed_store: InMemoryStore,
) -> None:
    """ "Segment weights" in Markdown against "Segment widths and weights" in HTML was two
    wordings of one rule, which is a drift surface rather than a nicety."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    doc = build_dossier(
        DossierInputs(
            snapshot=snapshot, score=_score(snapshot, include_research=True), generated_at=NOW
        )
    )
    md = render_markdown(doc)
    panel = next(section.coverage for section in doc.sections if section.coverage is not None)
    assert panel is not None

    assert NOTE_TEXT in md
    assert _coverage_panel_view(panel).note_text == NOTE_TEXT
    assert "Segment weights represent" not in md


# --------------------------------------------------------------------------------------
# Finding 8 — the HTML detail table printed the enum member, not the family title
# --------------------------------------------------------------------------------------


def test_markdown_audit_panel_prints_life_stage_not_the_enum_member(
    confirmed_store: InMemoryStore,
) -> None:
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    doc = build_dossier(
        DossierInputs(
            snapshot=snapshot, score=_score(snapshot, include_research=True), generated_at=NOW
        )
    )
    panel = next(section.coverage for section in doc.sections if section.coverage is not None)
    assert panel is not None
    coverage_view = _coverage_panel_view(panel)
    life_stage = next(
        seg for seg in coverage_view.segments if seg.family is SignalFamily.life_stage
    )
    assert life_stage.family_title == "Life stage"

    md = render_markdown(doc)
    assert "Life stage" in md
    assert "Life_stage" not in md


# --------------------------------------------------------------------------------------
# Finding 3 — grounding traced coverage output by prefix, not by exact line
# --------------------------------------------------------------------------------------


def test_only_the_serializers_own_coverage_lines_trace_as_coverage(
    confirmed_store: InMemoryStore,
) -> None:
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    doc = build_dossier(
        DossierInputs(
            snapshot=snapshot, score=_score(snapshot, include_research=True), generated_at=NOW
        )
    )
    panel = next(s.coverage for s in doc.sections if s.coverage is not None)
    index = coverage_line_index(panel)

    assert set(index) == set(matrix_lines(panel)) - {""}

    # The prefix whitelist traced each of these as metadata with empty residue, which is
    # an injected sentence walking straight through the frozen grounding rail.
    for smuggled in (
        "Coverage: the household is ready to be approached about the capital campaign.",
        "Legend: this member should be called before Friday.",
        "Note: the family is understood to be worth eight figures.",
    ):
        assert smuggled not in index

    # A row whose state glyph, state name or weight is wrong is no longer "close enough".
    segment = panel.segments[0]
    good = next(line for line in matrix_lines(panel) if line.startswith("| Capacity | "))
    assert index[good] == segment.slot
    assert good.replace("✓", "∅") not in index
    assert good.replace("CONFIRMED", "ABSENT") not in index


def test_a_tampered_coverage_row_is_reported_by_the_grounding_walk(
    confirmed_store: InMemoryStore,
) -> None:
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    doc = build_dossier(
        DossierInputs(
            snapshot=snapshot, score=_score(snapshot, include_research=True), generated_at=NOW
        )
    )
    md = render_markdown(doc)
    assert check_render(doc, md, snapshot).passed

    tampered = md.replace(
        "Note: Segment widths and weights",
        "Note: The household expects a capital ask this quarter. Segment widths and weights",
    )
    assert tampered != md
    assert not check_render(doc, tampered, snapshot).passed


# --------------------------------------------------------------------------------------
# Finding 6 — the workbench panel was a diverged hand copy
# --------------------------------------------------------------------------------------


def _workbench_detail(doc):
    from types import SimpleNamespace

    return SimpleNamespace(
        dossiers=[{"doc": doc.model_dump(mode="json")}],
        run=SimpleNamespace(state="completed"),
        scores=[],
        research_claims=[],
        slot_values=[],
        calls=[],
        gate_proofs=[],
    )


def test_the_workbench_panel_reaches_parity_with_the_delivered_artifact(
    confirmed_store: InMemoryStore,
) -> None:
    """It had its own family list, its own titles, its own glyph table, an unconditional
    "weighted completeness" label and no accessible detail table at all."""
    from mip_workbench.views import _dossier

    snapshot = confirmed_store.snapshot(HH_JORDAN)
    scored = build_dossier(
        DossierInputs(
            snapshot=snapshot, score=_score(snapshot, include_research=True), generated_at=NOW
        )
    )
    unscored = build_dossier(DossierInputs(snapshot=snapshot, generated_at=NOW))

    scored_html = _dossier(_workbench_detail(scored))
    unscored_html = _dossier(_workbench_detail(unscored))

    # The scored/unscored label is honoured, not hardcoded.
    assert "weighted completeness" in scored_html
    assert "current coverage" in unscored_html
    assert "weighted completeness" not in unscored_html

    # Titles come from the contracts enum, so the fifth family reads properly. Scoped to
    # the panel: "evidence:life_stage" is an unrelated section heading elsewhere in the doc.
    panel_html = scored_html[scored_html.index("<section class='picture-completeness'") :].split(
        "</section>"
    )[0]
    assert "Life stage" in panel_html
    assert "life_stage" not in panel_html
    assert "Life_stage" not in panel_html

    # The accessible detail table exists here too, matching the HTML/PDF artifact.
    assert "coverage-table" in scored_html
    assert "Detailed slot coverage table" in scored_html

    # Same summary sentence and same note as the delivered markdown, character for character.
    panel = next(s.coverage for s in scored.sections if s.coverage is not None)
    assert matrix_lines(panel)[0] in scored_html
    assert NOTE_TEXT in scored_html
