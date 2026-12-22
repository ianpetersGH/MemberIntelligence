"""Pure paired-cell replay and denominator-labelled metrics for issue #430."""

from __future__ import annotations

from collections import defaultdict
from datetime import date
from statistics import quantiles
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from mip_contracts.enums import ClaimCategory, DateStatus, IdentityStatus
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.evidence_admission import (
    ADMISSION_STANDARD_V1,
    AdmissionStandard,
    EvidenceAdmissionRequest,
    EvidenceLayer,
    decide,
)
from mip_contracts.research_anchor import AnchorClass
from mip_contracts.retrieval import AdmissionDisposition, RetrievalRedactionRecord
from mip_contracts.route_comparison import (
    MetricValue,
    PairedReplayCohort,
    RedactionDispositionMetric,
    RouteArm,
    RouteMetrics,
    StratumMetrics,
)


class ReplayClaim(BaseModel):
    """A captured claim plus its S4 verdict, without performing adjudication here."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: str
    arm: RouteArm
    stratum: str
    claim_key: str
    category: ClaimCategory
    value: str
    citation_url: str | None = None
    source_date: str | None = None
    date_status: DateStatus = DateStatus.undated
    identity_confirmed: bool = False
    subject_attribution: EvidenceSubjectAttribution = EvidenceSubjectAttribution.primary_person
    route_recorded: bool = True
    adjudication_verdict: str
    #: Result of S4's excerpt-containment tier, carried in rather than re-adjudicated here.
    citation_tier3_passed: bool = False
    useful: bool = False
    #: #617 S3 records; dispositions remain visible rather than becoming one opaque total.
    redactions: tuple[RetrievalRedactionRecord, ...] = ()


class ReplayIdentity(BaseModel):
    """A captured identity output used solely for rescue and unknown denominators."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: str
    arm: RouteArm
    stratum: str
    baseline_status: IdentityStatus | None = None
    decision: IdentityStatus | None = None
    output: str | None = None
    anchors: tuple["ReplayAnchor", ...] = ()


class ReplayAnchor(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    anchor_id: str = Field(min_length=1)
    anchor_class: AnchorClass
    source_url: str = Field(min_length=1)


class ReplayCall(BaseModel):
    """Captured recorded/modelled cost and call latency; no provider is contacted."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    profile_id: str
    arm: RouteArm
    stratum: str
    recorded_cost: float = Field(default=0, ge=0)
    modeled_cost: float = Field(default=0, ge=0)
    cost_basis: str = Field(min_length=1)
    duration_ms: int = Field(default=0, ge=0)


class ReplayCorpus(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    cohort: PairedReplayCohort
    claims: tuple[ReplayClaim, ...] = ()
    identities: tuple[ReplayIdentity, ...] = ()
    calls: tuple[ReplayCall, ...] = ()

    @model_validator(mode="after")
    def _observations_belong_to_paired_cells(self) -> ReplayCorpus:
        cells = {(cell.profile_id, cell.arm) for cell in self.cohort.cells}
        observed_strata: dict[str, str] = {}

        def validate(profile_id: str, arm: RouteArm, stratum: str) -> None:
            if (profile_id, arm) not in cells:
                raise ValueError("every replay observation must belong to a declared paired cell")
            prior = observed_strata.setdefault(profile_id, stratum)
            if prior != stratum:
                raise ValueError("a replay profile may appear in only one frozen stratum")

        for claim in self.claims:
            validate(claim.profile_id, claim.arm, claim.stratum)
        for identity in self.identities:
            validate(identity.profile_id, identity.arm, identity.stratum)
        for call in self.calls:
            validate(call.profile_id, call.arm, call.stratum)
        return self


def source_origin(url: str | None) -> str:
    """Return an equality-only registrable-ish origin with scheme and ``www.`` removed."""

    if not url:
        return ""
    host = (urlsplit(url).hostname or "").casefold().removeprefix("www.")
    # The captured corpus uses public web hosts.  Keep this deliberately exact: this is a
    # grouping key, never a source policy or an allow/deny decision.
    labels = host.split(".")
    if len(labels) > 2 and ".".join(labels[-2:]) in {"co.uk", "org.uk", "com.au", "co.jp"}:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:]) if len(labels) > 2 else host


def _metric(
    value: int | float, numerator: int | float, denominator: int | float, name: str
) -> MetricValue:
    return MetricValue(
        value=float(value),
        numerator=numerator,
        denominator=denominator,
        denominator_name=name,
    )


def _unavailable_metric(
    numerator: int | float, denominator: int | float, name: str, reason: str
) -> MetricValue:
    return MetricValue(
        value=None,
        numerator=numerator,
        denominator=denominator,
        denominator_name=name,
        unavailable_reason=reason,
    )


def _percentile(values: list[int], percentile: int) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return float(values[0])
    return float(quantiles(values, n=100, method="inclusive")[percentile - 1])


def _claim_key(claim: ReplayClaim) -> tuple[str, str, str]:
    # This is byte-for-byte the non-spouse branch of retrieval_anchors._normalise.  The
    # component boundary forbids orchestrator -> research imports; claims never use the
    # spouse-specific branch, so retaining the equivalent tiny function here preserves the
    # specified equality key without creating a package dependency.
    import unicodedata

    value = unicodedata.normalize("NFKC", claim.value).lower()
    value = " ".join(value.split()).rstrip()
    while value and unicodedata.category(value[-1]).startswith("P"):
        value = value[:-1].rstrip()
    return (claim.profile_id, claim.category.value, value)


def _accepted(claim: ReplayClaim, standard: AdmissionStandard) -> bool:
    source_date = None if claim.source_date is None else date.fromisoformat(claim.source_date)
    decision = decide(
        EvidenceAdmissionRequest(
            requested_layer=EvidenceLayer.accepted_evidence,
            identity_confirmed=claim.identity_confirmed,
            subject_attribution=claim.subject_attribution,
            category=claim.category,
            citation_url=claim.citation_url,
            source_date=source_date,
            date_status=claim.date_status,
            route_recorded=claim.route_recorded,
        ),
        standard,
    )
    return decision.layer is EvidenceLayer.accepted_evidence


def _rescue(identity: ReplayIdentity) -> bool:
    if identity.baseline_status not in {IdentityStatus.AMBIGUOUS, IdentityStatus.NOT_FOUND}:
        return False
    if identity.decision is not IdentityStatus.CONFIRMED:
        return False
    evidence = {
        (anchor.anchor_class, source_origin(anchor.source_url)) for anchor in identity.anchors
    }
    return (
        len({anchor_class for anchor_class, _ in evidence}) >= 2
        and len({origin for _, origin in evidence if origin}) >= 2
    )


def compute_metrics(
    corpus: ReplayCorpus, standard: AdmissionStandard = ADMISSION_STANDARD_V1
) -> tuple[RouteMetrics, ...]:
    """Replay captured cells identically under one standard and compute all S3 metrics."""

    if corpus.cohort.cells[0].standard_version != standard.version:
        raise ValueError("paired replay cell standard_version does not match AdmissionStandard")

    keys = {
        (cell.arm, corpus.cohort.strata_by_profile[cell.profile_id]) for cell in corpus.cohort.cells
    }

    results: dict[RouteArm, list[StratumMetrics]] = defaultdict(list)
    for arm, stratum in sorted(keys, key=lambda item: (item[0].value, item[1])):
        claims = tuple(item for item in corpus.claims if (item.arm, item.stratum) == (arm, stratum))
        identities = tuple(
            item for item in corpus.identities if (item.arm, item.stratum) == (arm, stratum)
        )
        calls = tuple(item for item in corpus.calls if (item.arm, item.stratum) == (arm, stratum))
        profiles = {
            cell.profile_id
            for cell in corpus.cohort.cells
            if cell.arm is arm and corpus.cohort.strata_by_profile[cell.profile_id] == stratum
        }
        cells = tuple(
            cell for cell in corpus.cohort.cells if cell.arm is arm and cell.profile_id in profiles
        )
        unique = {_claim_key(item) for item in claims}
        accepted_by_claim = {item.claim_key: _accepted(item, standard) for item in claims}
        accepted_supported_useful = {
            _claim_key(item)
            for item in claims
            if accepted_by_claim[item.claim_key]
            and item.adjudication_verdict == "supported"
            and item.useful
        }
        accepted = [item for item in claims if accepted_by_claim[item.claim_key]]
        citation_supported = sum(item.citation_tier3_passed for item in accepted)
        supported = sum(item.adjudication_verdict == "supported" for item in claims)
        unsupported = sum(item.adjudication_verdict == "unsupported" for item in claims)
        unadjudicated = sum(item.adjudication_verdict == "unadjudicated" for item in claims)
        profile_calls: dict[str, int] = defaultdict(int)
        for call in calls:
            profile_calls[call.profile_id] += call.duration_ms
        cross_route = 0
        if arm is RouteArm.F_combined_union:
            direct = {
                _claim_key(item)
                for item in corpus.claims
                if item.arm is RouteArm.A_direct_only and item.stratum == stratum
            }
            retrieval = {
                _claim_key(item)
                for item in corpus.claims
                if item.arm is RouteArm.B_parallel_base_x2 and item.stratum == stratum
            }
            cross_route = len(direct & retrieval)
        profile_count = len(profiles)
        eligible_rescue_profiles = {
            item.profile_id
            for item in identities
            if item.baseline_status in {IdentityStatus.AMBIGUOUS, IdentityStatus.NOT_FOUND}
        }
        duration_values = [item.duration_ms for item in calls]
        identity_by_profile = {item.profile_id: item for item in identities}
        unknown_count = sum(
            identity_by_profile.get(profile) is None
            or identity_by_profile[profile].decision is None
            or identity_by_profile[profile].output == "insufficient"
            for profile in profiles
        )
        redactions_by_disposition: dict[AdmissionDisposition, int] = defaultdict(int)
        for claim in claims:
            for record in claim.redactions:
                redactions_by_disposition[record.disposition] += record.count
        total_wall_ms = sum(profile_calls.values())
        results[arm].append(
            StratumMetrics(
                stratum=stratum,
                cells=cells,
                raw_claims=_metric(len(claims), len(claims), profile_count, "profiles_in_stratum"),
                unique_claims=_metric(len(unique), len(unique), len(claims), "raw_claims"),
                correctly_accepted_unique_useful_facts=_metric(
                    len(accepted_supported_useful),
                    len(accepted_supported_useful),
                    profile_count,
                    "profiles_in_stratum",
                ),
                identity_rescue_with_proof=_metric(
                    sum(_rescue(item) for item in identities),
                    sum(_rescue(item) for item in identities),
                    len(eligible_rescue_profiles),
                    "baseline_ambiguous_or_not_found_profiles",
                ),
                citation_support_rate=_metric(
                    citation_supported / len(accepted) if accepted else 0,
                    citation_supported,
                    len(accepted),
                    "accepted_claims",
                ),
                duplication_rate=_metric(
                    (len(claims) - len(unique)) / len(claims) if claims else 0,
                    len(claims) - len(unique),
                    len(claims),
                    "raw_claims",
                ),
                unknown_rate=_metric(
                    unknown_count / profile_count if profile_count else 0,
                    unknown_count,
                    profile_count,
                    "profiles_in_stratum",
                ),
                factual_precision=_metric(
                    supported / (supported + unsupported) if supported + unsupported else 0,
                    supported,
                    supported + unsupported,
                    "adjudicated_claims",
                ),
                unadjudicated=_metric(unadjudicated, unadjudicated, len(claims), "raw_claims"),
                redactions=tuple(
                    RedactionDispositionMetric(
                        disposition=disposition,
                        count=_metric(
                            count,
                            count,
                            len(claims),
                            "admission_decisions",
                        ),
                    )
                    for disposition, count in sorted(
                        redactions_by_disposition.items(), key=lambda item: item[0].value
                    )
                ),
                recorded_cost_usd=_metric(
                    sum(item.recorded_cost for item in calls),
                    sum(item.recorded_cost for item in calls),
                    len(calls),
                    "captured_calls",
                ),
                modeled_cost_usd=_metric(
                    sum(item.modeled_cost for item in calls),
                    sum(item.modeled_cost for item in calls),
                    len(calls),
                    "captured_calls",
                ),
                cost_basis=tuple(sorted({item.cost_basis for item in calls})) or ("unavailable",),
                latency_p50_ms=(
                    _metric(
                        _percentile(duration_values, 50),
                        _percentile(duration_values, 50),
                        len(calls),
                        "captured_calls",
                    )
                    if calls
                    else _unavailable_metric(0, 0, "captured_calls", "call_rows_absent")
                ),
                latency_p95_ms=(
                    _metric(
                        _percentile(duration_values, 95),
                        _percentile(duration_values, 95),
                        len(calls),
                        "captured_calls",
                    )
                    if calls
                    else _unavailable_metric(0, 0, "captured_calls", "call_rows_absent")
                ),
                per_profile_wall_ms=(
                    _metric(
                        total_wall_ms / len(profile_calls),
                        total_wall_ms,
                        len(profile_calls),
                        "profiles_with_captured_calls",
                    )
                    if profile_calls
                    else _unavailable_metric(
                        0,
                        0,
                        "profiles_with_captured_calls",
                        "call_rows_absent",
                    )
                ),
                cross_route_duplicate_share=_metric(
                    cross_route / len(unique) if unique else 0,
                    cross_route,
                    len(unique),
                    "combined_unique_claims",
                )
                if arm is RouteArm.F_combined_union
                else None,
            )
        )
    return tuple(
        RouteMetrics(arm=arm, cohort_ref=corpus.cohort.cohort_ref, strata=tuple(strata))
        for arm, strata in sorted(results.items(), key=lambda row: row[0].value)
    )


__all__ = [
    "ReplayAnchor",
    "ReplayCall",
    "ReplayClaim",
    "ReplayCorpus",
    "ReplayIdentity",
    "compute_metrics",
    "source_origin",
]
