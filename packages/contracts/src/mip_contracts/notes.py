"""Attributed staff-note contracts for issue #598.

A note is sourced context, not an instruction, identity anchor, fact, measurement, or
admission decision.  The immutable :class:`AttributedNote` row binds a concise projection
to its raw vault object and to one or more existing
:class:`~mip_contracts.evidence.EvidenceRecord` identities.  The evidence records remain
the source-and-date-grounded fact history; note-only metadata is deliberately auxiliary.

The models here are the bounded handoff between ingest, research, qualification, and
rendering.  They contain no score or free-form metadata bag.  A later #618 producer may
turn a :class:`NoteMeasurementCandidate` into a measurement only through an injected
:class:`NoteMeasurementQualifier` and a promoted #622 decision.  Until then, the note is
context only.  #519 may adapt :class:`NoteRenderContext` to its exclusively owned
``RenderNote`` type without reading vault contents or reconstructing lineage.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime
from enum import StrEnum
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator, model_validator

from .adoption import AcceptanceDecision, AdoptionCandidate
from .assessment import AssessmentDimension, DimensionMeasurement, MeasurementKind
from .enums import DateStatus, ResearchClaimState
from .evidence import EvidenceRecord, EvidenceRecordKind, EvidenceTemporalStatus
from .ids import EvidenceRecordId, HouseholdId, PersonId, ProfileId
from .person_profile import PersonProfile, ProfileSupersession
from .research import AttributedContextItem, AttributedContextKind
from .retrieval import normalize_http_url
from .roles import DatePrecision

NOTE_ID_PATTERN = r"^note-[0-9a-f]{64}$"
NOTE_RESOLUTION_ID_PATTERN = r"^note-resolution-[0-9a-f]{64}$"
CHECKSUM_PATTERN = r"^[0-9a-f]{64}$"

_TRACKING_QUERY_PARAMETERS = frozenset(
    {
        "fbclid",
        "gclid",
        "mc_cid",
        "mc_eid",
        "msclkid",
        "utm_campaign",
        "utm_content",
        "utm_id",
        "utm_medium",
        "utm_source",
        "utm_term",
    }
)


def canonical_note_source_identity(source_ref: str) -> str:
    """Return the comparison identity for note verification provenance.

    HTTP(S) identity preserves the page path and meaningful query values while removing
    fragments and well-known tracking parameters.  Non-web references retain their object
    identity; a fragment cannot manufacture a second identity for a vault object.
    """

    candidate = source_ref.strip()
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return candidate.partition("#")[0]
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"} or not parts.hostname:
        return candidate.partition("#")[0]

    parts = urlsplit(normalize_http_url(candidate))
    query = urlencode(
        sorted(
            (name, value)
            for name, value in parse_qsl(parts.query, keep_blank_values=True)
            if name.lower() not in _TRACKING_QUERY_PARAMETERS
            and not name.lower().startswith("utm_")
        )
    )
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


class NoteSubjectKind(StrEnum):
    person = "person"
    household = "household"


class NoteSourceKind(StrEnum):
    operator = "operator"
    csv_import = "csv_import"
    json_import = "json_import"
    connector = "connector"


class NoteAuthorState(StrEnum):
    known = "known"
    unknown = "unknown"


class NoteContextKind(StrEnum):
    observation = "observation"
    preference = "preference"
    promise = "promise"
    correction = "correction"
    other = "other"


class NoteSupportState(StrEnum):
    attributed = "attributed"
    hearsay = "hearsay"
    verified = "verified"


class NoteLifecycle(StrEnum):
    active = "active"
    superseded = "superseded"
    withdrawn = "withdrawn"
    disputed = "disputed"


class PromiseStatus(StrEnum):
    open = "open"
    fulfilled = "fulfilled"
    cancelled = "cancelled"
    unknown = "unknown"


class ContextOmissionReason(StrEnum):
    unsafe_to_compress = "unsafe_to_compress"
    material_qualifier_would_be_lost = "material_qualifier_would_be_lost"
    disputed_lineage = "disputed_lineage"
    inactive_revision = "inactive_revision"


class NoteQualificationState(StrEnum):
    context_only = "context_only"
    candidate = "candidate"
    qualified = "qualified"
    rejected = "rejected"


class NoteQualificationReason(StrEnum):
    not_evaluated = "not_evaluated"
    context_kind_not_measurable = "context_kind_not_measurable"
    hearsay_not_supported = "hearsay_not_supported"
    inactive_revision = "inactive_revision"
    disputed_lineage = "disputed_lineage"
    awaiting_measurement_qualification = "awaiting_measurement_qualification"
    qualified_measurement = "qualified_measurement"
    measurement_rejected = "measurement_rejected"


class NoteRenderOmissionReason(StrEnum):
    """Why a note is represented by an audit link instead of an assertion."""

    unsafe_to_compress = "unsafe_to_compress"
    material_qualifier_would_be_lost = "material_qualifier_would_be_lost"
    selection_bound = "selection_bound"
    old_owner = "old_owner"


class NoteSubject(BaseModel):
    """The exact owner and profile scope of a note revision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: NoteSubjectKind
    household_id: HouseholdId
    person_id: PersonId | None = None
    effective_profile_id: ProfileId | None = None
    effective_owner_version: int = Field(ge=1)

    @model_validator(mode="after")
    def _scope_is_exact(self) -> NoteSubject:
        person_scoped = self.kind is NoteSubjectKind.person
        if person_scoped != (self.person_id is not None):
            raise ValueError("person-scoped notes require person_id; household notes forbid it")
        if person_scoped != (self.effective_profile_id is not None):
            raise ValueError(
                "person-scoped notes require effective_profile_id; household notes forbid it"
            )
        return self

    def owner_key(self) -> tuple[HouseholdId, NoteSubjectKind, PersonId | None]:
        """Stable owner identity across effective-owner version changes."""

        return self.household_id, self.kind, self.person_id


@runtime_checkable
class NoteOwnerStore(Protocol):
    """Canonical ownership reads used at both note write and note consumption time."""

    def effective_household_for_person(self, person_id: PersonId) -> HouseholdId | None: ...

    def profile(self, profile_id: ProfileId) -> PersonProfile | None: ...

    def profile_for_person(
        self, household: HouseholdId, person: PersonId
    ) -> PersonProfile | None: ...

    def supersession_for(self, profile_id: ProfileId) -> ProfileSupersession | None: ...

    def profile_lineage(self, profile_id: ProfileId) -> tuple[ProfileId, ...]: ...


def effective_note_subject(
    store: NoteOwnerStore,
    *,
    household_id: HouseholdId,
    person_id: PersonId | None = None,
    profile_id: ProfileId | None = None,
) -> NoteSubject:
    """Resolve the current note owner and its append-only repair generation.

    Household notes have no person membership to transfer and therefore retain generation
    one.  A person note is admitted only for the current unsuperseded profile in the
    person's effective household.  Its generation is one plus the longest lineage path
    ending at that profile, so convergent repairs do not turn sibling count into a fake
    generation.
    """

    if person_id is None:
        if profile_id is not None:
            raise ValueError("household note ownership cannot name a person profile")
        return NoteSubject(
            kind=NoteSubjectKind.household,
            household_id=household_id,
            effective_owner_version=1,
        )
    if profile_id is None:
        raise ValueError("person note ownership requires an effective profile")
    if store.effective_household_for_person(person_id) != household_id:
        raise ValueError("person does not currently belong to the requested note household")
    profile = store.profile(profile_id)
    if (
        profile is None
        or profile.household_id != household_id
        or profile.person_id != person_id
        or store.profile_for_person(household_id, person_id) != profile
    ):
        raise ValueError("note profile is not the person's current household profile")
    if store.supersession_for(profile_id) is not None:
        raise ValueError("a superseded profile cannot own current note context")

    return note_subject_lineage(store, current_profile=profile)[-1]


def note_subject_lineage(
    store: NoteOwnerStore,
    *,
    current_profile: PersonProfile,
) -> tuple[NoteSubject, ...]:
    """Return exact historical and current person-note owners in repair order.

    A predecessor remains its own subject and household. Consumers may expose that
    durable history as omitted context, but cannot redirect its assertions to the
    successor.
    """

    profile_id = current_profile.profile_id
    household_id = current_profile.household_id
    person_id = current_profile.person_id
    if store.effective_household_for_person(person_id) != household_id:
        raise ValueError("person does not currently belong to the requested note household")
    if store.profile(profile_id) != current_profile or (
        store.profile_for_person(household_id, person_id) != current_profile
    ):
        raise ValueError("note profile is not the person's current household profile")
    if store.supersession_for(profile_id) is not None:
        raise ValueError("a superseded profile cannot own current note context")

    lineage = store.profile_lineage(profile_id)
    if profile_id not in lineage:
        raise ValueError("current note profile is absent from its durable lineage")
    lineage_set = set(lineage)
    predecessors: dict[ProfileId, set[ProfileId]] = {item: set() for item in lineage}
    for item in lineage:
        edge = store.supersession_for(item)
        if edge is None:
            continue
        if edge.successor_profile_id not in lineage_set:
            raise ValueError("note owner lineage is incomplete")
        predecessors[edge.successor_profile_id].add(item)

    memo: dict[ProfileId, int] = {}
    visiting: set[ProfileId] = set()

    def generation(item: ProfileId) -> int:
        if item in memo:
            return memo[item]
        if item in visiting:
            raise ValueError("note owner lineage contains a cycle")
        visiting.add(item)
        parents = predecessors[item]
        value = 1 if not parents else 1 + max(generation(parent) for parent in parents)
        visiting.remove(item)
        memo[item] = value
        return value

    profiles = {item: store.profile(item) for item in lineage}
    if any(row is None for row in profiles.values()):
        raise ValueError("note owner lineage references a missing profile")
    subjects = tuple(
        NoteSubject(
            kind=NoteSubjectKind.person,
            household_id=row.household_id,
            person_id=row.person_id,
            effective_profile_id=row.profile_id,
            effective_owner_version=generation(row.profile_id),
        )
        for row in sorted(
            (row for row in profiles.values() if row is not None),
            key=lambda row: (generation(row.profile_id), str(row.profile_id)),
        )
    )
    if not subjects or subjects[-1].effective_profile_id != profile_id:
        raise ValueError("current note profile is not the terminal lineage owner")
    return subjects


class NoteSourceTime(BaseModel):
    """A source-stated partial date; ``unknown`` carries no invented day or time."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: str | None = None
    precision: DatePrecision = DatePrecision.unknown

    @model_validator(mode="after")
    def _value_matches_precision(self) -> NoteSourceTime:
        if self.precision is DatePrecision.unknown:
            if self.value is not None:
                raise ValueError("unknown source-time precision requires value=None")
            return self
        if self.value is None:
            raise ValueError("a known source-time precision requires a value")
        try:
            if self.precision is DatePrecision.day:
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", self.value) is None:
                    raise ValueError
                date.fromisoformat(self.value)
            elif self.precision is DatePrecision.month:
                if re.fullmatch(r"\d{4}-\d{2}", self.value) is None:
                    raise ValueError
                date.fromisoformat(f"{self.value}-01")
            elif self.precision is DatePrecision.year:
                if re.fullmatch(r"\d{4}", self.value) is None:
                    raise ValueError
                date.fromisoformat(f"{self.value}-01-01")
        except ValueError as exc:
            raise ValueError(
                f"source-time value must match {self.precision.value!r} ISO precision"
            ) from exc
        return self

    def exact_date(self) -> date | None:
        """Return a date only when the source stated one to day precision."""

        if self.precision is not DatePrecision.day or self.value is None:
            return None
        return date.fromisoformat(self.value)


class NoteSource(BaseModel):
    """Immutable source identity, author attribution, and raw-object binding."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tenant_id: str = Field(min_length=1, max_length=120)
    kind: NoteSourceKind
    namespace: str = Field(min_length=1, max_length=120)
    source_record_id: str = Field(min_length=1, max_length=240)
    source_revision: str = Field(min_length=1, max_length=120)
    author_state: NoteAuthorState
    author_ref: str | None = Field(default=None, min_length=1, max_length=240)
    author_display: str | None = Field(default=None, min_length=1, max_length=120)
    raw_statement_ref: str = Field(min_length=1, max_length=240)
    raw_statement_checksum: str = Field(pattern=CHECKSUM_PATTERN)

    @field_validator(
        "tenant_id",
        "namespace",
        "source_record_id",
        "source_revision",
        "author_ref",
        "author_display",
        "raw_statement_ref",
    )
    @classmethod
    def _strip_nonblank(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = " ".join(value.split())
        if not normalized:
            raise ValueError("note source text fields must be nonblank")
        return normalized

    @model_validator(mode="after")
    def _unknown_author_stays_unknown(self) -> NoteSource:
        if self.author_state is NoteAuthorState.known:
            if self.author_ref is None or self.author_display is None:
                raise ValueError("known note authors require author_ref and author_display")
        elif self.author_ref is not None or self.author_display is not None:
            raise ValueError("unknown note authors cannot be replaced by importer attribution")
        return self

    def revision_key(self) -> tuple[str, str, str, str]:
        return self.tenant_id, self.namespace, self.source_record_id, self.source_revision


class NoteVerificationRef(BaseModel):
    """An independently sourced evidence record supporting the note proposition."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    evidence_id: EvidenceRecordId
    source_ref: str = Field(min_length=1, max_length=240)


def derive_import_note_id(subject: NoteSubject, source: NoteSource) -> str:
    """Derive a stable legacy CSV/JSON identity without using a file name or import time."""

    owner = subject.owner_key()
    digest = hashlib.sha256(
        "\x1f".join(
            (
                source.tenant_id,
                source.namespace,
                source.source_record_id,
                str(owner[0]),
                owner[1].value,
                str(owner[2] or ""),
                source.raw_statement_checksum,
            )
        ).encode("utf-8")
    ).hexdigest()
    return f"note-{digest}"


class AttributedNote(BaseModel):
    """One immutable source revision and its evidence bindings."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["attributed-note.v1"] = "attributed-note.v1"
    note_id: str = Field(pattern=NOTE_ID_PATTERN)
    revision: int = Field(ge=1)
    subject: NoteSubject
    source: NoteSource
    asserted_time: NoteSourceTime
    observed_time: NoteSourceTime | None = None
    recorded_at: AwareDatetime
    context_kind: NoteContextKind
    support_state: NoteSupportState
    lifecycle: NoteLifecycle = NoteLifecycle.active
    statement: str | None = Field(default=None, min_length=1, max_length=280)
    context_omission_reason: ContextOmissionReason | None = None
    promise_status: PromiseStatus | None = None
    promise_status_evidence_id: EvidenceRecordId | None = None
    primary_evidence_id: EvidenceRecordId
    evidence_ids: tuple[EvidenceRecordId, ...] = Field(min_length=1)
    verification_evidence: tuple[NoteVerificationRef, ...] = ()
    underlying_event_key: str = Field(min_length=1, max_length=240)
    extraction_version: str = Field(min_length=1, max_length=120)
    predecessor_note_id: str | None = Field(default=None, pattern=NOTE_ID_PATTERN)
    qualifies_note_id: str | None = Field(default=None, pattern=NOTE_ID_PATTERN)
    correction_reason: str | None = Field(default=None, min_length=1, max_length=280)
    untrusted_source_data: Literal[True] = True

    @field_validator("statement", "underlying_event_key", "extraction_version", "correction_reason")
    @classmethod
    def _nonblank(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("note text fields must be nonblank")
        return value

    @model_validator(mode="after")
    def _content_and_evidence_are_bounded(self) -> AttributedNote:
        if (self.statement is None) == (self.context_omission_reason is None):
            raise ValueError(
                "exactly one of statement or context_omission_reason is required; unsafe "
                "compression must omit the assertion visibly"
            )
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("evidence_ids must be unique")
        if self.primary_evidence_id not in self.evidence_ids:
            raise ValueError("primary_evidence_id must appear in evidence_ids")
        verification_ids = tuple(row.evidence_id for row in self.verification_evidence)
        if len(set(verification_ids)) != len(verification_ids):
            raise ValueError("verification evidence ids must be unique")
        verification_sources = {
            canonical_note_source_identity(row.source_ref) for row in self.verification_evidence
        }
        if len(verification_sources) != len(self.verification_evidence):
            raise ValueError("verification evidence sources must be independent")
        if not set(verification_ids) <= set(self.evidence_ids):
            raise ValueError("verification evidence must appear in evidence_ids")
        independent = set(verification_ids) - {self.primary_evidence_id}
        if self.support_state is NoteSupportState.verified and not independent:
            raise ValueError(
                "verified note support requires evidence independent of the note's primary record"
            )
        if self.support_state is not NoteSupportState.verified and self.verification_evidence:
            raise ValueError("only verified support may name verification evidence")
        primary_source = canonical_note_source_identity(self.source.raw_statement_ref)
        if any(
            canonical_note_source_identity(row.source_ref) == primary_source
            for row in self.verification_evidence
        ):
            raise ValueError("a note's own source cannot independently verify itself")
        return self

    @model_validator(mode="after")
    def _promise_and_lineage_are_explicit(self) -> AttributedNote:
        if self.promise_status is not None:
            if self.context_kind is not NoteContextKind.promise:
                raise ValueError("promise_status belongs only to a promise note")
            if self.promise_status_evidence_id not in self.evidence_ids:
                raise ValueError("promise status requires its explicit source evidence")
        elif self.promise_status_evidence_id is not None:
            raise ValueError("promise_status_evidence_id requires promise_status")
        if self.note_id in {self.predecessor_note_id, self.qualifies_note_id}:
            raise ValueError("a note cannot supersede or qualify itself")
        if self.context_kind is NoteContextKind.correction and self.predecessor_note_id is None:
            raise ValueError("a correction must name its predecessor note")
        if self.predecessor_note_id is not None and self.correction_reason is None:
            raise ValueError("a note revision must say why it replaces its predecessor")
        if self.predecessor_note_id is None and self.correction_reason is not None:
            raise ValueError("correction_reason requires predecessor_note_id")
        if self.revision == 1 and self.predecessor_note_id is not None:
            raise ValueError("revision 1 cannot name a predecessor")
        if self.revision > 1 and self.predecessor_note_id is None:
            raise ValueError("every revision after 1 must name its predecessor")
        return self


class NoteQualification(BaseModel):
    """Current qualification result; references only, never a numeric feature value."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: NoteQualificationState = NoteQualificationState.context_only
    reason: NoteQualificationReason = NoteQualificationReason.not_evaluated
    measurement_ref: str | None = Field(default=None, min_length=1, max_length=240)
    acceptance_decision_ref: str | None = Field(default=None, min_length=1, max_length=240)

    @model_validator(mode="after")
    def _qualified_requires_both_decisions(self) -> NoteQualification:
        has_refs = self.measurement_ref is not None and self.acceptance_decision_ref is not None
        if (self.state is NoteQualificationState.qualified) != has_refs:
            raise ValueError(
                "qualified notes require both a #618 measurement and a promoted #622 "
                "acceptance decision; other states carry neither"
            )
        if self.state is not NoteQualificationState.qualified and (
            self.measurement_ref is not None or self.acceptance_decision_ref is not None
        ):
            raise ValueError("only qualified notes carry measurement or acceptance references")
        if self.state is NoteQualificationState.qualified:
            if self.reason is not NoteQualificationReason.qualified_measurement:
                raise ValueError("qualified note reason must be qualified_measurement")
        elif self.reason is NoteQualificationReason.qualified_measurement:
            raise ValueError("qualified_measurement reason requires qualified state")
        expected = {
            NoteQualificationState.candidate: NoteQualificationReason.awaiting_measurement_qualification,
            NoteQualificationState.rejected: NoteQualificationReason.measurement_rejected,
        }
        if self.state in expected and self.reason is not expected[self.state]:
            raise ValueError(f"{self.state.value} note qualification has the wrong reason")
        context_reasons = {
            NoteQualificationReason.not_evaluated,
            NoteQualificationReason.context_kind_not_measurable,
            NoteQualificationReason.hearsay_not_supported,
            NoteQualificationReason.inactive_revision,
            NoteQualificationReason.disputed_lineage,
        }
        if self.state is NoteQualificationState.context_only and self.reason not in context_reasons:
            raise ValueError("context_only note qualification has the wrong reason")
        return self


class NoteContext(BaseModel):
    """Immutable effective-read row handed to research and briefing consumers."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-context.v1"] = "note-context.v1"
    note: AttributedNote
    effective_lifecycle: NoteLifecycle
    superseded_by_note_id: str | None = Field(default=None, pattern=NOTE_ID_PATTERN)
    qualification: NoteQualification = Field(default_factory=NoteQualification)
    projected_at: AwareDatetime

    @model_validator(mode="after")
    def _effective_lineage_and_qualification_agree(self) -> NoteContext:
        superseded = self.effective_lifecycle is NoteLifecycle.superseded
        if (self.superseded_by_note_id is not None and not superseded) or (
            superseded
            and self.superseded_by_note_id is None
            and self.note.lifecycle is not NoteLifecycle.superseded
        ):
            raise ValueError("superseded context requires exactly one superseded_by_note_id")
        if self.effective_lifecycle is not NoteLifecycle.active and (
            self.qualification.state is NoteQualificationState.qualified
        ):
            raise ValueError("inactive or disputed note revisions cannot remain qualified")
        if self.note.lifecycle is not NoteLifecycle.active and (
            self.effective_lifecycle is not self.note.lifecycle
        ):
            raise ValueError("a source-declared terminal lifecycle cannot project as another state")
        if self.projected_at < self.note.recorded_at:
            raise ValueError("note context cannot be projected before the note was recorded")
        return self


class NoteContextSet(BaseModel):
    """Versioned empty-compatible response from ``effective_note_context``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-context-set.v1"] = "note-context-set.v1"
    subject: NoteSubject
    as_of: AwareDatetime
    notes: tuple[NoteContext, ...] = ()

    @model_validator(mode="after")
    def _rows_belong_to_the_requested_owner(self) -> NoteContextSet:
        if any(row.note.subject != self.subject for row in self.notes):
            raise ValueError(
                "effective note context requires the current owner version and profile exactly"
            )
        if len({row.note.note_id for row in self.notes}) != len(self.notes):
            raise ValueError("effective note context cannot repeat a note revision")
        if any(row.note.recorded_at > self.as_of for row in self.notes):
            raise ValueError("effective note context cannot include notes recorded after as_of")
        if any(row.projected_at > self.as_of for row in self.notes):
            raise ValueError("effective note context cannot use a projection made after as_of")
        return self


class NoteLineageResolution(BaseModel):
    """One immutable, evidence-backed disposition of a successor conflict.

    A resolution names every branch it considered.  The projector applies only a complete,
    unambiguous tip; a partial or concurrently forked resolution leaves the conflict open.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-lineage-resolution.v1"] = "note-lineage-resolution.v1"
    resolution_id: str = Field(pattern=NOTE_RESOLUTION_ID_PATTERN)
    subject: NoteSubject
    conflict_root_note_id: str = Field(pattern=NOTE_ID_PATTERN)
    selected_successor_note_id: str = Field(pattern=NOTE_ID_PATTERN)
    rejected_successor_note_ids: tuple[str, ...] = Field(min_length=1)
    resolution_evidence_id: EvidenceRecordId
    recorded_at: AwareDatetime
    reason: str = Field(min_length=1, max_length=280)
    supersedes_resolution_ids: tuple[str, ...] = ()

    @field_validator("reason")
    @classmethod
    def _reason_is_nonblank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("resolution reason must be nonblank")
        return value

    @model_validator(mode="after")
    def _branches_are_distinct(self) -> NoteLineageResolution:
        rejected = self.rejected_successor_note_ids
        if len(set(rejected)) != len(rejected):
            raise ValueError("rejected successor note ids must be unique")
        if self.selected_successor_note_id in rejected:
            raise ValueError("a selected successor cannot also be rejected")
        predecessors = self.supersedes_resolution_ids
        if len(set(predecessors)) != len(predecessors) or any(
            re.fullmatch(NOTE_RESOLUTION_ID_PATTERN, value) is None for value in predecessors
        ):
            raise ValueError("superseded resolution ids must be unique valid resolution ids")
        return self


class NoteQualificationBinding(BaseModel):
    """A cached qualification attached to one immutable note revision for projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    note_id: str = Field(pattern=NOTE_ID_PATTERN)
    qualification: NoteQualification


class NoteHistory(BaseModel):
    """A validation envelope for one owner's immutable revision graph."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subject: NoteSubject
    revisions: tuple[AttributedNote, ...] = ()
    resolutions: tuple[NoteLineageResolution, ...] = ()

    @model_validator(mode="after")
    def _history_is_one_acyclic_owner_graph(self) -> NoteHistory:
        expected = self.subject.owner_key()
        if any(note.subject.owner_key() != expected for note in self.revisions):
            raise ValueError("note history cannot cross household or person ownership")
        by_id = {note.note_id: note for note in self.revisions}
        if len(by_id) != len(self.revisions):
            raise ValueError("note history cannot contain duplicate note ids")
        source_keys = [note.source.revision_key() for note in self.revisions]
        if len(set(source_keys)) != len(source_keys):
            raise ValueError("one source revision can identify only one immutable note")
        references: dict[str, tuple[str, ...]] = {}
        for note in self.revisions:
            refs = tuple(
                ref for ref in (note.predecessor_note_id, note.qualifies_note_id) if ref is not None
            )
            unknown = set(refs) - set(by_id)
            if unknown:
                raise ValueError(
                    f"note history contains unknown lineage references: {sorted(unknown)}"
                )
            references[note.note_id] = refs
            if any(by_id[ref].recorded_at > note.recorded_at for ref in refs):
                raise ValueError("note lineage cannot reference future history")
            if note.predecessor_note_id is not None:
                predecessor = by_id[note.predecessor_note_id]
                source_key = (
                    note.source.tenant_id,
                    note.source.namespace,
                    note.source.source_record_id,
                )
                predecessor_source_key = (
                    predecessor.source.tenant_id,
                    predecessor.source.namespace,
                    predecessor.source.source_record_id,
                )
                if source_key != predecessor_source_key:
                    raise ValueError(
                        "a note revision cannot cross tenant or source-record identity"
                    )
                if note.revision <= predecessor.revision:
                    raise ValueError("a successor revision must increase the revision number")
                if note.recorded_at < predecessor.recorded_at:
                    raise ValueError("a successor cannot be recorded before its predecessor")

        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(note_id: str) -> None:
            if note_id in visiting:
                raise ValueError("note lineage cannot contain a cycle")
            if note_id in visited:
                return
            visiting.add(note_id)
            for target in references[note_id]:
                visit(target)
            visiting.remove(note_id)
            visited.add(note_id)

        for note_id in references:
            visit(note_id)

        resolution_by_id = {row.resolution_id: row for row in self.resolutions}
        if len(resolution_by_id) != len(self.resolutions):
            raise ValueError("note history cannot contain duplicate resolution ids")
        resolution_references: dict[str, tuple[str, ...]] = {}
        for resolution in self.resolutions:
            if resolution.subject != self.subject:
                raise ValueError("lineage resolution must use the exact effective owner")
            branch_ids = {
                resolution.selected_successor_note_id,
                *resolution.rejected_successor_note_ids,
            }
            unknown = {resolution.conflict_root_note_id, *branch_ids} - set(by_id)
            if unknown:
                raise ValueError(
                    f"lineage resolution contains unknown note references: {sorted(unknown)}"
                )
            if any(
                by_id[note_id].predecessor_note_id != resolution.conflict_root_note_id
                for note_id in branch_ids
            ):
                raise ValueError("lineage resolution may select or reject only direct successors")
            if any(by_id[note_id].recorded_at > resolution.recorded_at for note_id in branch_ids):
                raise ValueError("lineage resolution cannot precede a branch it resolves")
            for predecessor_id in resolution.supersedes_resolution_ids:
                resolution_predecessor = resolution_by_id.get(predecessor_id)
                if resolution_predecessor is None:
                    raise ValueError("lineage resolution supersedes an unknown resolution")
                if resolution_predecessor.conflict_root_note_id != resolution.conflict_root_note_id:
                    raise ValueError("lineage resolution cannot cross conflict roots")
                if resolution_predecessor.recorded_at > resolution.recorded_at:
                    raise ValueError("lineage resolution cannot precede its predecessor")
            resolution_references[resolution.resolution_id] = resolution.supersedes_resolution_ids

        visiting.clear()
        visited.clear()

        def visit_resolution(resolution_id: str) -> None:
            if resolution_id in visiting:
                raise ValueError("lineage resolution cannot contain a cycle")
            if resolution_id in visited:
                return
            visiting.add(resolution_id)
            for target in resolution_references[resolution_id]:
                visit_resolution(target)
            visiting.remove(resolution_id)
            visited.add(resolution_id)

        for resolution_id in resolution_references:
            visit_resolution(resolution_id)
        return self


class NoteEvidenceBundle(BaseModel):
    """Validate a note graph against the existing evidence history it reuses."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    history: NoteHistory
    evidence_records: tuple[EvidenceRecord, ...]

    @model_validator(mode="after")
    def _evidence_preserves_owner_provenance_and_lineage(self) -> NoteEvidenceBundle:
        records = {record.record_id: record for record in self.evidence_records}
        if len(records) != len(self.evidence_records):
            raise ValueError("note evidence bundle cannot repeat an evidence record")
        notes = {note.note_id: note for note in self.history.revisions}
        for note in self.history.revisions:
            unknown = set(note.evidence_ids) - set(records)
            if unknown:
                raise ValueError(f"note names unknown evidence records: {sorted(unknown)}")
            for record_id in note.evidence_ids:
                record = records[record_id]
                if record.household_id != note.subject.household_id:
                    raise ValueError("note evidence cannot cross household ownership")
                if record.person_id != note.subject.person_id:
                    raise ValueError("note evidence cannot cross person ownership")
            primary = records[note.primary_evidence_id]
            if primary.underlying_event_key != note.underlying_event_key:
                raise ValueError("note and primary evidence must share one underlying event key")
            if primary.source_url != note.source.raw_statement_ref:
                raise ValueError("primary evidence source_url must equal the note raw reference")
            asserted_date = note.asserted_time.exact_date()
            if asserted_date is None:
                if primary.date_status is not DateStatus.undated or primary.source_date is not None:
                    raise ValueError(
                        "an inexact or unknown asserted time maps to undated evidence without "
                        "a fabricated source date"
                    )
            elif (
                primary.date_status is not DateStatus.dated or primary.source_date != asserted_date
            ):
                raise ValueError(
                    "day-precision asserted time must equal the primary evidence source date"
                )
            if primary.recorded_at != note.recorded_at:
                raise ValueError("note and primary evidence must share the durable recorded time")
            for verification in note.verification_evidence:
                record = records[verification.evidence_id]
                if record.recorded_at is None or record.recorded_at > note.recorded_at:
                    raise ValueError(
                        "verification evidence must be available when the note is recorded"
                    )
                if record.source_url != verification.source_ref:
                    raise ValueError("verification source reference must match its evidence record")
                same_source = canonical_note_source_identity(
                    record.source_url
                ) == canonical_note_source_identity(primary.source_url)
                if same_source or record.run_id == primary.run_id:
                    raise ValueError(
                        "verification evidence must have independent source provenance"
                    )
                if (
                    record.record_kind is not EvidenceRecordKind.assertion
                    or record.state is not ResearchClaimState.CONFIRMED
                    or record.temporal_status is EvidenceTemporalStatus.contradicted
                ):
                    raise ValueError(
                        "verification evidence must be a confirmed, non-contradicted assertion"
                    )
                if record.underlying_event_key != note.underlying_event_key:
                    raise ValueError(
                        "verification evidence must support the same event without extra credit"
                    )
            if note.context_kind is NoteContextKind.correction:
                if primary.record_kind is not EvidenceRecordKind.correction:
                    raise ValueError("a correction note requires correction-kind primary evidence")
                assert note.predecessor_note_id is not None
                predecessor = notes[note.predecessor_note_id]
                if primary.supersedes_record_id != predecessor.primary_evidence_id:
                    raise ValueError(
                        "a correction note and its evidence must supersede the same predecessor"
                    )
            if note.qualifies_note_id is not None:
                if primary.record_kind is not EvidenceRecordKind.qualifier:
                    raise ValueError("a qualifying note requires qualifier-kind primary evidence")
                qualified = notes[note.qualifies_note_id]
                if primary.qualifies_record_id != qualified.primary_evidence_id:
                    raise ValueError(
                        "a qualifying note and its evidence must qualify the same target"
                    )
        for resolution in self.history.resolutions:
            evidence = records.get(resolution.resolution_evidence_id)
            if evidence is None:
                raise ValueError("lineage resolution names unknown source evidence")
            if evidence.household_id != resolution.subject.household_id:
                raise ValueError("lineage resolution evidence cannot cross household ownership")
            if evidence.person_id != resolution.subject.person_id:
                raise ValueError("lineage resolution evidence cannot cross person ownership")
            if evidence.recorded_at != resolution.recorded_at:
                raise ValueError("lineage resolution must share its source evidence time")
            if (
                evidence.record_kind is not EvidenceRecordKind.correction
                or evidence.state is not ResearchClaimState.CONFIRMED
                or evidence.temporal_status is EvidenceTemporalStatus.contradicted
            ):
                raise ValueError(
                    "lineage resolution requires confirmed, non-contradicted correction evidence"
                )
            root = notes[resolution.conflict_root_note_id]
            if evidence.supersedes_record_id != root.primary_evidence_id:
                raise ValueError("lineage resolution evidence must correct the named conflict root")
        return self


def project_note_history(
    bundle: NoteEvidenceBundle,
    *,
    as_of: datetime,
    qualifications: tuple[NoteQualificationBinding, ...] = (),
) -> NoteContextSet:
    """Derive the bounded current context from immutable notes and sourced resolutions.

    Only terminal revisions are returned.  Every terminal below an unresolved successor
    fork is projected as disputed, and its cached qualification is cleared.  A resolution
    affects a fork only when one unambiguous resolution tip covers every direct successor
    visible at ``as_of``.
    """

    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("note history projection as_of must be timezone-aware")
    history = bundle.history
    visible = tuple(note for note in history.revisions if note.recorded_at <= as_of)
    by_id = {note.note_id: note for note in visible}
    children: dict[str, set[str]] = {}
    for note in visible:
        if note.predecessor_note_id is not None:
            children.setdefault(note.predecessor_note_id, set()).add(note.note_id)

    bindings = {binding.note_id: binding.qualification for binding in qualifications}
    if len(bindings) != len(qualifications):
        raise ValueError("note projection cannot repeat a qualification binding")
    unknown_bindings = set(bindings) - set(by_id)
    if unknown_bindings:
        raise ValueError(
            f"note projection contains unknown or future qualification bindings: {sorted(unknown_bindings)}"
        )

    visible_resolutions = tuple(row for row in history.resolutions if row.recorded_at <= as_of)
    superseded_resolution_ids = {
        predecessor_id
        for row in visible_resolutions
        for predecessor_id in row.supersedes_resolution_ids
    }
    resolution_tips: dict[str, list[NoteLineageResolution]] = {}
    for resolution in visible_resolutions:
        if resolution.resolution_id not in superseded_resolution_ids:
            resolution_tips.setdefault(resolution.conflict_root_note_id, []).append(resolution)

    def descends_from(note_id: str, ancestor_id: str) -> bool:
        cursor: str | None = note_id
        while cursor is not None:
            if cursor == ancestor_id:
                return True
            note = by_id.get(cursor)
            cursor = note.predecessor_note_id if note is not None else None
        return False

    suppressed_branch_roots: set[str] = set()
    unresolved_roots: set[str] = set()
    for root_id, successor_ids in children.items():
        if len(successor_ids) < 2:
            continue
        tips = resolution_tips.get(root_id, [])
        if len(tips) != 1:
            unresolved_roots.add(root_id)
            continue
        tip = tips[0]
        covered = {tip.selected_successor_note_id, *tip.rejected_successor_note_ids}
        if covered != successor_ids:
            unresolved_roots.add(root_id)
            continue
        suppressed_branch_roots.update(tip.rejected_successor_note_ids)

    terminal_ids = {note.note_id for note in visible} - set(children)
    contexts: list[NoteContext] = []
    for note_id in sorted(terminal_ids, key=lambda value: (by_id[value].recorded_at, value)):
        note = by_id[note_id]
        if note.subject != history.subject:
            continue
        if any(descends_from(note_id, root_id) for root_id in suppressed_branch_roots):
            continue
        conflicted = any(descends_from(note_id, root_id) for root_id in unresolved_roots)
        lifecycle = (
            NoteLifecycle.disputed
            if conflicted and note.lifecycle is NoteLifecycle.active
            else note.lifecycle
        )
        qualification = bindings.get(note_id, NoteQualification())
        if lifecycle is not NoteLifecycle.active:
            reason = (
                NoteQualificationReason.disputed_lineage
                if lifecycle is NoteLifecycle.disputed
                else NoteQualificationReason.inactive_revision
            )
            qualification = NoteQualification(
                state=NoteQualificationState.context_only,
                reason=reason,
            )
        contexts.append(
            NoteContext(
                note=note,
                effective_lifecycle=lifecycle,
                qualification=qualification,
                projected_at=as_of,
            )
        )
    return NoteContextSet(subject=history.subject, as_of=as_of, notes=tuple(contexts))


class NoteMeasurementCandidate(BaseModel):
    """Non-numeric note proposition submitted to the future #618 qualifier."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    note_id: str = Field(pattern=NOTE_ID_PATTERN)
    subject: NoteSubject
    proposition: str = Field(min_length=1, max_length=280)
    target_dimension: AssessmentDimension
    evidence_ids: tuple[EvidenceRecordId, ...] = Field(min_length=1)
    underlying_event_key: str = Field(min_length=1, max_length=240)
    feature_key: str = Field(min_length=1, max_length=120)

    @model_validator(mode="after")
    def _evidence_is_unique(self) -> NoteMeasurementCandidate:
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("candidate evidence_ids must be unique")
        return self


class NoteMeasurementReceipt(BaseModel):
    """Immutable #598 handoff binding a note proposition to one real measurement.

    The future #618 producer owns how the numeric measurement is built.  This receipt only
    makes one descriptive source-note input auditable: the complete nonnumeric candidate,
    source object, owner, evidence/event keys, and measurement travel under one content
    checksum.  Predictive features/models have their own aggregate adoption path; this
    receipt does not decide whether they may derive from already admitted measurements.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-measurement-receipt.v1"] = "note-measurement-receipt.v1"
    receipt_id: str = Field(pattern=r"^note-measurement-[0-9a-f]{64}$")
    candidate: NoteMeasurementCandidate
    feature_artifact_ref: str = Field(pattern=CHECKSUM_PATTERN)
    note_source_ref: str = Field(min_length=1, max_length=240)
    note_source_checksum: str = Field(pattern=CHECKSUM_PATTERN)
    measurement: DimensionMeasurement
    recorded_at: AwareDatetime
    content_checksum: str = Field(pattern=CHECKSUM_PATTERN)

    @model_validator(mode="after")
    def _measurement_and_identity_are_exact(self) -> NoteMeasurementReceipt:
        measurement = self.measurement
        candidate = self.candidate
        if measurement.kind is not MeasurementKind.descriptive:
            raise ValueError("a note receipt carries only a descriptive measurement")
        if measurement.dimension is not candidate.target_dimension:
            raise ValueError("note receipt measurement must target the candidate dimension")
        if measurement.household_id != candidate.subject.household_id:
            raise ValueError("note receipt measurement must retain the candidate household")
        if measurement.person_id != candidate.subject.person_id:
            raise ValueError("note receipt measurement must retain the candidate person owner")
        if candidate.underlying_event_key not in measurement.contributing_event_keys:
            raise ValueError("note receipt measurement must cite the candidate event key")
        payload = self.model_dump(mode="json", exclude={"receipt_id", "content_checksum"})
        checksum = hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
                "utf-8"
            )
        ).hexdigest()
        if self.content_checksum != checksum:
            raise ValueError("note measurement receipt content checksum does not match")
        if self.receipt_id != f"note-measurement-{checksum}":
            raise ValueError("note measurement receipt id does not match its content")
        return self


def build_note_measurement_receipt(
    context: NoteContext,
    candidate: NoteMeasurementCandidate,
    measurement: DimensionMeasurement,
    *,
    feature_artifact_ref: str,
    recorded_at: datetime,
) -> NoteMeasurementReceipt:
    """Build the exact receipt; source and candidate bindings are independently checked."""

    note = context.note
    if context.effective_lifecycle is not NoteLifecycle.active:
        raise ValueError("only an active effective note can produce a measurement receipt")
    if note.statement is None:
        raise ValueError("an omitted note assertion cannot produce a measurement receipt")
    if note.support_state is NoteSupportState.hearsay:
        raise ValueError("hearsay cannot produce a note measurement receipt")
    if candidate.note_id != note.note_id or candidate.subject != note.subject:
        raise ValueError("note measurement candidate must retain the exact note owner")
    if candidate.evidence_ids != note.evidence_ids:
        raise ValueError("note measurement candidate must retain the exact evidence sequence")
    if candidate.underlying_event_key != note.underlying_event_key:
        raise ValueError("note measurement candidate must retain the exact event identity")
    unchecked = NoteMeasurementReceipt.model_construct(
        receipt_id=f"note-measurement-{'0' * 64}",
        candidate=candidate,
        feature_artifact_ref=feature_artifact_ref,
        note_source_ref=note.source.raw_statement_ref,
        note_source_checksum=note.source.raw_statement_checksum,
        measurement=measurement,
        recorded_at=recorded_at,
        content_checksum="0" * 64,
    )
    payload = unchecked.model_dump(mode="json", exclude={"receipt_id", "content_checksum"})
    checksum = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    return NoteMeasurementReceipt(
        receipt_id=f"note-measurement-{checksum}",
        candidate=candidate,
        feature_artifact_ref=feature_artifact_ref,
        note_source_ref=note.source.raw_statement_ref,
        note_source_checksum=note.source.raw_statement_checksum,
        measurement=measurement,
        recorded_at=recorded_at,
        content_checksum=checksum,
    )


@runtime_checkable
class NoteMeasurementReceiptReader(Protocol):
    """Checksum-resolving receipt read supplied by the future #618 producer store."""

    def note_measurement_receipt_by_ref(
        self, content_checksum: str
    ) -> NoteMeasurementReceipt | None: ...


class NoteRenderContext(BaseModel):
    """Bounded #598 projection that #519 can adapt to its future ``RenderNote``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal["note-render-context.v1"] = "note-render-context.v1"
    note_id: str = Field(pattern=NOTE_ID_PATTERN)
    household_id: HouseholdId
    person_id: PersonId | None
    subject_kind: NoteSubjectKind
    effective_profile_id: ProfileId | None = None
    effective_owner_version: int = Field(ge=1)
    current_owner: bool = True
    author_state: NoteAuthorState
    author_ref: str | None = Field(default=None, min_length=1, max_length=240)
    author_display: str = Field(min_length=1, max_length=120)
    source_kind: NoteSourceKind
    source_ref: str = Field(min_length=1, max_length=240)
    source_record_id: str = Field(min_length=1, max_length=240)
    source_revision: str = Field(min_length=1, max_length=120)
    asserted_at: str | None
    asserted_precision: DatePrecision
    observed_at: str | None
    observed_precision: DatePrecision | None = None
    status: NoteLifecycle
    context_kind: NoteContextKind
    support_state: NoteSupportState
    promise_status: PromiseStatus | None = None
    statement: str | None = Field(default=None, min_length=1, max_length=280)
    omission_reason: NoteRenderOmissionReason | None = None
    history_ref: str | None = Field(default=None, min_length=1, max_length=400)
    superseded_by: str | None = Field(default=None, pattern=NOTE_ID_PATTERN)
    predecessor_note_id: str | None = Field(default=None, pattern=NOTE_ID_PATTERN)
    qualifies_note_id: str | None = Field(default=None, pattern=NOTE_ID_PATTERN)
    qualified_by_note_ids: tuple[str, ...] = ()
    correction_reason: str | None = Field(default=None, min_length=1, max_length=280)
    evidence_ids: tuple[EvidenceRecordId, ...] = Field(min_length=1)
    underlying_event_key: str = Field(min_length=1, max_length=240)
    qualification_state: NoteQualificationState
    qualification_reason: NoteQualificationReason
    raises_coverage: bool = False
    measurement_ref: str | None = Field(default=None, min_length=1, max_length=240)
    acceptance_decision_ref: str | None = Field(default=None, min_length=1, max_length=240)

    @model_validator(mode="after")
    def _coverage_requires_qualified_measurement(self) -> NoteRenderContext:
        qualified = self.measurement_ref is not None and self.acceptance_decision_ref is not None
        if (self.measurement_ref is None) != (self.acceptance_decision_ref is None):
            raise ValueError("measurement and acceptance decision references travel together")
        if self.raises_coverage and not qualified:
            raise ValueError(
                "raises_coverage requires both a qualified #618 measurement and its promoted "
                "#622 acceptance decision"
            )
        if self.status is not NoteLifecycle.active and self.raises_coverage:
            raise ValueError("inactive or disputed notes cannot raise coverage")
        # A source may explicitly declare a revision superseded without identifying its
        # replacement. Preserve that status without inventing a successor reference.
        if self.superseded_by is not None and self.status is not NoteLifecycle.superseded:
            raise ValueError("a successor id belongs only to superseded render context")
        if (self.statement is None) != (self.omission_reason is not None):
            raise ValueError("a render note carries either a statement or an omission reason")
        if (self.omission_reason is None) != (self.history_ref is None):
            raise ValueError("an omitted render note requires its durable history reference")
        if (
            not self.current_owner
            and self.omission_reason is not NoteRenderOmissionReason.old_owner
        ):
            raise ValueError("historical owners render only as an old_owner omission")
        if (
            self.raises_coverage
            and self.qualification_state is not NoteQualificationState.qualified
        ):
            raise ValueError("coverage requires a qualified note projection")
        if self.raises_coverage and (
            not self.current_owner
            or self.statement is None
            or self.support_state is NoteSupportState.hearsay
        ):
            raise ValueError(
                "only a current, directly supported note assertion can carry qualified coverage"
            )
        if self.qualification_state is NoteQualificationState.qualified:
            if self.qualification_reason is not NoteQualificationReason.qualified_measurement:
                raise ValueError("qualified render context requires qualified_measurement")
        elif self.qualification_reason is NoteQualificationReason.qualified_measurement:
            raise ValueError("qualified_measurement requires qualified render context")
        if self.author_state is NoteAuthorState.known and self.author_ref is None:
            raise ValueError("a known render-note author retains its author reference")
        if self.author_state is NoteAuthorState.unknown and (
            self.author_ref is not None or self.author_display != "Unknown author"
        ):
            raise ValueError("an unknown render-note author stays explicitly unknown")
        person_scoped = self.subject_kind is NoteSubjectKind.person
        if person_scoped != (self.person_id is not None) or person_scoped != (
            self.effective_profile_id is not None
        ):
            raise ValueError("render-note owner fields must retain the exact subject scope")
        NoteSourceTime(value=self.asserted_at, precision=self.asserted_precision)
        if (self.observed_at is None) != (self.observed_precision is None):
            raise ValueError("observed render-note time and precision travel together")
        if self.observed_precision is not None:
            NoteSourceTime(value=self.observed_at, precision=self.observed_precision)
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise ValueError("render-note evidence ids must be unique")
        if len(set(self.qualified_by_note_ids)) != len(self.qualified_by_note_ids):
            raise ValueError("render-note qualifier ids must be unique")
        if any(
            re.fullmatch(NOTE_ID_PATTERN, note_id) is None for note_id in self.qualified_by_note_ids
        ):
            raise ValueError("render-note qualifier ids must be note identities")
        if self.note_id in self.qualified_by_note_ids:
            raise ValueError("a render note cannot qualify itself")
        if self.promise_status is not None and self.context_kind is not NoteContextKind.promise:
            raise ValueError("render-note promise status belongs only to a promise")
        return self


def research_context_item(context: NoteContext) -> AttributedContextItem | None:
    """Project one active concise note into #616's existing research field."""

    note = context.note
    if context.effective_lifecycle is not NoteLifecycle.active or note.statement is None:
        return None
    author = note.source.author_display or "Unknown author"
    asserted = note.asserted_time.value or "unknown"
    observed = note.observed_time.value if note.observed_time is not None else None
    owner = "person" if note.subject.person_id is not None else "household"
    attribution = (
        f"owner={owner}; author={author}; source={note.source.kind.value}; "
        f"support={note.support_state.value}; asserted={asserted}; "
        f"observed={observed or 'unknown'}"
    )
    return AttributedContextItem(
        kind=AttributedContextKind.staff_note,
        statement=note.statement,
        attribution=attribution,
        source_ref=note.source.raw_statement_ref,
        as_of=(note.observed_time or note.asserted_time).exact_date(),
    )


def render_context(
    context: NoteContext,
    *,
    current_owner: bool = True,
    omission_reason: NoteRenderOmissionReason | None = None,
    history_ref: str | None = None,
    qualified_by_note_ids: tuple[str, ...] = (),
) -> NoteRenderContext | None:
    """Build the bounded #519 handoff without opening the raw-note vault object."""

    note = context.note
    if note.statement is None and history_ref is None:
        return None
    qualification = context.qualification
    rendered_omission = omission_reason
    if not current_owner:
        rendered_omission = NoteRenderOmissionReason.old_owner
    elif note.statement is None:
        assert note.context_omission_reason is not None
        rendered_omission = NoteRenderOmissionReason(note.context_omission_reason.value)
    return NoteRenderContext(
        note_id=note.note_id,
        household_id=note.subject.household_id,
        person_id=note.subject.person_id,
        subject_kind=note.subject.kind,
        effective_profile_id=note.subject.effective_profile_id,
        effective_owner_version=note.subject.effective_owner_version,
        current_owner=current_owner,
        author_state=note.source.author_state,
        author_ref=note.source.author_ref,
        author_display=note.source.author_display or "Unknown author",
        source_kind=note.source.kind,
        source_ref=note.source.raw_statement_ref,
        source_record_id=note.source.source_record_id,
        source_revision=note.source.source_revision,
        asserted_at=note.asserted_time.value,
        asserted_precision=note.asserted_time.precision,
        observed_at=note.observed_time.value if note.observed_time is not None else None,
        observed_precision=(
            note.observed_time.precision if note.observed_time is not None else None
        ),
        status=context.effective_lifecycle,
        context_kind=note.context_kind,
        support_state=note.support_state,
        promise_status=note.promise_status,
        statement=note.statement if rendered_omission is None else None,
        omission_reason=rendered_omission,
        history_ref=history_ref if rendered_omission is not None else None,
        superseded_by=context.superseded_by_note_id,
        predecessor_note_id=note.predecessor_note_id,
        qualifies_note_id=note.qualifies_note_id,
        qualified_by_note_ids=qualified_by_note_ids,
        correction_reason=note.correction_reason,
        evidence_ids=note.evidence_ids,
        underlying_event_key=note.underlying_event_key,
        qualification_state=qualification.state,
        qualification_reason=qualification.reason,
        raises_coverage=(
            qualification.state is NoteQualificationState.qualified
            and current_owner
            and rendered_omission is None
        ),
        measurement_ref=qualification.measurement_ref,
        acceptance_decision_ref=qualification.acceptance_decision_ref,
    )


@runtime_checkable
class NoteStore(Protocol):
    def append_note(self, note: AttributedNote) -> AttributedNote: ...

    def append_note_revision(
        self, note: AttributedNote, *, expected_current_id: str
    ) -> AttributedNote: ...

    def append_note_resolution(
        self, resolution: NoteLineageResolution
    ) -> NoteLineageResolution: ...

    def note_history(self, subject: NoteSubject) -> NoteHistory: ...

    def effective_note_context(
        self, subject: NoteSubject, *, as_of: datetime | None = None
    ) -> NoteContextSet: ...


@runtime_checkable
class NoteMeasurementQualifier(Protocol):
    """Injected #618/#622 seam; S1 deliberately supplies no implementation."""

    def qualify(
        self,
        candidate: NoteMeasurementCandidate,
        *,
        measurement_receipt: NoteMeasurementReceipt,
        adoption_candidate: AdoptionCandidate,
        accepted_decision: AcceptanceDecision,
    ) -> NoteQualification: ...


__all__ = [
    "AttributedNote",
    "ContextOmissionReason",
    "NoteAuthorState",
    "NoteContext",
    "NoteContextKind",
    "NoteContextSet",
    "NoteEvidenceBundle",
    "NoteHistory",
    "NoteLineageResolution",
    "NoteLifecycle",
    "NoteMeasurementCandidate",
    "NoteMeasurementReceipt",
    "NoteMeasurementReceiptReader",
    "NoteMeasurementQualifier",
    "NoteOwnerStore",
    "NoteQualification",
    "NoteQualificationBinding",
    "NoteQualificationReason",
    "NoteQualificationState",
    "NoteRenderOmissionReason",
    "NoteRenderContext",
    "NoteSource",
    "NoteSourceKind",
    "NoteSourceTime",
    "NoteStore",
    "NoteSubject",
    "NoteSubjectKind",
    "NoteSupportState",
    "NoteVerificationRef",
    "PromiseStatus",
    "build_note_measurement_receipt",
    "canonical_note_source_identity",
    "derive_import_note_id",
    "effective_note_subject",
    "note_subject_lineage",
    "project_note_history",
    "render_context",
    "research_context_item",
]
