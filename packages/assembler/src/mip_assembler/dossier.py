"""Dossier assembly — snapshot + score + research runs -> ``RenderDoc`` (Architecture B.13).

The whole component rests on one structural idea (Architecture C.14): **prose travels as
structured sentences with slot refs, not opaque markdown**. The ``RenderDoc`` built here is
the grounded artefact; :mod:`mip_assembler.markdown` is a pure function of it, and
:mod:`mip_assembler.grounding` walks the two against each other. That is what makes "every
declarative line maps to a slot or an attributed quote" an assertion rather than a promise
(F7.6).

Two absences are load-bearing and deliberate:

* There is **no ``dossier_prose`` call** anywhere in this module. The MVP dossier is a slot
  dump plus the research run's own narrative, quoted with attribution — the one thing F3.17
  permits quarantined narrative to be used for. No free LLM prose exists here to review,
  which is why adversarial render review ships off (MVP §6, and the coupling is enforced by
  :class:`~mip_contracts.config.AppConfig`).
* There is **no block a recommended sales action could occupy** (F7.5). ``DOSSIER_BLOCKS``
  is the whole template; the system grades and explains, the salesperson chooses the move.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from mip_assembler.gaps import build_gap_sentences
from mip_assembler.supporting_evidence import (
    build_note_briefing_sections,
    project_note_briefing,
)
from mip_assembler.supporting_evidence import (
    build_sections as build_supporting_evidence_sections,
)
from mip_contracts.birth_date import VerifiedBirthDate, verified_birth_date_for
from mip_contracts.connection_projection import (
    CONNECTION_KIND_LABEL,
    BookingDetail,
    ConnectionAvailability,
    CoPresenceDetail,
    EmployerDetail,
    HouseholdConnections,
    InstitutionalPathDetail,
    NamedConnection,
    NeighborDetail,
    RelationshipDetail,
    ReportedRelationshipDetail,
)
from mip_contracts.contact import ContactField, contact_fields_for
from mip_contracts.coverage import (
    FAMILY_ORDER,
    FAMILY_TITLES,
    RESOLVED_SLOT_STATES,
    STATE_GLYPHS,
)
from mip_contracts.coverage import build_panel as build_contract_panel
from mip_contracts.coverage import coverage_slots as active_coverage_slots
from mip_contracts.coverage import (
    suppressed_research_run_id as _suppressed_research_run_id,
)
from mip_contracts.domain import Fact, HouseholdSnapshot, ScoreRow, Slot
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    DateStatus,
    DossierEmphasis,
    IdentityStatus,
    RenderKind,
    ResolvedBy,
    SentenceKind,
    SlotState,
    SourceKind,
)
from mip_contracts.evidence import EvidenceRecord
from mip_contracts.ids import FactId, RunId
from mip_contracts.notes import NoteContextSet, NoteSubject
from mip_contracts.render import (
    CoveragePanel,
    FamilyContextLine,
    GroundedSentence,
    RenderAssessment,
    RenderContact,
    RenderDoc,
    RenderHeader,
    RenderLine,
    RenderSection,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec

#: The fixed md layout (MVP §5.4). Note what is absent: there is no "recommended action"
#: block, so there is no template slot one could appear in (F7.5).
DOSSIER_BLOCKS: tuple[str, ...] = (
    "header",  # household label, tier, E and C both, quadrant, surfaced by
    "picture_completeness",  # at-a-glance value-weighted coverage panel across the 5 signal families (F7)
    "short_version",  # short-version narrative prose over resolved slots and gated narrative
    "family_context",  # sourced first-party composition and member-parent introducer path
    "connections",  # household ↔ current-member evidence; never attributed to one adult
    "evidence",  # one block per family; state glyph, claim, source URL, source date
    # ADR-0021: repeatable evidence records, display-only, clearly subordinate to the slot
    # judgments above them and clearly labelled non-scoring. Deliberately *after* the
    # evidence body: a household's graded content is read first (epic #260, issue #259).
    "supporting_evidence",
    "research_narrative",  # quoted, attributed to the producing model and run id
    "what_we_dont_know",  # generated from open applicable slots + research outcome states
    "sources",
)

#: The digest's section order (Functional §7). Digest assembly itself stays stubbed in MVP.
DIGEST_SECTIONS: tuple[str, ...] = (
    "tours_needing_dossiers",
    "in_motion",
    "net_new",
    "territorial",
    "rated_inbound",
    "promising_thin",
    "member_follower_signals",
)

#: Evidence-body glyphs (``STATE_GLYPHS``): UNKNOWN never reaches the evidence body — an
#: open slot is a gap, and gaps live in "what we don't know". ABSENT can only ever arrive
#: from a *deterministic* complete-feed source; research cannot produce it at all (FR8,
#: Core rail 1).
#:
#: ``STATE_GLYPHS``, ``FAMILY_ORDER`` and ``FAMILY_TITLES`` are re-exported from
#: :mod:`mip_contracts.coverage`. They moved there when ``gates`` and ``workbench`` needed
#: the same four-state display contract and — under the component dependency rail — could
#: reach ``contracts`` but not ``assembler``. Every existing import of these names from
#: ``mip_assembler`` keeps working.

#: F3.17 caps the quoted narrative at 200 words. Enforced here rather than trusted, because
#: the quote is the only text in the dossier the system did not itself derive from slots.
NARRATIVE_WORD_LIMIT = 200

#: Rendered in place of a date when the source itself carried none. "undated" is an admitted,
#: confidence-capped state; a *missing* date is a broken run (F3.18) and never renders.
UNDATED = "undated"

#: The one resolved-state definition, owned by ``contracts`` (Issue #71).
_RESOLVED_STATES = RESOLVED_SLOT_STATES


class DossierInputs(BaseModel):
    """Everything the dossier is assembled from.

    Owned by ``assembler`` and consumed only by itself, in the same spirit as
    :class:`~mip_contracts.digest.DigestInputs`: the component reads its own inputs from the
    store, and the *shape* is frozen here so tests and (later) ``backtest`` can replay it.

    ``score`` and ``runs`` are handed in rather than read, because ``contracts`` exposes no
    score reader and no run-by-id reader — and inventing one would be a contracts change
    made for a convenience rather than for a rule.
    """

    model_config = ConfigDict(extra="forbid")

    snapshot: HouseholdSnapshot
    score: ScoreRow | None = None
    #: Frozen six-dimension read supplied by the composition root. Assembly never derives
    #: this projection from slot coverage or a legacy score.
    assessment: RenderAssessment | None = None
    #: Research runs for this household, oldest first. Persisted whatever their outcome.
    runs: list[ResearchRunRecord] = Field(default_factory=list)
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY
    #: Repeatable evidence records for this household, as the store returned them
    #: (ADR-0021). Unlike ``score`` and ``runs`` these *are* read from the store by
    #: :func:`~mip_assembler.assemble_dossier`, because ``contracts`` exposes a reader for
    #: them — ``EvidenceRecordStore.evidence_records_for`` — so no new surface had to be
    #: invented to reach them. Empty is the normal case and renders nothing at all.
    evidence_records: list[EvidenceRecord] = Field(default_factory=list)
    emphasis: DossierEmphasis = DossierEmphasis.discovery
    short_version: RenderSection | None = None
    family_context: list[FamilyContextLine] = Field(default_factory=list)
    connections: HouseholdConnections | None = None
    #: Effective, immutable sourced-note projections. Historical owners are passed here as
    #: separate context sets and are rendered only as bounded omission/history links.
    note_contexts: tuple[NoteContextSet, ...] = ()
    current_note_subjects: tuple[NoteSubject, ...] = ()
    #: Client sentences derived by the composition root from the registered enrichment
    #: connectors. The outer key is ``source_id``; inner keys are exactly ``provides``.
    connector_sentences: dict[str, dict[str, str]] = Field(default_factory=dict)
    generated_at: datetime = Field(default_factory=lambda: datetime.now(tz=UTC))

    @property
    def narrative_run(self) -> ResearchRunRecord | None:
        """The run the narrative is quoted from: the household's last run, by preference the
        one the snapshot names."""
        if not self.runs:
            return None
        last_run_id = self.snapshot.research.last_run_id
        for run in self.runs:
            if last_run_id is not None and run.run_id == last_run_id:
                return run
        return self.runs[-1]

    @property
    def suppressed_research_run_id(self) -> RunId | None:
        """The current NOT_FOUND run whose output must remain a gap, not dossier content.

        Delegates to ``contracts`` so ``gates`` re-derives the identical value from the
        identical inputs rather than trusting the document to have applied it.
        """
        return _suppressed_research_run_id(self.snapshot, self.runs)

    @property
    def coverage_slots(self) -> tuple[Slot, ...]:
        """The active coverage set: what the panel shows *and* what the header counts.

        One call, so the header sentence and the panel cannot state different
        denominators — which is exactly what the shipped ``research_free_variant`` fixture
        did ("2 of 15" against "1 of 14").
        """
        return active_coverage_slots(
            self.snapshot.slots,
            include_research=self.score.include_research if self.score is not None else True,
            inventory=self.inventory,
            snapshot=self.snapshot,
            facts=self.snapshot.facts,
            suppressed_run_id=self.suppressed_research_run_id,
        )


# --------------------------------------------------------------------------------------
# Header
# --------------------------------------------------------------------------------------


def _fmt_number(value: float) -> str:
    return f"{value:.0f}" if float(value).is_integer() else f"{value:.1f}"


def dossier_title(inputs: DossierInputs) -> str:
    """``{label} — {tier} · E {evidence}/100 · C {completeness}% · {quadrant}`` (MVP §5.4).

    Both axes, always. A single number is what turns a picture into a call list; the
    two-axis header is the whole point of the construction (Functional §4).
    """
    label = inputs.snapshot.label
    score = inputs.score
    if score is None:
        return f"{label} — not yet scored"
    return (
        f"{label} — {score.tier.value}"
        f" · E {_fmt_number(round(score.evidence_strength, 6))}/100"
        f" · C {_fmt_number(round(score.completeness * 100, 6))}%"
        f" · {score.quadrant.value}"
    )


def _header_section(inputs: DossierInputs) -> RenderSection:
    snapshot = inputs.snapshot
    surfaced_by = (
        (snapshot.entry.surfaced_by if snapshot.entry else None)
        or (inputs.score.surfaced_by if inputs.score else None)
        or "unrecorded"
    )
    #: The *same* set the panel renders (Issue #71). Counting all applicable slots here
    #: while the panel applied the score variant is how the header came to contradict the
    #: panel three lines below it.
    applicable = list(inputs.coverage_slots)
    resolved = [slot for slot in applicable if slot.state in _RESOLVED_STATES]
    families = {slot.family for slot in resolved}

    sentences = [
        GroundedSentence(text=f"Surfaced by: {surfaced_by}", kind=SentenceKind.boilerplate),
        GroundedSentence(
            text=(
                f"Generated: {inputs.generated_at.date().isoformat()}"
                " · renders current slot state, not a point-in-time record."
            ),
            kind=SentenceKind.boilerplate,
        ),
        GroundedSentence(
            text=(
                f"Coverage: {len(resolved)} of {len(applicable)} applicable slots resolved,"
                f" across {len(families)} of {len(FAMILY_ORDER)} signal families."
            ),
            kind=SentenceKind.boilerplate,
        ),
    ]
    if inputs.score is not None and inputs.score.reason_codes:
        phrases = "; ".join(f"{code.code} ({code.phrase})" for code in inputs.score.reason_codes)
        sentences.append(
            GroundedSentence(text=f"Reason codes: {phrases}", kind=SentenceKind.boilerplate)
        )
    if inputs.score is not None:
        header = RenderHeader(
            title=snapshot.label,
            tier=inputs.score.tier.value
            if hasattr(inputs.score.tier, "value")
            else str(inputs.score.tier),
            evidence_strength=inputs.score.evidence_strength,
            completeness=inputs.score.completeness,
            quadrant=inputs.score.quadrant,
        )
    else:
        header = RenderHeader(
            title=snapshot.label,
            tier=None,
            evidence_strength=None,
            completeness=None,
            quadrant=None,
        )
    return RenderSection(name="header", sentences=sentences, header=header)


# --------------------------------------------------------------------------------------
# Picture completeness (Coverage panel)
# --------------------------------------------------------------------------------------


def build_coverage_panel(inputs: DossierInputs) -> CoveragePanel:
    """Project the pure coverage panel from authoritative household slot state.

    The assembler owns this projection:
    * source labels from ``SlotSpec.ui.label``, falling back to the canonical slot name;
    * source family, state, and weight from the exact snapshot slots used for the dossier;
    * order from ``FAMILY_ORDER`` and the configured inventory;
    * include-research semantics from the attached score;
    * no facts, claims, URLs, private values, or research narrative enter the panel.

    The selection itself is :func:`mip_contracts.coverage.build_panel`, shared verbatim
    with the gate's expected-panel derivation. Three properties fall out of that sharing
    rather than out of remembering to duplicate them here: the ``SlotSpec.applicability``
    predicate is honoured (so the denominator equals ``mip_scoring``'s), the current
    NOT_FOUND run's slots are withheld (so the panel cannot reinstate a finding the
    evidence body dropped), and a panel that disagrees with the gate is not constructible.
    """
    score = inputs.score
    return build_contract_panel(
        inputs.snapshot.slots,
        include_research=score.include_research if score is not None else True,
        scored=score is not None,
        inventory=inputs.inventory,
        snapshot=inputs.snapshot,
        facts=inputs.snapshot.facts,
        suppressed_run_id=inputs.suppressed_research_run_id,
    )


def _coverage_section(inputs: DossierInputs) -> RenderSection:
    panel = build_coverage_panel(inputs)
    return RenderSection(name="picture_completeness", coverage=panel)


# --------------------------------------------------------------------------------------
# Evidence body
# --------------------------------------------------------------------------------------


def _facts_by_id(snapshot: HouseholdSnapshot) -> dict[FactId, Fact]:
    return {fact.fact_id: fact for fact in snapshot.facts}


def fact_for_slot(snapshot: HouseholdSnapshot, slot: Slot) -> Fact | None:
    """The fact that resolved this slot, or ``None``.

    ``fact_ref`` is the real link. The fallback — a fact whose body names the slot — exists
    because the operator-seed path (MVP step 3) writes the slot name into the fact body.
    Nothing else is guessed: a resolved slot with no traceable fact renders as a *gap*, not
    as an unsourced claim (FR6, F7.6).
    """
    if slot.fact_ref is not None:
        found = _facts_by_id(snapshot).get(slot.fact_ref)
        if found is not None:
            return found
    for fact in snapshot.facts:
        if fact.body.get("slot") == slot.slot_name:
            return fact
    return None


def absent_text(slot: Slot, fact: Fact) -> str:
    """How a checked absence reads (Functional §4, the ABSENT row).

    An ABSENT is a *deterministic* resolution against a feed declared complete for its
    coverage — never an operator assertion and never a research finding — and the line has
    to say so, because the same slot resolved the same way by an operator would mean
    something entirely different.

    The one variation is the one the spec asks for: **neutral-to-slightly-negative, only
    where presence was likely.** ``presence_likely`` is written by the service from the
    connector's own declared predicate (EDGAR's ``PUBLIC_COMPANY_ATTRIBUTES``, read off
    record attributes and never inferred from a name). Where it is false — the common case,
    and every FEC absence — the line reports the check and stops. Where it is true, and only
    there, it adds that a record was expected. That single clause is the whole licence
    Functional §4 grants for an absence to read against a household.
    """
    source = str(fact.body.get("checked_source") or fact.source_ref or "a complete source")
    checked = f"checked against {source}, a feed declared complete for what it covers"
    if fact.body.get("presence_likely"):
        return f"{slot.slot_name}: {checked}, where a record was expected — none found."
    return f"{slot.slot_name}: {checked} — no record found."


def connector_sentence_table(registry: Mapping[str, object]) -> dict[str, dict[str, str]]:
    """Derive the complete connector/slot sentence table from the live registry.

    A connector registration is incomplete unless it classifies every slot in ``provides``
    with one client sentence and no extras. That makes adding a connector or widening its
    slot surface fail loudly instead of reaching an engineer-facing fallback at render time.
    """

    table: dict[str, dict[str, str]] = {}
    for registration_name, connector in registry.items():
        source_id = str(getattr(connector, "source_id", "")).strip()
        provides = {str(slot) for slot in getattr(connector, "provides", ())}
        raw_claims = getattr(connector, "client_claims", None)
        if not source_id or not provides or not isinstance(raw_claims, Mapping):
            raise ValueError(
                f"registered connector {registration_name!r} lacks source_id, provides, "
                "or client_claims"
            )
        claims = {
            str(slot): str(sentence).strip()
            for slot, sentence in raw_claims.items()
            if str(sentence).strip()
        }
        if set(claims) != provides:
            missing = sorted(provides - set(claims))
            extra = sorted(set(claims) - provides)
            raise ValueError(
                f"registered connector {registration_name!r} client claims do not match "
                f"provides; missing={missing}, extra={extra}"
            )
        existing = table.get(source_id)
        if existing is not None and existing != claims:
            raise ValueError(f"registered source_id {source_id!r} has conflicting client claims")
        table[source_id] = claims
    return table


def _claim_text(
    slot: Slot,
    fact: Fact,
    connector_sentences: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    if slot.state is SlotState.ABSENT:
        # Before the body scan, not after: an absence gets its own wording whatever stray
        # prose the writing component happened to leave in the body.
        return absent_text(slot, fact)
    body = fact.body
    for key in ("claim", "text", "note"):
        value = body.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    # Provenance decides the wording, and the operator wording is reachable from exactly one
    # source kind. Phase 3 exit criterion 6: no CONFIRMED fact renders as operator-seeded
    # unless its ``source_kind`` IS ``operator_seed``. A structured body is the normal shape
    # for every deterministic feed — a parcel hit, an EDGAR filing, a club export row — so a
    # default that named the operator would ship a lie the first time one of them resolved.
    if fact.source_kind is SourceKind.operator_seed:
        return f"{slot.slot_name} asserted by the operator at seed time."
    if fact.source_kind is SourceKind.llm_research:
        # Research facts carry claim text in practice; the fallback still must not invent a
        # source, so it names the pass and stops.
        return f"{slot.slot_name} established by research."
    if fact.source_kind is SourceKind.enrichment:
        sentence = (connector_sentences or {}).get(fact.source_ref or "", {}).get(slot.slot_name)
        if sentence:
            return sentence
        # Old persisted facts and isolated component callers may not carry the runtime
        # registry. Their fallback must remain truthful and client-readable; it must never
        # expose either a slot code or a connector identifier.
        label = slot.slot_name.replace("_", " ").capitalize()
        return f"{label} is confirmed by a public record."
    return f"{slot.slot_name} resolved by {fact.source_ref or fact.source_kind.value}."


def claim_text_for(
    slot: Slot,
    fact: Fact,
    connector_sentences: Mapping[str, Mapping[str, str]] | None = None,
) -> str:
    return _claim_text(slot, fact, connector_sentences)


def _provenance(fact: Fact, models_by_run: dict[RunId, str]) -> str:
    """Deterministic vs. research-derived, rendered quietly as a source label (F7.10)."""
    if fact.source_kind is SourceKind.llm_research:
        model = models_by_run.get(fact.research_run_id or RunId(""), "")
        return f"research: {model}" if model else "research"
    if fact.source_kind is SourceKind.operator_seed:
        return "operator"
    return fact.source_kind.value


def _source_date(fact: Fact) -> str:
    if fact.date_status is DateStatus.undated or fact.source_date is None:
        return UNDATED
    return fact.source_date.isoformat()


def _evidence_sections(
    inputs: DossierInputs, models_by_run: dict[RunId, str]
) -> tuple[list[RenderSection], list[Slot]]:
    """One section per evidenced family. Returns the sections and the resolved-but-unsourced
    slots, which the caller hands to the gap block."""
    snapshot = inputs.snapshot
    suppressed_run_id = inputs.suppressed_research_run_id
    sections: list[RenderSection] = []
    unsourced: list[Slot] = []
    #: Inventory order, so the heaviest slot in a family leads its block.
    order = {spec.slot_name: index for index, spec in enumerate(inputs.inventory)}
    labels = {spec.slot_name: spec.ui.label for spec in inputs.inventory}

    for family in FAMILY_ORDER:
        rows: list[RenderLine] = []
        sources: list[str] = []
        family_slots = [
            slot
            for slot in snapshot.slots
            if slot.family is family and slot.applicable and slot.state in _RESOLVED_STATES
        ]
        for slot in sorted(family_slots, key=lambda s: (order.get(s.slot_name, 99), s.slot_name)):
            fact = fact_for_slot(snapshot, slot)
            if fact is None:
                if (
                    slot.state is SlotState.CONFIRMED
                    and slot.resolved_by is not ResolvedBy.research
                ):
                    label = labels.get(slot.slot_name, slot.slot_name.replace("_", " "))
                    rows.append(
                        RenderLine(
                            slot=slot.slot_name,
                            state_glyph=STATE_GLYPHS[slot.state],
                            text=(f"{slot.state.value} · {label} is confirmed by club knowledge."),
                            source_url=None,
                            source_date=(slot.as_of.date().isoformat() if slot.as_of else UNDATED),
                            provenance="operator",
                        )
                    )
                    continue
                unsourced.append(slot)
                continue
            if suppressed_run_id is not None and fact.research_run_id == suppressed_run_id:
                # A NOT_FOUND result supplies only the generated F7.10 gap.  A valid run
                # has no claims, but this defensive seam keeps malformed/stale facts from
                # turning its outcome into a finding.
                continue
            rows.append(
                RenderLine(
                    slot=slot.slot_name,
                    state_glyph=STATE_GLYPHS[slot.state],
                    text=(
                        f"{slot.state.value} · "
                        f"{_claim_text(slot, fact, inputs.connector_sentences)}"
                    ),
                    source_url=fact.source_url,
                    source_title=(
                        str(fact.body.get("source_title", "")).strip() or None
                        if fact.source_kind is SourceKind.llm_research
                        else None
                    ),
                    source_date=_source_date(fact),
                    source_event_id=(
                        str(
                            fact.body.get("underlying_event_key")
                            or fact.body.get("source_event_id")
                            or fact.fact_id
                        )
                    ),
                    provenance=_provenance(fact, models_by_run),
                    corroborating_models=fact.corroborating_runs,
                )
            )
            if fact.source_url:
                sources.append(fact.source_url)
        if rows:
            sections.append(
                RenderSection(name=f"evidence:{family.value}", rows=rows, sources=sources)
            )
    return sections, unsourced


# --------------------------------------------------------------------------------------
# Quoted research narrative
# --------------------------------------------------------------------------------------


def quote_narrative(text: str, *, limit: int = NARRATIVE_WORD_LIMIT) -> str:
    words = text.split()
    if len(words) <= limit:
        return text.strip()
    return " ".join(words[:limit]) + f" … [quoted narrative truncated at {limit} words]"


def _narrative_section(inputs: DossierInputs) -> RenderSection | None:
    """The one place quarantined model prose is allowed into the dossier — quoted, capped,
    and attributed to its producing model and run (F3.17). It is never evidence, and no
    other line in the document rests on it.

    A refused or exhausted run gets no narrative block at all: its "narrative" is a provider
    message about the request, not a reading of the public record. Branch on ``outcome``
    before ``identity_status`` (contracts golden fixtures, refused-run note).
    """
    run = inputs.narrative_run
    if run is None or not run.narrative.strip():
        return None
    if run.identity_status is IdentityStatus.NOT_FOUND:
        # F7.10's generated gap is the only dossier text a NOT_FOUND result contributes.
        return None
    if run.outcome.value in {"refused", "exhausted", "error"}:
        return None
    attribution = f"{run.model or 'an unrecorded model'}, run {run.run_id}"
    return RenderSection(
        name="research_narrative",
        sentences=[
            GroundedSentence(
                text=quote_narrative(run.narrative),
                # Not a `claim`: the system asserts nothing here. The quote carries its
                # attribution instead of slot refs, which is exactly what F3.17 permits and
                # what the grounding walk checks for.
                kind=SentenceKind.boilerplate,
                attributed_to=attribution,
            )
        ],
    )


# --------------------------------------------------------------------------------------
# Sources
# --------------------------------------------------------------------------------------


def _sources_section(evidence: Sequence[RenderSection]) -> RenderSection | None:
    seen: list[str] = []
    for section in evidence:
        for row in section.rows:
            if row.source_url and row.source_url not in seen:
                seen.append(row.source_url)
    if not seen:
        return None
    return RenderSection(name="sources", sources=seen)


def _family_context_section(inputs: DossierInputs) -> RenderSection | None:
    if not inputs.family_context:
        return None
    return RenderSection(
        name="family_context",
        rows=[
            RenderLine(
                slot=line.slot,
                state_glyph="✓",
                text=line.text,
                source_url=line.source_ref,
                source_date=line.source_date,
                provenance=line.source_kind.value,
                contains_minor_detail=line.contains_minor_detail,
            )
            for line in inputs.family_context
        ],
        sources=list(dict.fromkeys(line.source_ref for line in inputs.family_context)),
    )


def _connection_detail_text(connection: NamedConnection) -> str:
    detail = connection.detail
    if isinstance(detail, NeighborDetail):
        return f"{detail.band.value.replace('_', ' ').capitalize()}; about {detail.distance_meters} m apart"
    if isinstance(detail, EmployerDetail):
        return detail.employer_name or "name withheld: source not render-eligible"
    if isinstance(detail, BookingDetail):
        noun = "booking" if detail.distinct_bookings == 1 else "bookings"
        text = f"{detail.distinct_bookings} shared {noun}"
        if detail.first_seen is not None and detail.last_seen is not None:
            if detail.first_seen == detail.last_seen:
                return f"{text} on {detail.first_seen.isoformat()}"
            return f"{text} from {detail.first_seen.isoformat()} to {detail.last_seen.isoformat()}"
        if detail.first_seen is not None:
            return f"{text} from {detail.first_seen.isoformat()}"
        if detail.last_seen is not None:
            return f"{text} through {detail.last_seen.isoformat()}"
        return text
    if isinstance(detail, CoPresenceDetail):
        noun = "day" if detail.distinct_days == 1 else "days"
        seasons = "season" if len(detail.seasons) == 1 else "seasons"
        return f"{detail.distinct_days} distinct {noun} across {len(detail.seasons)} {seasons}"
    if isinstance(detail, RelationshipDetail):
        return connection.relation_label or detail.relationship_type.value.replace("_", " ")
    if isinstance(detail, ReportedRelationshipDetail):
        # The claimed type is audit-only until confirmed; client renderers receive only this
        # neutral sentence while the typed value is retained in provenance below.
        return "Unverified report; claimed details remain audit-only"
    if isinstance(detail, InstitutionalPathDetail):
        return detail.explanation
    return "Evidence on record"


def _connection_text(connection: NamedConnection) -> str:
    stem = (
        f"{connection.status_label}: {connection.counterpart_display_name} — "
        f"{connection.kind_label}"
    )
    detail = _connection_detail_text(connection)
    if isinstance(connection.detail, RelationshipDetail):
        text = f"{stem} ({detail.lower()})"
    else:
        text = f"{stem}. {detail}"
    if connection.strength_band:
        text += f" · {connection.strength_band.capitalize()} evidence"
    return text + "."


def _citable_connection_source(source_ref: str | None) -> str | None:
    """Return only public HTTP(S) citations; opaque evidence ids stay audit-only."""

    if source_ref and source_ref.startswith(("https://", "http://")):
        return source_ref
    return None


def _connection_provenance(connection: NamedConnection) -> str:
    parts = [
        "connection",
        f"counterpart_person_id={connection.counterpart_person_id}",
        "evidence_ids=" + ",".join(item.evidence_id for item in connection.evidence),
        f"strength={connection.strength!r}",
    ]
    if isinstance(connection.detail, EmployerDetail):
        parts.append("fact_ids=" + ",".join(connection.detail.fact_refs))
    if isinstance(connection.detail, ReportedRelationshipDetail):
        parts.append(
            f"reported as {connection.detail.reported_relationship_type.value} (unverified)"
        )
    opaque_refs = [
        item.source_ref
        for item in connection.evidence
        if item.source_ref and _citable_connection_source(item.source_ref) is None
    ]
    if opaque_refs:
        parts.append("source_refs=" + ",".join(opaque_refs))
    return "; ".join(parts)


def _connections_section(inputs: DossierInputs) -> RenderSection | None:
    table = inputs.connections
    if table is None:
        return None
    rows: list[RenderLine] = []
    empty_labels: list[str] = []
    for summary in table.by_kind:
        if summary.availability is not ConnectionAvailability.populated:
            reason = {
                ConnectionAvailability.no_evidence: "none on record",
                ConnectionAvailability.source_inactive: "source inactive",
                ConnectionAvailability.not_derived: "not derived",
                ConnectionAvailability.stale_only: "only stale evidence",
            }[summary.availability]
            empty_labels.append(f"{CONNECTION_KIND_LABEL[summary.kind]} ({reason})")
            continue
        for connection in summary.connections:
            evidence = connection.evidence[0]
            rows.append(
                RenderLine(
                    slot=f"connection:{evidence.evidence_id}",
                    state_glyph="✓",
                    text=_connection_text(connection),
                    source_url=_citable_connection_source(evidence.source_ref),
                    source_title=evidence.source_label,
                    source_date=(
                        evidence.source_date.isoformat() if evidence.source_date else "undated"
                    ),
                    provenance=_connection_provenance(connection),
                    connection_evidence=True,
                )
            )
    rows.extend(
        RenderLine(
            slot=f"connection-skip:{skip.evidence_id}",
            state_glyph="·",
            text=f"Projection skip: {skip.reason.value}",
            source_title="Connection projection audit",
            source_date=table.as_of.date().isoformat(),
            provenance=(
                f"connection_skip evidence_id={skip.evidence_id}; "
                f"endpoint_ids={','.join(skip.endpoint_ids)}"
            ),
            connection_evidence=True,
        )
        for skip in table.skips
    )
    sentences = (
        [
            GroundedSentence(
                text="No other connection kinds on record: " + "; ".join(empty_labels) + ".",
                kind=SentenceKind.boilerplate,
            )
        ]
        if empty_labels
        else []
    )
    return RenderSection(
        name="connections",
        rows=rows,
        sentences=sentences,
        sources=list(dict.fromkeys(row.source_url for row in rows if row.source_url)),
    )


# --------------------------------------------------------------------------------------
# The document
# --------------------------------------------------------------------------------------


def _render_contacts(inputs: DossierInputs) -> tuple[RenderContact, ...]:
    """Map #616's effective typed fields without inventing contact evidence."""

    people_by_id = {person.person_id: person for person in inputs.snapshot.people}
    fields = contact_fields_for(
        inputs.snapshot.people,
        inputs.snapshot.facts,
        inputs.evidence_records,
    )

    def render_contact(field: ContactField) -> RenderContact:
        person = people_by_id.get(field.person_id) if field.person_id is not None else None
        return RenderContact(
            kind=field.kind,
            value=field.value,
            label=field.label,
            attribution=field.attribution,
            source_title=field.source_url or field.source_ref,
            source_date=field.source_date,
            person_display=person.full_name if person is not None else None,
        )

    return tuple(render_contact(field) for field in fields)


def _verified_birth_dates(inputs: DossierInputs) -> tuple[VerifiedBirthDate, ...]:
    """Keep verified dates in the audit document; client projections never read them."""

    return tuple(
        birth_date
        for person in inputs.snapshot.people
        if (birth_date := verified_birth_date_for(person, inputs.snapshot.facts)) is not None
    )


def build_dossier(inputs: DossierInputs) -> RenderDoc:
    """Assemble the ``RenderDoc``. Pure: no store, no LLM, no clock beyond ``inputs``."""
    models_by_run: dict[RunId, str] = {
        run.run_id: str(run.model) for run in inputs.runs if run.model
    }
    evidence_provenance_by_run = {
        run.run_id: (
            "retrieval · parallel"
            if run.call_site is CallSite.RETRIEVAL
            else f"research: {run.model}"
            if run.model
            else "research"
        )
        for run in inputs.runs
    }
    evidence, unsourced = _evidence_sections(inputs, models_by_run)
    suppressed_run_id = inputs.suppressed_research_run_id

    header_section = _header_section(inputs)
    sections: list[RenderSection] = [header_section, _coverage_section(inputs)]
    if inputs.short_version is not None:
        sections.append(inputs.short_version)
    family_context = _family_context_section(inputs)
    if family_context is not None:
        sections.append(family_context)
    connections = _connections_section(inputs)
    if connections is not None:
        sections.append(connections)
    sections.extend(evidence)

    # ADR-0021 §9. After the slot judgments, never before: the graded content is what the
    # reader is meant to weigh, and this block says so about itself. A NOT_FOUND run's
    # records are suppressed on the same seam the evidence body uses — that outcome's only
    # dossier contribution is the generated F7.10 gap.
    supporting = build_supporting_evidence_sections(
        [
            record
            for record in inputs.evidence_records
            if record.category is not ClaimCategory.sourced_staff_note
            and (suppressed_run_id is None or record.run_id != suppressed_run_id)
        ],
        evidence_provenance_by_run,
        # The day this document speaks from. It decides one thing: whether a record that
        # claims to be current has outlived the ADR-0017 window and owes the reader an
        # as-of frame instead of the present tense (#252 §3; Test Operator, 2026-08-14).
        inputs.generated_at.date(),
    )
    sections.extend(supporting)

    note_supporting = build_note_briefing_sections(
        project_note_briefing(
            inputs.note_contexts,
            current_subjects=inputs.current_note_subjects,
        )
    )
    sections.extend(note_supporting)

    narrative = _narrative_section(inputs)
    if narrative is not None:
        sections.append(narrative)

    sections.append(
        RenderSection(
            name="what_we_dont_know",
            sentences=build_gap_sentences(
                snapshot=inputs.snapshot,
                runs=inputs.runs,
                inventory=inputs.inventory,
                unsourced=unsourced,
            ),
        )
    )

    # Supporting-evidence URLs belong in Sources for the same reason every other rendered
    # URL does: a citation the reader can see but not look up is not a citation.
    sources = _sources_section(
        [
            *evidence,
            *([family_context] if family_context is not None else []),
            *([connections] if connections is not None else []),
            *supporting,
            *note_supporting,
        ]
    )
    if sources is not None:
        sections.append(sources)

    return RenderDoc(
        kind=RenderKind.pretour_dossier
        if inputs.emphasis is DossierEmphasis.pretour
        else RenderKind.dossier,
        household=inputs.snapshot.household_id,
        title=dossier_title(inputs),
        sections=sections,
        assessment=inputs.assessment,
        contacts=_render_contacts(inputs),
        verified_birth_dates=_verified_birth_dates(inputs),
        generated_at=inputs.generated_at,
    )


def profile_section_parts(section_name: str) -> tuple[str, str] | None:
    """Return ``(person_id, nested_section_name)`` for a profiled dossier section.

    A profiled dossier deliberately keeps the existing section vocabulary *inside* a
    profile namespace (``profile:<person>:evidence:capacity``).  That lets the original
    single-profile builder remain byte-compatible while giving serializers an explicit
    structural boundary between adults.  The namespace is a rendering address, not a
    synthetic canonical slot key.
    """

    parts = section_name.split(":", 2)
    if len(parts) == 3 and parts[0] == "profile" and parts[1] and parts[2]:
        return parts[1], parts[2]
    return None


def section_content_name(section_name: str) -> str:
    """Return the legacy section name nested inside a profile namespace, if any."""

    parts = profile_section_parts(section_name)
    return parts[1] if parts is not None else section_name


def block_of(section_name: str) -> str:
    """Return the fixed block a section belongs to.

    ``evidence:capacity`` and ``profile:alice:evidence:capacity`` both belong to the
    ``evidence`` block.  Family blocks are sections; their block order is
    :data:`DOSSIER_BLOCKS`.
    """

    return section_content_name(section_name).split(":", 1)[0]


def section_named(doc: RenderDoc, name: str) -> RenderSection | None:
    for section in doc.sections:
        if section.name == name:
            return section
    return None


__all__ = [
    "DIGEST_SECTIONS",
    "DOSSIER_BLOCKS",
    "FAMILY_ORDER",
    "FAMILY_TITLES",
    "NARRATIVE_WORD_LIMIT",
    "STATE_GLYPHS",
    "UNDATED",
    "DossierInputs",
    "absent_text",
    "block_of",
    "build_coverage_panel",
    "build_dossier",
    "claim_text_for",
    "connector_sentence_table",
    "dossier_title",
    "fact_for_slot",
    "quote_narrative",
    "section_named",
    "profile_section_parts",
    "section_content_name",
]
