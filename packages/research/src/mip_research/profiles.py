"""Pure profiled-adult instantiation gate (ADR-0023 §2).

This module deliberately has no store, queue, connector, or clock dependency.  The caller
hands it a first-party snapshot or an operator disposition and receives an auditable
decision.  In particular, no web-research object appears in the input vocabulary, making
"web research alone never instantiates a profile" a type-level property instead of a
best-effort conditional in an orchestration path.
"""

from __future__ import annotations

import hashlib
from datetime import datetime
from typing import Annotated, Literal, TypeAlias

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    StringConstraints,
)

from mip_contracts.first_party import AgeEligibility
from mip_contracts.ids import HouseholdId, PersonId, ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.source_chassis import canonical_json
from mip_contracts.timeutil import require_aware

AwareDatetime = Annotated[datetime, AfterValidator(require_aware)]
NonBlank = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class FirstPartyDeclaration(BaseModel):
    """An adult named in the CRM-style declared-spouse surface."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["first_party_declaration"] = "first_party_declaration"
    household_id: HouseholdId
    person_id: PersonId
    display_name: NonBlank
    source_ref: NonBlank
    age_eligibility: AgeEligibility
    observed_at: AwareDatetime


class FirstPartyCoParty(BaseModel):
    """A named participant in a retail ticketing party, with source-owned age state."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["first_party_co_party"] = "first_party_co_party"
    household_id: HouseholdId
    person_id: PersonId
    display_name: NonBlank
    source_ref: NonBlank
    age_eligibility: AgeEligibility
    observed_at: AwareDatetime
    #: This describes lineage only. It neither changes the profile basis nor lets evidence
    #: cross the parent/candidate-household firewall.
    is_adult_child: bool = False


class OperatorProfileDisposition(BaseModel):
    """The existing named-human authority surface expressed as a gate input."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal["operator"] = "operator"
    household_id: HouseholdId
    person_id: PersonId
    display_name: NonBlank
    disposition_id: NonBlank
    operator: NonBlank
    rationale: NonBlank
    age_eligibility: AgeEligibility
    observed_at: AwareDatetime


ProfileInstantiationInput: TypeAlias = (
    FirstPartyDeclaration | FirstPartyCoParty | OperatorProfileDisposition
)


class ProfileGateRelationship(BaseModel):
    """The narrowly stated edge emitted by a successful first-party gate decision."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    relationship_class: Literal["spouse", "co_party"]
    household_id: HouseholdId
    person_id: PersonId
    source_ref: NonBlank


class CandidateHouseholdStub(BaseModel):
    """Discovery-only child candidate. It is a different household, never an evidence bridge."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    candidate_household_id: HouseholdId
    primary_person_id: PersonId
    display_name: NonBlank
    source_ref: NonBlank
    origin_household_id: HouseholdId


class ProfileGateDecision(BaseModel):
    """One pure gate evaluation."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    profile: PersonProfile
    relationship: ProfileGateRelationship | None = None
    candidate_stub: CandidateHouseholdStub | None = None


def profile_id_for(
    household_id: HouseholdId, person_id: PersonId, basis: ProfileInstantiationBasis
) -> ProfileId:
    """Stable origin identity: retrying the exact gate cannot duplicate a profile."""

    digest = hashlib.sha256(
        canonical_json([str(household_id), str(person_id), basis.value]).encode("utf-8")
    ).hexdigest()
    return ProfileId(f"profile-{digest}")


def candidate_household_id_for(
    origin: HouseholdId, person_id: PersonId, source_ref: str
) -> HouseholdId:
    """Stable discovery key for the adult-child dual surface."""

    digest = hashlib.sha256(
        canonical_json([str(origin), str(person_id), source_ref, "adult_child_stub"]).encode(
            "utf-8"
        )
    ).hexdigest()[:24]
    return HouseholdId(f"candidate-adult-child-{digest}")


def decide_profile_instantiation(input_: ProfileInstantiationInput) -> ProfileGateDecision:
    """Evaluate one of the three permitted profile bases without I/O.

    Every origin carries a source-owned age state, but it is lineage, never a gate: age
    eligibility does not block instantiation (ADR-0027 — unknown means admit, and the
    minors carve-out is dropped as a concept).  What the gate still cannot do is derive
    a profile from a web finding; the input vocabulary keeps that a type-level property.
    """

    source_ref = (
        input_.source_ref
        if not isinstance(input_, OperatorProfileDisposition)
        else input_.disposition_id
    )
    if isinstance(input_, FirstPartyDeclaration):
        basis = ProfileInstantiationBasis.first_party_declaration
        relationship: ProfileGateRelationship | None = ProfileGateRelationship(
            relationship_class="spouse",
            household_id=input_.household_id,
            person_id=input_.person_id,
            source_ref=input_.source_ref,
        )
        operator = None
    elif isinstance(input_, FirstPartyCoParty):
        basis = ProfileInstantiationBasis.first_party_co_party
        relationship = ProfileGateRelationship(
            relationship_class="co_party",
            household_id=input_.household_id,
            person_id=input_.person_id,
            source_ref=input_.source_ref,
        )
        operator = None
    else:
        basis = ProfileInstantiationBasis.operator
        relationship = None
        operator = input_.operator

    profile = PersonProfile(
        profile_id=profile_id_for(input_.household_id, input_.person_id, basis),
        household_id=input_.household_id,
        person_id=input_.person_id,
        display_name=input_.display_name,
        instantiation_basis=basis,
        instantiation_source_ref=source_ref,
        instantiated_by_human=operator,
        instantiated_at=input_.observed_at,
        research_posture=ProfileResearchPosture.not_yet_researched,
        is_origin_profile=False,
    )
    stub = (
        CandidateHouseholdStub(
            candidate_household_id=candidate_household_id_for(
                input_.household_id, input_.person_id, input_.source_ref
            ),
            primary_person_id=input_.person_id,
            display_name=input_.display_name,
            source_ref=input_.source_ref,
            origin_household_id=input_.household_id,
        )
        if isinstance(input_, FirstPartyCoParty) and input_.is_adult_child
        else None
    )
    return ProfileGateDecision(profile=profile, relationship=relationship, candidate_stub=stub)


def decide_profile_instantiations(
    inputs: tuple[ProfileInstantiationInput, ...],
) -> tuple[ProfileGateDecision, ...]:
    """Batch wrapper whose ordering is intentionally exactly the source ordering.

    The store owns idempotency and rejects a conflicting second basis for the same person;
    this pure function does not invent a precedence policy that ADR-0023 did not decide.
    """

    return tuple(decide_profile_instantiation(input_) for input_ in inputs)


__all__ = [
    "CandidateHouseholdStub",
    "FirstPartyCoParty",
    "FirstPartyDeclaration",
    "OperatorProfileDisposition",
    "ProfileGateDecision",
    "ProfileGateRelationship",
    "ProfileInstantiationInput",
    "candidate_household_id_for",
    "decide_profile_instantiation",
    "decide_profile_instantiations",
    "profile_id_for",
]
