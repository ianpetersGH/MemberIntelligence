"""Reviewed bootstrap-roster manifest for Issue #369.

The club spreadsheet has names and useful membership flags, but no upstream identifiers.
Importing it directly would make a row number or a mutable spelling the identity key.  This
module creates the review artifact that sits between those two states:

* source validation is strict and has a PII-safe aggregate projection;
* row identity is independent of CSV order;
* product household, person, and profile IDs are opaque and live in the reviewed manifest;
* uncertain name expansion is explicit instead of silently becoming research identity; and
* verification distinguishes a byte-for-byte replay from a harmless row reorder.

The apply function consumes only an approved manifest and writes through existing store
interfaces, keeping the first bulk write behind a human identity review.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import secrets
from collections import Counter
from contextlib import AbstractContextManager, contextmanager
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_contracts.domain import NewFact, Person, Provenance
from mip_contracts.enums import (
    DateStatus,
    IdentitySourceKind,
    PersonKind,
    SourceKind,
)
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.name_forms import attested_forms
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.source_chassis import canonical_json

from .canonical import candidate_name_key, normalize_name

MANIFEST_SCHEMA_VERSION = "bootstrap-roster-manifest-v2"
RECONCILIATION_SCHEMA_VERSION = "bootstrap-roster-reconciliation-v2"
NAME_REVIEW_SCHEMA_VERSION = "bootstrap-roster-name-review-v1"
SOURCE_ID = "bootstrap-club-roster-2026"
EXPECTED_HEADERS: tuple[str, ...] = (
    "last_name",
    "first_name_spouse_1",
    "first_name_spouse_2",
    "seasonal_membership",
    "new_member",
    "business_owner",
)
_FLAG_VALUES = frozenset({"Yes", "No"})
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_ALIAS_ATTESTED_REASON = "parenthetical_alias_attested"
_ALIAS_DECLINED_REASON = "parenthetical_alias_declined"


class NameInterpretation(StrEnum):
    household_surname = "household_surname"
    as_written = "as_written"


class AliasDisposition(StrEnum):
    attest = "attest"
    decline = "decline"


class ManifestReviewStatus(StrEnum):
    proposed = "proposed"
    approved = "approved"


class IdentityBinding(StrEnum):
    create = "create"
    existing = "existing"


class OverlapDisposition(StrEnum):
    same_person = "same_person"
    different_person = "different_person"


class ReconciliationDecision(StrEnum):
    pending = "pending"
    same_person = "same_person"
    different_person = "different_person"


class ReviewedNameOverlap(BaseModel):
    """One operator-dispositioned exact-name candidate embedded in the manifest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    existing_household_id: str = Field(min_length=1)
    existing_person_id: str = Field(min_length=1)
    existing_profile_id: str | None = None
    existing_display_name: str = Field(min_length=1)
    disposition: OverlapDisposition
    decision_ref: str = Field(min_length=1)


class BootstrapRosterProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_cell: Literal["primary", "spouse"]
    source_profile_key: str = Field(min_length=1)
    source_name_value: str = Field(min_length=1)
    person_id: str = Field(min_length=1)
    person_binding: IdentityBinding = IdentityBinding.create
    profile_id: str = Field(min_length=1)
    profile_binding: IdentityBinding = IdentityBinding.create
    display_name: str = Field(min_length=1)
    name_interpretation: NameInterpretation
    is_origin_profile: bool = False
    review_reasons: tuple[str, ...] = ()
    display_name_decision_ref: str | None = None
    reviewed_name_overlaps: tuple[ReviewedNameOverlap, ...] = ()

    @model_validator(mode="after")
    def _bindings_have_review_evidence(self) -> BootstrapRosterProfile:
        if (
            self.person_binding is IdentityBinding.create
            and re.fullmatch(r"bootstrap-person-[0-9a-f]{24}", self.person_id) is None
        ):
            raise ValueError("a new roster person requires an opaque bootstrap person ID")
        if (
            self.profile_binding is IdentityBinding.create
            and re.fullmatch(r"bootstrap-profile-[0-9a-f]{24}", self.profile_id) is None
        ):
            raise ValueError("a new roster profile requires an opaque bootstrap profile ID")
        same = [
            review
            for review in self.reviewed_name_overlaps
            if review.disposition is OverlapDisposition.same_person
        ]
        reviewed_people = [review.existing_person_id for review in self.reviewed_name_overlaps]
        if len(reviewed_people) != len(set(reviewed_people)):
            raise ValueError("a roster profile cannot review the same existing person twice")
        if self.person_binding is IdentityBinding.existing:
            if len(same) != 1 or same[0].existing_person_id != self.person_id:
                raise ValueError("an existing person binding requires one same-person decision")
        elif same:
            raise ValueError("a new person binding cannot claim a same-person decision")
        if self.profile_binding is IdentityBinding.existing and (
            self.person_binding is not IdentityBinding.existing
            or len(same) != 1
            or same[0].existing_profile_id != self.profile_id
        ):
            raise ValueError("an existing profile binding requires matching review evidence")
        if not self.review_reasons and self.display_name_decision_ref is not None:
            raise ValueError("an unflagged display name cannot claim review evidence")
        return self


class BootstrapRosterHousehold(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_row_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    household_id: str = Field(min_length=1)
    household_binding: IdentityBinding = IdentityBinding.create
    last_name: str = Field(min_length=1)
    seasonal_membership: bool
    new_member: bool
    business_owner: bool
    profiles: tuple[BootstrapRosterProfile, ...] = Field(min_length=1, max_length=2)

    @model_validator(mode="after")
    def _profile_cells_match_household_shape(self) -> BootstrapRosterHousehold:
        cells = tuple(profile.source_cell for profile in self.profiles)
        if not cells or cells[0] != "primary" or len(cells) != len(set(cells)):
            raise ValueError("a roster household needs one primary and at most one spouse cell")
        origins = sum(profile.is_origin_profile for profile in self.profiles)
        if self.household_binding is IdentityBinding.create:
            if re.fullmatch(r"bootstrap-household-[0-9a-f]{24}", self.household_id) is None:
                raise ValueError("a new roster household requires an opaque bootstrap household ID")
            if origins != 1:
                raise ValueError("a new roster household requires exactly one origin profile")
            if any(profile.person_binding is IdentityBinding.existing for profile in self.profiles):
                raise ValueError("a new household cannot contain an existing person binding")
        elif origins > 1:
            raise ValueError("an existing household can name at most one origin profile")
        return self


class BootstrapRosterManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[MANIFEST_SCHEMA_VERSION] = MANIFEST_SCHEMA_VERSION
    source_id: Literal[SOURCE_ID] = SOURCE_ID
    artifact_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    generated_at: datetime
    review_status: ManifestReviewStatus = ManifestReviewStatus.proposed
    reviewed_by: str | None = None
    review_decision_ref: str | None = None
    reviewed_at: datetime | None = None
    source_effective_date: date | None = None
    households: tuple[BootstrapRosterHousehold, ...] = Field(min_length=1)
    manifest_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _ids_and_review_are_consistent(self) -> BootstrapRosterManifest:
        household_ids = [row.household_id for row in self.households]
        people = [profile.person_id for row in self.households for profile in row.profiles]
        profiles = [profile.profile_id for row in self.households for profile in row.profiles]
        source_keys = [
            profile.source_profile_key for row in self.households for profile in row.profiles
        ]
        row_fingerprints = [row.source_row_fingerprint for row in self.households]
        for label, values in (
            ("household IDs", household_ids),
            ("person IDs", people),
            ("profile IDs", profiles),
            ("source profile keys", source_keys),
            ("source row fingerprints", row_fingerprints),
        ):
            if len(values) != len(set(values)):
                raise ValueError(f"bootstrap manifest has duplicate {label}")
        for household in self.households:
            same_households = {
                review.existing_household_id
                for profile in household.profiles
                for review in profile.reviewed_name_overlaps
                if review.disposition is OverlapDisposition.same_person
            }
            if household.household_binding is IdentityBinding.existing:
                if same_households != {household.household_id}:
                    raise ValueError(
                        "an existing household binding requires same-person review evidence"
                    )
            elif same_households:
                raise ValueError("a new household cannot claim a same-person review")
        review_fields = (
            self.reviewed_by,
            self.review_decision_ref,
            self.reviewed_at,
            self.source_effective_date,
        )
        if self.review_status is ManifestReviewStatus.approved and any(
            value is None for value in review_fields
        ):
            raise ValueError(
                "an approved roster manifest requires reviewer, decision ref, and time"
            )
        if self.review_status is ManifestReviewStatus.approved and any(
            profile.review_reasons and not profile.display_name_decision_ref
            for household in self.households
            for profile in household.profiles
        ):
            raise ValueError("an approved roster manifest has unresolved display-name review")
        if self.review_status is ManifestReviewStatus.proposed and any(
            value is not None for value in review_fields
        ):
            raise ValueError("a proposed roster manifest cannot claim review evidence")
        return self


class BootstrapRosterInspection(BaseModel):
    """The console-safe view: counts and checksums only, never member names."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_sha256: str
    source_content_checksum: str
    household_count: int
    profile_count: int
    single_profile_households: int
    seasonal_households: int
    new_member_households: int
    business_owner_households: int
    repeated_surname_groups: int
    duplicate_display_name_groups: int
    profiles_requiring_name_review: int
    multi_token_spouse_cells: int
    alias_notation_cells: int


class ManifestVerification(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["verified"] = "verified"
    artifact_exact: bool
    row_reordering_only: bool
    household_count: int
    profile_count: int
    profiles_requiring_name_review: int
    review_status: ManifestReviewStatus
    manifest_checksum: str


class ManifestApplyReceipt(BaseModel):
    """PII-safe receipt for an atomic roster apply or exact replay."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["complete"] = "complete"
    manifest_checksum: str
    source_content_checksum: str
    vault_path: str
    household_count: int
    households_bound_existing: int
    households_created: int
    person_count: int
    people_bound_existing: int
    people_created: int
    profile_count: int
    profiles_bound_existing: int
    profiles_created: int
    facts_written: int
    facts_reused: int
    applied_at: datetime


class ExistingNameOverlap(BaseModel):
    """PII-bearing attended review row; never printed by aggregate inspection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_profile_key: str
    manifest_household_id: str
    manifest_person_id: str
    manifest_profile_id: str
    manifest_display_name: str
    manifest_household_display_names: tuple[str, ...]
    existing_household_id: str
    existing_household_label: str
    existing_household_display_names: tuple[str, ...]
    existing_person_id: str
    existing_person_kind: PersonKind
    existing_profile_id: str | None = None
    existing_display_name: str
    existing_source_refs: tuple[str, ...]
    decision: ReconciliationDecision = ReconciliationDecision.pending
    decision_ref: str | None = None

    @model_validator(mode="after")
    def _decision_has_evidence(self) -> ExistingNameOverlap:
        if self.decision is ReconciliationDecision.pending and self.decision_ref is not None:
            raise ValueError("a pending overlap cannot claim decision evidence")
        if self.decision is not ReconciliationDecision.pending and not (
            self.decision_ref and self.decision_ref.strip()
        ):
            raise ValueError("a resolved overlap requires a decision reference")
        return self


class BootstrapRosterReconciliation(BaseModel):
    """Private, PII-bearing attended identity decision worksheet."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[RECONCILIATION_SCHEMA_VERSION] = RECONCILIATION_SCHEMA_VERSION
    manifest_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    generated_at: datetime
    overlaps: tuple[ExistingNameOverlap, ...]

    @model_validator(mode="after")
    def _candidate_rows_are_unique(self) -> BootstrapRosterReconciliation:
        keys = [
            (row.source_profile_key, row.existing_household_id, row.existing_person_id)
            for row in self.overlaps
        ]
        if len(keys) != len(set(keys)):
            raise ValueError("reconciliation contains a duplicate overlap candidate")
        return self


class DisplayNameReview(BaseModel):
    """One PII-bearing interpretation decision for a flagged roster name cell."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_profile_key: str = Field(min_length=1)
    source_cell: Literal["primary", "spouse"]
    source_name_value: str = Field(min_length=1)
    household_last_name: str = Field(min_length=1)
    proposed_display_name: str = Field(min_length=1)
    review_reasons: tuple[str, ...] = Field(min_length=1)
    reviewed_display_name: str | None = None
    decision_ref: str | None = None
    alias_disposition: AliasDisposition | None = None

    @model_validator(mode="after")
    def _decision_fields_are_paired(self) -> DisplayNameReview:
        reviewed = bool(self.reviewed_display_name and self.reviewed_display_name.strip())
        reference = bool(self.decision_ref and self.decision_ref.strip())
        if reviewed != reference:
            raise ValueError("a display-name decision requires both a name and decision reference")
        if self.alias_disposition is not None and not reviewed:
            raise ValueError("an alias disposition requires a completed display-name decision")
        if (
            self.alias_disposition is not None
            and "alias_notation_requires_display_name_review" not in (self.review_reasons)
        ):
            raise ValueError("an alias disposition requires parenthetical alias notation")
        return self


class BootstrapRosterNameReview(BaseModel):
    """Private worksheet for the interpretations that cannot be inferred from roster cells."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[NAME_REVIEW_SCHEMA_VERSION] = NAME_REVIEW_SCHEMA_VERSION
    manifest_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    generated_at: datetime
    reviews: tuple[DisplayNameReview, ...]

    @model_validator(mode="after")
    def _profile_rows_are_unique(self) -> BootstrapRosterNameReview:
        keys = [row.source_profile_key for row in self.reviews]
        if len(keys) != len(set(keys)):
            raise ValueError("name review contains a duplicate source profile")
        return self


class RosterAliasChange(BaseModel):
    """One reviewed alias addition for an already-imported roster person."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    person_id: str
    source_profile_key: str
    decision_ref: str
    additions: tuple[str, ...]
    name_variants_before: tuple[str, ...]
    name_variants_after: tuple[str, ...]


class RosterAliasSyncReceipt(BaseModel):
    """Deterministic diff emitted by roster alias sync."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["dry-run", "apply"]
    reviewed_profile_count: int
    alias_candidate_count: int
    person_update_count: int
    changes: tuple[RosterAliasChange, ...]


class BootstrapRosterStore(Protocol):
    """Existing store seams used by the importer; it owns every durable write."""

    inventory: tuple[object, ...]

    def transaction(self) -> AbstractContextManager[object]: ...

    def list_households(self) -> list[HouseholdId]: ...

    def snapshot(self, household: HouseholdId): ...

    def create_household(
        self,
        household: HouseholdId,
        label: str,
        *,
        people: list[Person] | None = None,
        applicable: set[str] | None = None,
        municipality: str | None = None,
    ) -> HouseholdId: ...

    def person_by_id(self, person_id: PersonId) -> Person | None: ...

    def add_person(self, person: Person) -> PersonId: ...

    def update_person_from_source(self, person: Person) -> None: ...

    def fill_person_identity_blanks(self, person: Person) -> None: ...

    def person_for_source(
        self, source_kind: IdentitySourceKind, upstream_id: str
    ) -> PersonId | None: ...

    def source_refs_for(self, person_id: PersonId) -> list[SourceRecordRef]: ...

    def record_source_ref(self, person_id: PersonId, ref: SourceRecordRef) -> None: ...

    def instantiate_profile(self, profile: PersonProfile) -> PersonProfile: ...

    def profile_for_person(
        self, household: HouseholdId, person: PersonId
    ) -> PersonProfile | None: ...

    def profiles_for_household(self, household: HouseholdId) -> tuple[PersonProfile, ...]: ...

    def facts_for(self, household: HouseholdId): ...

    def append(self, fact: NewFact): ...

    def link_fact_source_refs(self, fact_id: object, refs: list[SourceRecordRef]) -> None: ...


class _ParsedProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_cell: Literal["primary", "spouse"]
    source_name_value: str
    proposed_display_name: str
    name_interpretation: NameInterpretation
    review_reasons: tuple[str, ...]


class _ParsedRow(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_row_fingerprint: str
    last_name: str
    primary: str
    spouse: str
    seasonal_membership: bool
    new_member: bool
    business_owner: bool
    profiles: tuple[_ParsedProfile, ...]

    def content_document(self) -> dict[str, object]:
        return {
            "business_owner": self.business_owner,
            "last_name": self.last_name,
            "new_member": self.new_member,
            "primary": self.primary,
            "seasonal_membership": self.seasonal_membership,
            "spouse": self.spouse,
        }


class _ParsedRoster(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_sha256: str
    source_content_checksum: str
    rows: tuple[_ParsedRow, ...]


def _checksum(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def _clean(value: str | None, *, field: str, row_number: int, required: bool) -> str:
    cleaned = (value or "").strip()
    if required and not cleaned:
        raise ValueError(f"row {row_number}: {field} is required")
    if _CONTROL.search(cleaned):
        raise ValueError(f"row {row_number}: {field} contains a control character")
    return cleaned


def _flag(value: str | None, *, field: str, row_number: int) -> bool:
    cleaned = _clean(value, field=field, row_number=row_number, required=True)
    if cleaned not in _FLAG_VALUES:
        raise ValueError(f"row {row_number}: {field} must be exactly Yes or No")
    return cleaned == "Yes"


def _review_reasons(value: str, *, multi_token_spouse: bool = False) -> tuple[str, ...]:
    reasons: list[str] = []
    if multi_token_spouse:
        reasons.append("multi_token_spouse_name_requires_surname_interpretation")
    if "(" in value or ")" in value:
        reasons.append("alias_notation_requires_display_name_review")
    return tuple(reasons)


def _profiles(last_name: str, primary: str, spouse: str) -> tuple[_ParsedProfile, ...]:
    primary_display = f"{primary} {last_name}"
    result = [
        _ParsedProfile(
            source_cell="primary",
            source_name_value=primary,
            proposed_display_name=primary_display,
            name_interpretation=NameInterpretation.household_surname,
            review_reasons=_review_reasons(primary),
        )
    ]
    if spouse:
        multi_token = len(spouse.split()) > 1
        result.append(
            _ParsedProfile(
                source_cell="spouse",
                source_name_value=spouse,
                proposed_display_name=spouse if multi_token else f"{spouse} {last_name}",
                name_interpretation=(
                    NameInterpretation.as_written
                    if multi_token
                    else NameInterpretation.household_surname
                ),
                review_reasons=_review_reasons(spouse, multi_token_spouse=multi_token),
            )
        )
    return tuple(result)


def parse_roster(payload: bytes) -> _ParsedRoster:
    """Parse the exact bootstrap source contract and return an order-neutral snapshot."""

    artifact_sha256 = hashlib.sha256(payload).hexdigest()
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("bootstrap roster must be UTF-8 CSV") from exc
    reader = csv.DictReader(io.StringIO(text, newline=""))
    if tuple(reader.fieldnames or ()) != EXPECTED_HEADERS:
        raise ValueError(
            "bootstrap roster headers must exactly match: " + ",".join(EXPECTED_HEADERS)
        )

    rows: list[_ParsedRow] = []
    fingerprints: set[str] = set()
    for row_number, source in enumerate(reader, start=2):
        if source.get(None):
            raise ValueError(f"row {row_number}: unexpected extra CSV columns")
        last_name = _clean(
            source["last_name"], field="last_name", row_number=row_number, required=True
        )
        primary = _clean(
            source["first_name_spouse_1"],
            field="first_name_spouse_1",
            row_number=row_number,
            required=True,
        )
        spouse = _clean(
            source["first_name_spouse_2"],
            field="first_name_spouse_2",
            row_number=row_number,
            required=False,
        )
        document = {
            "business_owner": _flag(
                source["business_owner"], field="business_owner", row_number=row_number
            ),
            "last_name": last_name,
            "new_member": _flag(source["new_member"], field="new_member", row_number=row_number),
            "primary": primary,
            "seasonal_membership": _flag(
                source["seasonal_membership"],
                field="seasonal_membership",
                row_number=row_number,
            ),
            "spouse": spouse,
        }
        fingerprint = _checksum(document)
        if fingerprint in fingerprints:
            raise ValueError(f"row {row_number}: duplicate roster row")
        fingerprints.add(fingerprint)
        rows.append(
            _ParsedRow(
                source_row_fingerprint=fingerprint,
                profiles=_profiles(last_name, primary, spouse),
                **document,
            )
        )
    if not rows:
        raise ValueError("bootstrap roster contains no household rows")
    rows.sort(key=lambda row: row.source_row_fingerprint)
    content_checksum = _checksum([row.content_document() for row in rows])
    return _ParsedRoster(
        artifact_sha256=artifact_sha256,
        source_content_checksum=content_checksum,
        rows=tuple(rows),
    )


def inspect_roster(payload: bytes) -> BootstrapRosterInspection:
    parsed = parse_roster(payload)
    surnames = Counter(row.last_name.casefold() for row in parsed.rows)
    display_names = Counter(
        profile.proposed_display_name.casefold() for row in parsed.rows for profile in row.profiles
    )
    profiles = [profile for row in parsed.rows for profile in row.profiles]
    return BootstrapRosterInspection(
        artifact_sha256=parsed.artifact_sha256,
        source_content_checksum=parsed.source_content_checksum,
        household_count=len(parsed.rows),
        profile_count=len(profiles),
        single_profile_households=sum(len(row.profiles) == 1 for row in parsed.rows),
        seasonal_households=sum(row.seasonal_membership for row in parsed.rows),
        new_member_households=sum(row.new_member for row in parsed.rows),
        business_owner_households=sum(row.business_owner for row in parsed.rows),
        repeated_surname_groups=sum(count > 1 for count in surnames.values()),
        duplicate_display_name_groups=sum(count > 1 for count in display_names.values()),
        profiles_requiring_name_review=sum(bool(profile.review_reasons) for profile in profiles),
        multi_token_spouse_cells=sum(
            "multi_token_spouse_name_requires_surname_interpretation" in profile.review_reasons
            for profile in profiles
        ),
        alias_notation_cells=sum(
            "alias_notation_requires_display_name_review" in profile.review_reasons
            for profile in profiles
        ),
    )


def _opaque_id(kind: str) -> str:
    return f"bootstrap-{kind}-{secrets.token_hex(12)}"


def _manifest_checksum(manifest: BootstrapRosterManifest) -> str:
    return _checksum(manifest.model_dump(mode="json", exclude={"manifest_checksum"}))


def build_manifest(
    payload: bytes, *, generated_at: datetime | None = None
) -> BootstrapRosterManifest:
    parsed = parse_roster(payload)
    at = generated_at or datetime.now(tz=UTC)
    households: list[BootstrapRosterHousehold] = []
    for row in parsed.rows:
        profiles = tuple(
            BootstrapRosterProfile(
                source_cell=profile.source_cell,
                source_profile_key=f"{row.source_row_fingerprint}:{profile.source_cell}",
                source_name_value=profile.source_name_value,
                person_id=_opaque_id("person"),
                profile_id=_opaque_id("profile"),
                display_name=profile.proposed_display_name,
                name_interpretation=profile.name_interpretation,
                is_origin_profile=profile.source_cell == "primary",
                review_reasons=profile.review_reasons,
            )
            for profile in row.profiles
        )
        households.append(
            BootstrapRosterHousehold(
                source_row_fingerprint=row.source_row_fingerprint,
                household_id=_opaque_id("household"),
                last_name=row.last_name,
                seasonal_membership=row.seasonal_membership,
                new_member=row.new_member,
                business_owner=row.business_owner,
                profiles=profiles,
            )
        )
    provisional = BootstrapRosterManifest(
        artifact_sha256=parsed.artifact_sha256,
        source_content_checksum=parsed.source_content_checksum,
        generated_at=at,
        households=tuple(households),
        manifest_checksum="0" * 64,
    )
    return provisional.model_copy(update={"manifest_checksum": _manifest_checksum(provisional)})


def load_manifest(payload: bytes) -> BootstrapRosterManifest:
    manifest = _parse_manifest_unchecked(payload)
    if manifest.manifest_checksum != _manifest_checksum(manifest):
        raise ValueError("bootstrap roster manifest checksum does not match its content")
    return manifest


def _parse_manifest_unchecked(payload: bytes) -> BootstrapRosterManifest:
    try:
        return BootstrapRosterManifest.model_validate_json(payload)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid bootstrap roster manifest") from exc


def _verify_manifest_bindings(parsed: _ParsedRoster, manifest: BootstrapRosterManifest) -> None:
    if manifest.source_content_checksum != parsed.source_content_checksum:
        raise ValueError("roster content changed; correction/rebind review is required")
    parsed_by_fingerprint = {row.source_row_fingerprint: row for row in parsed.rows}
    if set(parsed_by_fingerprint) != {
        household.source_row_fingerprint for household in manifest.households
    }:
        raise ValueError("roster manifest does not cover the exact source household set")
    for household in manifest.households:
        row = parsed_by_fingerprint[household.source_row_fingerprint]
        source_profiles = {profile.source_cell: profile for profile in row.profiles}
        manifest_profiles = {profile.source_cell: profile for profile in household.profiles}
        if set(source_profiles) != set(manifest_profiles):
            raise ValueError("roster manifest profile cells do not match their source row")
        for cell, profile in manifest_profiles.items():
            if profile.source_name_value != source_profiles[cell].source_name_value:
                raise ValueError("roster manifest changed a source name value")
            if profile.source_profile_key != f"{row.source_row_fingerprint}:{cell}":
                raise ValueError("roster manifest source profile key is not canonical")


def approve_manifest(
    source: bytes,
    manifest_payload: bytes,
    *,
    reviewed_by: str,
    decision_ref: str,
    source_effective_date: date,
    reviewed_at: datetime | None = None,
) -> BootstrapRosterManifest:
    """Seal an edited proposal after one attended review of all profile identities."""

    reviewer = reviewed_by.strip()
    reference = decision_ref.strip()
    if not reviewer or not reference:
        raise ValueError("roster approval requires a named reviewer and decision reference")
    parsed = parse_roster(source)
    proposed = _parse_manifest_unchecked(manifest_payload)
    if proposed.review_status is not ManifestReviewStatus.proposed:
        raise ValueError("only a proposed roster manifest can be approved")
    _verify_manifest_bindings(parsed, proposed)
    at = reviewed_at or datetime.now(tz=UTC)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("roster review time must be timezone-aware")
    approved_document = proposed.model_dump(mode="python")
    approved_document.update(
        {
            "artifact_sha256": parsed.artifact_sha256,
            "review_status": ManifestReviewStatus.approved,
            "reviewed_by": reviewer,
            "review_decision_ref": reference,
            "reviewed_at": at,
            "source_effective_date": source_effective_date,
            "manifest_checksum": "0" * 64,
        }
    )
    approved = BootstrapRosterManifest.model_validate(approved_document)
    return approved.model_copy(update={"manifest_checksum": _manifest_checksum(approved)})


def verify_manifest(source: bytes, manifest_payload: bytes) -> ManifestVerification:
    parsed = parse_roster(source)
    manifest = load_manifest(manifest_payload)
    _verify_manifest_bindings(parsed, manifest)
    profile_count = sum(len(row.profiles) for row in manifest.households)
    review_count = sum(
        bool(profile.review_reasons) for row in manifest.households for profile in row.profiles
    )
    artifact_exact = manifest.artifact_sha256 == parsed.artifact_sha256
    return ManifestVerification(
        artifact_exact=artifact_exact,
        row_reordering_only=not artifact_exact,
        household_count=len(manifest.households),
        profile_count=profile_count,
        profiles_requiring_name_review=review_count,
        review_status=manifest.review_status,
        manifest_checksum=manifest.manifest_checksum,
    )


def _display_name_review_rows(
    manifest: BootstrapRosterManifest,
) -> tuple[DisplayNameReview, ...]:
    return tuple(
        DisplayNameReview(
            source_profile_key=profile.source_profile_key,
            source_cell=profile.source_cell,
            source_name_value=profile.source_name_value,
            household_last_name=household.last_name,
            proposed_display_name=profile.display_name,
            review_reasons=profile.review_reasons,
        )
        for household in manifest.households
        for profile in household.profiles
        if profile.review_reasons
    )


def build_name_review(
    manifest_payload: bytes, *, generated_at: datetime | None = None
) -> BootstrapRosterNameReview:
    """Build the private worksheet that precedes live-database name reconciliation."""

    manifest = load_manifest(manifest_payload)
    if manifest.review_status is not ManifestReviewStatus.proposed:
        raise ValueError("display-name review requires a proposed roster manifest")
    if any(
        profile.display_name_decision_ref
        or profile.reviewed_name_overlaps
        or profile.person_binding is IdentityBinding.existing
        for household in manifest.households
        for profile in household.profiles
    ):
        raise ValueError("roster manifest already contains identity review decisions")
    at = generated_at or datetime.now(tz=UTC)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("display-name review time must be timezone-aware")
    return BootstrapRosterNameReview(
        manifest_checksum=manifest.manifest_checksum,
        generated_at=at,
        reviews=_display_name_review_rows(manifest),
    )


def _display_name_candidate_document(review: DisplayNameReview) -> dict[str, object]:
    return review.model_dump(
        mode="json",
        exclude={"reviewed_display_name", "decision_ref", "alias_disposition"},
    )


def resolve_name_review(
    source: bytes,
    manifest_payload: bytes,
    review_payload: bytes,
) -> BootstrapRosterManifest:
    """Apply reviewed display names to a new checksummed proposal without touching storage."""

    parsed = parse_roster(source)
    manifest = load_manifest(manifest_payload)
    _verify_manifest_bindings(parsed, manifest)
    if manifest.review_status is not ManifestReviewStatus.proposed:
        raise ValueError("only a proposed roster manifest can resolve display names")
    try:
        review = BootstrapRosterNameReview.model_validate_json(review_payload)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid bootstrap roster name review") from exc
    if review.manifest_checksum != manifest.manifest_checksum:
        raise ValueError("name review was produced for a different roster manifest")
    unresolved = [
        row for row in review.reviews if not row.reviewed_display_name or not row.decision_ref
    ]
    if unresolved:
        raise ValueError(f"name review still has {len(unresolved)} pending decision(s)")
    current_candidates = sorted(
        canonical_json(_display_name_candidate_document(row))
        for row in _display_name_review_rows(manifest)
    )
    reviewed_candidates = sorted(
        canonical_json(_display_name_candidate_document(row)) for row in review.reviews
    )
    if current_candidates != reviewed_candidates:
        raise ValueError("name-review candidates are stale or edited; generate a fresh report")

    reviews_by_profile = {row.source_profile_key: row for row in review.reviews}
    households: list[BootstrapRosterHousehold] = []
    for household in manifest.households:
        profiles: list[BootstrapRosterProfile] = []
        for profile in household.profiles:
            decision = reviews_by_profile.get(profile.source_profile_key)
            if decision is None:
                profiles.append(profile)
                continue
            alias_review_reason = (
                (_ALIAS_ATTESTED_REASON,)
                if decision.alias_disposition is AliasDisposition.attest
                else (
                    (_ALIAS_DECLINED_REASON,)
                    if decision.alias_disposition is AliasDisposition.decline
                    else ()
                )
            )
            profiles.append(
                profile.model_copy(
                    update={
                        "display_name": (decision.reviewed_display_name or "").strip(),
                        "display_name_decision_ref": (decision.decision_ref or "").strip(),
                        "review_reasons": (*profile.review_reasons, *alias_review_reason),
                    }
                )
            )
        households.append(household.model_copy(update={"profiles": tuple(profiles)}))
    document = manifest.model_dump(mode="python")
    document.update(
        {
            "artifact_sha256": parsed.artifact_sha256,
            "households": tuple(households),
            "manifest_checksum": "0" * 64,
        }
    )
    provisional = BootstrapRosterManifest.model_validate(document)
    return provisional.model_copy(update={"manifest_checksum": _manifest_checksum(provisional)})


_ALIAS_NOTATION = re.compile(r"^\s*([^()]*)\s*\(\s*([^()]*)\s*\)\s*$")


def _roster_name_with_surname(value: str, surname: str) -> str:
    value = value.strip()
    value_tokens = normalize_name(value).split()
    surname_tokens = normalize_name(surname).split()
    if surname_tokens and value_tokens[-len(surname_tokens) :] == surname_tokens:
        return value
    return f"{value} {surname}".strip()


def _reviewed_alias_variant(review: DisplayNameReview) -> str | None:
    """Return the non-display parenthetical form only after an explicit review choice."""

    if (
        not review.reviewed_display_name
        or not review.decision_ref
        or review.alias_disposition is not AliasDisposition.attest
    ):
        return None
    match = _ALIAS_NOTATION.fullmatch(review.source_name_value)
    if match is None:
        return None
    outside, inside = (part.strip() for part in match.groups())
    if not outside or not inside:
        return None
    alternatives = (
        (_roster_name_with_surname(outside, review.household_last_name), inside),
        (_roster_name_with_surname(inside, review.household_last_name), outside),
    )
    chosen_key = normalize_name(review.reviewed_display_name)
    matches = [alias for display, alias in alternatives if normalize_name(display) == chosen_key]
    if len(matches) != 1:
        return None
    alias = matches[0]
    forms = attested_forms(review.reviewed_display_name, [alias])
    if len(forms) < 2 or not any(form.source == alias for form in forms[1:]):
        return None
    return alias


def _profile_name_review(
    household: BootstrapRosterHousehold, profile: BootstrapRosterProfile
) -> DisplayNameReview:
    base_reasons = tuple(
        reason
        for reason in profile.review_reasons
        if reason not in {_ALIAS_ATTESTED_REASON, _ALIAS_DECLINED_REASON}
    )
    alias_disposition = (
        AliasDisposition.attest
        if _ALIAS_ATTESTED_REASON in profile.review_reasons
        else (
            AliasDisposition.decline if _ALIAS_DECLINED_REASON in profile.review_reasons else None
        )
    )
    proposed = (
        profile.source_name_value
        if profile.name_interpretation is NameInterpretation.as_written
        else f"{profile.source_name_value} {household.last_name}"
    )
    return DisplayNameReview(
        source_profile_key=profile.source_profile_key,
        source_cell=profile.source_cell,
        source_name_value=profile.source_name_value,
        household_last_name=household.last_name,
        proposed_display_name=proposed,
        review_reasons=base_reasons,
        reviewed_display_name=(profile.display_name if profile.display_name_decision_ref else None),
        decision_ref=profile.display_name_decision_ref,
        alias_disposition=alias_disposition,
    )


def _profile_alias_variants(
    household: BootstrapRosterHousehold, profile: BootstrapRosterProfile
) -> list[str]:
    if _ALIAS_ATTESTED_REASON not in profile.review_reasons:
        return []
    alias = _reviewed_alias_variant(_profile_name_review(household, profile))
    return [] if alias is None else [alias]


def _load_name_review(review_payload: bytes) -> BootstrapRosterNameReview:
    try:
        return BootstrapRosterNameReview.model_validate_json(review_payload)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid bootstrap roster name review") from exc


def _validated_alias_reviews(
    manifest: BootstrapRosterManifest, review_payload: bytes
) -> tuple[DisplayNameReview, ...]:
    review = _load_name_review(review_payload)
    flagged = {
        profile.source_profile_key: (household, profile)
        for household in manifest.households
        for profile in household.profiles
        if profile.review_reasons
    }
    reviewed = {row.source_profile_key: row for row in review.reviews}
    if len(reviewed) != len(review.reviews):
        raise ValueError("name review contains a duplicate source profile")
    if set(reviewed) != set(flagged):
        raise ValueError("name review does not cover the manifest's flagged profiles")
    for source_profile_key, row in reviewed.items():
        household, profile = flagged[source_profile_key]
        expected = _profile_name_review(household, profile)
        immutable_fields = (
            "source_cell",
            "source_name_value",
            "household_last_name",
            "proposed_display_name",
            "review_reasons",
        )
        if any(getattr(row, field) != getattr(expected, field) for field in immutable_fields):
            raise ValueError("name-review candidates are stale or edited; generate a fresh report")
        if (
            row.reviewed_display_name != expected.reviewed_display_name
            or row.decision_ref != expected.decision_ref
            or row.alias_disposition != expected.alias_disposition
        ):
            raise ValueError("name review decisions do not match the imported manifest")
    return tuple(review.reviews)


@contextmanager
def _alias_sync_audit_actor(store: BootstrapRosterStore, actor: str):
    request_context = getattr(store, "request_context", None)
    if callable(request_context):
        with request_context(actor):
            yield
        return
    previous = getattr(store, "request_actor", None)
    if not hasattr(store, "request_actor"):
        raise TypeError("roster alias sync store cannot attach an audit actor")
    store.request_actor = actor
    try:
        yield
    finally:
        store.request_actor = previous


def sync_roster_aliases(
    store: BootstrapRosterStore,
    manifest_payload: bytes,
    review_payload: bytes,
    *,
    apply: bool,
) -> RosterAliasSyncReceipt:
    """Diff or apply reviewed roster aliases without changing later identity enrichment."""

    manifest = load_manifest(manifest_payload)
    if manifest.review_status is not ManifestReviewStatus.approved:
        raise ValueError("roster alias sync requires the approved imported manifest")
    reviews = _validated_alias_reviews(manifest, review_payload)
    profiles = {
        profile.source_profile_key: profile
        for household in manifest.households
        for profile in household.profiles
    }
    planned: list[tuple[Person, RosterAliasChange]] = []
    alias_candidate_count = 0
    for review in reviews:
        alias = _reviewed_alias_variant(review)
        if alias is None:
            continue
        alias_candidate_count += 1
        profile = profiles[review.source_profile_key]
        person_id = store.person_for_source(
            IdentitySourceKind.manual_seed,
            f"{SOURCE_ID}:{profile.source_profile_key}",
        )
        if person_id is None:
            raise ValueError(f"roster source profile is not imported: {profile.source_profile_key}")
        person = store.person_by_id(person_id)
        if person is None:
            raise ValueError(f"roster source profile resolves to a missing person: {person_id}")
        if normalize_name(person.full_name) != normalize_name(review.reviewed_display_name or ""):
            raise ValueError(
                f"roster source profile resolves to a different reviewed display name: {person_id}"
            )
        existing_keys = {normalize_name(value) for value in person.name_variants}
        if normalize_name(alias) in existing_keys:
            continue
        after = (*person.name_variants, alias)
        change = RosterAliasChange(
            person_id=str(person.person_id),
            source_profile_key=profile.source_profile_key,
            decision_ref=review.decision_ref or "",
            additions=(alias,),
            name_variants_before=tuple(person.name_variants),
            name_variants_after=after,
        )
        planned.append((person.model_copy(update={"name_variants": list(after)}), change))

    if apply and planned:
        with store.transaction():
            for expected_person, change in planned:
                current_id = store.person_for_source(
                    IdentitySourceKind.manual_seed,
                    f"{SOURCE_ID}:{change.source_profile_key}",
                )
                if current_id != expected_person.person_id:
                    raise ValueError("roster source identity changed during alias sync")
                person = store.person_by_id(expected_person.person_id)
                if person != expected_person.model_copy(
                    update={"name_variants": list(change.name_variants_before)}
                ):
                    raise ValueError("roster person changed during alias sync")
                with _alias_sync_audit_actor(store, f"alias-sync:{change.decision_ref}"):
                    store.update_person_from_source(
                        person.model_copy(
                            update={"name_variants": list(change.name_variants_after)}
                        )
                    )
    return RosterAliasSyncReceipt(
        mode="apply" if apply else "dry-run",
        reviewed_profile_count=len(reviews),
        alias_candidate_count=alias_candidate_count,
        person_update_count=len(planned),
        changes=tuple(change for _person, change in planned),
    )


def _source_ref(
    household: BootstrapRosterHousehold,
    profile: BootstrapRosterProfile,
    *,
    observed_at: datetime,
) -> SourceRecordRef:
    return SourceRecordRef(
        source_kind=IdentitySourceKind.manual_seed,
        upstream_id=f"{SOURCE_ID}:{profile.source_profile_key}",
        observed_at=observed_at,
        payload_fingerprint=_checksum(
            {
                "source_name_value": profile.source_name_value,
                "source_profile_key": profile.source_profile_key,
                "source_row_fingerprint": household.source_row_fingerprint,
            }
        ),
    )


def _people_for(household: BootstrapRosterHousehold, *, at: datetime) -> list[Person]:
    names = [profile.display_name for profile in household.profiles]
    people: list[Person] = []
    for index, profile in enumerate(household.profiles):
        spouse_name = names[1 - index] if len(names) == 2 else None
        people.append(
            Person(
                person_id=PersonId(profile.person_id),
                household_id=HouseholdId(household.household_id),
                full_name=profile.display_name,
                name_variants=_profile_alias_variants(household, profile),
                spouse_name=spouse_name,
                kind=(
                    PersonKind.member
                    if profile.source_cell == "primary"
                    else PersonKind.household_member
                ),
                age_band="unknown",
                created_at=at,
                updated_at=at,
            )
        )
    return people


def _assert_existing_person(existing: Person, expected: Person) -> None:
    if (
        existing.household_id != expected.household_id
        or existing.full_name != expected.full_name
        or existing.kind is not expected.kind
        or existing.age_band != expected.age_band
        or existing.spouse_name != expected.spouse_name
    ):
        raise ValueError("bootstrap person ID is already bound to different identity fields")


def _assert_bound_existing_person(existing: Person, expected: Person) -> None:
    if existing.household_id != expected.household_id or candidate_name_key(
        existing.full_name
    ) != candidate_name_key(expected.full_name):
        raise ValueError("reconciled person no longer matches the reviewed member identity")


def _assert_bound_existing_profile(
    existing: PersonProfile,
    household: BootstrapRosterHousehold,
    profile: BootstrapRosterProfile,
) -> None:
    if (
        str(existing.profile_id) != profile.profile_id
        or str(existing.household_id) != household.household_id
        or str(existing.person_id) != profile.person_id
        or candidate_name_key(existing.display_name) != candidate_name_key(profile.display_name)
        or existing.is_origin_profile != profile.is_origin_profile
    ):
        raise ValueError("reconciled profile no longer matches the reviewed member identity")


def _record_source_ref(store: BootstrapRosterStore, person: Person, ref: SourceRecordRef) -> bool:
    linked = store.person_for_source(ref.source_kind, ref.upstream_id)
    if linked is None:
        store.record_source_ref(person.person_id, ref)
        return True
    if linked != person.person_id:
        raise ValueError("bootstrap source profile key is already bound to another person")
    matches = [
        item
        for item in store.source_refs_for(person.person_id)
        if item.source_kind is ref.source_kind and item.upstream_id == ref.upstream_id
    ]
    if len(matches) != 1 or matches[0].payload_fingerprint != ref.payload_fingerprint:
        raise ValueError("bootstrap source profile changed; correction/rebind review is required")
    return False


def _fact_body(value: object, *, at: datetime) -> dict[str, object]:
    return {
        "value": value,
        "provenance": Provenance(
            value=value,
            source=SOURCE_ID,
            as_of=at,
            confidence=1.0,
        ).model_dump(mode="json"),
    }


def _write_household_facts(
    store: BootstrapRosterStore,
    household: BootstrapRosterHousehold,
    refs: list[SourceRecordRef],
    *,
    source_date: date,
    at: datetime,
) -> tuple[int, int]:
    household_id = HouseholdId(household.household_id)
    source_ref = f"{SOURCE_ID}:{household.source_row_fingerprint}"
    declarations: tuple[tuple[str, object], ...] = (
        ("membership.roster_class", "member"),
        ("membership.seasonal", household.seasonal_membership),
        ("membership.new_member", household.new_member),
        ("membership.business_owner", household.business_owner),
    )
    current = [fact for fact in store.facts_for(household_id) if fact.valid_to is None]
    written = 0
    reused = 0
    for category, value in declarations:
        body = _fact_body(value, at=at)
        existing = next(
            (
                fact
                for fact in current
                if fact.person_id is None
                and fact.category == category
                and fact.source_ref == source_ref
                and fact.body == body
            ),
            None,
        )
        if existing is not None:
            reused += 1
            continue
        fact_id = store.append(
            NewFact(
                household_id=household_id,
                category=category,
                body=body,
                source_kind=SourceKind.club_export,
                source_ref=source_ref,
                confidence=1.0,
                source_date=source_date,
                date_status=DateStatus.dated,
                created_by="ingest:bootstrap_roster",
            )
        )
        store.link_fact_source_refs(fact_id, refs)
        written += 1
    return written, reused


def find_existing_name_overlaps(
    store: BootstrapRosterStore, manifest_payload: bytes
) -> tuple[ExistingNameOverlap, ...]:
    """Find exact normalized names already attached to different product person IDs."""

    manifest = load_manifest(manifest_payload)
    existing: dict[str, list[Person]] = {}
    snapshots = {}
    for household_id in store.list_households():
        snapshot = store.snapshot(household_id)
        snapshots[household_id] = snapshot
        for person in snapshot.people:
            existing.setdefault(candidate_name_key(person.full_name), []).append(person)
    overlaps: list[ExistingNameOverlap] = []
    for household in manifest.households:
        for profile in household.profiles:
            for person in existing.get(candidate_name_key(profile.display_name), []):
                if str(person.person_id) == profile.person_id:
                    continue
                existing_profile = store.profile_for_person(person.household_id, person.person_id)
                existing_snapshot = snapshots[person.household_id]
                overlaps.append(
                    ExistingNameOverlap(
                        source_profile_key=profile.source_profile_key,
                        manifest_household_id=household.household_id,
                        manifest_person_id=profile.person_id,
                        manifest_profile_id=profile.profile_id,
                        manifest_display_name=profile.display_name,
                        manifest_household_display_names=tuple(
                            item.display_name for item in household.profiles
                        ),
                        existing_household_id=str(person.household_id),
                        existing_household_label=existing_snapshot.label,
                        existing_household_display_names=tuple(
                            item.full_name for item in existing_snapshot.people
                        ),
                        existing_person_id=str(person.person_id),
                        existing_person_kind=person.kind,
                        existing_profile_id=(
                            str(existing_profile.profile_id) if existing_profile else None
                        ),
                        existing_display_name=person.full_name,
                        existing_source_refs=tuple(
                            sorted(
                                f"{ref.source_kind.value}:{ref.upstream_id}"
                                for ref in store.source_refs_for(person.person_id)
                            )
                        ),
                    )
                )
    return tuple(
        sorted(
            overlaps,
            key=lambda row: (
                candidate_name_key(row.manifest_display_name),
                row.existing_person_id,
            ),
        )
    )


def build_reconciliation(
    store: BootstrapRosterStore,
    manifest_payload: bytes,
    *,
    generated_at: datetime | None = None,
) -> BootstrapRosterReconciliation:
    """Build a private worksheet whose candidate fields are rechecked before binding."""

    manifest = load_manifest(manifest_payload)
    if manifest.review_status is not ManifestReviewStatus.proposed:
        raise ValueError("roster reconciliation requires a proposed manifest")
    at = generated_at or datetime.now(tz=UTC)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("roster reconciliation time must be timezone-aware")
    return BootstrapRosterReconciliation(
        manifest_checksum=manifest.manifest_checksum,
        generated_at=at,
        overlaps=find_existing_name_overlaps(store, manifest_payload),
    )


def _candidate_document(overlap: ExistingNameOverlap) -> dict[str, object]:
    return overlap.model_dump(mode="json", exclude={"decision", "decision_ref"})


def resolve_reconciliation(
    store: BootstrapRosterStore,
    source: bytes,
    manifest_payload: bytes,
    reconciliation_payload: bytes,
) -> BootstrapRosterManifest:
    """Embed attended same/different-person decisions and bind approved existing IDs."""

    parsed = parse_roster(source)
    manifest = load_manifest(manifest_payload)
    _verify_manifest_bindings(parsed, manifest)
    if manifest.review_status is not ManifestReviewStatus.proposed:
        raise ValueError("only a proposed roster manifest can be reconciled")
    if any(
        profile.reviewed_name_overlaps
        or profile.person_binding is IdentityBinding.existing
        or profile.profile_binding is IdentityBinding.existing
        for household in manifest.households
        for profile in household.profiles
    ):
        raise ValueError("roster manifest already contains reconciliation decisions")
    try:
        reconciliation = BootstrapRosterReconciliation.model_validate_json(reconciliation_payload)
    except (ValueError, json.JSONDecodeError) as exc:
        raise ValueError("invalid bootstrap roster reconciliation") from exc
    if reconciliation.manifest_checksum != manifest.manifest_checksum:
        raise ValueError("reconciliation was produced for a different roster manifest")
    unresolved = [
        row for row in reconciliation.overlaps if row.decision is ReconciliationDecision.pending
    ]
    if unresolved:
        raise ValueError(f"reconciliation still has {len(unresolved)} pending identity decision(s)")

    current = find_existing_name_overlaps(store, manifest_payload)
    current_candidates = sorted((canonical_json(_candidate_document(row)) for row in current))
    reviewed_candidates = sorted(
        (canonical_json(_candidate_document(row)) for row in reconciliation.overlaps)
    )
    if current_candidates != reviewed_candidates:
        raise ValueError("reconciliation candidates are stale or edited; generate a fresh report")

    decisions_by_profile: dict[str, list[ExistingNameOverlap]] = {}
    for decision in reconciliation.overlaps:
        decisions_by_profile.setdefault(decision.source_profile_key, []).append(decision)

    reconciled_households: list[BootstrapRosterHousehold] = []
    for household in manifest.households:
        same_person_rows = [
            decision
            for profile in household.profiles
            for decision in decisions_by_profile.get(profile.source_profile_key, [])
            if decision.decision is ReconciliationDecision.same_person
        ]
        target_households = {row.existing_household_id for row in same_person_rows}
        if len(target_households) > 1:
            raise ValueError(
                "one roster household cannot bind people from different existing households"
            )
        target_household = next(iter(target_households), None)
        stored_profiles = (
            store.profiles_for_household(HouseholdId(target_household))
            if target_household is not None
            else ()
        )
        stored_profiles_by_person = {str(profile.person_id): profile for profile in stored_profiles}
        updated_profiles: list[BootstrapRosterProfile] = []
        for profile in household.profiles:
            decisions = decisions_by_profile.get(profile.source_profile_key, [])
            matches = [
                decision
                for decision in decisions
                if decision.decision is ReconciliationDecision.same_person
            ]
            if len(matches) > 1:
                raise ValueError("one roster profile cannot bind to multiple existing people")
            reviewed = tuple(
                ReviewedNameOverlap(
                    existing_household_id=decision.existing_household_id,
                    existing_person_id=decision.existing_person_id,
                    existing_profile_id=decision.existing_profile_id,
                    existing_display_name=decision.existing_display_name,
                    disposition=OverlapDisposition(decision.decision.value),
                    decision_ref=(decision.decision_ref or "").strip(),
                )
                for decision in decisions
            )
            if not matches:
                origin = profile.is_origin_profile if not stored_profiles else False
                updated_profiles.append(
                    profile.model_copy(
                        update={
                            "is_origin_profile": origin,
                            "reviewed_name_overlaps": reviewed,
                        }
                    )
                )
                continue
            match = matches[0]
            stored_profile = stored_profiles_by_person.get(match.existing_person_id)
            if (stored_profile is None) != (match.existing_profile_id is None):
                raise ValueError("existing profile state changed; generate a fresh reconciliation")
            if stored_profile is not None and str(stored_profile.profile_id) != (
                match.existing_profile_id
            ):
                raise ValueError("existing profile state changed; generate a fresh reconciliation")
            updated_profiles.append(
                profile.model_copy(
                    update={
                        "person_id": match.existing_person_id,
                        "person_binding": IdentityBinding.existing,
                        "profile_id": (match.existing_profile_id or profile.profile_id),
                        "profile_binding": (
                            IdentityBinding.existing
                            if match.existing_profile_id is not None
                            else IdentityBinding.create
                        ),
                        "is_origin_profile": (
                            stored_profile.is_origin_profile
                            if stored_profile is not None
                            else profile.is_origin_profile
                        ),
                        "reviewed_name_overlaps": reviewed,
                    }
                )
            )
        reconciled_households.append(
            household.model_copy(
                update={
                    "household_id": target_household or household.household_id,
                    "household_binding": (
                        IdentityBinding.existing
                        if target_household is not None
                        else IdentityBinding.create
                    ),
                    "profiles": tuple(updated_profiles),
                }
            )
        )

    provisional_document = manifest.model_dump(mode="python")
    provisional_document.update(
        {
            "artifact_sha256": parsed.artifact_sha256,
            "households": tuple(reconciled_households),
            "manifest_checksum": "0" * 64,
        }
    )
    provisional = BootstrapRosterManifest.model_validate(provisional_document)
    return provisional.model_copy(update={"manifest_checksum": _manifest_checksum(provisional)})


def _is_reviewed_different_person(
    manifest: BootstrapRosterManifest, overlap: ExistingNameOverlap
) -> bool:
    for household in manifest.households:
        for profile in household.profiles:
            if profile.source_profile_key != overlap.source_profile_key:
                continue
            return any(
                review.disposition is OverlapDisposition.different_person
                and review.existing_household_id == overlap.existing_household_id
                and review.existing_person_id == overlap.existing_person_id
                and candidate_name_key(review.existing_display_name)
                == candidate_name_key(overlap.existing_display_name)
                for review in profile.reviewed_name_overlaps
            )
    return False


def apply_manifest(
    store: BootstrapRosterStore,
    source: bytes,
    manifest_payload: bytes,
    *,
    vault_path: str,
    applied_at: datetime | None = None,
) -> ManifestApplyReceipt:
    """Atomically materialize one approved roster through the existing identity/profile spine."""

    parsed = parse_roster(source)
    manifest = load_manifest(manifest_payload)
    _verify_manifest_bindings(parsed, manifest)
    if manifest.review_status is not ManifestReviewStatus.approved:
        raise ValueError("roster apply requires an approved manifest")
    assert manifest.reviewed_at is not None
    assert manifest.source_effective_date is not None
    at = applied_at or datetime.now(tz=UTC)
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError("roster apply time must be timezone-aware")
    overlaps = find_existing_name_overlaps(store, manifest_payload)
    unreviewed_overlaps = [
        overlap for overlap in overlaps if not _is_reviewed_different_person(manifest, overlap)
    ]
    if unreviewed_overlaps:
        raise ValueError(
            f"roster apply found {len(unreviewed_overlaps)} unreviewed exact-name "
            "identity overlap(s); "
            "attended reconciliation is required before any write"
        )

    households_created = 0
    people_created = 0
    profiles_created = 0
    facts_written = 0
    facts_reused = 0
    with store.transaction():
        known_households = set(store.list_households())
        for household in manifest.households:
            household_id = HouseholdId(household.household_id)
            expected_people = _people_for(household, at=manifest.reviewed_at)
            people_by_id = {str(person.person_id): person for person in expected_people}
            label = f"{expected_people[0].full_name} Household"
            household_exists = household_id in known_households
            if not household_exists:
                if household.household_binding is IdentityBinding.existing:
                    raise ValueError("reconciled existing household no longer exists")
                store.create_household(
                    household_id,
                    label,
                    people=expected_people,
                    applicable={str(item.slot_name) for item in store.inventory},
                    municipality=None,
                )
                households_created += 1
                people_created += len(expected_people)
                known_households.add(household_id)
            else:
                if (
                    household.household_binding is IdentityBinding.create
                    and store.snapshot(household_id).label != label
                ):
                    raise ValueError("bootstrap household ID is already bound to a different label")
                for profile in household.profiles:
                    person = people_by_id[profile.person_id]
                    existing_person = store.person_by_id(PersonId(profile.person_id))
                    if existing_person is None:
                        if profile.person_binding is IdentityBinding.existing:
                            raise ValueError("reconciled existing person no longer exists")
                        store.add_person(person)
                        people_created += 1
                    elif profile.person_binding is IdentityBinding.existing:
                        _assert_bound_existing_person(existing_person, person)
                        merged_variants = list(
                            dict.fromkeys([*existing_person.name_variants, *person.name_variants])
                        )
                        if (
                            existing_person.kind is not person.kind
                            or merged_variants != existing_person.name_variants
                        ):
                            store.update_person_from_source(
                                existing_person.model_copy(
                                    update={
                                        "kind": person.kind,
                                        "name_variants": merged_variants,
                                        "updated_at": manifest.reviewed_at,
                                    }
                                )
                            )
                        store.fill_person_identity_blanks(person)
                    else:
                        _assert_existing_person(existing_person, person)

            refs: list[SourceRecordRef] = []
            ordered_profiles = sorted(
                household.profiles,
                key=lambda profile: (not profile.is_origin_profile, profile.source_cell),
            )
            for profile in ordered_profiles:
                expected_person = people_by_id[profile.person_id]
                person = store.person_by_id(expected_person.person_id)
                if person is None:
                    raise ValueError("roster person was not materialized")
                ref = _source_ref(household, profile, observed_at=manifest.reviewed_at)
                _record_source_ref(store, person, ref)
                refs.append(ref)
                existing_profile = store.profile_for_person(household_id, person.person_id)
                if profile.profile_binding is IdentityBinding.existing:
                    if existing_profile is None:
                        raise ValueError("reconciled existing profile no longer exists")
                    _assert_bound_existing_profile(existing_profile, household, profile)
                    continue
                expected_profile = PersonProfile(
                    profile_id=ProfileId(profile.profile_id),
                    household_id=household_id,
                    person_id=person.person_id,
                    display_name=profile.display_name,
                    instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                    instantiation_source_ref=(
                        f"{SOURCE_ID}:{profile.source_profile_key}:"
                        f"manifest:{manifest.manifest_checksum}"
                    ),
                    instantiated_at=manifest.reviewed_at,
                    is_origin_profile=profile.is_origin_profile,
                )
                stored_profile = store.instantiate_profile(expected_profile)
                if existing_profile is None:
                    profiles_created += 1
                if stored_profile.profile_id != expected_profile.profile_id:
                    raise ValueError("bootstrap person is already bound to another profile")

            written, reused = _write_household_facts(
                store,
                household,
                refs,
                source_date=manifest.source_effective_date,
                at=manifest.reviewed_at,
            )
            facts_written += written
            facts_reused += reused

    profile_count = sum(len(row.profiles) for row in manifest.households)
    return ManifestApplyReceipt(
        manifest_checksum=manifest.manifest_checksum,
        source_content_checksum=manifest.source_content_checksum,
        vault_path=vault_path,
        household_count=len(manifest.households),
        households_bound_existing=sum(
            row.household_binding is IdentityBinding.existing for row in manifest.households
        ),
        households_created=households_created,
        person_count=profile_count,
        people_bound_existing=sum(
            profile.person_binding is IdentityBinding.existing
            for row in manifest.households
            for profile in row.profiles
        ),
        people_created=people_created,
        profile_count=profile_count,
        profiles_bound_existing=sum(
            profile.profile_binding is IdentityBinding.existing
            for row in manifest.households
            for profile in row.profiles
        ),
        profiles_created=profiles_created,
        facts_written=facts_written,
        facts_reused=facts_reused,
        applied_at=at,
    )


__all__ = [
    "EXPECTED_HEADERS",
    "AliasDisposition",
    "MANIFEST_SCHEMA_VERSION",
    "NAME_REVIEW_SCHEMA_VERSION",
    "RECONCILIATION_SCHEMA_VERSION",
    "SOURCE_ID",
    "BootstrapRosterInspection",
    "BootstrapRosterManifest",
    "BootstrapRosterNameReview",
    "BootstrapRosterHousehold",
    "BootstrapRosterProfile",
    "BootstrapRosterReconciliation",
    "BootstrapRosterStore",
    "RosterAliasChange",
    "RosterAliasSyncReceipt",
    "ExistingNameOverlap",
    "DisplayNameReview",
    "IdentityBinding",
    "ManifestApplyReceipt",
    "ManifestReviewStatus",
    "ManifestVerification",
    "NameInterpretation",
    "OverlapDisposition",
    "ReconciliationDecision",
    "ReviewedNameOverlap",
    "apply_manifest",
    "approve_manifest",
    "build_reconciliation",
    "build_name_review",
    "build_manifest",
    "find_existing_name_overlaps",
    "inspect_roster",
    "load_manifest",
    "parse_roster",
    "resolve_name_review",
    "resolve_reconciliation",
    "sync_roster_aliases",
    "verify_manifest",
]
