"""Profiled-adult contracts and the household projection (ADR-0023).

The profile is deliberately a separate, frozen contract rather than an optional field on
``Person``. A person may exist in the identity spine without being an adult the club is
allowed to research. Conversely, every ``PersonProfile`` is an explicit, auditable grant
to give that person the full research and slot surface.

``legacy_single_subject`` is intentionally present only to represent the migration of
pre-gate households. It is *not* a runtime instantiation basis; the pure gate in
``mip_research.profiles`` admits only the three bases the operator ruled for new profiles.

After an identity repair, current-state readers use the profile's effective slots: the
base rows overlaid by the latest person-addressed repair assignment, while a superseded
profile contributes only UNKNOWN slots. Frozen base rows and historical projection
receipts remain unchanged.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    model_validator,
)

from .domain import ScoreRow, Slot
from .enums import SlotState
from .ids import FactId, HouseholdId, PersonId, ProfileId
from .timeutil import require_aware

AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ProfileInstantiationBasis(StrEnum):
    """The persisted profile-origin vocabulary.

    The first three values are the complete runtime gate. The final value can only be
    written by the original person-profiles migration (now folded into the baseline)
    for a profile that predates the gate; modelling that
    historical fact avoids inventing either a first-party record or a human action.
    """

    first_party_declaration = "first_party_declaration"
    first_party_co_party = "first_party_co_party"
    operator = "operator"
    legacy_single_subject = "legacy_single_subject"


RUNTIME_PROFILE_INSTANTIATION_BASES: frozenset[ProfileInstantiationBasis] = frozenset(
    {
        ProfileInstantiationBasis.first_party_declaration,
        ProfileInstantiationBasis.first_party_co_party,
        ProfileInstantiationBasis.operator,
    }
)


class ProfileResearchPosture(StrEnum):
    not_yet_researched = "not_yet_researched"
    confirmed = "confirmed"
    ambiguous = "ambiguous"
    thin = "thin"


class PersonProfile(BaseModel):
    """An identity-confirmed adult's immutable profile origin and mutable research cadence."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile_id: ProfileId
    household_id: HouseholdId
    person_id: PersonId
    display_name: NonBlank
    instantiation_basis: ProfileInstantiationBasis
    #: Exact first-party record, operator disposition, or the migration marker for legacy
    #: profiles. It is never explanatory free text.
    instantiation_source_ref: NonBlank | None = None
    #: Required exactly for a human operator disposition; migration is intentionally not
    #: represented as a human act.
    instantiated_by_human: NonBlank | None = None
    instantiated_at: AwareDatetime
    research_posture: ProfileResearchPosture = ProfileResearchPosture.not_yet_researched
    last_research_attempt_at: AwareDatetime | None = None
    next_refresh_due_at: AwareDatetime | None = None
    is_origin_profile: bool = False

    @model_validator(mode="after")
    def _origin_is_auditable(self) -> PersonProfile:
        if self.instantiation_basis is ProfileInstantiationBasis.operator:
            if self.instantiated_by_human is None:
                raise ValueError("operator profile instantiation requires a named human")
            if self.instantiation_source_ref is None:
                raise ValueError("operator profile instantiation requires a disposition id")
        elif self.instantiation_basis is ProfileInstantiationBasis.legacy_single_subject:
            if self.instantiated_by_human is not None:
                raise ValueError("legacy migration profiles cannot fabricate a human instantiator")
            if self.instantiation_source_ref != "migration:0061_person_profiles":
                raise ValueError("legacy migration profiles require the 0061 migration marker")
            if not self.is_origin_profile:
                raise ValueError("legacy migration profiles are the household origin only")
        else:
            if self.instantiated_by_human is not None:
                raise ValueError("first-party profile instantiation cannot name a human operator")
            if self.instantiation_source_ref is None:
                raise ValueError("first-party profile instantiation requires its exact source ref")
        if (
            self.last_research_attempt_at is not None
            and self.next_refresh_due_at is not None
            and self.next_refresh_due_at < self.last_research_attempt_at
        ):
            raise ValueError("profile refresh due time cannot precede the recorded attempt")
        return self

    @property
    def is_runtime_instantiated(self) -> bool:
        """Whether this provenance could have been emitted by the live three-basis gate."""

        return self.instantiation_basis in RUNTIME_PROFILE_INSTANTIATION_BASES


class ProfileRepairKind(StrEnum):
    """The two identity repairs that can supersede a profile (ADR-0001, ADR-0024 §1).

    The member names are upper-case, as ``SlotState``'s are, for a reason that is not
    style: a ``StrEnum`` member called ``split`` shadows ``str.split`` on every instance.
    The persisted values stay lower-case, matching ``IdentityRepairResult.action``.
    """

    MERGE = "merge"
    SPLIT = "split"


class ProfileSupersession(BaseModel):
    """One append-only lineage link: this profile was superseded by that one.

    ADR-0024 §1 rules that a profile never follows a person across a household. A repair
    supersedes the old profile and operator-instantiates a successor, and the link between
    them is "durable and explicit: the superseded profile names its successor and the
    reason, appended through a guarded function, never by editing either profile row".

    The record is deliberately not a household statement. A merge successor may land in the
    surviving household or in another one; which is legal is the repair's adjudication, not
    the lineage row's. This model records what happened.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    superseded_profile_id: ProfileId
    successor_profile_id: ProfileId
    repair_kind: ProfileRepairKind
    #: ADR-0024 §6.3: the named ``--operator`` string is the authority for identity repair.
    #: It is asserted rather than proven, and it is the whole of the required authority.
    operator: NonBlank
    reason: NonBlank
    #: The first-party record or operator disposition the repair rests on — the same
    #: reference ``person_profile_operator_source`` already forces onto the successor.
    disposition_ref: NonBlank
    repaired_at: AwareDatetime

    @model_validator(mode="after")
    def _lineage_is_a_link_between_two_profiles(self) -> ProfileSupersession:
        if self.successor_profile_id == self.superseded_profile_id:
            raise ValueError("a person profile cannot supersede itself")
        return self


def successor_profile_id(
    *,
    repair_kind: ProfileRepairKind,
    superseded_profile_id: ProfileId,
    destination_household_id: HouseholdId,
    person_id: PersonId,
) -> ProfileId:
    """Derive a repair's successor profile id deterministically.

    ADR-0024 §4 makes this a correctness requirement rather than a convenience: replay of a
    repair "only works if the successor ``profile_id`` is **deterministic** — derived from
    the operation, the person, and the destination household ... A random successor id
    would make a retry create a second profile and silently defeat the whole property."
    ``person_profile_instantiate()`` returns the existing row on an exact-match retry and
    raises ``profile id cannot be rebound`` otherwise, so a stable id is exactly what turns
    a retried repair into a no-op.

    The digest shape follows the CLI's existing ``sha256(...)[:12]`` split ids rather than
    inventing a second convention. This function performs no I/O and asserts nothing about
    whether the repair is legal; it names the profile such a repair would create.
    """

    digest = hashlib.sha256(
        "|".join(
            (
                "person-profile-successor-v1",
                str(repair_kind.value),
                str(superseded_profile_id),
                str(destination_household_id),
                str(person_id),
            )
        ).encode("utf-8")
    ).hexdigest()[:12]
    return ProfileId(f"profile-{repair_kind.value}-{digest}")


#: Prefixes that mark a reference as something found on the web rather than a first-party
#: record or a written operator disposition. ADR-0023 §2 rules that web research never
#: instantiates a profile; ADR-0024 §4 draws the consequence that it never *moves* one
#: either. The list is deliberately a prefix test on the reference's own scheme rather than
#: a search for a URL anywhere in the string: an operator disposition may legitimately
#: *quote* a URL as the thing it reviewed, and refusing that would refuse the honest case.
WEB_ONLY_DISPOSITION_PREFIXES: tuple[str, ...] = (
    "http://",
    "https://",
    "www.",
    "web:",
    "websearch:",
    "search:",
    "research:",
    "serp:",
)


def is_web_only_disposition_ref(disposition_ref: str) -> bool:
    """Whether this reference names only web research (ADR-0024 §4 — refuse the repair).

    A repair is an operator act resting on a first-party record or a written disposition.
    ``person_profile_operator_source`` already forces *some* reference onto an operator
    profile; this is the one thing that reference may not be.
    """

    return disposition_ref.strip().lower().startswith(WEB_ONLY_DISPOSITION_PREFIXES)


#: ADR-0017's standing re-sweep window, in days. A split successor is parked here rather
#: than queued: ADR-0024 §6.2 rules that "a repair spends nothing at the moment it runs".
STANDING_REFRESH_WINDOW_DAYS = 180


def parked_refresh_due_at(repaired_at: datetime) -> datetime:
    """The next ADR-0017 window a split successor becomes due at, never sooner."""

    return repaired_at + timedelta(days=STANDING_REFRESH_WINDOW_DAYS)


class ProfileRepairMove(BaseModel):
    """Everything a profile-aware repair will do to profiles, decided before it writes.

    The planner below is pure, so both stores and (in slice 6) the CLI dry run answer the
    same question the same way, and the answer can be printed before anything is applied.
    ``successor_profile_id`` is deterministic for exactly that reason (ADR-0024 §4).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    repair_kind: ProfileRepairKind
    #: ``None`` for a split. A split leaves its source person live in the source household
    #: and ``person_profile_person_once`` forbids replacing their profile, so superseding it
    #: would freeze a person who did not move. See ADR-0024 §2 and the baseline's guarded move.
    superseded_profile_id: ProfileId | None
    successor_profile_id: ProfileId
    destination_household_id: HouseholdId
    person_id: PersonId
    display_name: NonBlank
    operator: NonBlank
    reason: NonBlank
    disposition_ref: NonBlank
    repaired_at: AwareDatetime
    #: Written only when this repair instantiates the successor. An already-live surviving
    #: profile keeps its own clock, and a replay must not clobber research performed since.
    research_posture: ProfileResearchPosture | None = None
    last_research_attempt_at: AwareDatetime | None = None
    next_refresh_due_at: AwareDatetime | None = None

    @model_validator(mode="after")
    def _a_move_is_not_a_self_supersession(self) -> ProfileRepairMove:
        if self.superseded_profile_id == self.successor_profile_id:
            raise ValueError("a person profile cannot supersede itself")
        if (
            self.superseded_profile_id is not None
            and self.repair_kind is not ProfileRepairKind.MERGE
        ):
            raise ValueError("only a merge supersedes a person profile")
        return self


def require_first_party_disposition_ref(disposition_ref: str) -> str:
    """Return the cleaned reference, or refuse a blank or web-only one (ADR-0024 §4)."""

    cleaned = disposition_ref.strip()
    if not cleaned:
        raise ValueError("a profile-aware identity repair requires a disposition reference")
    if is_web_only_disposition_ref(cleaned):
        raise ValueError("identity repair cannot rest on web research alone")
    return cleaned


def plan_merge_profile_move(
    *,
    superseded: PersonProfile | None,
    existing_successor: PersonProfile | None,
    destination_household_id: HouseholdId,
    person_id: PersonId,
    display_name: str,
    operator: str,
    reason: str,
    disposition_ref: str,
    repaired_at: datetime,
) -> ProfileRepairMove | None:
    """Plan the profile half of a merge, or ``None`` when there is no profile to move.

    The tombstoned person's profile is what a merge supersedes: after the merge that person
    has no live identity, so their profile has no live person. The successor is the
    surviving person's profile — the one they already hold if any, because
    ``person_profile_person_once`` makes that the only shape available, and otherwise a
    fresh ``operator`` profile at the deterministic id.
    """

    cleaned = require_first_party_disposition_ref(disposition_ref)
    if superseded is None:
        return None
    if existing_successor is not None:
        return ProfileRepairMove(
            repair_kind=ProfileRepairKind.MERGE,
            superseded_profile_id=superseded.profile_id,
            successor_profile_id=existing_successor.profile_id,
            destination_household_id=destination_household_id,
            person_id=person_id,
            display_name=existing_successor.display_name,
            operator=operator,
            reason=reason,
            disposition_ref=cleaned,
            repaired_at=repaired_at,
        )
    return ProfileRepairMove(
        repair_kind=ProfileRepairKind.MERGE,
        superseded_profile_id=superseded.profile_id,
        successor_profile_id=successor_profile_id(
            repair_kind=ProfileRepairKind.MERGE,
            superseded_profile_id=superseded.profile_id,
            destination_household_id=destination_household_id,
            person_id=person_id,
        ),
        destination_household_id=destination_household_id,
        person_id=person_id,
        display_name=display_name,
        operator=operator,
        reason=reason,
        disposition_ref=cleaned,
        repaired_at=repaired_at,
        # ADR-0024 §2: a merge asserts the two records were always one person, and
        # ``record_research_identity_subject`` keys the confirmed subject to the person, so
        # the research already performed carries rather than being re-bought.
        research_posture=superseded.research_posture,
        last_research_attempt_at=superseded.last_research_attempt_at,
        next_refresh_due_at=superseded.next_refresh_due_at,
    )


def plan_split_profile_move(
    *,
    source_profile: PersonProfile | None,
    destination_household_id: HouseholdId,
    person_id: PersonId,
    display_name: str,
    operator: str,
    reason: str,
    disposition_ref: str,
    repaired_at: datetime,
) -> ProfileRepairMove | None:
    """Plan the profile half of a split, or ``None`` when the source is unprofiled.

    Nothing is superseded (see :class:`ProfileRepairMove`). The successor starts
    ``not_yet_researched`` and parked at the next ADR-0017 window: ADR-0024 §6.2 rules that
    a repair spends nothing at the moment it runs, so the successor is never queued here.
    """

    cleaned = require_first_party_disposition_ref(disposition_ref)
    if source_profile is None:
        return None
    return ProfileRepairMove(
        repair_kind=ProfileRepairKind.SPLIT,
        superseded_profile_id=None,
        successor_profile_id=successor_profile_id(
            repair_kind=ProfileRepairKind.SPLIT,
            superseded_profile_id=source_profile.profile_id,
            destination_household_id=destination_household_id,
            person_id=person_id,
        ),
        destination_household_id=destination_household_id,
        person_id=person_id,
        display_name=display_name,
        operator=operator,
        reason=reason,
        disposition_ref=cleaned,
        repaired_at=repaired_at,
        research_posture=ProfileResearchPosture.not_yet_researched,
        last_research_attempt_at=None,
        next_refresh_due_at=parked_refresh_due_at(repaired_at),
    )


def live_projection_slots(slots: Sequence[Slot], *, superseded: bool) -> tuple[Slot, ...]:
    """A superseded profile's contribution to a live household projection is nothing.

    Frozen is not the same as current. The rows themselves are untouched (ADR-0024 §2); this
    only declines to read a retired profile's resolved state into a receipt that describes
    the household now. Store-backed current-state readers should prefer
    ``PersonProfileStore.effective_slots_for_profile``; this helper remains the equivalent
    operation for callers that already hold slot rows.
    """

    if not superseded:
        return tuple(slots)
    return tuple(
        slot.model_copy(
            update={
                "state": SlotState.UNKNOWN,
                "fact_ref": None,
                "resolved_by": None,
                "research_contributed": False,
            }
        )
        for slot in slots
    )


class SlotRef(BaseModel):
    """The only person-addressed canonical-slot key.

    Household readers intentionally do not synthesize one of these. They take a
    ``HouseholdId`` and read a :class:`HouseholdProjection` instead.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    person_id: PersonId
    slot_name: NonBlank


class ProjectedSlot(BaseModel):
    """One household slot selected from an explicit profiled adult."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    slot_name: NonBlank
    state: SlotState
    contributing_person_id: PersonId
    contributing_fact_ref: FactId | None = None
    research_contributed: bool = False


class ProfileContribution(BaseModel):
    """The transparent per-name explanation of a household roll-up."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    person_id: PersonId
    display_name: NonBlank
    driving_slots: tuple[NonBlank, ...] = ()
    completeness: float = Field(ge=0.0, le=1.0)
    research_posture: ProfileResearchPosture


class HouseholdProjection(BaseModel):
    """Append-only derived household view over one or more profile surfaces.

    ``both_strong_bonus_applied`` is intentionally not computed in #283. Keeping the
    output bit here makes the future calibrated decision observable rather than allowing a
    hidden sum to become a bonus by accident.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    profiles: tuple[ProfileContribution, ...] = Field(min_length=1)
    projected_slots: tuple[ProjectedSlot, ...] = ()
    completeness: float = Field(ge=0.0, le=1.0)
    deduplicated_event_keys: tuple[NonBlank, ...] = ()
    both_strong_bonus_applied: bool = False
    #: Projection-owned scalar surfaces. They default to ``None`` so existing one-profile
    #: reads retain their historical score object rather than forcing a score migration.
    fit: float | None = Field(default=None, ge=0.0, le=100.0)
    evidence_strength: float | None = Field(default=None, ge=0.0, le=100.0)
    tier_rank: int | None = Field(default=None, ge=0)

    @model_validator(mode="after")
    def _contributors_and_events_are_unique(self) -> HouseholdProjection:
        people = [entry.person_id for entry in self.profiles]
        if len(people) != len(set(people)):
            raise ValueError("a household projection contains each profile at most once")
        names = [entry.slot_name for entry in self.projected_slots]
        if len(names) != len(set(names)):
            raise ValueError("a household projection has at most one projected row per slot")
        if len(self.deduplicated_event_keys) != len(set(self.deduplicated_event_keys)):
            raise ValueError("joint evidence event keys must already be deduplicated")
        if self.both_strong_bonus_applied:
            raise ValueError("the both-strong bonus is inert until #259 admits it")
        return self


class HouseholdProjectionReceipt(BaseModel):
    """One append-only materialization of a household projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    household_id: HouseholdId
    projection_version: int = Field(ge=1)
    computed_at: AwareDatetime
    checksum: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    projection: HouseholdProjection

    @model_validator(mode="after")
    def _identity_agrees(self) -> HouseholdProjectionReceipt:
        if self.projection.household_id != self.household_id:
            raise ValueError("projection receipt household must match its projection")
        return self


class ProfileProjectionInput(BaseModel):
    """One profile's complete input to the pure max/OR household projection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: PersonProfile
    slots: tuple[Slot, ...]
    #: Distinctness is enforced at household projection time so the same joint event can
    #: honestly appear in two profiles' inputs before it is deduplicated across them.
    underlying_event_keys: tuple[NonBlank, ...] = ()
    score: ScoreRow | None = None


__all__ = [
    "AwareDatetime",
    "STANDING_REFRESH_WINDOW_DAYS",
    "WEB_ONLY_DISPOSITION_PREFIXES",
    "is_web_only_disposition_ref",
    "live_projection_slots",
    "parked_refresh_due_at",
    "plan_merge_profile_move",
    "plan_split_profile_move",
    "require_first_party_disposition_ref",
    "HouseholdProjection",
    "HouseholdProjectionReceipt",
    "PersonProfile",
    "ProfileContribution",
    "ProfileProjectionInput",
    "ProfileInstantiationBasis",
    "ProfileRepairKind",
    "ProfileRepairMove",
    "ProfileResearchPosture",
    "ProfileSupersession",
    "ProjectedSlot",
    "RUNTIME_PROFILE_INSTANTIATION_BASES",
    "SlotRef",
    "successor_profile_id",
]
