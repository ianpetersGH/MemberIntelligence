"""Typed, sourced contact-point contracts (issue #616)."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .domain import Fact, Person
from .enums import SourceKind
from .ids import HouseholdId, PersonId
from .privacy import EMAIL, PHONE, ContactDetail, find_contact_details

if TYPE_CHECKING:
    from .evidence import EvidenceRecord, EvidenceSubjectAttribution


class ContactKind(StrEnum):
    phone = "phone"
    email = "email"


class ContactSourceKind(StrEnum):
    operator_seed = "operator_seed"
    roster = "roster"
    first_party = "first_party"
    research = "research"
    retrieval = "retrieval"


def normalize_contact(kind: ContactKind | str, value: str) -> str:
    """Return the stable comparison form for a typed contact point."""
    contact_kind = ContactKind(kind)
    normalized = value.strip()
    expected = EMAIL if contact_kind is ContactKind.email else PHONE
    if find_contact_details(normalized) != [ContactDetail(kind=expected, text=normalized)]:
        raise ValueError(f"{value!r} is not a recognized {contact_kind.value} contact point")
    if contact_kind is ContactKind.email:
        return normalized.casefold()
    digits = "".join(character for character in normalized if character.isdigit())
    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    return digits


@dataclass(frozen=True)
class ContactAnchor:
    kind: ContactKind
    value: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "kind", ContactKind(self.kind))
        object.__setattr__(self, "value", " ".join(self.value.split()))
        normalize_contact(self.kind, self.value)


class ContactRecordDetail(BaseModel):
    """A research evidence payload for one recognized contact point."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    subtype: Literal["contact_point"] = "contact_point"
    kind: ContactKind
    value: str = Field(min_length=1)
    value_norm: str = Field(min_length=1)
    label: str | None = Field(default=None, min_length=1, max_length=120)

    @model_validator(mode="after")
    def _value_is_typed_and_normalized(self) -> ContactRecordDetail:
        expected = normalize_contact(self.kind, self.value)
        if self.value_norm != expected:
            raise ValueError(f"value_norm must be {expected!r} for this {self.kind.value}")
        return self


@dataclass(frozen=True)
class ContactField:
    kind: ContactKind
    value: str
    value_norm: str
    label: str | None
    person_id: PersonId | None
    household_id: HouseholdId
    source_kind: ContactSourceKind
    source_ref: str
    source_url: str | None
    source_date: date | None
    attribution: EvidenceSubjectAttribution
    recorded_at: datetime

    def __post_init__(self) -> None:
        if self.value_norm != normalize_contact(self.kind, self.value):
            raise ValueError("contact field value_norm does not match value")
        if not self.source_ref.strip():
            raise ValueError("contact field requires source_ref provenance")
        if self.recorded_at.tzinfo is None:
            raise ValueError("contact field recorded_at must be timezone-aware")


class ContactRenderPolicy(StrEnum):
    redact = "redact"
    labelled_block = "labelled_block"
    verbatim = "verbatim"


DEFAULT_CLIENT_POLICY = ContactRenderPolicy.labelled_block
DEFAULT_AUDIT_POLICY = ContactRenderPolicy.verbatim


def _fact_source_kind(source_kind: SourceKind) -> ContactSourceKind | None:
    if source_kind is SourceKind.operator_seed:
        return ContactSourceKind.operator_seed
    if source_kind is SourceKind.club_export:
        return ContactSourceKind.roster
    if source_kind in {SourceKind.person_research, SourceKind.llm_research}:
        return ContactSourceKind.research
    return None


def contact_fields_for(
    people: Sequence[Person],
    facts: Iterable[Fact],
    evidence_records: Iterable[EvidenceRecord],
) -> tuple[ContactField, ...]:
    """Project effective identity facts and typed research records deterministically."""
    from .enums import ResearchClaimState
    from .evidence import EvidenceSubjectAttribution, EvidenceTemporalStatus

    person_households = {person.person_id: person.household_id for person in people}
    scoped_households = set(person_households.values())
    rows: list[ContactField] = []
    for fact in facts:
        if fact.valid_to is not None or fact.category not in {"identity.phone", "identity.email"}:
            continue
        kind = ContactKind(fact.category.removeprefix("identity."))
        value = fact.body.get("value")
        if not isinstance(value, str) or not fact.source_ref:
            continue
        if fact.person_id is None or fact.person_id not in person_households:
            continue
        household_id = person_households[fact.person_id]
        if fact.household_id is not None and fact.household_id != household_id:
            continue
        source_kind = _fact_source_kind(fact.source_kind)
        if source_kind is None:
            continue
        try:
            value_norm = normalize_contact(kind, value)
        except ValueError:
            continue
        rows.append(
            ContactField(
                kind=kind,
                value=value,
                value_norm=value_norm,
                label=fact.body.get("label") if isinstance(fact.body.get("label"), str) else None,
                person_id=fact.person_id,
                household_id=household_id,
                source_kind=source_kind,
                source_ref=fact.source_ref,
                source_url=fact.source_url,
                source_date=fact.source_date,
                attribution=EvidenceSubjectAttribution.primary_person,
                recorded_at=fact.retrieved_at,
            )
        )

    records = [
        record
        for record in evidence_records
        if record.household_id in scoped_households
        and (
            record.person_id is None
            or person_households.get(record.person_id) == record.household_id
        )
    ]
    records_by_id = {record.record_id: record for record in records}
    superseded = {
        record.supersedes_record_id
        for record in records
        if record.supersedes_record_id is not None
        and (target := records_by_id.get(record.supersedes_record_id)) is not None
        and target.household_id == record.household_id
        and target.person_id == record.person_id
    }
    for record in records:
        detail = record.detail
        if (
            record.record_id in superseded
            or not isinstance(detail, ContactRecordDetail)
            or record.effective_to is not None
            or record.state is not ResearchClaimState.CONFIRMED
            or record.temporal_status
            in {
                EvidenceTemporalStatus.historical,
                EvidenceTemporalStatus.future_announced,
                EvidenceTemporalStatus.contradicted,
            }
            or record.disputed_field is not None
            or record.recorded_at is None
        ):
            continue
        rows.append(
            ContactField(
                kind=detail.kind,
                value=detail.value,
                value_norm=detail.value_norm,
                label=detail.label,
                person_id=record.person_id,
                household_id=record.household_id,
                source_kind=ContactSourceKind.research,
                source_ref=str(record.claim_id),
                source_url=record.source_url,
                source_date=record.source_date,
                attribution=record.subject_attribution,
                recorded_at=record.recorded_at,
            )
        )
    return tuple(
        sorted(
            rows,
            key=lambda row: (
                str(row.household_id),
                str(row.person_id or ""),
                row.kind.value,
                row.value_norm,
                row.recorded_at,
                row.source_ref,
            ),
        )
    )


__all__ = [
    "DEFAULT_AUDIT_POLICY",
    "DEFAULT_CLIENT_POLICY",
    "ContactAnchor",
    "ContactField",
    "ContactKind",
    "ContactRecordDetail",
    "ContactRenderPolicy",
    "ContactSourceKind",
    "contact_fields_for",
    "normalize_contact",
]
