"""Shared, secret-free route comparison vocabulary."""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .adoption import DataOrigin
from .ids import HouseholdId, ProfileId
from .retrieval import AdmissionDisposition

CredentialState = Literal["not_configured", "configured_unverified", "credentialed_and_exercised"]


class AdjudicationTier(StrEnum):
    """The first reproducible adjudication tier that determined a claim's verdict."""

    reference = "reference"
    code_checks = "code_checks"
    excerpt_containment = "excerpt_containment"
    reviewer = "reviewer"


AdjudicationVerdict = Literal["supported", "unsupported", "unadjudicated"]


class AdjudicationRecord(BaseModel):
    """A secret-free, one-verdict record for a route-comparison claim."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_key: str = Field(min_length=1)
    tier: AdjudicationTier
    verdict: AdjudicationVerdict
    evidence_ref: str = Field(min_length=1)
    rubric_version: str | None = None
    prompt_hash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class RouteArmSpec(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    profile_id: str
    task: str
    chain: tuple[str, ...] = ()
    search_backend: str = "unknown"
    execution_kind: str = "unknown"
    gateway: str | None = None
    credential_env_var: str | None = None
    credential_present: bool = False
    credential_state: CredentialState = "not_configured"
    receipt_ref: str | None = None


class RouteInventory(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
    schema_version: str = "issue-430-s1-v1"
    config_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")
    profiles: tuple[RouteArmSpec, ...]
    retrieval: dict[str, object]


class CohortStratum(StrEnum):
    """The pre-rerun posture stratum used to pair route observations."""

    confirmed = "confirmed"
    thin = "thin"
    ambiguous = "ambiguous"
    not_found = "not_found"
    identity_hard_case = "identity_hard_case"


class CapturedRunRef(BaseModel):
    """An opaque, recorded route input; never a current-config inference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    kind: Literal["research_run", "retrieval_batch_call"]
    ref: str = Field(min_length=1)
    call_site: str | None = None
    tier: str | None = None

    @model_validator(mode="after")
    def _kind_fields(self) -> CapturedRunRef:
        if self.kind == "research_run" and not self.call_site:
            raise ValueError("research_run references require call_site")
        if self.kind == "retrieval_batch_call" and not self.tier:
            raise ValueError("retrieval_batch_call references require tier")
        return self


class CohortMember(BaseModel):
    """One PII-free, household-paired comparison subject."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: ProfileId
    household_id: HouseholdId
    stratum: CohortStratum
    baseline_posture: str = Field(min_length=1)
    captured_runs: tuple[CapturedRunRef, ...] = ()


class CohortSource(BaseModel):
    """A tracked source binding so the frozen cohort remains independently reproducible."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RouteComparisonCohort(BaseModel):
    """S2's content-addressed, PII-free route-comparison cohort."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schema_version: Literal["route-comparison-cohort-v1"] = "route-comparison-cohort-v1"
    data_origin: DataOrigin
    members: tuple[CohortMember, ...]
    sources: tuple[CohortSource, ...]
    cohort_ref: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _cohort_invariants(self) -> RouteComparisonCohort:
        ids = [str(member.profile_id) for member in self.members]
        if len(ids) != len(set(ids)):
            raise ValueError("each profile must appear exactly once in the cohort")
        ordered_members = tuple(
            sorted(
                self.members, key=lambda member: (str(member.household_id), str(member.profile_id))
            )
        )
        if ordered_members != self.members:
            raise ValueError("cohort members must be sorted by household_id and profile_id")
        if tuple(sorted(self.sources, key=lambda source: source.path)) != self.sources:
            raise ValueError("cohort sources must be sorted by path")
        payload = self.model_dump(mode="json", exclude={"cohort_ref"})
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if hashlib.sha256(canonical.encode()).hexdigest() != self.cohort_ref:
            raise ValueError("cohort_ref does not match canonical cohort bytes")
        return self

    @classmethod
    def freeze(
        cls,
        *,
        data_origin: DataOrigin,
        members: tuple[CohortMember, ...],
        sources: tuple[CohortSource, ...],
    ) -> RouteComparisonCohort:
        ordered_members = tuple(
            sorted(members, key=lambda member: (str(member.household_id), str(member.profile_id)))
        )
        ordered_sources = tuple(sorted(sources, key=lambda source: source.path))
        payload = {
            "schema_version": "route-comparison-cohort-v1",
            "data_origin": data_origin.value,
            "members": [member.model_dump(mode="json") for member in ordered_members],
            "sources": [source.model_dump(mode="json") for source in ordered_sources],
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return cls(
            data_origin=data_origin,
            members=ordered_members,
            sources=ordered_sources,
            cohort_ref=hashlib.sha256(canonical.encode()).hexdigest(),
        )


class RouteArm(StrEnum):
    """The six pre-registered route arms, not provider labels or configuration guesses."""

    A_direct_only = "A_direct_only"
    B_parallel_base_x2 = "B_parallel_base_x2"
    C_parallel_pro_x2 = "C_parallel_pro_x2"
    D_cascade_direct_then_base = "D_cascade_direct_then_base"
    E_cascade_direct_then_pro = "E_cascade_direct_then_pro"
    F_combined_union = "F_combined_union"


class PairedCell(BaseModel):
    """One replayable profile/arm observation under a named admission standard."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: str = Field(min_length=1)
    arm: RouteArm
    replayed: bool
    standard_version: str = Field(min_length=1)


class PairedReplayCohort(BaseModel):
    """S3's replayable arm cells over an S2-owned frozen cohort.

    ``cohort_ref`` is deliberately just the checksum issued by S2.  This contract models
    replay coverage and does not duplicate S2's member, household, or stratum ownership.
    Every profile must have the same selected arms: an absent arm is a missing observation,
    not permission to silently compare two different populations.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    cohort_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    cells: tuple[PairedCell, ...] = Field(min_length=1)
    #: Copied from the S2 projection for grouping only; S3 never re-stratifies a profile.
    strata_by_profile: dict[str, str] = Field(min_length=1)

    @model_validator(mode="after")
    def _is_paired(self) -> PairedReplayCohort:
        seen: set[tuple[str, RouteArm]] = set()
        by_profile: dict[str, set[RouteArm]] = {}
        versions: set[str] = set()
        for cell in self.cells:
            key = (cell.profile_id, cell.arm)
            if key in seen:
                raise ValueError("a paired replay cohort has one cell per profile and arm")
            seen.add(key)
            by_profile.setdefault(cell.profile_id, set()).add(cell.arm)
            versions.add(cell.standard_version)
        if len(versions) != 1:
            raise ValueError("all cells in a replay must use one admission standard version")
        expected = next(iter(by_profile.values()))
        if any(arms != expected for arms in by_profile.values()):
            raise ValueError("every profile must have the same route arms for paired replay")
        if set(self.strata_by_profile) != set(by_profile):
            raise ValueError("paired replay strata must name exactly the frozen cohort profiles")
        if any(not value for value in self.strata_by_profile.values()):
            raise ValueError("paired replay strata must be non-empty")
        return self


class MetricValue(BaseModel):
    """A value with its explicit numerator and denominator (where applicable)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    value: float | None
    numerator: int | float
    denominator: int | float
    denominator_name: str = Field(min_length=1)
    unavailable_reason: str | None = None

    @model_validator(mode="after")
    def _value_or_reason(self) -> MetricValue:
        if self.value is None and not self.unavailable_reason:
            raise ValueError("an unavailable metric must name its reason")
        if self.value is not None and self.unavailable_reason is not None:
            raise ValueError("an available metric cannot also be unavailable")
        return self


class RedactionDispositionMetric(BaseModel):
    """Informational #617 S3 redaction count, never folded into fact yield."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    disposition: AdmissionDisposition
    count: MetricValue


class StratumMetrics(BaseModel):
    """All replay metrics for one arm in one frozen cohort stratum."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    stratum: str = Field(min_length=1)
    cells: tuple[PairedCell, ...]
    raw_claims: MetricValue
    unique_claims: MetricValue
    correctly_accepted_unique_useful_facts: MetricValue
    identity_rescue_with_proof: MetricValue
    citation_support_rate: MetricValue
    duplication_rate: MetricValue
    unknown_rate: MetricValue
    factual_precision: MetricValue
    unadjudicated: MetricValue
    redactions: tuple[RedactionDispositionMetric, ...]
    recorded_cost_usd: MetricValue
    modeled_cost_usd: MetricValue
    cost_basis: tuple[str, ...] = Field(min_length=1)
    latency_p50_ms: MetricValue
    latency_p95_ms: MetricValue
    per_profile_wall_ms: MetricValue
    cross_route_duplicate_share: MetricValue | None = None


class RouteMetrics(BaseModel):
    """The complete, denominator-labelled metric output for one route arm."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    arm: RouteArm
    cohort_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    strata: tuple[StratumMetrics, ...]


class RoutePolicyPayload(BaseModel):
    """Immutable route policy handed from #430 to the shared adoption ledger.

    ``decision_ref`` identifies the frozen route-selection intent that produced this
    candidate.  The later :class:`~mip_contracts.adoption.AcceptanceDecision` is recorded
    separately by the adoption service; making this field point back to that decision
    would create a checksum cycle through ``AdoptionCandidate.payload_ref``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    policy_version: str = Field(min_length=1)
    incumbent_arm: RouteArm
    selected_arm: RouteArm
    retrieval_tier: str | None = None
    repeats: int = Field(ge=1)
    standard_version: str = Field(min_length=1)
    cohort_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    decision_ref: str = Field(pattern=r"^[0-9a-f]{64}$")
    content_checksum: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _policy_shape_and_checksum(self) -> RoutePolicyPayload:
        tier_by_arm = {
            RouteArm.A_direct_only: None,
            RouteArm.B_parallel_base_x2: "base",
            RouteArm.C_parallel_pro_x2: "pro",
            RouteArm.D_cascade_direct_then_base: "base",
            RouteArm.E_cascade_direct_then_pro: "pro",
            RouteArm.F_combined_union: "base",
        }
        if self.retrieval_tier != tier_by_arm[self.selected_arm]:
            raise ValueError("retrieval_tier must match the selected route arm")
        payload = self.model_dump(mode="json", exclude={"content_checksum"})
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if hashlib.sha256(canonical.encode()).hexdigest() != self.content_checksum:
            raise ValueError("route policy content checksum mismatch")
        return self

    @classmethod
    def freeze(
        cls,
        *,
        policy_version: str,
        incumbent_arm: RouteArm,
        selected_arm: RouteArm,
        retrieval_tier: str | None,
        repeats: int,
        standard_version: str,
        cohort_ref: str,
        decision_ref: str,
    ) -> RoutePolicyPayload:
        payload = {
            "policy_version": policy_version,
            "incumbent_arm": incumbent_arm.value,
            "selected_arm": selected_arm.value,
            "retrieval_tier": retrieval_tier,
            "repeats": repeats,
            "standard_version": standard_version,
            "cohort_ref": cohort_ref,
            "decision_ref": decision_ref,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return cls(
            policy_version=policy_version,
            incumbent_arm=incumbent_arm,
            selected_arm=selected_arm,
            retrieval_tier=retrieval_tier,
            repeats=repeats,
            standard_version=standard_version,
            cohort_ref=cohort_ref,
            decision_ref=decision_ref,
            content_checksum=hashlib.sha256(canonical.encode()).hexdigest(),
        )
