"""Digest assembly — section ordering, floor filtering, and ranking (Step 3.3 / Functional §7).

Owns `select` (ordering and filtering `DigestInputs`) and `assemble_digest` (building a
`RenderDoc` with `kind=RenderKind.digest`).
"""

from __future__ import annotations

from mip_assembler.exploration import (
    DEFAULT_EXPLORATION_SHARE,
    DEFAULT_RANKED_CAPACITY,
    allocate_exploration,
    exploration_capacity,
)
from mip_contracts.assessment import Lane, ReadinessState
from mip_contracts.config import AppConfig, TierBounds
from mip_contracts.digest import DigestInputs, ScoredRecordView
from mip_contracts.enums import (
    DevelopmentClass,
    RenderKind,
    SentenceKind,
    Tier,
    TimeBasis,
)
from mip_contracts.ids import RenderId
from mip_contracts.ingest import DateRange
from mip_contracts.learning import ExplorationStore
from mip_contracts.render import (
    GroundedSentence,
    RenderDoc,
    RenderLine,
    RenderPeriod,
    RenderSection,
)
from mip_contracts.store import RenderStore

from .capacity_order import order_capacity_cohort

#: Default digest sections if not overridden by AppConfig.digest.sections.
DEFAULT_DIGEST_SECTIONS: tuple[str, ...] = (
    "tours_needing_dossiers",
    "in_motion",
    "net_new",
    "territorial",
    "rated_inbound",
    "promising_thin",
    "member_follower_signals",
)

#: Suffix that makes an exploration row read as intentional rather than as a mistake in
#: the ranking (F4.7). The durable label lives on the persisted cohort; this is the half
#: the reader sees.
EXPLORATION_ROW_SUFFIX = " — exploration slice (not ranked)"


def _monitor_signal_label(event: object) -> str:
    """Render delivery class distinctly from the legacy alert-priority presentation."""

    development_class = getattr(event, "development_class", None)
    age_label = getattr(event, "age_label", None)
    if development_class is DevelopmentClass.urgent:
        age = age_label.value.replace("_", " ") if age_label is not None else "time unknown"
        return f"Urgent ({age}) Member Follower Signal"
    category = getattr(event, "category", None)
    return (
        f"Member Follower Signal · {category.value.title()}"
        if category is not None
        else "Pipeline flag"
    )


def _monitor_time_label(event: object) -> str:
    """Keep source time and monitor-seen time explicit, especially when source time is unknown."""

    time_basis = getattr(event, "time_basis", None)
    first_seen_at = getattr(event, "first_seen_at", None)
    seen = first_seen_at.date().isoformat() if first_seen_at is not None else "unknown"
    if time_basis is TimeBasis.first_seen_only:
        return f"time unknown; seen {seen}"
    age_label = getattr(event, "age_label", None)
    age = f", {age_label.value.replace('_', ' ')}" if age_label is not None else ""
    time_prefix = "published" if time_basis is TimeBasis.published_stated else "source dated"
    return f"{time_prefix} {event.occurred_at.date().isoformat()}, seen {seen}{age}"


#: One-line explanation rendered under the section when exploration rows are present (Decision 26a).
EXPLORATION_SECTION_EXPLANATION: str = (
    "Rows marked ? are the exploration slice — surfaced to test the model's reach, not ranked."
)

#: Thresholds and named word bands for presentation register (F7.2 / Decisions 24b, 25a).
EVIDENCE_STRONG_FLOOR: float = 70.0
EVIDENCE_MODERATE_FLOOR: float = 40.0
PICTURE_WELL_DEVELOPED_FLOOR: float = 0.66
PICTURE_PARTIAL_FLOOR: float = 0.33

EVIDENCE_BAND_LIMITED: str = "Limited"
EVIDENCE_BAND_MODERATE: str = "Moderate"
EVIDENCE_BAND_STRONG: str = "Strong"

PICTURE_BAND_THIN: str = "Thin"
PICTURE_BAND_PARTIAL: str = "Partial"
PICTURE_BAND_WELL_DEVELOPED: str = "Well-developed"


def opportunity_band(point: float | None, bounds: TierBounds | None = None) -> str:
    bounds = bounds or TierBounds()
    if point is None:
        return "Unassessed"
    if point >= bounds.a_min:
        return "High"
    if point >= bounds.b_min:
        return "Moderate"
    return "Early"


def confidence_band(confidence: float) -> str:
    if confidence >= PICTURE_WELL_DEVELOPED_FLOOR:
        return "High"
    if confidence >= PICTURE_PARTIAL_FLOOR:
        return "Moderate"
    return "Thin"


def readiness_band(state: ReadinessState) -> str:
    return {
        ReadinessState.none_observed: "No consideration observed",
        ReadinessState.signal: "Signal",
        ReadinessState.active_consideration: "Active consideration",
        ReadinessState.in_pipeline: "In pipeline",
        ReadinessState.unknown: "Unknown",
        ReadinessState.unavailable: "Unavailable",
    }[state]


def evidence_band(strength: float) -> str:
    """Deterministic word band for evidence strength (0-100). Monotone and total."""
    if strength >= EVIDENCE_STRONG_FLOOR:
        return EVIDENCE_BAND_STRONG
    if strength >= EVIDENCE_MODERATE_FLOOR:
        return EVIDENCE_BAND_MODERATE
    return EVIDENCE_BAND_LIMITED


def picture_band(completeness: float) -> str:
    """Deterministic word band for picture completeness (0.0-1.0). Monotone and total."""
    if completeness >= PICTURE_WELL_DEVELOPED_FLOOR:
        return PICTURE_BAND_WELL_DEVELOPED
    if completeness >= PICTURE_PARTIAL_FLOOR:
        return PICTURE_BAND_PARTIAL
    return PICTURE_BAND_THIN


#: Empty-by-design language for sections when their feeds carry no rows in the period.
EMPTY_SECTION_MESSAGES: dict[str, str] = {
    "tours_needing_dossiers": "No scheduled tours needing dossiers.",
    "in_motion": "No candidate updates recorded in this period.",
    "net_new": "No net-new candidates surfaced in this period.",
    "territorial": "No territorial candidates surfaced in this period.",
    "rated_inbound": "No inbound leads rated in this period.",
    "rated_leads": "No inbound leads rated in this period.",
    "promising_thin": "No candidates needing your knowledge surfaced in this period.",
    "member_follower_signals": "No Member Follower Signals or pipeline flags recorded in this period.",
    "folio_moments": "No Member Follower Signals or pipeline flags recorded in this period.",
    "priority_member_follower_signal_status": "No priority Member Follower Signals.",
}


def _referral_rank(view: ScoredRecordView) -> int:
    """F7.2's one named exception: *a referral-routed A-tier lead leads.*

    The pairing, not either half. A route on its own does not lift a record here, because a
    detected tie has already been counted once — it is the SocialBoost inside the score
    (F4.4/F5.5), and paying for it twice would let a routed C·Watch outrank the
    best-evidenced lead of the week. What the spec singles out is the combination: a warm
    introduction to a household the evidence already ranks top is the one row that should
    never be second.
    """
    return 1 if view.score.referral_route is not None and view.score.tier is Tier.A else 0


def _lane_for_digest(view: ScoredRecordView, threshold: float) -> Lane | None:
    """Apply the surfaced lane dial without deriving a new opportunity value."""
    assessment = view.assessment
    if assessment is None:
        return None
    if assessment.lane is Lane.ranked and assessment.ranking_assessed_weight < threshold:
        return Lane.thin_evidence
    return assessment.lane


def _digest_rank_key(
    view: ScoredRecordView, *, floor: float = 0.0
) -> tuple[int, int, float, float, float, str]:
    """Order only: referral-routed A, lane, opportunity, confidence, stable id."""
    assessment = view.assessment
    if assessment is None:
        combined = view.score.evidence_strength * view.household_completeness
        return (
            _referral_rank(view),
            0,
            combined,
            view.score.fit,
            view.score.evidence_strength,
            str(view.household),
        )
    lane_rank = {Lane.unassessed: 0, Lane.thin_evidence: 1, Lane.ranked: 2}[assessment.lane]
    opportunity = assessment.opportunity_point if assessment.opportunity_point is not None else -1.0
    return (
        _referral_rank(view),
        lane_rank,
        opportunity,
        assessment.confidence,
        view.score.evidence_strength,
        str(view.household),
    )


def _order_scored_cohort(
    views: list[ScoredRecordView], *, floor: float = 0.0
) -> list[ScoredRecordView]:
    """Apply C17's cohort partial order over the fixed S15 digest order."""

    return order_capacity_cohort(
        views,
        baseline_key=lambda view: _digest_rank_key(view, floor=floor),
        score_cohort_key=lambda view: _digest_rank_key(view, floor=floor)[:-1],
    )


def _format_candidate_line(item: ScoredRecordView, bounds: TierBounds | None = None) -> str:
    """Format a candidate row carrying both axes on every row in word bands (F7.2, 24b, 25a)."""
    if item.assessment is None:
        text = f"{item.label} — Evidence: {evidence_band(item.score.evidence_strength)} · Picture: {picture_band(item.household_completeness)}"
    else:
        assessment = item.assessment
        text = (
            f"{item.label} — Opportunity: {opportunity_band(assessment.opportunity_point, bounds)} "
            f"· Readiness: {readiness_band(assessment.readiness_state)} "
            f"· Confidence: {confidence_band(assessment.confidence)} "
            f"· Coverage: {picture_band(assessment.completeness)}"
        )
        if assessment.lane is Lane.unassessed:
            text += " — Unassessed — no dimension has evidence yet"
    if item.why_surfaced:
        text += " — " + "; ".join(item.why_surfaced)
    return text


def _candidate_rows(
    item: ScoredRecordView, *, exploration: bool = False, bounds: TierBounds | None = None
) -> list[RenderLine]:
    """The candidate's own line plus its family-context lines.

    An exploration row carries its label on the candidate line and keeps the same family
    context beneath it: the slice changes why a household is on the page, not what is
    known about it.
    """
    rows = [
        RenderLine(
            slot=str(item.household),
            state_glyph="?" if exploration else "·",
            text=_format_candidate_line(item, bounds)
            + (EXPLORATION_ROW_SUFFIX if exploration else ""),
        )
    ]
    rows.extend(
        RenderLine(
            slot=f"{item.household}:{line.slot}",
            state_glyph="✓",
            text=line.text,
            source_url=line.source_ref,
            source_date=line.source_date,
            provenance=line.source_kind.value,
            contains_minor_detail=line.contains_minor_detail,
        )
        for line in item.family_context
    )
    if item.profile_contributions:
        contributions = "; ".join(
            (
                f"{profile.display_name}: {', '.join(profile.driving_slots)}"
                if profile.driving_slots
                else f"{profile.display_name}: quiet"
            )
            for profile in item.profile_contributions
        )
        marker = f" · {item.composition_marker}" if item.composition_marker else ""
        rows.append(
            RenderLine(
                slot=f"{item.household}:profile-contributions",
                state_glyph="·",
                text=f"Profile contributions{marker} — {contributions}",
            )
        )
    if item.connection is not None:
        connection = item.connection
        source_ref = connection.evidence[0].source_ref
        rows.append(
            RenderLine(
                slot=f"connection:{connection.evidence[0].evidence_id}",
                state_glyph="·",
                text=(
                    f"{connection.status_label}: {connection.counterpart_display_name} — "
                    f"{connection.kind_label}"
                ),
                source_date=(
                    connection.evidence[0].source_date.isoformat()
                    if connection.evidence[0].source_date
                    else "undated"
                ),
                source_url=(
                    source_ref
                    if source_ref and source_ref.startswith(("https://", "http://"))
                    else None
                ),
                source_title=connection.evidence[0].source_label,
                provenance=(
                    "connection evidence_ids="
                    + ",".join(item.evidence_id for item in connection.evidence)
                ),
                connection_evidence=True,
            )
        )
    return rows


def select(inputs: DigestInputs, *, config: AppConfig | None = None) -> DigestInputs:
    """Select, filter, and order digest records per Functional §7.

    Ranked sections honor the completeness floor and are never sorted by strength alone
    (F7.2). Thin weeks surface the next tier down (F7.3).
    """
    floor = (
        float(inputs.surfacing_bar.value)
        if inputs.surfacing_bar is not None
        else (config.digest.completeness_floor if config is not None else 0.20)
    )
    thin_threshold = config.digest.thin_week_threshold if config is not None else 3

    # Section 5: Rated inbound leads — every CRM lead, enriched and scored.
    rated_leads = _order_scored_cohort(inputs.rated_leads, floor=0.0)

    # The floor is now a lane threshold dial, never a completeness veto.
    ranked = [
        item
        for item in inputs.net_new
        if (
            _lane_for_digest(item, floor) is Lane.ranked
            or (item.assessment is None and item.household_completeness >= floor)
        )
    ]
    top_tiers = [item for item in ranked if item.score.tier in (Tier.A, Tier.B)]
    if len(top_tiers) >= thin_threshold:
        net_new_selected = top_tiers
    else:
        net_new_selected = ranked
    net_new = _order_scored_cohort(net_new_selected)

    # F4.7: the exploration slice comes *out of* ranked capacity, never in addition to it.
    # Bounding the ordinary section here is what keeps the digest one fixed length
    # regardless of the share, so raising the share cannot silently lengthen the week.
    total_slots = config.digest.ranked_capacity if config is not None else DEFAULT_RANKED_CAPACITY
    share = config.digest.exploration_share if config is not None else DEFAULT_EXPLORATION_SHARE
    ordinary_capacity = total_slots - exploration_capacity(total_slots, share)
    net_new = net_new[:ordinary_capacity]

    # Section 4: Territorial candidates — property transaction entries with ranking ceiling framing.
    territorial = _order_scored_cohort(inputs.territorial, floor=0.0)

    # Section 6: Promising / thin — high signal, low completeness. Strength orders this one
    # and no floor applies, which is not an exception to F7.2 but its point: the section IS
    # the high-E/low-C quadrant, so there is no completeness to rank on and nothing gets
    # buried by ranking on strength. It is explicitly "worth a look, not yet researched, not
    # a call list" — what it routes is the next research dollar, not an approach.
    promising_thin = _order_scored_cohort(
        [
            *inputs.promising_thin,
            *(
                item
                for item in inputs.net_new
                if _lane_for_digest(item, floor) in {Lane.thin_evidence, Lane.unassessed}
            ),
        ]
    )

    plan, exploration = allocate_exploration(
        candidates=list(inputs.net_new) + list(inputs.promising_thin) + list(inputs.rated_leads),
        ordinary_ranked=net_new,
        rated_leads=rated_leads,
        promising_thin=promising_thin,
        period_ref=inputs.period.end.isoformat(),
        floor=floor,
        config=config,
    )

    return inputs.model_copy(
        update={
            "rated_leads": rated_leads,
            "net_new": net_new,
            "territorial": territorial,
            "promising_thin": promising_thin,
            "exploration": exploration,
            "exploration_plan": plan,
        }
    )


def assemble_digest(
    period: DateRange,
    *,
    inputs: DigestInputs,
    store: RenderStore | None = None,
    config: AppConfig | None = None,
) -> RenderDoc:
    """Assemble a digest RenderDoc across live households per Functional §7."""
    selected = select(inputs, config=config)
    bounds = config.tier_bounds if config is not None else TierBounds()
    section_names = config.digest.sections if config is not None else list(DEFAULT_DIGEST_SECTIONS)

    allowed_sections = set(DEFAULT_DIGEST_SECTIONS) | {
        "rated_leads",
        "folio_moments",
        "priority_member_follower_signal_status",
    }

    rendered_sections: list[RenderSection] = []
    for name in section_names:
        rows: list[RenderLine] = []
        sentences: list[GroundedSentence] = []

        if name == "tours_needing_dossiers":
            if not selected.tours_needing_dossiers:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["tours_needing_dossiers"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                for item in selected.tours_needing_dossiers:
                    rows.append(
                        RenderLine(
                            slot=str(item.household),
                            state_glyph="→",
                            text=(
                                f"{item.label} — tour scheduled "
                                f"{item.scheduled_at.date().isoformat()}; no dossier on file"
                            ),
                        )
                    )
        elif name == "in_motion":
            if not selected.in_motion:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["in_motion"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                for ch in selected.in_motion:
                    rows.append(
                        RenderLine(
                            slot=str(ch.household),
                            state_glyph="→",
                            text=(f"{ch.label} — {ch.change} ({ch.at.date().isoformat()})"),
                        )
                    )
        elif name == "net_new":
            if not selected.net_new and not selected.exploration:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["net_new"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                if selected.exploration:
                    sentences.append(
                        GroundedSentence(
                            text=EXPLORATION_SECTION_EXPLANATION,
                            kind=SentenceKind.boilerplate,
                        )
                    )
                for item in selected.net_new:
                    rows.extend(_candidate_rows(item, bounds=bounds))
                # Appended, never interleaved: the ranked order above is untouched and
                # every exploration row says what it is.
                for item in selected.exploration:
                    rows.extend(_candidate_rows(item, exploration=True, bounds=bounds))
        elif name == "territorial":
            if not selected.territorial:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["territorial"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                for item in selected.territorial:
                    rows.extend(_candidate_rows(item, bounds=bounds))
        elif name in ("rated_inbound", "rated_leads"):
            if not selected.rated_leads:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["rated_inbound"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                for item in selected.rated_leads:
                    rows.extend(_candidate_rows(item, bounds=bounds))
        elif name == "promising_thin":
            if not selected.promising_thin:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["promising_thin"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                for item in selected.promising_thin:
                    rows.extend(_candidate_rows(item, bounds=bounds))
        elif name in ("member_follower_signals", "folio_moments"):
            events_to_render = selected.member_follower_signals or selected.folio_moments
            if not events_to_render:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["member_follower_signals"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                for ev in events_to_render:
                    is_monitor_event = ev.time_basis is not None
                    label = (
                        _monitor_signal_label(ev)
                        if is_monitor_event
                        else (
                            f"{'Priority ' if ev.priority else ''}Member Follower Signal"
                            f" · {ev.category.value.title()}"
                            if ev.category is not None
                            else "Pipeline flag"
                        )
                    )
                    glyph = "!" if ev.priority else "·"
                    time_label = (
                        _monitor_time_label(ev)
                        if is_monitor_event
                        else ev.occurred_at.date().isoformat()
                    )
                    rows.append(
                        RenderLine(
                            slot=str(ev.household) if ev.household else "member_follower_signals",
                            state_glyph=glyph,
                            text=(
                                f"{ev.person_label} ({label}; {ev.kind}): {ev.summary} "
                                f"— {ev.source_url or 'source unavailable'} "
                                f"({time_label})"
                            ),
                        )
                    )
        elif name == "priority_member_follower_signal_status":
            if not selected.priority_member_follower_signal_status:
                sentences.append(
                    GroundedSentence(
                        text=EMPTY_SECTION_MESSAGES["priority_member_follower_signal_status"],
                        kind=SentenceKind.boilerplate,
                    )
                )
            else:
                for alert in selected.priority_member_follower_signal_status:
                    rows.append(
                        RenderLine(
                            slot="priority_member_follower_signal",
                            state_glyph="!",
                            text=(
                                f"{alert.person_label} — "
                                f"{'Priority ' if alert.priority else ''}"
                                f"{alert.category.value.title()} Member Follower Signal — "
                                f"{alert.status} "
                                f"(Event {alert.event_id}, {alert.pushed_at.date().isoformat()})"
                            ),
                        )
                    )
        else:
            raise ValueError(
                f"Unknown digest section {name!r}; expected one of {sorted(allowed_sections)}"
            )

        rendered_sections.append(
            RenderSection(
                name=name,
                sentences=sentences,
                rows=rows,
            )
        )

    title = f"Member Intelligence Digest — {period.start.isoformat()} to {period.end.isoformat()}"
    doc = RenderDoc(
        kind=RenderKind.digest,
        household=None,
        title=title,
        period=RenderPeriod.from_date(period.end),
        sections=rendered_sections,
    )

    if store is not None:
        plan = selected.exploration_plan
        if plan is not None and isinstance(store, ExplorationStore):
            # One commit: the digest receipt and the cohort it was selected under. A run
            # that dies between them would otherwise leave a cohort nothing delivered.
            receipt = store.create_digest_draft(doc, plan)
            doc = doc.model_copy(update={"render_id": RenderId(receipt.render_ref)})
        else:
            render_id = store.create_draft(doc)
            doc = doc.model_copy(update={"render_id": render_id})

    return doc


__all__ = [
    "DEFAULT_DIGEST_SECTIONS",
    "EMPTY_SECTION_MESSAGES",
    "EXPLORATION_ROW_SUFFIX",
    "EXPLORATION_SECTION_EXPLANATION",
    "EVIDENCE_BAND_LIMITED",
    "EVIDENCE_BAND_MODERATE",
    "EVIDENCE_BAND_STRONG",
    "PICTURE_BAND_THIN",
    "PICTURE_BAND_PARTIAL",
    "PICTURE_BAND_WELL_DEVELOPED",
    "EVIDENCE_STRONG_FLOOR",
    "EVIDENCE_MODERATE_FLOOR",
    "PICTURE_WELL_DEVELOPED_FLOOR",
    "PICTURE_PARTIAL_FLOOR",
    "assemble_digest",
    "evidence_band",
    "picture_band",
    "select",
]
