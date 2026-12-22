"""The supporting-evidence block — repeatable evidence records, rendered (ADR-0021 §9).

PR #268 gave the system a second retention layer: a claim whose only defect was
``no_open_slot_for_category`` now attaches as an
:class:`~mip_contracts.evidence.EvidenceRecord` instead of being quarantined. Nothing read
those rows, so from the salesperson's side the improvement was invisible. This module is
the read side, and every design choice in it is a constraint ADR-0021 states rather than a
presentation preference:

* **Subordinate by construction.** The block renders *after* the slot evidence body, under
  its own heading that says "non-scoring", led by a sentence that says these records
  resolve nothing and count toward no completeness measure. Epic #260 and issue #259 name
  the failure mode this exists to avoid: display-only evidence still shapes operator
  perception, and a household with a thicker public footprint must not read as a stronger
  household. A per-category cap keeps the block from outgrowing the judgments it sits under
  — and the cap can never drop a contradiction, a qualifier or a correction (see
  :func:`_select`).
* **Never present tense unless the record earned it.** ``temporal_status`` leads every line.
  The mapper writes ``unknown``/``undated``/``contradicted`` and never ``current``, so in
  practice every line today opens by saying its period is not established. That is the
  point: a 2019 directorship reading as today's job is exactly what ADR-0021 §5 refuses.
* **Attribution is stated, not implied.** ``subject_attribution`` is ``other`` on every
  record the mapper writes. The line says so in neutral words rather than letting adjacency
  to the subject's dossier imply personal capacity (ADR-0021 §4, ADR-0020).
* **Contradictions and qualifiers are not netted out.** Records sharing a
  ``proposition_key`` each render, each with their own source, and the line says the
  proposition is contested and how many records contest it. A qualifier renders as its own
  line next to what it qualifies, *and* the record it qualifies says on its own line that
  it is qualified — issue #253 §2.4's "a qualified amount is never rendered unqualified"
  has to hold for a reader who reads one line, not only for one who reads the block.
  Nothing is averaged, and nothing is silently preferred.
* **An amount is stated, never converted.** A financial record (#253) prints whose amount
  it is before the amount itself, renders a band as a band and an open band as a floor,
  says "no amount stated by the source" rather than going blank, and prints a share count
  as a quantity that is explicitly not a valuation.
* **A degree is what a source said, with its anchor and without an adjective.** An
  education record (#256) prints the institution and program as the sources word them, a
  graduation year as a graduation year rather than as a span, an estimated span with the
  word "estimated" ahead of it, and the identity anchor that tied the schooling to this
  person. It prints no date clause at all when the source gave none: a subject with no
  sourceable education is UNKNOWN, and must never read as weaker than one with a published
  bio (§5.1; #259's framing rule).
* **Not prose.** Every line here is a :class:`~mip_contracts.render.RenderLine` with a URL
  and a date, built deterministically from record fields. No ``GroundedSentence`` of kind
  ``claim`` is produced, so nothing in this block enters the prose grounding layers, and a
  prose-off dossier degrades exactly as it does today.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date

from mip_contracts.conflict_projection import proposition_group_sizes
from mip_contracts.education import EducationRecordDetail
from mip_contracts.education_projection import attendance_phrase, degree_phrase
from mip_contracts.enums import ClaimCategory, SentenceKind
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceResolutionState,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from mip_contracts.financial import FinancialRecordDetail
from mip_contracts.financial_projection import amount_phrase
from mip_contracts.ids import EvidenceRecordId, RunId
from mip_contracts.notes import (
    NoteContext,
    NoteContextSet,
    NoteLifecycle,
    NoteQualificationState,
    NoteRenderContext,
    NoteRenderOmissionReason,
    NoteSubject,
    NoteSupportState,
    render_context,
)
from mip_contracts.regional import RegionalTieDetail
from mip_contracts.regional_projection import active_records
from mip_contracts.render import GroundedSentence, RenderLine, RenderSection
from mip_contracts.role_projection import ESTABLISHED_CURRENT_DAYS, as_of_note
from mip_contracts.roles import DateBasis, RoleRecordDetail

#: The block name. ``supporting_evidence:<category>`` sections hang off it, mirroring the
#: ``evidence:<family>`` idiom — with the record's own ``category`` as the key, because
#: household + category is the attachment key ADR-0021 §1 gives this layer. A signal family
#: is a property of a *slot*, and inferring one here would be the first step back toward
#: treating a record as a small slot.
BLOCK = "supporting_evidence"

#: Deliberately not a :data:`~mip_assembler.dossier.STATE_GLYPHS` value. A record has no
#: slot state, and borrowing ``·`` (UNKNOWN) or ``✓`` (CONFIRMED) would say it has one.
#: It is also deliberately a character the PDF path's base font can draw: the HTML/PDF
#: renderers are projections of this same document, and a glyph that renders as a tofu box
#: in one of the three formats breaks claim-set parity for no gain.
GLYPH = "»"

#: Rendered per category. Records that carry a contested proposition, a qualifier or a
#: correction are exempt (:func:`_select`), so proportionality can never cost a
#: contradiction its visibility.
CATEGORY_LIMIT = 5

CATEGORY_TITLES: dict[ClaimCategory, str] = {
    ClaimCategory.career: "Career",
    ClaimCategory.capacity: "Capacity",
    ClaimCategory.regional: "Regional",
    ClaimCategory.affiliation: "Affiliation",
    ClaimCategory.life_stage: "Life stage",
    ClaimCategory.family: "Family",
    ClaimCategory.public_profile: "Public profile",
    ClaimCategory.education: "Education",
    ClaimCategory.sourced_staff_note: "Attributed staff notes",
}

#: Category order in the block. The enum's declaration order, so there is one place for it.
CATEGORY_ORDER: tuple[ClaimCategory, ...] = tuple(ClaimCategory)

#: How a record's temporal status opens its line. None of these is a present-tense
#: assertion except ``current``, which no producer writes today (ADR-0021 §5).
TEMPORAL_PHRASES: dict[EvidenceTemporalStatus, str] = {
    EvidenceTemporalStatus.current: "Recorded as current",
    EvidenceTemporalStatus.historical: "Historical record",
    EvidenceTemporalStatus.future_announced: "Announced, not yet in effect",
    EvidenceTemporalStatus.undated: "Undated source, period not established",
    EvidenceTemporalStatus.contradicted: "Contradicted by another source",
    EvidenceTemporalStatus.unknown: "Period not established",
}

#: Whose evidence this is, in words that never imply the subject's personal capacity for
#: anything outside ``primary_person``/``household`` (ADR-0021 §4).
ATTRIBUTION_PHRASES: dict[EvidenceSubjectAttribution, str] = {
    EvidenceSubjectAttribution.primary_person: "attributed to the subject",
    EvidenceSubjectAttribution.household: "attributed to the household",
    EvidenceSubjectAttribution.spouse: "attributed to a spouse, not to the subject personally",
    EvidenceSubjectAttribution.parent: "attributed to a parent, not to the subject personally",
    EvidenceSubjectAttribution.adult_child: (
        "attributed to an adult child, not to the subject personally"
    ),
    EvidenceSubjectAttribution.firm: "attributed to a firm, not to the subject personally",
    EvidenceSubjectAttribution.fund: "attributed to a fund, not to the subject personally",
    EvidenceSubjectAttribution.foundation: (
        "attributed to a foundation, not to the subject personally"
    ),
    EvidenceSubjectAttribution.other: (
        "attribution not established, and not read as the subject personally"
    ),
}

#: How a non-assertion record announces itself.
KIND_PREFIXES: dict[EvidenceRecordKind, str] = {
    EvidenceRecordKind.qualifier: "Qualifier",
    EvidenceRecordKind.correction: "Correction",
}

#: Rendered in place of a date when the record's source carried none — the same word the
#: slot evidence body uses, so one vocabulary covers both (``dossier.UNDATED``).
UNDATED = "undated"

# Note rows share the existing non-scoring line path but have source-stated partial time,
# rather than a research record's temporal status.  The grounding walk recognizes this
# exact prefix and therefore cannot accept an unframed staff assertion.
NOTE_TEMPORAL_PREFIX = "Source-stated time"
NOTE_BRIEFING_LIMIT = 8
NOTE_DIRECT_QUALIFIED_PROVENANCE = "staff_note:qualified_current_projection"


@dataclass(frozen=True)
class NoteBriefingOmission:
    """Bounded accounting for note rows that must not be asserted in the briefing."""

    subject: NoteSubject
    reason: NoteRenderOmissionReason
    count: int
    history_ref: str


@dataclass(frozen=True)
class NoteBriefingProjection:
    """Assembler-owned grouping over the public ``NoteRenderContext`` handoff."""

    notes: tuple[NoteRenderContext, ...] = ()
    omissions: tuple[NoteBriefingOmission, ...] = ()


def _note_history_ref(subject: NoteSubject) -> str:
    person = str(subject.person_id) if subject.person_id is not None else "household"
    profile = (
        str(subject.effective_profile_id)
        if subject.effective_profile_id is not None
        else "household"
    )
    return (
        f"note-history:{subject.household_id}:{subject.kind.value}:{person}:"
        f"{profile}:owner-v{subject.effective_owner_version}"
    )


def project_note_briefing(
    contexts: Sequence[NoteContextSet],
    *,
    current_subjects: Sequence[NoteSubject],
    max_items_per_subject: int = NOTE_BRIEFING_LIMIT,
) -> NoteBriefingProjection:
    """Select current note rows while retaining visible omission and owner history links."""

    if max_items_per_subject < 0:
        raise ValueError("note briefing max_items_per_subject must be non-negative")
    current = set(current_subjects)
    if len(current) != len(current_subjects):
        raise ValueError("current note subjects must be unique")
    rendered: list[NoteRenderContext] = []
    omissions: list[NoteBriefingOmission] = []
    seen_note_ids: set[str] = set()

    for context_set in sorted(
        contexts,
        key=lambda row: (
            str(row.subject.household_id),
            row.subject.kind.value,
            str(row.subject.person_id or ""),
            row.subject.effective_owner_version,
        ),
    ):
        note_ids = {row.note.note_id for row in context_set.notes}
        duplicate_ids = seen_note_ids & note_ids
        if duplicate_ids:
            raise ValueError(f"note briefing repeats note revisions: {sorted(duplicate_ids)}")
        seen_note_ids.update(note_ids)
        history_ref = _note_history_ref(context_set.subject)
        if context_set.subject not in current:
            if context_set.notes:
                omissions.append(
                    NoteBriefingOmission(
                        subject=context_set.subject,
                        reason=NoteRenderOmissionReason.old_owner,
                        count=len(context_set.notes),
                        history_ref=history_ref,
                    )
                )
            continue

        ordered = sorted(
            context_set.notes,
            key=lambda row: (row.note.recorded_at, row.note.note_id),
            reverse=True,
        )
        by_id = {row.note.note_id: row for row in ordered}
        neighbours = {note_id: set[str]() for note_id in by_id}
        for row in ordered:
            target_id = row.note.qualifies_note_id
            if target_id is not None and target_id in by_id:
                neighbours[row.note.note_id].add(target_id)
                neighbours[target_id].add(row.note.note_id)

        components: list[list[NoteContext]] = []
        unseen = set(by_id)
        while unseen:
            seed = min(unseen)
            pending = [seed]
            component_ids: set[str] = set()
            while pending:
                note_id = pending.pop()
                if note_id in component_ids:
                    continue
                component_ids.add(note_id)
                pending.extend(neighbours[note_id] - component_ids)
            unseen -= component_ids
            components.append(
                sorted(
                    (by_id[note_id] for note_id in component_ids),
                    key=lambda row: (row.note.recorded_at, row.note.note_id),
                    reverse=True,
                )
            )
        components.sort(
            key=lambda group: max((row.note.recorded_at, row.note.note_id) for row in group),
            reverse=True,
        )

        selected_count = 0
        bounded_count = 0
        material_count = 0
        for group in components:
            linked = len(group) > 1
            if selected_count + len(group) > max_items_per_subject:
                if linked:
                    material_count += len(group)
                else:
                    bounded_count += 1
                continue
            reverse_qualifiers: dict[str, list[str]] = {}
            for row in group:
                target_id = row.note.qualifies_note_id
                if target_id is not None and target_id in by_id:
                    reverse_qualifiers.setdefault(target_id, []).append(row.note.note_id)
            for row in group:
                projected = render_context(
                    row,
                    history_ref=history_ref,
                    qualified_by_note_ids=tuple(
                        sorted(set(reverse_qualifiers.get(row.note.note_id, ())))
                    ),
                )
                if projected is not None:  # only possible for legacy callers without a link
                    rendered.append(projected)
            selected_count += len(group)
        if material_count:
            omissions.append(
                NoteBriefingOmission(
                    subject=context_set.subject,
                    reason=NoteRenderOmissionReason.material_qualifier_would_be_lost,
                    count=material_count,
                    history_ref=history_ref,
                )
            )
        if bounded_count:
            omissions.append(
                NoteBriefingOmission(
                    subject=context_set.subject,
                    reason=NoteRenderOmissionReason.selection_bound,
                    count=bounded_count,
                    history_ref=history_ref,
                )
            )
    return NoteBriefingProjection(notes=tuple(rendered), omissions=tuple(omissions))


_MARKDOWN_CONTROL = re.compile(r"([\\`*_\[\]<>#|])")


def _escaped_note_text(value: str) -> str:
    """Keep one source string on one Markdown line; Jinja escapes it again for HTML."""

    one_line = " ".join(value.split())
    return _MARKDOWN_CONTROL.sub(r"\\\1", one_line)


def _note_source_url(note: NoteRenderContext) -> str:
    """Use an inert audit identity in output while the typed handoff retains the raw ref."""

    # ``source_ref`` may name a run-local vault path. ``note_id`` already binds the source
    # namespace, source record, owner, and raw-content checksum, so it is the stable public
    # citation identity across deterministic replays in different working directories.
    digest = note.note_id.removeprefix("note-")
    return f"vault://note-source/{digest}"


def _note_time(note: NoteRenderContext) -> tuple[str, str]:
    asserted = note.asserted_at or "unknown"
    asserted_precision = note.asserted_precision.value
    observed = note.observed_at or "unknown"
    observed_precision = (
        note.observed_precision.value if note.observed_precision is not None else "unknown"
    )
    text = (
        f"{NOTE_TEMPORAL_PREFIX}: asserted={asserted} ({asserted_precision} precision); "
        f"observed={observed} ({observed_precision} precision)"
    )
    return text, note.asserted_at or UNDATED


def _note_provenance(note: NoteRenderContext) -> str:
    directly_qualified = (
        note.current_owner
        and note.status is NoteLifecycle.active
        and note.statement is not None
        and note.support_state is not NoteSupportState.hearsay
        and note.raises_coverage
    )
    if directly_qualified:
        return NOTE_DIRECT_QUALIFIED_PROVENANCE
    return (
        f"staff_note:context_only:{note.support_state.value}:"
        f"{note.status.value}:{note.qualification_reason.value}"
    )


def note_factual_fallback_eligible(note: NoteRenderContext) -> bool:
    """Public #619 projection rule over a freshly S3-verified typed context.

    This result is not durable authorization. #619 must re-read effective note history and
    run the injected S3 verifier for the fallback being built; a historical render context
    may outlive a withdrawal or adoption rollback.
    """

    return (
        note.current_owner
        and note.status is NoteLifecycle.active
        and note.statement is not None
        and note.support_state is not NoteSupportState.hearsay
        and note.raises_coverage
        and note.qualification_state is NoteQualificationState.qualified
        and bool(
            note.source_ref
            and note.evidence_ids
            and note.underlying_event_key
            and note.measurement_ref
            and note.acceptance_decision_ref
        )
    )


def _note_line(note: NoteRenderContext) -> RenderLine:
    temporal, source_date = _note_time(note)
    owner = (
        f"person {note.person_id}"
        if note.person_id is not None
        else f"household {note.household_id or 'unknown'}"
    )
    parts = [
        temporal,
        f"owner={_escaped_note_text(owner)}",
        f"author={_escaped_note_text(note.author_display)} ({note.author_state.value})",
        f"source={note.source_kind.value}",
        f"kind={note.context_kind.value}",
        f"support={note.support_state.value}",
        f"lifecycle={note.status.value}",
    ]
    if note.promise_status is not None:
        parts.append(f"promise={note.promise_status.value}")
    if note.predecessor_note_id is not None:
        parts.append(f"corrects={note.predecessor_note_id}")
    if note.correction_reason is not None:
        parts.append(f"correction reason={_escaped_note_text(note.correction_reason)}")
    if note.qualifies_note_id is not None:
        parts.append(f"qualifies={note.qualifies_note_id}")
    if note.qualified_by_note_ids:
        parts.append(f"qualified by={','.join(note.qualified_by_note_ids)}")
    if note.statement is not None:
        parts.append(_escaped_note_text(note.statement))
    else:
        assert note.omission_reason is not None and note.history_ref is not None
        parts.append(
            "statement omitted="
            f"{note.omission_reason.value}; history={_escaped_note_text(note.history_ref)}"
        )
    if note.raises_coverage:
        parts.append(
            "qualified descriptive measurement; coverage is resolved by the fact/gap ledger"
        )
    else:
        parts.append("context only; raises no verified coverage")
    note_author = f"{note.author_display} ({note.author_state.value})"
    statement_text = (
        _escaped_note_text(note.statement)
        if note.statement is not None
        else f"Statement omitted ({note.omission_reason.value.replace('_', ' ')}); history retained in the audit."
    )
    note_owner = (
        "For this person"
        if note.person_id is not None
        else "For this household"
        if note.household_id is not None
        else "For the recorded subject"
    )
    timing_display = temporal.removeprefix(f"{NOTE_TEMPORAL_PREFIX}: ")
    timing_display = timing_display.replace("asserted=", "Asserted ").replace(
        "observed=", "observed "
    )
    states: list[str] = [
        note.context_kind.value.replace("_", " ").strip().capitalize(),
        (
            "Hearsay"
            if note.support_state.value == "hearsay"
            else "Source-supported"
            if note.support_state.value == "verified"
            else "Attributed assertion"
        ),
    ]
    if note.status.value != "active":
        states.append(note.status.value.replace("_", " ").strip().capitalize())
    if note.promise_status is not None:
        states.append("Promise " + note.promise_status.value.replace("_", " "))
    if (
        note.predecessor_note_id is not None
        or note.qualifies_note_id is not None
        or note.qualified_by_note_ids
    ):
        states.append("Related revision retained in the audit")
    if note.correction_reason is not None:
        states.append("Correction: " + note.correction_reason)
    return RenderLine(
        slot=f"{BLOCK}:{ClaimCategory.sourced_staff_note.value}:{note.note_id}",
        state_glyph=GLYPH,
        text=" · ".join(parts),
        source_url=_note_source_url(note),
        source_title=f"Staff note — {note.author_display}",
        source_date=source_date,
        source_event_id=note.underlying_event_key,
        provenance=_note_provenance(note),
        non_scoring_evidence=True,
        note_author=note_author,
        note_text=statement_text,
        note_support=note.support_state.value,
        note_owner=note_owner,
        note_source=note.source_kind.value.replace("_", " ").strip().capitalize(),
        note_timing=timing_display,
        note_states=tuple(states),
    )


def _omission_line(omission: NoteBriefingOmission) -> RenderLine:
    owner = (
        f"person {omission.subject.person_id}"
        if omission.subject.person_id is not None
        else f"household {omission.subject.household_id}"
    )
    owner_display = (
        "For this person" if omission.subject.person_id is not None else "For this household"
    )
    history = _escaped_note_text(omission.history_ref)
    omission_text = (
        f"{omission.count} note(s) omitted ({omission.reason.value.replace('_', ' ')}); "
        "history retained in the audit."
    )
    return RenderLine(
        slot=f"{BLOCK}:{ClaimCategory.sourced_staff_note.value}:omission",
        state_glyph=GLYPH,
        text=(
            f"{NOTE_TEMPORAL_PREFIX}: not projected · owner={_escaped_note_text(owner)} · "
            f"{omission.count} note(s) omitted={omission.reason.value}; history={history} · "
            "context only; raises no verified coverage"
        ),
        source_url=(
            "vault://note-history/"
            + hashlib.sha256(omission.history_ref.encode("utf-8")).hexdigest()
        ),
        source_title="Staff note history",
        source_date=UNDATED,
        provenance=f"staff_note:context_only:omitted:{omission.reason.value}",
        non_scoring_evidence=True,
        note_text=omission_text,
        note_owner=owner_display,
        note_timing="not projected",
        note_states=("Context only",),
    )


def build_note_briefing_sections(projection: NoteBriefingProjection) -> list[RenderSection]:
    """Render attributed notes through the existing non-scoring dossier line path."""

    rows = [*(_note_line(note) for note in projection.notes)]
    rows.extend(_omission_line(omission) for omission in projection.omissions)
    if not rows:
        return []
    return [
        RenderSection(
            name=BLOCK,
            sentences=[
                GroundedSentence(
                    text=(
                        "Attributed staff notes are source-bound context. Bare assertions "
                        "resolve no slot, carry no score, and raise no verified coverage."
                    ),
                    kind=SentenceKind.boilerplate,
                )
            ],
        ),
        RenderSection(
            name=f"{BLOCK}:{ClaimCategory.sourced_staff_note.value}",
            rows=rows,
            sources=list(dict.fromkeys(row.source_url for row in rows if row.source_url)),
        ),
    ]


def lede(record_count: int, category_count: int, *, includes_retrieval: bool = False) -> str:
    """The sentence that keeps the block proportional (epic #260, issue #259).

    It states the count, and then states what the count is *not*: no slot, no score, no
    completeness. Without it, a long block reads as a strong household — which is the exact
    bias #259 exists to prevent, arriving through presentation rather than through scoring.
    """
    records = "record" if record_count == 1 else "records"
    categories = "category" if category_count == 1 else "categories"
    retention = (
        "These include retrieval observations retained after identity confirmation."
        if includes_retrieval
        else "These are sourced observations that no open slot could take."
    )
    return (
        f"{record_count} retained research {records} in {category_count} {categories}. "
        f"{retention} They resolve no slot, "
        "carry no score, and count toward no completeness measure — a thicker public "
        "footprint here does not make this household stronger, and the slot judgments above "
        "remain the only graded content in this dossier."
    )


def truncation_note(shown: int, total: int) -> str:
    return (
        f"{shown} of {total} retained records shown for this category; the remainder are "
        "held in the record store, are equally non-scoring, and were not selected over any "
        "contested, qualifying or correcting record."
    )


def _interval(record: EvidenceRecord) -> str:
    """Only what the source actually stated. An absent interval stays absent (ADR-0021 §5)."""
    if record.effective_from and record.effective_to:
        return f"covers {record.effective_from.isoformat()} to {record.effective_to.isoformat()}"
    if record.effective_from:
        return f"from {record.effective_from.isoformat()}"
    if record.effective_to:
        return f"until {record.effective_to.isoformat()}"
    return ""


def _conflict_segments(record: EvidenceRecord, group_sizes: dict[str, int]) -> list[str]:
    """The contradiction, qualifier and supersession semantics of issue #258, kept visible.

    A contested proposition says so on every record that contests it, and says how many.
    Netting the group down to a preferred reading is what ADR-0021 §6 refuses: an
    unresolved contradiction that renders as one confident line is a false certainty the
    reader has no way to detect.
    """
    out: list[str] = []
    key = record.proposition_key
    if key is not None and group_sizes.get(key, 0) > 1:
        out.append(f"contested: {group_sizes[key]} records under one proposition")
        if record.disputed_field:
            out.append(f"disputed field: {record.disputed_field}")
    if record.supersedes_record_id is not None:
        out.append("supersedes an earlier record")
    if record.resolution_state is not EvidenceResolutionState.unresolved:
        segment = f"resolution: {record.resolution_state.value} — {record.resolution_rationale}"
        if record.resolved_by_human:
            segment += f" (decided by {record.resolved_by_human})"
        out.append(segment)
    elif key is not None and group_sizes.get(key, 0) > 1:
        out.append("resolution: unresolved")
    return out


def _financial_segments(detail: FinancialRecordDetail, qualified: bool) -> list[str]:
    """How a financial record states its amount and its uncertainty (#253 §7).

    Four things, in this order, and each one is a rail rather than a layout choice:

    * **whose amount it is, before the amount.** ``amount_kind`` is printed as its own
      clause because the record's ``subject_attribution`` — already printed above — answers
      a different question, and a reader who conflates them is one step from reading a
      fund's close as a person's money (#253 §2.2);
    * **the amount exactly as stated.** :func:`~mip_contracts.financial_projection.amount_phrase`
      renders a band as a band, an open band as a floor or a ceiling, and an undisclosed
      figure as "no amount stated" rather than as blank — a blank reads as an oversight,
      and "the source did not say" is information;
    * **a qualified amount says it is qualified.** ``_order`` already prints the qualifier
      on the next line and ``_is_protected`` already stops the cap dropping either, but a
      reader skimming one line must not take the figure as unqualified (#253 §2.4);
    * **the personal bridge, only when a source stated it.** Silence is the default and it
      is never phrased as an absence of capacity: an unbridged figure says whose amount it
      is and stops, which is FR8's "unknown never becomes negative".
    """
    kind = detail.amount_kind.value if detail.amount_kind else "unattributed"
    segments = [
        f"{detail.subtype.value.replace('_', ' ')} — {detail.entity_name}",
        f"{kind} amount: {amount_phrase(detail)}",
    ]
    if qualified:
        segments.append("qualified by a further record below; not to be read on its own")
    if detail.personal_bridge_supported:
        segments.append("the source states this person's own interest in the amount")
    return segments


def _role_segments(detail: RoleRecordDetail) -> list[str]:
    """The domain shape of a role record, stated rather than left in the sentence (#252).

    Two segments and no more. The subtype and organization say *what kind of relationship
    this is with whom*, which is what the singleton ``exec_or_founder_role`` slot could
    never hold for more than one role at a time. A derived interval is labelled as derived
    and printed separately from the record's own stated interval, because the record
    carries no ``effective_from`` for a derivation — a reader must be able to tell a
    source's words from an inference drawn out of them (#252 §2.1).
    """
    role = detail.subtype.value.replace("_", " ")
    if detail.role_title:
        role = f"{role}: {detail.role_title}"
    segments = [f"{role} — {detail.organization_name}"]
    if detail.date_basis is DateBasis.derived and detail.has_interval:
        bounds = " to ".join(
            value.isoformat() for value in (detail.start_date, detail.end_date) if value is not None
        )
        segments.append(f"interval {bounds} derived from the source, not stated by it")
    return segments


def _regional_segments(detail: RegionalTieDetail) -> list[str]:
    """The domain shape of a regional tie (#254 §2.2).

    **The municipality is the location of a regional tie.** A regional record carries a
    region label and a parcel identifier, not a situs address — the address, where a deed
    supplies one, lives on the deed row (ADR-0029, issue #589) and is rendered from there;
    the parcel identifier is the one further identifier a public roll gives (spec §2.2).

    Two qualifications are printed rather than implied. An **out-of-region** tie says so:
    the corpus contains an out-of-state company and a lakeside cabin, and adjacency to a
    Highlands dossier is exactly how one of those starts reading as a Highlands tie. And a
    tie's **basis** is printed, because "the assessment roll lists him" and "a magazine
    called it his retreat" are different kinds of knowing, and the second one says nothing
    about title (Ground Rules 5 and 6).
    """
    place = detail.region_label if detail.in_target_region else f"{detail.region_label}, "
    if not detail.in_target_region:
        place += "outside the target region"
    segments = [f"{detail.subtype.value.replace('_', ' ')} — {place}"]
    if detail.parcel_identifier:
        segments.append(f"parcel {detail.parcel_identifier}")
    segments.append(f"basis: {detail.tie_basis.value.replace('_', ' ')}")
    if detail.ownership_named_holders:
        segments.append(f"instrument names: {', '.join(detail.ownership_named_holders)}")
    if detail.as_of_date:
        segments.append(f"as of {detail.as_of_date.isoformat()}")
    return segments


def _education_segments(detail: EducationRecordDetail) -> list[str]:
    """The domain shape of an education record (#256 §5.1).

    Three segments and no more, and each one is a refusal as much as a statement:

    * **the schooling, worded as the sources word it.** Institution, division and program,
      with no adjective attached: nothing here calls a school selective or a degree
      advanced, because school prestige must never become a value or capacity proxy and the
      cheapest way for it to do so is an adjective in a render (Ground Rule 8);
    * **the dates, only as the source gave them, and an estimate saying it is one.**
      :func:`~mip_contracts.education_projection.attendance_phrase` prints a graduation year
      as a graduation year and a projected span with the word "estimated" ahead of the
      years, so a reader who reads one clause still knows which they have (Ground Rule 4);
    * **what tied the schooling to this person.** The identity anchor is printed rather than
      assumed, because an education line that names a school and no anchor is exactly the
      alumni-list match §3.2 refuses, and a reader has no other way to tell one from a
      properly anchored record.

    A record with no dates prints no date clause at all. "Dates not established" would make
    an ordinary firm bio read as a deficient one, which is the framing rule §5.1 names as
    this issue's most likely way of doing harm.
    """
    segments = [degree_phrase(detail)]
    dates = attendance_phrase(detail)
    if dates:
        segments.append(dates)
    anchor = detail.identity_anchor
    segments.append(f"identity anchored on {anchor.kind.value.replace('_', ' ')}: {anchor.value}")
    return segments


def _domain_segments(record: EvidenceRecord, qualified: bool = False) -> list[str]:
    """Dispatch on the payload the record actually carries.

    ``detail`` is a union and it grows one member per domain issue, so a reader that
    assumed a single shape would break on the next one. It is written as an explicit
    dispatch rather than a duck-typed attribute walk because a missing branch should be a
    type error at review time, not a blank line in a delivered dossier.

    ``qualified`` is only meaningful to the financial branch: issue #253 §2.4 requires a
    qualified *amount* to say so on its own line, and a role, a regional tie or a degree has
    no figure for a qualifier to constrain.
    """
    detail = record.detail
    if isinstance(detail, RoleRecordDetail):
        return _role_segments(detail)
    if isinstance(detail, FinancialRecordDetail):
        return _financial_segments(detail, qualified)
    if isinstance(detail, RegionalTieDetail):
        return _regional_segments(detail)
    if isinstance(detail, EducationRecordDetail):
        return _education_segments(detail)
    return []


def _staleness_segments(record: EvidenceRecord, as_of: date | None) -> list[str]:
    """the operator's 2026-08-14 staleness ruling, applied at render time only.

    Nothing is edited and nothing decays negative: a ``current`` record that has outlived
    the ADR-0017 refresh window keeps its stored status and gains an explicit as-of frame,
    so "he is the CIO" becomes "stated as current as of <date>". A caller with no clock
    passes ``None`` and gets exactly the pre-#252 line.
    """
    if as_of is None:
        return []
    note = as_of_note(record, as_of=as_of, refresh_days=ESTABLISHED_CURRENT_DAYS)
    return [note] if note else []


def line_text(
    record: EvidenceRecord,
    group_sizes: dict[str, int],
    as_of: date | None = None,
    qualified: frozenset[EvidenceRecordId] = frozenset(),
) -> str:
    """``[kind ·] temporal · attribution · claim [· domain] [· interval] [· conflict…]``.

    Temporal framing leads, attribution follows, and the claim itself comes third —
    deliberately, so the two qualifications a reader must carry are read before the
    sentence they qualify rather than after it.

    ``qualified`` is the set of record ids some qualifier constrains. Passing it is what
    keeps issue #253 §2.4's rule — a qualified amount is never rendered unqualified — true
    of a single line read on its own, and omitting it renders exactly the pre-#253 line.
    """
    parts: list[str] = []
    prefix = KIND_PREFIXES.get(record.record_kind)
    if prefix is not None:
        parts.append(prefix)
    parts.append(TEMPORAL_PHRASES[record.temporal_status])
    parts.extend(_staleness_segments(record, as_of))
    parts.append(ATTRIBUTION_PHRASES[record.subject_attribution])
    parts.append(record.claim.strip())
    parts.extend(_domain_segments(record, record.record_id in qualified))
    interval = _interval(record)
    if interval:
        parts.append(interval)
    parts.extend(_conflict_segments(record, group_sizes))
    return " · ".join(parts)


def _source_date(record: EvidenceRecord) -> str:
    return record.source_date.isoformat() if record.source_date else UNDATED


def _provenance(record: EvidenceRecord, provenance_by_run: dict[RunId, str]) -> str:
    """Research provenance, always.

    Every record in this layer came out of a research pass, so every line here is a
    research-derived line and the render gate's existing FR6/FR7 rule — a research line
    carries a URL *and* a date, both — applies to it unchanged. That is why the gate needed
    no new source-and-date assertion.
    """
    return provenance_by_run.get(record.run_id, "research")


def _row(
    record: EvidenceRecord,
    group_sizes: dict[str, int],
    provenance_by_run: dict[RunId, str],
    as_of: date | None,
    qualified: frozenset[EvidenceRecordId] = frozenset(),
) -> RenderLine:
    return RenderLine(
        # Namespaced, and therefore not a slot name: no canonical slot contains a colon.
        # This keeps the row out of `RenderContext.evidence_text`, so a record can never
        # become the corpus that grounds a prose sentence about a slot.
        slot=f"{BLOCK}:{record.category.value}",
        state_glyph=GLYPH,
        text=line_text(record, group_sizes, as_of, qualified),
        source_url=record.source_url,
        source_date=_source_date(record),
        provenance=_provenance(record, provenance_by_run),
        non_scoring_evidence=True,
    )


def _is_protected(
    record: EvidenceRecord,
    group_sizes: dict[str, int],
    qualified: frozenset[EvidenceRecordId],
) -> bool:
    """A record the per-category cap may never drop.

    Proportionality is about volume, not about hiding conflict. A contested record, a
    qualifier, a correction or a contradicted claim is exactly the material that would be
    most damaging to omit, so the cap steps around it (issue #258). So is a record some
    qualifier constrains: dropping it would leave the qualifier printed against nothing,
    which is the free-floating qualifier the contract refuses to let anyone construct.
    """
    if record.record_kind is not EvidenceRecordKind.assertion:
        return True
    if record.temporal_status is EvidenceTemporalStatus.contradicted:
        return True
    if record.record_id in qualified:
        return True
    key = record.proposition_key
    return key is not None and group_sizes.get(key, 0) > 1


def _sort_key(record: EvidenceRecord) -> tuple[int, str, date, str]:
    """Deterministic and reproducible: same records in, same document out.

    Contested records sort first so that, when the cap bites, the material the reader most
    needs is also the material at the top of the block.
    """
    return (
        0 if record.proposition_key else 1,
        record.proposition_key or "",
        record.source_date or date.min,
        str(record.record_id),
    )


def _order(records: Sequence[EvidenceRecord]) -> list[EvidenceRecord]:
    """Sorted, with each qualifier pulled up to sit beside the record it constrains.

    A qualifier that travels alone reads as an independent proposition — the contract
    refuses to construct one, and the render must not manufacture the same effect by
    printing it three lines away from its referent (ADR-0021 §6).
    """
    ordered = sorted(records, key=_sort_key)
    qualifiers: dict[EvidenceRecordId, list[EvidenceRecord]] = {}
    for record in ordered:
        if record.record_kind is EvidenceRecordKind.qualifier and record.qualifies_record_id:
            qualifiers.setdefault(record.qualifies_record_id, []).append(record)
    attached = {record.record_id for group in qualifiers.values() for record in group}

    out: list[EvidenceRecord] = []
    for record in ordered:
        if record.record_id in attached:
            continue
        out.append(record)
        out.extend(qualifiers.pop(record.record_id, ()))
    # Qualifiers whose referent is not in this category still render — orphaned in layout,
    # never dropped.
    for group in qualifiers.values():
        out.extend(group)
    return out


def _select(
    records: Sequence[EvidenceRecord],
    group_sizes: dict[str, int],
    qualified: frozenset[EvidenceRecordId],
) -> tuple[list[EvidenceRecord], int]:
    """Apply the per-category cap. Returns the kept records and the total considered."""
    kept: list[EvidenceRecord] = []
    plain = 0
    for record in records:
        if _is_protected(record, group_sizes, qualified):
            kept.append(record)
            continue
        if plain < CATEGORY_LIMIT:
            plain += 1
            kept.append(record)
    return kept, len(records)


def group_sizes_for(records: Iterable[EvidenceRecord]) -> dict[str, int]:
    """How many records contest each proposition, counted across the whole household.

    Household-wide rather than per-category, because a contradiction does not stop being one
    when its two records land under different categories.

    Delegated to :mod:`mip_contracts.conflict_projection`, which the Workbench's conflict-set
    surface projects from as well: "these records contest each other" must mean one thing in
    the dossier and in the review surface, and two copies of the counting loop is how it
    would come to mean two.
    """
    return proposition_group_sizes(records)


def build_sections(
    records: Sequence[EvidenceRecord],
    provenance_by_run: dict[RunId, str],
    as_of: date | None = None,
) -> list[RenderSection]:
    """The block, or nothing at all.

    A household with no retained records gets **no sections**, which is what makes the
    empty-state dossier byte-identical to the one this slice replaces.

    ``as_of`` is the day the dossier speaks from, and it is used for one thing: deciding
    whether a ``current`` record has outlived its ADR-0017 window and owes the reader an
    as-of frame. Omitting it renders exactly the pre-#252 line for every record.

    A record another record **supersedes** is dropped before anything else, including
    before the per-category cap's protections: ADR-0020 §6.3 and ADR-0021 §6 both say a
    superseded record "immediately stops feeding renders … while retaining tombstoned
    provenance", and a superseded holding that survived because it happened to be contested
    would be the render saying something the store already retracted. Nothing is edited and
    nothing is deleted — the record is still in the store with its source and its date, and
    the only thing it loses is the page. No producer writes a supersession today, so this
    changes not one byte of any dossier the system currently renders (issue #254 §4).
    """
    if not records:
        return []

    records = active_records(records)
    if not records:  # pragma: no cover - a set cannot supersede all of itself
        return []

    group_sizes = group_sizes_for(records)
    qualified = frozenset(
        record.qualifies_record_id for record in records if record.qualifies_record_id
    )
    by_category: dict[ClaimCategory, list[EvidenceRecord]] = {}
    for record in records:
        by_category.setdefault(record.category, []).append(record)

    sections: list[RenderSection] = []
    for category in CATEGORY_ORDER:
        in_category = by_category.get(category)
        if not in_category:
            continue
        kept, total = _select(_order(in_category), group_sizes, qualified)
        sentences = (
            [
                GroundedSentence(
                    text=truncation_note(len(kept), total),
                    # Not a claim: it says nothing about the household, only about how much
                    # of the record store this page chose to print.
                    kind=SentenceKind.boilerplate,
                )
            ]
            if len(kept) < total
            else []
        )
        sections.append(
            RenderSection(
                name=f"{BLOCK}:{category.value}",
                rows=[
                    _row(record, group_sizes, provenance_by_run, as_of, qualified)
                    for record in kept
                ],
                sentences=sentences,
                sources=list(dict.fromkeys(record.source_url for record in kept)),
            )
        )

    if not sections:  # pragma: no cover - every record carries a category
        return []

    shown = sum(len(section.rows) for section in sections)
    header = RenderSection(
        name=BLOCK,
        sentences=[
            GroundedSentence(
                text=lede(
                    shown,
                    len(sections),
                    includes_retrieval=any(
                        record.attachment_reason == "retrieval_supporting_evidence"
                        for record in records
                    ),
                ),
                kind=SentenceKind.boilerplate,
            )
        ],
    )
    return [header, *sections]


def category_title(section_name: str) -> str:
    return CATEGORY_TITLES[ClaimCategory(section_name.split(":", 1)[1])]


__all__ = [
    "ATTRIBUTION_PHRASES",
    "BLOCK",
    "CATEGORY_LIMIT",
    "CATEGORY_ORDER",
    "CATEGORY_TITLES",
    "GLYPH",
    "KIND_PREFIXES",
    "NOTE_BRIEFING_LIMIT",
    "NOTE_DIRECT_QUALIFIED_PROVENANCE",
    "NOTE_TEMPORAL_PREFIX",
    "NoteBriefingOmission",
    "NoteBriefingProjection",
    "TEMPORAL_PHRASES",
    "UNDATED",
    "build_sections",
    "build_note_briefing_sections",
    "category_title",
    "group_sizes_for",
    "lede",
    "line_text",
    "note_factual_fallback_eligible",
    "project_note_briefing",
    "truncation_note",
]
