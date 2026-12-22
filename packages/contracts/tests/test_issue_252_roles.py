"""Issue #252 — professional roles, governance, affiliations and milestones.

The nine test names below are frozen by
`specs/Issue-252-Roles-Governance-Spec.md` §7.1 and are the issue's acceptance criteria in
executable form. They run against an example corpus shaped like Issue #239's — the 46 rows of
`specs/evidence/issue-251/claim-matrix.csv` this domain owns, joined to the domain overlay
in `specs/evidence/issue-252/role-records.csv` — rather than against one-off fixtures,
because the claims that broke the singleton slot are the only claims that can prove it is
fixed.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest

from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.roles import (
    DateBasis,
    DatePrecision,
    RoleRecordDetail,
    RoleRecordSubtype,
    normalize_organization_key,
    role_detail,
)

ROOT = Path(__file__).resolve().parents[3]

#: Spec §6's bucket sizes. Asserted rather than assumed: a fixture file that silently lost
#: four rows would still pass every per-row check below.
EXPECTED_ROWS = 46

#: The matrix's subject-attribution words, mapped to the contract's vocabulary.
ATTRIBUTIONS: dict[str, EvidenceSubjectAttribution] = {
    "primary person": EvidenceSubjectAttribution.primary_person,
    "spouse": EvidenceSubjectAttribution.spouse,
    "parent": EvidenceSubjectAttribution.parent,
    "adult child": EvidenceSubjectAttribution.adult_child,
    "household": EvidenceSubjectAttribution.household,
    "firm": EvidenceSubjectAttribution.firm,
    "fund": EvidenceSubjectAttribution.fund,
    "foundation": EvidenceSubjectAttribution.foundation,
    "other": EvidenceSubjectAttribution.other,
}

TEMPORAL: dict[str, EvidenceTemporalStatus] = {
    status.value: status for status in EvidenceTemporalStatus
}

#: The matrix's quarantine reason is the honest attachment reason for each row. Two of the
#: three have no producer yet — the mapper still quarantines them, and routing them here is
#: ADR-0021 §7's owed matcher slice — which is exactly why the contract can *name* them.
ATTACHMENT_REASONS = {
    "no_open_slot_for_category",
    "category_ambiguous_without_slot",
    "named_slot_semantic_mismatch",
}


@dataclass(frozen=True)
class Fixture:
    """One corpus claim, its matrix row and its domain overlay."""

    claim_id: str
    matrix: dict[str, str]
    overlay: dict[str, str]

    @property
    def household(self) -> HouseholdId:
        return HouseholdId(f"hh-{self.claim_id.split('-')[1]}")

    @property
    def run_id(self) -> RunId:
        return RunId(self.claim_id.rsplit("-", 1)[0])

    @property
    def source_date(self) -> date | None:
        raw = self.matrix["source_date"]
        return None if raw == "undated" else date.fromisoformat(raw)

    @property
    def date_status(self) -> DateStatus:
        return DateStatus.undated if self.source_date is None else DateStatus.dated

    @property
    def state(self) -> ResearchClaimState:
        return ResearchClaimState[self.matrix["state"]]

    @property
    def expected_temporal(self) -> EvidenceTemporalStatus:
        return TEMPORAL[self.matrix["temporal_status"]]

    @property
    def attribution(self) -> EvidenceSubjectAttribution:
        return ATTRIBUTIONS[self.matrix["subject_attribution"]]

    @property
    def scoring_eligibility(self) -> EvidenceScoringEligibility:
        raw = self.matrix["scoring_eligibility"]
        return (
            EvidenceScoringEligibility.requires_human_resolution
            if raw == "requires_human_resolution"
            else EvidenceScoringEligibility.non_scoring
        )

    @property
    def detail(self) -> RoleRecordDetail:
        overlay = self.overlay

        def _date(key: str) -> date | None:
            raw = overlay[key]
            return date.fromisoformat(raw) if raw else None

        return role_detail(
            subtype=RoleRecordSubtype(overlay["subtype"]),
            organization_name=overlay["organization_name"],
            role_title=overlay["role_title"] or None,
            start_date=_date("start_date"),
            end_date=_date("end_date"),
            start_precision=DatePrecision(overlay["start_precision"]),
            end_precision=DatePrecision(overlay["end_precision"]),
            date_basis=DateBasis(overlay["date_basis"]),
        )

    def record(self, *, person_id: PersonId | None = None) -> EvidenceRecord:
        """The record this claim normalizes into, with nothing dropped on the way."""
        detail = self.detail
        attribution = EvidenceSubjectAttribution.primary_person if person_id else self.attribution
        stated = detail.date_basis is DateBasis.stated
        record = new_evidence_record(
            household_id=self.household,
            run_id=self.run_id,
            claim_id=ClaimId(self.claim_id),
            category=ClaimCategory(self.matrix["original_category"] or "career"),
            claim=self.matrix["claim_text"],
            source_url=self.matrix["source_url"],
            source_date=self.source_date,
            date_status=self.date_status,
            state=self.state,
            confidence=ClaimConfidence[self.matrix["confidence"]],
            candidate_slot=self.matrix["named_slot"] or None,
            attachment_reason=self.matrix["quarantine_reason"],
            subject_attribution=attribution,
            temporal_status=self.expected_temporal,
            person_id=person_id,
            detail=detail,
            effective_from=detail.start_date if stated else None,
            effective_to=detail.end_date if stated else None,
        )
        return record.model_copy(
            update={
                "scoring_eligibility": self.scoring_eligibility,
                "proposition_key": self.overlay["proposition_key"] or None,
                "disputed_field": self.overlay["disputed_field"] or None,
                "underlying_event_key": self.matrix["underlying_event_id"] or None,
            }
        )


def test_the_organization_key_splits_rather_than_merges_when_it_is_unsure() -> None:
    """Spec §2.4: a false merge collapses two careers; a false split only fails to join."""
    assert (
        normalize_organization_key("Pinwheel Garages")
        == normalize_organization_key("Pinwheel Garages, Inc.")
        == normalize_organization_key("PINWHEEL GARAGES INC")
        == "pinwheel-garages"
    )
    # Words that are part of a name are never folded away, so two firms stay two.
    assert normalize_organization_key("North Harbor Partners") != normalize_organization_key(
        "North Harbor"
    )
    assert normalize_organization_key("Tamarack Capital") != normalize_organization_key(
        "Tamarack Capital Partners II"
    )
    # A name that is only a legal form keeps it rather than normalizing to nothing.
    assert normalize_organization_key("LLC") == "llc"
    with pytest.raises(ValueError, match="organization name"):
        normalize_organization_key("   ")
    # And a hand-set key that disagrees with the name is not constructible.
    with pytest.raises(ValueError, match="normalization"):
        RoleRecordDetail(
            subtype=RoleRecordSubtype.employment,
            organization_name="Pinwheel Garages",
            organization_key="morrison",
        )


def test_a_role_detail_never_invents_precision_it_was_not_given() -> None:
    """Spec §2.1: a date and its precision travel together, or neither travels."""
    with pytest.raises(ValueError, match="start_precision"):
        RoleRecordDetail(
            subtype=RoleRecordSubtype.employment,
            organization_name="Harborlight Exchange",
            organization_key="harborlight-exchange",
            start_precision=DatePrecision.year,
        )
    with pytest.raises(ValueError, match="start_precision"):
        RoleRecordDetail(
            subtype=RoleRecordSubtype.employment,
            organization_name="Harborlight Exchange",
            organization_key="harborlight-exchange",
            start_date=date(1990, 1, 1),
        )
    with pytest.raises(ValueError, match="end_date precedes"):
        role_detail(
            subtype=RoleRecordSubtype.employment,
            organization_name="Harborlight Exchange",
            start_date=date(1995, 1, 1),
            start_precision=DatePrecision.year,
            end_date=date(1990, 1, 1),
            end_precision=DatePrecision.year,
        )
    with pytest.raises(ValueError, match="role_title"):
        role_detail(
            subtype=RoleRecordSubtype.employment,
            organization_name="Harborlight Exchange",
            role_title="  ",
        )
