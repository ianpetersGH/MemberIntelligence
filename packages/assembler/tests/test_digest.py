"""Tests for digest assembly, selection, floor filtering, and ranking (Step 3.3).

AC covered:
* a digest over the live households renders with both axes on every row and floor-filtered
  ranked sections (named test for the never-strength-alone sort);
* appearance rows persist with timestamps;
* an empty-data section renders as empty-by-design language, not an error.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from mip_assembler import (
    EMPTY_SECTION_MESSAGES,
    EVIDENCE_BAND_LIMITED,
    EVIDENCE_BAND_MODERATE,
    EVIDENCE_BAND_STRONG,
    EVIDENCE_MODERATE_FLOOR,
    EVIDENCE_STRONG_FLOOR,
    EXPLORATION_ROW_SUFFIX,
    EXPLORATION_SECTION_EXPLANATION,
    PICTURE_BAND_PARTIAL,
    PICTURE_BAND_THIN,
    PICTURE_BAND_WELL_DEVELOPED,
    PICTURE_PARTIAL_FLOOR,
    PICTURE_WELL_DEVELOPED_FLOOR,
    assemble_digest,
    evidence_band,
    picture_band,
    render_markdown,
    select,
)
from mip_assembler.grounding import trace_markdown
from mip_contracts.config import AppConfig, DigestConfig
from mip_contracts.digest import (
    ChangeSummary,
    DigestInputs,
    EventSummary,
    PreTourSummary,
    ScoredRecordView,
)
from mip_contracts.domain import DialValue, ScoreRow
from mip_contracts.enums import MemberFollowerSignalCategory, Quadrant, Tier
from mip_contracts.errors import AppearanceImmutable
from mip_contracts.ids import HouseholdId
from mip_contracts.ingest import DateRange
from mip_contracts.testing.memory_store import InMemoryStore

HH1 = HouseholdId("hh-digest-1")
HH2 = HouseholdId("hh-digest-2")
HH3 = HouseholdId("hh-digest-3")
HH4 = HouseholdId("hh-digest-4")


def _score(
    strength: float,
    completeness: float,
    tier: Tier = Tier.A,
    referral: str | None = None,
    exploration_eligible: bool = False,
) -> ScoreRow:
    return ScoreRow(
        household_id=HH1,
        tier=tier,
        quadrant=Quadrant.strong,
        evidence_strength=strength,
        completeness=completeness,
        fit=50.0,
        referral_route=referral,
        model_version="2.0",
        exploration_eligible=exploration_eligible,
    )


def test_never_strength_alone_sort() -> None:
    """Ranked sections combine strength and completeness and never sort by strength alone (F7.2)."""
    # Candidate A has higher strength (90) but lower completeness (0.25) -> combined = 22.5
    # Candidate B has lower strength (70) but higher completeness (0.80) -> combined = 56.0
    # Candidate C is below completeness floor (0.10, floor=0.20) -> must be filtered out
    # Candidate D is referral A-tier -> must lead regardless of score
    item_a = ScoredRecordView(
        household=HH1,
        label="Smith Household",
        score=_score(90.0, 0.25, Tier.B),
    )
    item_b = ScoredRecordView(
        household=HH2,
        label="Jones Household",
        score=_score(70.0, 0.80, Tier.B),
    )
    item_c = ScoredRecordView(
        household=HH3,
        label="Below Floor",
        score=_score(95.0, 0.10, Tier.A),
    )
    item_d = ScoredRecordView(
        household=HH4,
        label="Referral Lead",
        score=_score(60.0, 0.50, Tier.A, referral="Partner X"),
    )

    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
        net_new=[item_a, item_b, item_c, item_d],
    )
    config = AppConfig(digest=DigestConfig(completeness_floor=0.20))
    selected = select(inputs, config=config)

    # Legacy rows retain their floor semantics while assessments supply lanes.
    labels = [i.label for i in selected.net_new]
    assert "Below Floor" not in labels

    # Referral A-tier lead must lead, then item_b (higher combined score), then item_a
    assert labels == ["Referral Lead", "Jones Household", "Smith Household"]


def test_thin_week_threshold() -> None:
    """Thin weeks surface the next tier down (F7.3)."""
    item_b1 = ScoredRecordView(
        household=HH1,
        label="B Lead 1",
        score=_score(80.0, 0.50, Tier.B),
    )
    item_c1 = ScoredRecordView(
        household=HH2,
        label="C Lead 1",
        score=_score(60.0, 0.50, Tier.C),
    )

    # With thin_week_threshold=3, having only 1 top-tier lead surfaces the C lead
    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
        net_new=[item_b1, item_c1],
    )
    config_thin = AppConfig(digest=DigestConfig(thin_week_threshold=3))
    selected_thin = select(inputs, config=config_thin)
    assert [i.label for i in selected_thin.net_new] == ["B Lead 1", "C Lead 1"]

    # With thin_week_threshold=1, having 1 top-tier lead satisfies the threshold
    config_strict = AppConfig(digest=DigestConfig(thin_week_threshold=1))
    selected_strict = select(inputs, config=config_strict)
    assert [i.label for i in selected_strict.net_new] == ["B Lead 1"]


def test_the_assembler_reads_the_dial_over_the_config_default() -> None:
    item = ScoredRecordView(
        household=HH1,
        label="Between Dial And Default",
        score=_score(70.0, 0.30, Tier.B),
    )
    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
        net_new=[item],
        surfacing_bar=DialValue(
            dial="surfacing_bar",
            value=0.40,
            reason="operator override",
            set_at=datetime.now(tz=UTC),
        ),
    )
    selected = select(inputs, config=AppConfig(digest=DigestConfig(completeness_floor=0.20)))
    assert selected.net_new == []

    without_dial = inputs.model_copy(update={"surfacing_bar": None})
    selected_from_config = select(
        without_dial,
        config=AppConfig(digest=DigestConfig(completeness_floor=0.20)),
    )
    assert selected_from_config.net_new == [item]


def test_both_axes_on_every_row() -> None:
    """Every candidate row in the digest carries both E and C axes in word bands (F7.2, 24b, 25a)."""
    item = ScoredRecordView(
        household=HH1,
        label="Smith Household",
        score=_score(85.0, 0.65, Tier.A),
        why_surfaced=["High net worth"],
    )
    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
        rated_leads=[item],
        net_new=[item],
        promising_thin=[item],
    )
    doc = assemble_digest(inputs.period, inputs=inputs)
    md = render_markdown(doc)

    assert "Smith Household — Evidence: Strong · Picture: Partial — High net worth" in md
    assert "Evidence: Strong · Picture: Partial" in md
    assert "High net worth" in md


def test_empty_section_boilerplate() -> None:
    """An empty-data section renders as empty-by-design language, not an error."""
    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
    )
    doc = assemble_digest(inputs.period, inputs=inputs)
    md = render_markdown(doc)

    assert EMPTY_SECTION_MESSAGES["tours_needing_dossiers"] in md
    assert EMPTY_SECTION_MESSAGES["in_motion"] in md
    assert EMPTY_SECTION_MESSAGES["net_new"] in md
    assert EMPTY_SECTION_MESSAGES["territorial"] in md
    assert EMPTY_SECTION_MESSAGES["rated_inbound"] in md
    assert EMPTY_SECTION_MESSAGES["promising_thin"] in md
    assert EMPTY_SECTION_MESSAGES["member_follower_signals"] in md


def test_tours_needing_dossiers_renders_factual_line() -> None:
    period = DateRange(start=date(2026, 8, 1), end=date(2026, 8, 7))
    tour = PreTourSummary(
        household=HH1,
        label="Smith Household",
        scheduled_at=datetime(2026, 8, 5, 10, 0, tzinfo=UTC),
    )
    doc = assemble_digest(
        period,
        inputs=DigestInputs(period=period, tours_needing_dossiers=[tour]),
    )
    md = render_markdown(doc)
    assert "Smith Household — tour scheduled 2026-08-05; no dossier on file" in md


def test_territorial_section_renders_candidate_and_framing() -> None:
    period = DateRange(start=date(2026, 8, 1), end=date(2026, 8, 7))
    item = ScoredRecordView(
        household=HH1,
        label="Alder Household",
        score=_score(60.0, 0.40, Tier.C),
        why_surfaced=[
            "Territorial: high-value property purchase in Alderbrook, August 2026",
            "Territorial entry: score ceiling armed",
        ],
    )
    doc = assemble_digest(
        period,
        inputs=DigestInputs(period=period, territorial=[item]),
    )
    md = render_markdown(doc)
    assert "Alder Household" in md
    assert "Territorial: high-value property purchase in Alderbrook, August 2026" in md
    assert "Territorial entry: score ceiling armed" in md


def test_member_follower_signal_category_is_independent_from_priority() -> None:
    period = DateRange(start=date(2026, 8, 1), end=date(2026, 8, 7))
    signal = EventSummary(
        event_id="event-celebratory-priority",
        person_label="Jordan Vale",
        kind="incident",
        summary="A public incident item matched two independent folio anchors.",
        occurred_at=datetime(2026, 8, 4, tzinfo=UTC),
        source_url="https://news.test/incident",
        category=MemberFollowerSignalCategory.sensitive,
        priority=True,
    )
    rendered = render_markdown(
        assemble_digest(
            period,
            inputs=DigestInputs(
                period=period,
                member_follower_signals=[signal],
            ),
        )
    )
    assert "Priority Member Follower Signal · Sensitive" in rendered
    assert "https://news.test/incident" in rendered


def test_member_follower_signals_section_renders_events_with_sources_and_stays_empty_by_design() -> (
    None
):
    period = DateRange(start=date(2026, 7, 25), end=date(2026, 7, 31))
    moment = EventSummary(
        event_id="event-synthetic",
        person_label="Jordan Vale",
        kind="milestone",
        summary="Appointed chair of Synthetic Labs",
        occurred_at=datetime(2026, 7, 30, tzinfo=UTC),
        source_url="https://news.test/synthetic-appointment",
        category=MemberFollowerSignalCategory.celebratory,
    )
    rendered = render_markdown(
        assemble_digest(
            period,
            inputs=DigestInputs(period=period, member_follower_signals=[moment]),
        )
    )
    assert "Appointed chair of Synthetic Labs" in rendered
    assert "https://news.test/synthetic-appointment" in rendered
    assert "2026-07-30" in rendered
    assert "Member Follower Signal · Celebratory" in rendered

    empty = render_markdown(assemble_digest(period, inputs=DigestInputs(period=period)))
    assert EMPTY_SECTION_MESSAGES["member_follower_signals"] in empty


def test_digest_with_all_seven_sections_renders_correct_headings_and_passes_grounding() -> None:
    """F7.6 reachability: all 7 sections render in target order and pass trace_markdown."""
    period = DateRange(start=date(2026, 8, 1), end=date(2026, 8, 7))
    inputs = DigestInputs(
        period=period,
        tours_needing_dossiers=[
            PreTourSummary(
                household=HH1,
                label="Tour HH",
                scheduled_at=datetime(2026, 8, 3, tzinfo=UTC),
            )
        ],
        in_motion=[
            ChangeSummary(
                household=HH2,
                label="In Motion HH",
                change="Evidence strengthened",
                at=datetime(2026, 8, 2, tzinfo=UTC),
            )
        ],
        net_new=[
            ScoredRecordView(
                household=HH3,
                label="Net New HH",
                score=_score(85.0, 0.70, Tier.A),
            )
        ],
        territorial=[
            ScoredRecordView(
                household=HH4,
                label="Territorial HH",
                score=_score(60.0, 0.40, Tier.C),
                why_surfaced=[
                    "Territorial: high-value property purchase in Alderbrook, August 2026"
                ],
            )
        ],
        rated_leads=[
            ScoredRecordView(
                household=HH1,
                label="Rated Inbound HH",
                score=_score(75.0, 0.60, Tier.B),
            )
        ],
        promising_thin=[
            ScoredRecordView(
                household=HH2,
                label="Promising Thin HH",
                score=_score(90.0, 0.15, Tier.B),
            )
        ],
        member_follower_signals=[
            EventSummary(
                event_id="ev-1",
                person_label="Alice",
                kind="milestone",
                summary="Honored with industry award",
                occurred_at=datetime(2026, 8, 4, tzinfo=UTC),
                source_url="https://news.test/award",
                category=MemberFollowerSignalCategory.celebratory,
            )
        ],
    )
    doc = assemble_digest(period, inputs=inputs)
    md = render_markdown(doc)

    expected_headings = [
        "## Tours needing dossiers",
        "## Updates on candidates in motion",
        "## Net-new candidates",
        "## Territorial candidates",
        "## Rated inbound leads",
        "## Needs your knowledge",
        "## Member Follower Signals and pipeline flags",
    ]
    lines = md.splitlines()
    heading_lines = [line for line in lines if line.startswith("## ")]
    assert heading_lines == expected_headings

    # F7.6 Grounding / Traceability walk: no untraceable lines
    traces = trace_markdown(doc, md)
    untraceable = [trace for trace in traces if trace.kind == "untraceable"]
    assert untraceable == [], f"Untraceable lines found: {untraceable}"


def test_appearance_timestamps_persist() -> None:
    """Digest delivery records appearance timestamps that are immutable (FR5)."""
    store = InMemoryStore()
    store.create_household(HH1, "HH1")
    store.create_household(HH2, "HH2")

    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
    )
    doc = assemble_digest(inputs.period, inputs=inputs, store=store)
    assert doc.render_id is not None

    at = datetime.now(tz=UTC)
    store.record_appearance(HH1, doc.render_id, at)
    store.record_appearance(HH2, doc.render_id, at)

    with pytest.raises(AppearanceImmutable):
        store.record_appearance(HH1, doc.render_id, at + timedelta(minutes=1))


def test_a_referral_route_alone_does_not_outrank_an_a_tier_lead() -> None:
    """F7.2 names one thing that leads: a referral-routed *A-tier* lead.

    The discriminating case the other sort test cannot see, because there the referral and
    the A tier arrive on the same candidate. Split them and the rule has to choose: a warm
    route into a C·Watch household is worth surfacing, and it is not worth more than the
    best-evidenced lead of the week.
    """
    referral_c = ScoredRecordView(
        household=HH1,
        label="Routed Watch",
        score=_score(40.0, 0.50, Tier.C, referral="Member Y"),
    )
    plain_a = ScoredRecordView(
        household=HH2,
        label="Strong Lead",
        score=_score(90.0, 0.80, Tier.A),
    )
    referral_a = ScoredRecordView(
        household=HH3,
        label="Routed Strong Lead",
        score=_score(50.0, 0.40, Tier.A, referral="Member Z"),
    )

    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
        net_new=[referral_c, plain_a, referral_a],
    )
    selected = select(inputs, config=AppConfig(digest=DigestConfig(completeness_floor=0.20)))

    assert [i.label for i in selected.net_new] == [
        "Routed Strong Lead",
        "Strong Lead",
        "Routed Watch",
    ]


def test_a_household_filtered_out_of_the_digest_earns_no_appearance() -> None:
    """FR5/F7.1: the attribution record is of what appeared.

    The ranked sections drop everything under the completeness floor, so the households a
    digest *surfaced* are the selection's, never the candidate pool's. Crediting the pool
    would put households in the Lane-B success-fee record for a digest they were filtered
    out of — the one record in the system that has money attached to it.
    """
    surfaced = ScoredRecordView(
        household=HH1, label="Above Floor", score=_score(70.0, 0.60, Tier.A)
    )
    filtered = ScoredRecordView(
        household=HH2, label="Below Floor", score=_score(95.0, 0.05, Tier.A)
    )

    inputs = DigestInputs(
        period=DateRange(start=date(2026, 7, 1), end=date(2026, 7, 7)),
        net_new=[surfaced, filtered],
    )
    selected = select(inputs, config=AppConfig(digest=DigestConfig(completeness_floor=0.20)))

    appeared = {view.household for view in selected.net_new}
    assert appeared == {HH1}
    assert HH2 not in appeared, "a filtered household never appeared and is owed no timestamp"


def test_word_band_boundaries() -> None:
    """Band mappings are monotone, total, and correctly thresholded (F7.2 / 25a)."""
    # Evidence band boundaries (0-100)
    assert evidence_band(100.0) == EVIDENCE_BAND_STRONG
    assert evidence_band(EVIDENCE_STRONG_FLOOR) == EVIDENCE_BAND_STRONG
    assert evidence_band(EVIDENCE_STRONG_FLOOR + 0.001) == EVIDENCE_BAND_STRONG
    assert evidence_band(EVIDENCE_STRONG_FLOOR - 0.001) == EVIDENCE_BAND_MODERATE
    assert evidence_band(55.0) == EVIDENCE_BAND_MODERATE
    assert evidence_band(EVIDENCE_MODERATE_FLOOR) == EVIDENCE_BAND_MODERATE
    assert evidence_band(EVIDENCE_MODERATE_FLOOR - 0.001) == EVIDENCE_BAND_LIMITED
    assert evidence_band(0.0) == EVIDENCE_BAND_LIMITED
    assert evidence_band(-10.0) == EVIDENCE_BAND_LIMITED

    # Picture band boundaries (0.0-1.0)
    assert picture_band(1.0) == PICTURE_BAND_WELL_DEVELOPED
    assert picture_band(PICTURE_WELL_DEVELOPED_FLOOR) == PICTURE_BAND_WELL_DEVELOPED
    assert picture_band(PICTURE_WELL_DEVELOPED_FLOOR + 0.001) == PICTURE_BAND_WELL_DEVELOPED
    assert picture_band(PICTURE_WELL_DEVELOPED_FLOOR - 0.001) == PICTURE_BAND_PARTIAL
    assert picture_band(0.50) == PICTURE_BAND_PARTIAL
    assert picture_band(PICTURE_PARTIAL_FLOOR) == PICTURE_BAND_PARTIAL
    assert picture_band(PICTURE_PARTIAL_FLOOR - 0.001) == PICTURE_BAND_THIN
    assert picture_band(0.0) == PICTURE_BAND_THIN
    assert picture_band(-0.5) == PICTURE_BAND_THIN

    # Monotonicity checks across the full ranges
    evidence_scores = [-10.0, 0.0, 39.9, 40.0, 40.1, 69.9, 70.0, 70.1, 100.0, 150.0]
    expected_e = [
        EVIDENCE_BAND_LIMITED,
        EVIDENCE_BAND_LIMITED,
        EVIDENCE_BAND_LIMITED,
        EVIDENCE_BAND_MODERATE,
        EVIDENCE_BAND_MODERATE,
        EVIDENCE_BAND_MODERATE,
        EVIDENCE_BAND_STRONG,
        EVIDENCE_BAND_STRONG,
        EVIDENCE_BAND_STRONG,
        EVIDENCE_BAND_STRONG,
    ]
    assert [evidence_band(s) for s in evidence_scores] == expected_e

    completeness_scores = [-0.1, 0.0, 0.329, 0.33, 0.331, 0.659, 0.66, 0.661, 1.0, 1.5]
    expected_p = [
        PICTURE_BAND_THIN,
        PICTURE_BAND_THIN,
        PICTURE_BAND_THIN,
        PICTURE_BAND_PARTIAL,
        PICTURE_BAND_PARTIAL,
        PICTURE_BAND_PARTIAL,
        PICTURE_BAND_WELL_DEVELOPED,
        PICTURE_BAND_WELL_DEVELOPED,
        PICTURE_BAND_WELL_DEVELOPED,
        PICTURE_BAND_WELL_DEVELOPED,
    ]
    assert [picture_band(c) for c in completeness_scores] == expected_p


def test_exploration_section_explanation_rendered_and_grounded() -> None:
    """Exploration explanation appears when exploration rows exist and passes grounding (26a)."""
    period = DateRange(start=date(2026, 8, 1), end=date(2026, 8, 7))
    ordinary_item = ScoredRecordView(
        household=HH1,
        label="Ranked Household",
        score=_score(85.0, 0.70, Tier.A),
    )
    exploration_item = ScoredRecordView(
        household=HH2,
        label="Explored Household",
        score=_score(75.0, 0.40, Tier.B, exploration_eligible=True),
    )
    config = AppConfig(digest=DigestConfig(ranked_capacity=2, exploration_share=0.5))

    # 1. With exploration rows: explanation sentence is present under net_new
    inputs_with_exp = DigestInputs(
        period=period,
        net_new=[ordinary_item, exploration_item],
    )
    doc_with_exp = assemble_digest(period, inputs=inputs_with_exp, config=config)
    md_with_exp = render_markdown(doc_with_exp)

    assert EXPLORATION_SECTION_EXPLANATION in md_with_exp
    assert f"- {EXPLORATION_SECTION_EXPLANATION}" in md_with_exp
    assert (
        f"? Explored Household — Evidence: Strong · Picture: Partial{EXPLORATION_ROW_SUFFIX}"
        in md_with_exp
    )
    assert "· Ranked Household — Evidence: Strong · Picture: Well-developed" in md_with_exp

    traces_with_exp = trace_markdown(doc_with_exp, md_with_exp)
    untraceable_with_exp = [t for t in traces_with_exp if t.kind == "untraceable"]
    assert untraceable_with_exp == [], f"Untraceable lines found: {untraceable_with_exp}"

    # 2. Without exploration rows: explanation sentence is absent
    inputs_without_exp = DigestInputs(
        period=period,
        net_new=[ordinary_item],
    )
    doc_without_exp = assemble_digest(period, inputs=inputs_without_exp, config=config)
    md_without_exp = render_markdown(doc_without_exp)

    assert EXPLORATION_SECTION_EXPLANATION not in md_without_exp


def test_digest_presentation_strings_are_f75_clean() -> None:
    """F7.5 / 29a: all presentation strings describe factual state, never actions."""
    action_terms = (
        "recommend",
        "should",
        "reach out",
        "suggest",
        "next step",
        "follow up",
        "call them",
        "invite",
        "pitch",
        "close them",
        "action item",
        "suggested approach",
        "worth a call",
        "next best action",
    )

    all_strings = [
        EVIDENCE_BAND_LIMITED,
        EVIDENCE_BAND_MODERATE,
        EVIDENCE_BAND_STRONG,
        PICTURE_BAND_THIN,
        PICTURE_BAND_PARTIAL,
        PICTURE_BAND_WELL_DEVELOPED,
        EXPLORATION_ROW_SUFFIX,
        EXPLORATION_SECTION_EXPLANATION,
        *EMPTY_SECTION_MESSAGES.values(),
    ]

    for text in all_strings:
        lowered = text.lower()
        for term in action_terms:
            assert term not in lowered, (
                f"Presentation string {text!r} contains banned action term {term!r} (F7.5)"
            )
