"""``assembler`` — digest and dossier assembly (Architecture B.13).

**MVP depth: THIN.** ``assemble_dossier`` and ``assemble_digest`` are real and emit
:class:`RenderDoc` values. The configured delivery path serialises dossier and digest renders
to **markdown** (MVP §5.4), with HTML/PDF renderers available for the operator workbench.

``dossier_prose`` and adversarial render review both ship **on** in the checked-in
configuration. The dossier body is still the slot dump plus the research run's own ≤200-word
narrative quoted *with attribution* (the use F3.17 permits for quarantined narrative);
``dossier_prose`` adds the reviewed prose on top. :class:`~mip_contracts.config.AppConfig`
couples the two flags so prose can never render without the adversarial gate, and the render
state machine blocks delivery without ``review_passed``.

The component is the only author of surfacing policy; ``scoring`` owns numbers only
(Architecture E.7). It never sends: ``delivery`` owns emission, and in MVP that means writing
the file.

Layout::

    mip_assembler.dossier    RenderDoc construction (header, evidence, narrative, sources)
    mip_assembler.gaps       "what we don't know" — generated from state, never authored
    mip_assembler.markdown   the fixed md template (MVP §5.4)
    mip_assembler.grounding  the walk that proves every declarative line maps to a slot
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Protocol

from mip_assembler.capacity_order import CAPACITY_COHORT_ORDER_VERSION, order_capacity_cohort
from mip_assembler.citations import CitationRegistry
from mip_assembler.connections import connections_from_affiliation_paths, household_connections
from mip_assembler.digest import (
    DEFAULT_DIGEST_SECTIONS,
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
    confidence_band,
    evidence_band,
    opportunity_band,
    picture_band,
    readiness_band,
    select,
)
from mip_assembler.dossier import (
    DIGEST_SECTIONS,
    DOSSIER_BLOCKS,
    FAMILY_ORDER,
    FAMILY_TITLES,
    NARRATIVE_WORD_LIMIT,
    STATE_GLYPHS,
    DossierInputs,
    absent_text,
    block_of,
    build_coverage_panel,
    build_dossier,
    claim_text_for,
    connector_sentence_table,
    dossier_title,
    fact_for_slot,
    section_named,
)
from mip_assembler.gaps import (
    GAP_EXHAUSTED,
    GAP_NO_RESEARCH_YET,
    GAP_RESEARCH_FOUND_LITTLE,
    GAP_TRUNCATED,
    build_gap_sentences,
)
from mip_assembler.grounding import (
    LineTrace,
    RenderCheck,
    check_grounding,
    check_render,
    find_contact_details,
    find_recommended_actions,
    redact_contact_details,
    trace_markdown,
)
from mip_assembler.html import render_html
from mip_assembler.markdown import dossier_filename, render_markdown
from mip_assembler.pdf import render_pdf
from mip_assembler.profiled_dossier import (
    ProfiledDossierInputs,
    ProfileDossierInput,
    build_profiled_dossier,
)
from mip_assembler.prose_prompt import render_prose_prompt
from mip_assembler.supporting_evidence import (
    CATEGORY_LIMIT as SUPPORTING_EVIDENCE_CATEGORY_LIMIT,
)
from mip_assembler.supporting_evidence import (
    GLYPH as SUPPORTING_EVIDENCE_GLYPH,
)
from mip_assembler.supporting_evidence import (
    NoteBriefingProjection,
    build_note_briefing_sections,
    note_factual_fallback_eligible,
    project_note_briefing,
)
from mip_assembler.supporting_evidence import (
    build_sections as build_supporting_evidence_sections,
)
from mip_contracts.call_attribution import attributed_calls
from mip_contracts.config import AppConfig
from mip_contracts.digest import DigestInputs
from mip_contracts.domain import HouseholdSnapshot, ScoreRow
from mip_contracts.dossier_prose import DossierProseOutput, DossierProseRequest, ResolvedSlotRow
from mip_contracts.enums import (
    DossierEmphasis,
    RenderStatus,
    SentenceKind,
    SlotState,
    TaskKind,
)
from mip_contracts.errors import NotInMVP
from mip_contracts.gates import GateVerdict
from mip_contracts.ids import EvaluationRunId, HouseholdId, RenderId
from mip_contracts.ingest import DateRange
from mip_contracts.llm import LLMService
from mip_contracts.notes import (
    NoteContextSet,
    NoteOwnerStore,
    NoteStore,
    NoteSubject,
    effective_note_subject,
    note_subject_lineage,
)
from mip_contracts.person_profile import PersonProfile, ProfileProjectionInput
from mip_contracts.profile_projection import project_household
from mip_contracts.render import (
    GroundedSentence,
    RenderAssessment,
    RenderDoc,
    RenderSection,
    SlotRef,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY, SlotSpec
from mip_contracts.store import (
    AffiliationPathReader,
    EvidenceRecordStore,
    FirstPartyRelationshipReader,
    GraphEdgeReader,
    HouseholdProjectionStore,
    IdentitySpineStore,
    PersonProfileStore,
    RenderStore,
    ResearchRelationshipStore,
    ResearchRunStore,
    SnapshotReader,
)

from .fallback import project_fallback

#: Who the render row records as the actor for assembler-driven transitions.
ACTOR = "assembler"


class DossierStore(
    SnapshotReader,
    AffiliationPathReader,
    GraphEdgeReader,
    FirstPartyRelationshipReader,
    IdentitySpineStore,
    RenderStore,
    EvidenceRecordStore,
    PersonProfileStore,
    HouseholdProjectionStore,
    ResearchRunStore,
    ResearchRelationshipStore,
    NoteStore,
    NoteOwnerStore,
    Protocol,
):
    """The store surface a dossier needs: read the snapshot and its retained evidence,
    write the draft.

    Composed from the frozen ``store`` protocols so this component can be built and tested
    against ``InMemoryStore`` without importing ``mip_store`` (Architecture E.1/E.3).
    ``EvidenceRecordStore`` joins it for ADR-0021: the assembler reads records through the
    protocol ``contracts`` already publishes — the append half of that protocol is
    ``research``'s and is never called from here — rather than importing ``mip_research`` or
    ``mip_store`` to reach the rows.
    """


class RenderGate(Protocol):
    def review_render(self, doc: RenderDoc) -> GateVerdict: ...

    def persist_render_verdict(
        self, store: RenderStore, render_id: RenderId, verdict: GateVerdict
    ) -> RenderId: ...


class NoteQualificationProjector(Protocol):
    """Current S3 verification injected at the composition boundary.

    A typed historical projection is evidence of what a prior render saw, not durable
    authorization. Every new dossier calls this collaborator again so a correction,
    withdrawal, or adoption rollback changes the current briefing without a model call.
    """

    def qualify_note_context(self, context: NoteContextSet) -> NoteContextSet: ...


logger = logging.getLogger(__name__)

#: Slot states that resolve a slot and may therefore ground a prose sentence. UNKNOWN is
#: absent deliberately: an open slot may be *mentioned* by the gap block, never asserted by
#: the prose (F7.6).
_PROSE_GROUNDABLE = (SlotState.CONFIRMED, SlotState.CONTRADICTED, SlotState.ABSENT)


def _profile_projection_event_keys(
    store: DossierStore,
    snapshot: HouseholdSnapshot,
    profile: PersonProfile,
) -> tuple[str, ...]:
    """Recover named/joint retained-event provenance for a fallback projection.

    A freshly scored household normally reads its append-only projection receipt.  When a
    dossier is assembled before that score, compose the exact same event-key inputs from
    evidence-producing runs and fact provenance instead of silently rendering a zero-event
    household block.
    """

    keys: set[str] = set()
    for record in store.evidence_records_for(snapshot.household_id):
        run = store.get_run(record.run_id)
        if (
            record.underlying_event_key
            and run is not None
            and run.profile_id == profile.profile_id
            and run.person_id == profile.person_id
        ):
            keys.add(record.underlying_event_key)
    for fact in snapshot.facts:
        body = fact.body
        key = body.get("underlying_event_key") if isinstance(body, dict) else None
        named_people = body.get("joint_instrument_person_ids") if isinstance(body, dict) else None
        is_named_joint = (
            fact.person_id is None
            and isinstance(named_people, list)
            and str(profile.person_id) in {str(person) for person in named_people}
        )
        if (
            isinstance(key, str)
            and key.strip()
            and (fact.person_id == profile.person_id or is_named_joint)
        ):
            keys.add(key.strip())
    return tuple(sorted(keys))


class ProseUngrounded(RuntimeError):
    """The model returned a sentence that does not map to a resolved slot.

    Raised rather than repaired. The tempting repair — reclassify the sentence as
    non-declarative so the grounding walk stops asking — is precisely the failure F7.6 names
    the worst in the system: it does not remove the hallucination, it removes the check.
    The caller treats this as a prose failure and degrades to the slot-dump dossier, which
    is the one honest response to a producer that cannot ground its own output.
    """


def _household_note_inputs(
    store: DossierStore,
    household: HouseholdId,
    *,
    as_of: datetime,
) -> tuple[tuple[NoteContextSet, ...], tuple[NoteSubject, ...]]:
    subject = effective_note_subject(store, household_id=household)
    return (store.effective_note_context(subject, as_of=as_of),), (subject,)


def _profile_note_inputs(
    store: DossierStore,
    profile: PersonProfile,
    *,
    as_of: datetime,
) -> tuple[tuple[NoteContextSet, ...], tuple[NoteSubject, ...]]:
    # ``profiles_for_household`` intentionally retains repaired profiles for historical
    # sections. Their notes reappear through the current successor's lineage and must not
    # be projected as current on the retired profile itself.
    if store.supersession_for(profile.profile_id) is not None:
        return (), ()
    lineage = note_subject_lineage(store, current_profile=profile)
    contexts = tuple(store.effective_note_context(subject, as_of=as_of) for subject in lineage)
    return contexts, (lineage[-1],)


def _apply_note_qualifications(
    contexts: tuple[NoteContextSet, ...],
    projector: NoteQualificationProjector | None,
) -> tuple[NoteContextSet, ...]:
    if projector is None:
        return contexts
    qualified: list[NoteContextSet] = []
    for source in contexts:
        projected = projector.qualify_note_context(source)
        if projected.subject != source.subject or projected.as_of != source.as_of:
            raise ValueError("note qualification projector changed the context owner or as_of")
        if [row.note.note_id for row in projected.notes] != [
            row.note.note_id for row in source.notes
        ]:
            raise ValueError("note qualification projector changed the effective note sequence")
        for before, after in zip(source.notes, projected.notes, strict=True):
            before_data = before.model_dump(mode="python", exclude={"qualification"})
            after_data = after.model_dump(mode="python", exclude={"qualification"})
            if before_data != after_data:
                raise ValueError("note qualification projector changed source note context")
        qualified.append(projected)
    return tuple(qualified)


def generate_short_version(
    snapshot: HouseholdSnapshot,
    runs: Sequence[ResearchRunRecord],
    llm: LLMService,
    *,
    note_briefing: NoteBriefingProjection | None = None,
) -> RenderSection | None:
    """The short version: grounded prose over resolved slots and the gated narrative only
    (Tech §6 job 3).

    Every declarative sentence must map to a slot or an attributed quote; open slots may be
    mentioned, never filled (F7.6). That rule is enforced here, before the document exists —
    the cheap code-side layer the model review sits behind. Raises
    :class:`ProseUngrounded` if the model returns a sentence this component cannot back.
    """
    target_run = next(
        (run for run in runs if run.run_id == snapshot.research.last_run_id),
        runs[-1] if runs else None,
    )
    suppressed_run_id = (
        target_run.run_id
        if target_run is not None and target_run.identity_status.value == "NOT_FOUND"
        else None
    )

    resolved_slots = []
    for slot in snapshot.slots:
        if slot.applicable and slot.state in _PROSE_GROUNDABLE:
            fact = fact_for_slot(snapshot, slot)
            if (
                fact is not None
                and suppressed_run_id is not None
                and fact.research_run_id == suppressed_run_id
            ):
                continue
            resolved_slots.append(
                ResolvedSlotRow(
                    name=slot.slot_name,
                    state=slot.state,
                    claim=claim_text_for(slot, fact) if fact else "",
                    source=(fact.source_url or "") if fact else "",
                    date=fact.source_date.isoformat() if fact and fact.source_date else "",
                )
            )

    gated_narrative = None
    if runs:
        if (
            target_run
            and target_run.narrative.strip()
            and target_run.outcome.value not in {"refused", "exhausted", "error"}
            and target_run.identity_status.value != "NOT_FOUND"
        ):
            gated_narrative = target_run.narrative.strip()

    request = DossierProseRequest(
        household=snapshot.household_id,
        resolved_slots=resolved_slots,
        gated_narrative=gated_narrative,
    )
    # Prose spend is attributed to the research run it summarises (issue #186), not to a
    # render: this call happens before `assemble_dossier` creates the draft, so no
    # `render_id` exists yet. Three things about that attribution are decisions, not
    # deductions, and are written here because the call site does not show them:
    #
    #  * `target_run` is the parent whenever there is one, even when its narrative was
    #    rejected as unusable — sub-decision (a) of #186. A refused or NOT_FOUND run still
    #    shaped this call (it suppresses its own facts from `resolved_slots` above), the
    #    money was spent either way, and attributing only successful runs would make
    #    per-household prose cost incomparable between them.
    #  * The narrative has exactly one parent, the slots do not. Each resolved slot's fact
    #    carries its own `research_run_id`, which may be a different run or none at all.
    #    Billing the whole call to `target_run` is therefore exact for the narrative half
    #    and a deliberate simplification for the slot half — the alternative, splitting one
    #    indivisible call across several parents, invents precision.
    #  * A household with no research runs leaves this NULL and is meant to. There is no
    #    parent to name, and manufacturing one would be a guess wearing a join key.
    #
    # `llm` owns no prompt content (Architecture B.3): the producing component renders the
    # prompt and hands it over. Without this the call raises NotInMVP, which the caller
    # catches as a prose failure — so a missing prompt degrades to the Phase-2 dossier
    # silently, and every fake-backed test still passes.
    with attributed_calls(llm, target_run.run_id if target_run is not None else None):
        output = llm.complete(
            TaskKind.dossier_prose,
            request,
            DossierProseOutput,
            prompt=render_prose_prompt(
                request,
                note_briefing=note_briefing or NoteBriefingProjection(),
            ),
        )
    if not output.sentences:
        return None

    groundable = {row.name for row in resolved_slots}
    sentences = []
    for sentence in output.sentences:
        # Prose is declarative by construction, so every sentence is a claim sentence and
        # faces the grounding walk. There is no kind that means "declarative but exempt".
        if not sentence.slot_names:
            raise ProseUngrounded(
                f"prose sentence {sentence.text!r} names no slot: a short-version sentence "
                "is declarative by construction and must map to a resolved slot (F7.6)"
            )
        unbacked = sorted(set(sentence.slot_names) - groundable)
        if unbacked:
            raise ProseUngrounded(
                f"prose sentence {sentence.text!r} cites {unbacked}, which are not resolved "
                f"applicable slots on {snapshot.household_id}: an open slot may be mentioned "
                "in the gap block, never asserted by the prose (F7.6)"
            )
        sentences.append(
            GroundedSentence(
                text=sentence.text,
                kind=SentenceKind.claim,
                slot_refs=[
                    SlotRef(household=snapshot.household_id, slot=name)
                    for name in sentence.slot_names
                ],
            )
        )
    return RenderSection(name="short_version", sentences=sentences)


def assemble_dossier(
    household: HouseholdId,
    emphasis: DossierEmphasis = DossierEmphasis.discovery,
    *,
    store: DossierStore,
    score: ScoreRow | None = None,
    assessment: RenderAssessment | None = None,
    runs: Sequence[ResearchRunRecord] = (),
    inventory: tuple[SlotSpec, ...] = DEFAULT_SLOT_INVENTORY,
    generated_at: datetime | None = None,
    llm: LLMService | None = None,
    config: AppConfig | None = None,
    evaluation_run_id: EvaluationRunId | None = None,
    connector_sentences: dict[str, dict[str, str]] | None = None,
    note_qualification_projector: NoteQualificationProjector | None = None,
) -> RenderDoc:
    """Assemble the dossier and open its render row in ``draft`` (Architecture B.13).

    ``score`` and ``runs`` are passed in rather than read: ``contracts`` exposes no score
    reader and no run-by-id reader, and inventing one to save a caller an argument would be a
    contracts change made for convenience rather than for a rule.

    Returns the document stamped with its ``render_id``. Nothing has been reviewed and
    nothing has been written to disk — the state machine governs both (Tech §6).
    """
    snapshot = store.snapshot(household)
    profiles = store.profiles_for_household(household)
    generated = generated_at or datetime.now(tz=UTC)
    connections = household_connections(store, household, as_of=generated)
    household_note_contexts, household_note_subjects = _household_note_inputs(
        store,
        household,
        as_of=generated,
    )
    household_note_contexts = _apply_note_qualifications(
        household_note_contexts,
        note_qualification_projector,
    )

    # One profiled adult is the compatibility identity: its projection is the old surface,
    # so the signed #239 / existing dossier call shape remains byte-for-byte unchanged.
    # Multiple adults switch to explicitly parallel sections before any prose call can
    # blend their evidence into one subject narrative.
    #
    # Deliberately counts every profile row, retired ones included (issue #295 slice 5).
    # Which households render parallel sections follows the active profile set. What slice 5
    # changed is the ``runs`` argument: a lineage chain now arrives as one person's history
    # rather than as a live section plus a tombstoned one (``research_runs_for``).
    if len(profiles) > 1:
        profile_note_inputs = {}
        for profile in profiles:
            profile_contexts, profile_subjects = _profile_note_inputs(
                store,
                profile,
                as_of=generated,
            )
            profile_note_inputs[profile.profile_id] = (
                _apply_note_qualifications(
                    profile_contexts,
                    note_qualification_projector,
                ),
                profile_subjects,
            )
        receipt = store.latest_household_projection(household)
        projection = (
            receipt.projection
            if receipt is not None
            else project_household(
                household,
                tuple(
                    ProfileProjectionInput(
                        profile=profile,
                        slots=tuple(
                            store.effective_slots_for_profile(household, profile.person_id)
                        ),
                        underlying_event_keys=_profile_projection_event_keys(
                            store, snapshot, profile
                        ),
                    )
                    for profile in profiles
                ),
            )
        )
        evidence_records = tuple(store.evidence_records_for(household))
        doc = build_profiled_dossier(
            ProfiledDossierInputs(
                profiles=tuple(
                    ProfileDossierInput(
                        profile=profile,
                        # The profile builder defensively filters again, but provide its
                        # canonical slots at the boundary so an in-memory snapshot's
                        # household projection cannot hide a quiet adult's UNKNOWNs.
                        snapshot=snapshot.model_copy(
                            update={
                                "slots": store.effective_slots_for_profile(
                                    household, profile.person_id
                                )
                            }
                        ),
                        runs=tuple(runs),
                        evidence_records=evidence_records,
                        note_contexts=profile_note_inputs[profile.profile_id][0],
                        current_note_subjects=profile_note_inputs[profile.profile_id][1],
                    )
                    for profile in profiles
                ),
                projection=projection,
                connector_sentences=connector_sentences or {},
                household_note_contexts=household_note_contexts,
                current_household_note_subjects=household_note_subjects,
                connections=connections,
                generated_at=generated,
            )
        )
        if evaluation_run_id is not None:
            doc = doc.model_copy(update={"evaluation_run_id": evaluation_run_id})
        if assessment is not None:
            doc = doc.model_copy(update={"assessment": assessment})
        render_id = store.create_draft(doc)
        return doc.model_copy(update={"render_id": render_id})

    person_note_contexts: tuple[NoteContextSet, ...] = ()
    person_note_subjects: tuple[NoteSubject, ...] = ()
    if profiles:
        person_note_contexts, person_note_subjects = _profile_note_inputs(
            store,
            profiles[0],
            as_of=generated,
        )
        person_note_contexts = _apply_note_qualifications(
            person_note_contexts,
            note_qualification_projector,
        )
    note_contexts = (*household_note_contexts, *person_note_contexts)
    current_note_subjects = (*household_note_subjects, *person_note_subjects)
    note_briefing = project_note_briefing(
        note_contexts,
        current_subjects=current_note_subjects,
    )

    short_version: RenderSection | None = None
    # Prose is an enhancement, never a dependency: a task error, a schema failure or an
    # ungrounded sentence costs the section, never the dossier. One retry, then the
    # Phase-2 slot-dump form — and the reason is logged, because a silent degrade is
    # indistinguishable from a feature nobody turned on. Both attempts are separate provider
    # calls and both are attributed, because `generate_short_version` opens the scope itself:
    # a retried call costs real money and dropping its row would understate the run (#186).
    if config is not None and config.dossier_prose_enabled and llm is not None:
        for attempt in range(1, 3):
            try:
                short_version = generate_short_version(
                    snapshot,
                    list(runs),
                    llm,
                    note_briefing=note_briefing,
                )
                break
            except Exception as exc:
                logger.warning(
                    "dossier_prose attempt %d/2 failed for household %s: %s",
                    attempt,
                    household,
                    exc,
                )
                short_version = None
        if short_version is None:
            logger.info("dossier for household %s renders without the short version", household)

    doc = build_dossier(
        DossierInputs(
            snapshot=snapshot,
            score=score,
            assessment=assessment,
            runs=list(runs),
            evidence_records=list(store.evidence_records_for(household)),
            inventory=inventory,
            emphasis=emphasis,
            short_version=short_version,
            note_contexts=note_contexts,
            current_note_subjects=current_note_subjects,
            connector_sentences=connector_sentences or {},
            generated_at=generated,
            connections=connections,
        )
    )
    if evaluation_run_id is not None:
        doc = doc.model_copy(update={"evaluation_run_id": evaluation_run_id})
    render_id = store.create_draft(doc)
    return doc.model_copy(update={"render_id": render_id})


def review_dossier(doc: RenderDoc, *, store: RenderStore, gates: RenderGate) -> GateVerdict:
    """Submit the draft and let the gate decide (Architecture B.13/C.7).

    ``assembler`` does not own verdicts. It moves the row to ``review_pending``, hands the
    document to ``gates``, and obeys: a pass advances to ``review_passed``, a rejection
    returns the row to ``draft`` carrying the gate's named reasons. Nothing surfaces without
    ``review_passed``, and the store enforces that independently of this function.
    """
    if doc.render_id is None:
        raise ValueError("review_dossier needs a doc with a render_id — create the draft first")
    store.transition(doc.render_id, RenderStatus.review_pending, by=ACTOR)
    verdict = gates.review_render(doc)
    gates.persist_render_verdict(store, doc.render_id, verdict)
    return verdict


__all__ = [
    "ACTOR",
    "CAPACITY_COHORT_ORDER_VERSION",
    "DEFAULT_DIGEST_SECTIONS",
    "DIGEST_SECTIONS",
    "DOSSIER_BLOCKS",
    "FAMILY_ORDER",
    "FAMILY_TITLES",
    "GAP_EXHAUSTED",
    "GAP_NO_RESEARCH_YET",
    "GAP_RESEARCH_FOUND_LITTLE",
    "GAP_TRUNCATED",
    "NARRATIVE_WORD_LIMIT",
    "NoteQualificationProjector",
    "NoteBriefingProjection",
    "STATE_GLYPHS",
    "SUPPORTING_EVIDENCE_CATEGORY_LIMIT",
    "SUPPORTING_EVIDENCE_GLYPH",
    "EMPTY_SECTION_MESSAGES",
    "EVIDENCE_BAND_LIMITED",
    "EVIDENCE_BAND_MODERATE",
    "EVIDENCE_BAND_STRONG",
    "EVIDENCE_MODERATE_FLOOR",
    "EVIDENCE_STRONG_FLOOR",
    "EXPLORATION_ROW_SUFFIX",
    "EXPLORATION_SECTION_EXPLANATION",
    "PICTURE_BAND_PARTIAL",
    "PICTURE_BAND_THIN",
    "PICTURE_BAND_WELL_DEVELOPED",
    "PICTURE_PARTIAL_FLOOR",
    "PICTURE_WELL_DEVELOPED_FLOOR",
    "DateRange",
    "CitationRegistry",
    "DigestInputs",
    "DossierInputs",
    "ProfileDossierInput",
    "ProfiledDossierInputs",
    "DossierStore",
    "connections_from_affiliation_paths",
    "household_connections",
    "NotInMVP",
    "LineTrace",
    "RenderCheck",
    "RenderGate",
    "assemble_digest",
    "assemble_dossier",
    "absent_text",
    "block_of",
    "build_coverage_panel",
    "build_dossier",
    "build_profiled_dossier",
    "build_gap_sentences",
    "build_note_briefing_sections",
    "build_supporting_evidence_sections",
    "check_grounding",
    "check_render",
    "connector_sentence_table",
    "confidence_band",
    "dossier_filename",
    "dossier_title",
    "evidence_band",
    "find_contact_details",
    "find_recommended_actions",
    "note_factual_fallback_eligible",
    "opportunity_band",
    "order_capacity_cohort",
    "generate_short_version",
    "picture_band",
    "project_note_briefing",
    "redact_contact_details",
    "readiness_band",
    "render_html",
    "render_markdown",
    "render_pdf",
    "render_prose_prompt",
    "review_dossier",
    "project_fallback",
    "section_named",
    "select",
    "trace_markdown",
]
