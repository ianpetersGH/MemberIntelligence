"""Normalize manual and source-chassis rows into durable attributed notes (#598 S2)."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
)
from mip_contracts.ids import ClaimId, EvidenceRecordId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.note_ingest import (
    NOTE_IMPORT_ERROR_DETAILS,
    NoteImportCheckpoint,
    NoteImportChunk,
    NoteImportEntry,
    NoteImportErrorCode,
    NoteImportOutcome,
    NoteImportReceipt,
    NoteIngestStore,
    note_import_receipt_id,
)
from mip_contracts.notes import (
    AttributedNote,
    ContextOmissionReason,
    NoteAuthorState,
    NoteContextKind,
    NoteLifecycle,
    NoteOwnerStore,
    NoteSource,
    NoteSourceKind,
    NoteSourceTime,
    NoteSubject,
    NoteSubjectKind,
    NoteSupportState,
    PromiseStatus,
    derive_import_note_id,
    effective_note_subject,
)
from mip_contracts.roles import DatePrecision
from mip_contracts.source_chassis import (
    CanonicalObservation,
    CapturedArtifact,
    CaptureFormat,
    EvidenceScope,
    QuarantineRecord,
    ReplayReceipt,
    ReplayState,
)


def _now() -> datetime:
    return datetime.now(tz=UTC)


def _digest_id(prefix: str, *parts: str) -> str:
    canonical = "".join(f"{len(part.encode('utf-8'))}:{part};" for part in parts)
    return f"{prefix}{hashlib.sha256(canonical.encode('utf-8')).hexdigest()}"


def _source_time(value: object, precision: object) -> NoteSourceTime:
    if value in (None, ""):
        return NoteSourceTime()
    text = str(value)
    if precision in (None, ""):
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
            precision = DatePrecision.day
        elif re.fullmatch(r"\d{4}-\d{2}", text):
            precision = DatePrecision.month
        elif re.fullmatch(r"\d{4}", text):
            precision = DatePrecision.year
        else:
            raise ValueError("source time has no inferable ISO precision")
    return NoteSourceTime(value=text, precision=DatePrecision(str(precision)))


def _enum_value(enum_type, value: object, default):
    return default if value in (None, "") else enum_type(str(value))


def _source_kind(artifact: CapturedArtifact) -> NoteSourceKind:
    format_ = artifact.inner_format or artifact.capture_format
    if format_ is CaptureFormat.csv:
        return NoteSourceKind.csv_import
    if format_ in {CaptureFormat.json, CaptureFormat.ndjson}:
        return NoteSourceKind.json_import
    raise ValueError("note import requires CSV, JSON, or NDJSON source rows")


def _subject(fields: dict[str, object], store: NoteOwnerStore) -> NoteSubject:
    kind = _enum_value(NoteSubjectKind, fields.get("subject_kind"), NoteSubjectKind.person)
    household_id = HouseholdId(str(fields["household_id"]))
    person_id = PersonId(str(fields["person_id"])) if kind is NoteSubjectKind.person else None
    profile_id = (
        ProfileId(str(fields["effective_profile_id"])) if kind is NoteSubjectKind.person else None
    )
    resolved = effective_note_subject(
        store,
        household_id=household_id,
        person_id=person_id,
        profile_id=profile_id,
    )
    supplied_version = fields.get("effective_owner_version")
    if (
        supplied_version not in (None, "")
        and int(supplied_version) != resolved.effective_owner_version
    ):
        raise ValueError("supplied note owner version is not the effective repair generation")
    return resolved


def _evidence_for(note: AttributedNote) -> EvidenceRecord:
    exact_date = note.asserted_time.exact_date()
    if note.context_kind is NoteContextKind.correction:
        record_kind = EvidenceRecordKind.correction
    elif note.qualifies_note_id is not None:
        record_kind = EvidenceRecordKind.qualifier
    else:
        record_kind = EvidenceRecordKind.assertion
    claim = note.statement or "Attributed staff note retained; safe compression was unavailable."
    digest = note.note_id.removeprefix("note-")
    confidence = (
        ClaimConfidence.low
        if note.support_state is NoteSupportState.hearsay
        else ClaimConfidence.medium
    )
    return EvidenceRecord(
        record_id=note.primary_evidence_id,
        household_id=note.subject.household_id,
        person_id=note.subject.person_id,
        category=ClaimCategory.sourced_staff_note,
        run_id=RunId(f"note-import-{digest}"),
        claim_id=ClaimId(f"note-claim-{digest}"),
        claim=claim,
        source_url=note.source.raw_statement_ref,
        source_date=exact_date,
        date_status=DateStatus.dated if exact_date is not None else DateStatus.undated,
        state=ResearchClaimState.CONFIRMED,
        confidence=confidence,
        record_kind=record_kind,
        temporal_status=(
            EvidenceTemporalStatus.current
            if exact_date is not None
            else EvidenceTemporalStatus.undated
        ),
        subject_attribution=(
            EvidenceSubjectAttribution.primary_person
            if note.subject.person_id is not None
            else EvidenceSubjectAttribution.household
        ),
        scoring_eligibility=EvidenceScoringEligibility.non_scoring,
        attachment_reason="sourced_staff_note_context",
        underlying_event_key=note.underlying_event_key,
        qualifies_record_id=None,
        supersedes_record_id=None,
        recorded_at=note.recorded_at,
    )


def build_note_import_entry(
    *,
    replay_id: str,
    source_id: str,
    row_ordinal: int,
    tenant_id: str,
    namespace: str,
    source_record_id: str,
    source_revision: str,
    raw_statement: str,
    raw_statement_ref: str,
    subject: NoteSubject,
    recorded_at: datetime,
    source_kind: NoteSourceKind,
    author_ref: str | None = None,
    author_display: str | None = None,
    asserted_time: NoteSourceTime | None = None,
    observed_time: NoteSourceTime | None = None,
    context_kind: NoteContextKind = NoteContextKind.other,
    support_state: NoteSupportState = NoteSupportState.attributed,
    lifecycle: NoteLifecycle = NoteLifecycle.active,
    promise_status: PromiseStatus | None = None,
    revision: int = 1,
    predecessor_note_id: str | None = None,
    correction_reason: str | None = None,
    predecessor_primary_evidence_id: EvidenceRecordId | None = None,
) -> NoteImportEntry:
    """Build one source-bound note without inferring corrections or verification."""

    if not raw_statement.strip():
        raise ValueError("note statement is empty")
    if (author_ref is None) != (author_display is None):
        raise ValueError("known author requires both reference and display")
    checksum = hashlib.sha256(raw_statement.encode("utf-8")).hexdigest()
    source = NoteSource(
        tenant_id=tenant_id,
        kind=source_kind,
        namespace=namespace,
        source_record_id=source_record_id,
        source_revision=source_revision,
        author_state=(NoteAuthorState.unknown if author_ref is None else NoteAuthorState.known),
        author_ref=author_ref,
        author_display=author_display,
        raw_statement_ref=raw_statement_ref,
        raw_statement_checksum=checksum,
    )
    note_id = derive_import_note_id(subject, source)
    evidence_id = EvidenceRecordId(_digest_id("evidence-", "sourced-staff-note", note_id))
    statement = raw_statement.strip() if len(raw_statement.strip()) <= 280 else None
    note = AttributedNote(
        note_id=note_id,
        revision=revision,
        subject=subject,
        source=source,
        asserted_time=asserted_time or NoteSourceTime(),
        observed_time=observed_time,
        recorded_at=recorded_at,
        context_kind=context_kind,
        support_state=support_state,
        lifecycle=lifecycle,
        statement=statement,
        context_omission_reason=(
            None if statement is not None else ContextOmissionReason.unsafe_to_compress
        ),
        promise_status=promise_status,
        promise_status_evidence_id=evidence_id if promise_status is not None else None,
        primary_evidence_id=evidence_id,
        evidence_ids=(evidence_id,),
        underlying_event_key=_digest_id(
            "staff-note-event-", tenant_id, namespace, source_record_id
        ),
        extraction_version="note-ingest.v1",
        predecessor_note_id=predecessor_note_id,
        correction_reason=correction_reason,
    )
    evidence = _evidence_for(note)
    if predecessor_primary_evidence_id is not None:
        evidence = evidence.model_copy(
            update={"supersedes_record_id": predecessor_primary_evidence_id}
        )
    receipt_id = note_import_receipt_id(
        replay_id=replay_id,
        source_id=source_id,
        source_record_id=source_record_id,
        source_revision=source_revision,
        row_ordinal=row_ordinal,
    )
    return NoteImportEntry(
        replay_id=replay_id,
        source_id=source_id,
        row_ordinal=row_ordinal,
        receipt_id=receipt_id,
        note=note,
        evidence=evidence,
    )


@dataclass(frozen=True)
class NoteImportRun:
    receipts: tuple[NoteImportReceipt, ...]
    checkpoint: NoteImportCheckpoint | None


class SourceNoteIngestStore(NoteIngestStore, NoteOwnerStore, Protocol):
    """The persisted source/note read surface required by the source adapter."""

    def replay_receipt_by_id(self, replay_id: str) -> ReplayReceipt | None: ...

    def observations_for_replay(self, replay_id: str) -> tuple[CanonicalObservation, ...]: ...

    def source_quarantines_for_replay(self, replay_id: str) -> tuple[QuarantineRecord, ...]: ...


class NoteImportService:
    """Materialize persisted source-chassis observations in bounded atomic chunks."""

    def __init__(
        self,
        store: SourceNoteIngestStore,
        *,
        tenant_id: str,
        namespace: str,
        chunk_size: int = 100,
        now: Callable[[], datetime] = _now,
    ) -> None:
        if chunk_size < 1:
            raise ValueError("note import chunk_size must be positive")
        self.store = store
        self.tenant_id = tenant_id
        self.namespace = namespace
        self.chunk_size = chunk_size
        self._now = now

    def import_replay(
        self,
        artifact: CapturedArtifact,
        *,
        replay_id: str,
        scope: EvidenceScope,
    ) -> NoteImportRun:
        replay = self.store.replay_receipt_by_id(replay_id)
        if (
            replay is None
            or replay.state is not ReplayState.complete
            or replay.source_id != artifact.source_id
            or replay.key.artifact_checksum != artifact.artifact_checksum
            or replay.key.evidence_scope is not scope
        ):
            raise ValueError("note materialization requires the exact completed source replay")
        observations = self.store.observations_for_replay(replay_id)
        quarantines = self.store.source_quarantines_for_replay(replay_id)
        if any(
            row.replay_id != replay_id
            or row.source_id != artifact.source_id
            or row.artifact_checksum != artifact.artifact_checksum
            or row.mapping_version != replay.key.mapping_version
            or row.evidence_scope is not scope
            for row in (*observations, *quarantines)
        ):
            raise ValueError("source replay children do not match replay provenance")
        if (
            replay.received_count != len(observations) + len(quarantines)
            or replay.canonicalized_count != len(observations)
            or replay.quarantined_count != len(quarantines)
        ):
            raise ValueError("source replay children do not reconcile its durable row counts")
        assert replay.completed_at is not None
        return self.import_observations(
            artifact,
            observations,
            replay_id=replay_id,
            _source_rejections=tuple(
                self._quarantine_receipt(row, recorded_at=replay.completed_at)
                for row in quarantines
            ),
        )

    def import_observations(
        self,
        artifact: CapturedArtifact,
        observations: Sequence[CanonicalObservation],
        *,
        replay_id: str,
        _source_rejections: Sequence[NoteImportReceipt] = (),
    ) -> NoteImportRun:
        ordered = tuple(sorted(observations, key=lambda row: row.row_ordinal))
        source_rejections = tuple(sorted(_source_rejections, key=lambda row: row.row_ordinal))
        if not ordered and not source_rejections:
            return NoteImportRun(receipts=(), checkpoint=None)
        ordinals = [row.row_ordinal for row in ordered]
        ordinals.extend(row.row_ordinal for row in source_rejections)
        if len(ordinals) != len(set(ordinals)) or sorted(ordinals) != list(range(len(ordinals))):
            raise ValueError("note import requires every source row in ordinal order")
        if any(
            row.replay_id != replay_id
            or row.source_id != artifact.source_id
            or row.artifact_checksum != artifact.artifact_checksum
            or row.evidence_scope is not artifact.evidence_scope
            for row in ordered
        ):
            raise ValueError("note observations do not belong to the requested artifact replay")
        if any(
            row.replay_id != replay_id
            or row.source_id != artifact.source_id
            or row.outcome is not NoteImportOutcome.rejected
            or row.error_code is not NoteImportErrorCode.source_row_quarantined
            or re.fullmatch(
                rf"quarantine-row:{row.row_ordinal}:(?:[0-9a-f]{{16}}|redacted)",
                row.source_record_id,
            )
            is None
            for row in source_rejections
        ):
            raise ValueError("source quarantine receipts do not belong to the artifact replay")
        last_row_ordinal = max(ordinals)
        existing = self.store.note_import_checkpoint(artifact.source_id, self.namespace)
        if (
            existing is not None
            and existing.replay_id == replay_id
            and existing.artifact_checksum == artifact.artifact_checksum
            and existing.through_row_ordinal == last_row_ordinal
        ):
            receipts = self.store.note_import_receipts(replay_id)
            if tuple(row.row_ordinal for row in receipts) != tuple(range(len(ordinals))):
                raise ValueError("completed note replay receipts do not reconcile every row")
            self._validate_completed_replay(
                artifact,
                ordered,
                source_rejections,
                replay_id,
                receipts,
            )
            return NoteImportRun(receipts=receipts, checkpoint=existing)

        start = (
            existing.through_row_ordinal + 1
            if existing is not None
            and existing.replay_id == replay_id
            and existing.artifact_checksum == artifact.artifact_checksum
            else 0
        )
        all_receipts = list(self.store.note_import_receipts(replay_id))
        checkpoint = existing
        observations_by_row = {row.row_ordinal: row for row in ordered}
        rejections_by_row = {row.row_ordinal: row for row in source_rejections}
        for offset in range(start, len(ordinals), self.chunk_size):
            row_ordinals = range(offset, min(offset + self.chunk_size, len(ordinals)))
            recorded_at = self._now()
            entries: list[NoteImportEntry] = []
            rejected: list[NoteImportReceipt] = []
            pending_notes: dict[str, AttributedNote] = {}
            for row_ordinal in row_ordinals:
                source_rejection = rejections_by_row.get(row_ordinal)
                if source_rejection is not None:
                    rejected.append(source_rejection)
                    continue
                row = observations_by_row[row_ordinal]
                built = self._build_row(
                    artifact,
                    row,
                    replay_id=replay_id,
                    recorded_at=recorded_at,
                    pending_notes=pending_notes,
                )
                if isinstance(built, NoteImportEntry):
                    entries.append(built)
                    pending_notes[built.note.note_id] = built.note
                else:
                    rejected.append(built)
            generation = 1 if checkpoint is None else checkpoint.generation + 1
            next_checkpoint = NoteImportCheckpoint(
                source_id=artifact.source_id,
                namespace=self.namespace,
                generation=generation,
                replay_id=replay_id,
                artifact_checksum=artifact.artifact_checksum,
                through_row_ordinal=max(row_ordinals),
                advanced_at=recorded_at,
            )
            result = self.store.commit_note_import_chunk(
                NoteImportChunk(
                    source_id=artifact.source_id,
                    namespace=self.namespace,
                    replay_id=replay_id,
                    artifact_checksum=artifact.artifact_checksum,
                    expected_checkpoint_generation=generation - 1,
                    entries=tuple(entries),
                    rejected_receipts=tuple(rejected),
                    checkpoint=next_checkpoint,
                )
            )
            all_receipts.extend(result.receipts)
            checkpoint = result.checkpoint
        return NoteImportRun(
            receipts=tuple(sorted(all_receipts, key=lambda row: row.row_ordinal)),
            checkpoint=checkpoint,
        )

    def _build_row(
        self,
        artifact: CapturedArtifact,
        row: CanonicalObservation,
        *,
        replay_id: str,
        recorded_at: datetime,
        pending_notes: dict[str, AttributedNote] | None = None,
    ) -> NoteImportEntry | NoteImportReceipt:
        fields = row.canonical_fields
        source_revision = str(fields.get("source_revision") or artifact.artifact_checksum)
        receipt_id = note_import_receipt_id(
            replay_id=replay_id,
            source_id=row.source_id,
            source_record_id=row.source_record_id,
            source_revision=source_revision,
            row_ordinal=row.row_ordinal,
        )

        def reject(code: NoteImportErrorCode) -> NoteImportReceipt:
            return NoteImportReceipt(
                receipt_id=receipt_id,
                replay_id=replay_id,
                source_id=row.source_id,
                source_record_id=row.source_record_id,
                source_revision=source_revision,
                row_ordinal=row.row_ordinal,
                outcome=NoteImportOutcome.rejected,
                error_code=code,
                error_detail=NOTE_IMPORT_ERROR_DETAILS[code],
                recorded_at=recorded_at,
            )

        raw_note = fields.get("note")
        if not isinstance(raw_note, str) or not raw_note.strip():
            return reject(NoteImportErrorCode.missing_note)
        try:
            subject = _subject(fields, self.store)
        except (KeyError, TypeError, ValueError):
            return reject(NoteImportErrorCode.invalid_owner)
        try:
            asserted = _source_time(fields.get("asserted_time"), fields.get("asserted_precision"))
            observed = (
                _source_time(fields.get("observed_time"), fields.get("observed_precision"))
                if fields.get("observed_time") not in (None, "")
                else (
                    NoteSourceTime(
                        value=row.observed_at.date().isoformat(), precision=DatePrecision.day
                    )
                    if row.observed_at is not None
                    else None
                )
            )
        except (TypeError, ValueError):
            return reject(NoteImportErrorCode.invalid_source_time)
        try:
            predecessor_id = (
                str(fields["predecessor_note_id"])
                if fields.get("predecessor_note_id") not in (None, "")
                else None
            )
            predecessor_evidence = None
            if predecessor_id is not None:
                history = self.store.note_history(subject)
                predecessor = (pending_notes or {}).get(predecessor_id)
                if predecessor is None:
                    predecessor = next(
                        (note for note in history.revisions if note.note_id == predecessor_id),
                        None,
                    )
                if predecessor is None:
                    raise ValueError("unknown predecessor")
                predecessor_evidence = predecessor.primary_evidence_id
            entry = build_note_import_entry(
                replay_id=replay_id,
                source_id=row.source_id,
                row_ordinal=row.row_ordinal,
                tenant_id=self.tenant_id,
                namespace=self.namespace,
                source_record_id=row.source_record_id,
                source_revision=source_revision,
                raw_statement=raw_note,
                raw_statement_ref=f"{artifact.vault_path}#row={row.row_ordinal}",
                subject=subject,
                recorded_at=recorded_at,
                source_kind=_source_kind(artifact),
                author_ref=(
                    str(fields["author_ref"])
                    if fields.get("author_ref") not in (None, "")
                    else None
                ),
                author_display=(
                    str(fields["author_display"])
                    if fields.get("author_display") not in (None, "")
                    else None
                ),
                asserted_time=asserted,
                observed_time=observed,
                context_kind=_enum_value(
                    NoteContextKind, fields.get("context_kind"), NoteContextKind.other
                ),
                support_state=_enum_value(
                    NoteSupportState, fields.get("support_state"), NoteSupportState.attributed
                ),
                lifecycle=_enum_value(NoteLifecycle, fields.get("lifecycle"), NoteLifecycle.active),
                promise_status=(
                    PromiseStatus(str(fields["promise_status"]))
                    if fields.get("promise_status") not in (None, "")
                    else None
                ),
                revision=int(fields.get("revision", 1)),
                predecessor_note_id=predecessor_id,
                correction_reason=(
                    str(fields["correction_reason"])
                    if fields.get("correction_reason") not in (None, "")
                    else None
                ),
                predecessor_primary_evidence_id=predecessor_evidence,
            )
            history = self.store.note_history(subject)
            existing_note = next(
                (note for note in history.revisions if note.note_id == entry.note.note_id),
                None,
            )
            if existing_note is not None:
                candidate_at_original_time = entry.note.model_copy(
                    update={"recorded_at": existing_note.recorded_at}
                )
                if candidate_at_original_time == existing_note:
                    entry = entry.model_copy(
                        update={
                            "note": existing_note,
                            "evidence": entry.evidence.model_copy(
                                update={"recorded_at": existing_note.recorded_at}
                            ),
                        }
                    )
            return entry
        except (TypeError, ValueError):
            return reject(NoteImportErrorCode.invalid_note_shape)

    def _validate_completed_replay(
        self,
        artifact: CapturedArtifact,
        observations: tuple[CanonicalObservation, ...],
        source_rejections: tuple[NoteImportReceipt, ...],
        replay_id: str,
        receipts: tuple[NoteImportReceipt, ...],
    ) -> None:
        """Refuse caller-supplied rows that disagree with the durable replay result."""

        by_row = {row.row_ordinal: row for row in receipts}
        for source_rejection in source_rejections:
            if by_row[source_rejection.row_ordinal] != source_rejection:
                raise ValueError("completed note replay input disagrees with its row receipt")
        pending_notes: dict[str, AttributedNote] = {}
        for observation in observations:
            receipt = by_row[observation.row_ordinal]
            built = self._build_row(
                artifact,
                observation,
                replay_id=replay_id,
                recorded_at=receipt.recorded_at,
                pending_notes=pending_notes,
            )
            if isinstance(built, NoteImportReceipt):
                if built != receipt:
                    raise ValueError("completed note replay input disagrees with its row receipt")
                continue
            pending_notes[built.note.note_id] = built.note
            history = self.store.note_history(built.note.subject)
            existing_note = next(
                (row for row in history.revisions if row.note_id == built.note.note_id), None
            )
            if receipt.outcome is NoteImportOutcome.rejected:
                if (
                    receipt.error_code is not NoteImportErrorCode.immutable_source_revision
                    or existing_note is None
                    or existing_note == built.note
                ):
                    raise ValueError("completed note replay input disagrees with its row receipt")
            elif existing_note != built.note or receipt.note_id != built.note.note_id:
                raise ValueError(
                    "completed note replay input disagrees with immutable note history"
                )

    @staticmethod
    def _quarantine_receipt(
        quarantine: QuarantineRecord, *, recorded_at: datetime
    ) -> NoteImportReceipt:
        source_record_id = (
            f"quarantine-row:{quarantine.row_ordinal}:"
            f"{quarantine.source_record_token or 'redacted'}"
        )
        source_revision = quarantine.mapping_version
        error_code = NoteImportErrorCode.source_row_quarantined
        return NoteImportReceipt(
            receipt_id=note_import_receipt_id(
                replay_id=quarantine.replay_id,
                source_id=quarantine.source_id,
                source_record_id=source_record_id,
                source_revision=source_revision,
                row_ordinal=quarantine.row_ordinal,
            ),
            replay_id=quarantine.replay_id,
            source_id=quarantine.source_id,
            source_record_id=source_record_id,
            source_revision=source_revision,
            row_ordinal=quarantine.row_ordinal,
            outcome=NoteImportOutcome.rejected,
            error_code=error_code,
            error_detail=NOTE_IMPORT_ERROR_DETAILS[error_code],
            recorded_at=recorded_at,
        )


__all__ = [
    "NoteImportRun",
    "NoteImportService",
    "build_note_import_entry",
]
