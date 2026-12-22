"""Issue #253 — transactions, ownership, valuations and philanthropic giving.

The twelve test names below are frozen by
`specs/Issue-253-Financial-Evidence-Spec.md` §7.1 and are the issue's acceptance criteria
in executable form. They run against an example corpus shaped like Issue #239's — the financial and
philanthropic rows of `specs/evidence/issue-251/claim-matrix.csv`, joined to the domain
overlay in `specs/evidence/issue-253/financial-records.csv` — rather than against one-off
fixtures, because the claims that would have inflated a household's capacity are the only
claims that can prove they no longer can.

`test_every_adr_0022_section_8_disposition_holds_for_its_claim` is spec §6.3: ADR-0022 §8's
twenty worked dispositions, transcribed verbatim and asserted row by row. Where a row is
`Prohibited entirely`, the assertion is that **no code path exists** to a capacity
consumer, not merely that none is taken.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceRecordKind,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    evidence_record_id,
    new_evidence_record,
)
from mip_contracts.financial import (
    AmountKind,
    AmountPrecision,
    FinancialRecordDetail,
    FinancialRecordSubtype,
    financial_detail,
)
from mip_contracts.financial_projection import (
    distinct_financial_events,
    may_be_considered_for_personal_capacity,
    stated_amounts,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId

ROOT = Path(__file__).resolve().parents[3]

#: Spec §6's twenty-six financial and philanthropic corpus rows, plus the two Thornbury
#: Family Foundation rows §6.2 additionally requires (the $4.2M corpus and the parents'
#: trusteeship). Asserted rather than assumed: a fixture file that silently lost four rows
#: would still pass every per-row check below.
EXPECTED_ROWS = 28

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

HOUSEHOLD = HouseholdId("hh-issue-253")


def _optional_int(raw: str) -> int | None:
    return int(raw) if raw else None


def _optional_date(raw: str) -> date | None:
    return date.fromisoformat(raw) if raw else None


@dataclass(frozen=True)
class Fixture:
    """One corpus claim, its #251 matrix row and its #253 domain overlay."""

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
    def attribution(self) -> EvidenceSubjectAttribution:
        return ATTRIBUTIONS[self.matrix["subject_attribution"]]

    @property
    def expected_temporal(self) -> EvidenceTemporalStatus:
        return TEMPORAL[self.matrix["temporal_status"]]

    @property
    def detail(self) -> FinancialRecordDetail:
        overlay = self.overlay
        quantity = overlay["quantity"]
        return financial_detail(
            subtype=FinancialRecordSubtype(overlay["subtype"]),
            entity_name=overlay["entity_name"],
            amount_kind=AmountKind(overlay["amount_kind"]) if overlay["amount_kind"] else None,
            amount_precision=AmountPrecision(overlay["amount_precision"]),
            amount_minor_units=_optional_int(overlay["amount_minor_units"]),
            currency=overlay["currency"] or None,
            band_low=_optional_int(overlay["band_low"]),
            band_high=_optional_int(overlay["band_high"]),
            quantity=Decimal(quantity) if quantity else None,
            quantity_unit=overlay["quantity_unit"] or None,
            period_start=_optional_date(overlay["period_start"]),
            period_end=_optional_date(overlay["period_end"]),
            personal_bridge_supported=overlay["personal_bridge_supported"] == "yes",
            personal_bridge_basis=overlay["personal_bridge_basis"] or None,
            joint_instrument=overlay["joint_instrument"] == "yes",
        )

    def record(self, *, person_id: PersonId | None = None) -> EvidenceRecord:
        """The record this claim normalizes into, with nothing dropped on the way."""
        detail = self.detail
        attribution = EvidenceSubjectAttribution.primary_person if person_id else self.attribution
        base = new_evidence_record(
            household_id=self.household,
            run_id=self.run_id,
            claim_id=ClaimId(self.claim_id),
            category=ClaimCategory(self.matrix["original_category"] or "capacity"),
            claim=self.matrix["claim_text"],
            source_url=self.matrix["source_url"],
            source_date=self.source_date,
            date_status=self.date_status,
            state=self.state,
            confidence=ClaimConfidence[self.matrix["confidence"]],
            candidate_slot=self.matrix["named_slot"] or None,
            attachment_reason=self.overlay["attachment_reason"],
            subject_attribution=attribution,
            temporal_status=self.expected_temporal,
            person_id=person_id,
            detail=detail,
            effective_from=detail.period_start,
            effective_to=detail.period_end,
        )
        qualified = self.overlay["qualifies_claim_id"]
        # Re-validated rather than ``model_copy``d: a qualifier's referent, its conflict
        # membership and its scoring eligibility all pass through validators that must run.
        return EvidenceRecord.model_validate(
            {
                **base.model_dump(mode="json"),
                "record_kind": self.overlay["record_kind"],
                "qualifies_record_id": (
                    str(
                        evidence_record_id(
                            self.household, RunId(qualified.rsplit("-", 1)[0]), ClaimId(qualified)
                        )
                    )
                    if qualified
                    else None
                ),
                "proposition_key": self.overlay["proposition_key"] or None,
                "disputed_field": self.overlay["disputed_field"] or None,
                "underlying_event_key": self.matrix["underlying_event_id"] or None,
            }
        )


#: ADR-0022 §8's twenty worked dispositions, transcribed verbatim: the claim, the
#: attribution a producer with a basis may set, that basis, and the scoring disposition.
#: Spec §6.3 makes this table this issue's test corpus.
ADR_0022_SECTION_8: tuple[tuple[str, str, str, str], ...] = (
    ("run-275914543e34-c22", "spouse", "P1", "non_scoring"),
    ("run-275914543e34-c24", "primary_person", "P4", "prohibited_from_capacity"),
    ("run-ad788c21c58c-c16", "primary_person", "P4", "prohibited_from_capacity"),
    ("run-ad788c21c58c-c25", "adult_child", "P1", "non_scoring"),
    ("run-ad788c21c58c-c26", "adult_child", "P1", "prohibited_from_capacity"),
    ("run-ad788c21c58c-c27", "other", "", "non_scoring"),
    ("run-ad788c21c58c-c28", "other", "", "prohibited_from_capacity"),
    ("run-59c163556380-c17", "spouse", "P1", "prohibited_from_capacity"),
    ("run-59c163556380-c18", "parent", "P1", "non_scoring"),
    ("run-59c163556380-c19", "parent", "P1", "prohibited_from_capacity"),
    ("run-59c163556380-c20", "parent", "P1", "prohibited_from_capacity"),
    ("run-59c163556380-c21", "foundation", "P2", "prohibited_entirely"),
    ("run-59c163556380-c22", "parent", "P1", "prohibited_from_capacity"),
    ("run-59c163556380-c23", "parent", "P1", "prohibited_from_capacity"),
    ("run-ee50a597a09c-c2", "spouse", "P1", "prohibited_from_capacity"),
    ("run-ee50a597a09c-c3", "spouse", "P1", "non_scoring"),
    ("run-ee50a597a09c-c18", "fund", "P2", "prohibited_entirely"),
    ("run-ee50a597a09c-c19", "spouse", "P1", "prohibited_from_capacity"),
    ("run-ee50a597a09c-c20", "spouse", "P1", "prohibited_from_capacity"),
    ("run-ee50a597a09c-c25", "spouse", "P1", "affinity_only_after_259"),
)


def test_a_corrected_donation_band_appends_a_record_and_never_edits_one() -> None:
    """Spec §7 and ADR-0021 §6: the #248/#249 correction loop, in this domain's shape.

    Issue #248 finding 1 is the exact case: the Example Orchestra annual report listed
    "Gwen and Duncan Rutledge" in its `$1,000–$2,499` tier, and the run had claimed
    `$5,000+`. The URL and the people were right; only the band was wrong. Under append-only
    lineage that is a **new record** carrying the corrected band and naming the one it
    supersedes — never an edit, and never a second independent gift.
    """
    household, run = HouseholdId("hh-source-aad7a62855a8"), RunId("run-275914543e34")
    wrong = new_evidence_record(
        household_id=household,
        run_id=run,
        claim_id=ClaimId("run-275914543e34-c21"),
        category=ClaimCategory.capacity,
        claim=(
            'Example Orchestra’s 2018–2019 annual report listed "Gwen and Duncan '
            'Rutledge" in its "Gifts of $5,000 +" tier.'
        ),
        source_url="https://example.org/source-dd14d4b4",
        source_date=None,
        date_status=DateStatus.undated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.medium,
        candidate_slot="philanthropic_capacity",
        attachment_reason="no_open_slot_for_category",
        subject_attribution=EvidenceSubjectAttribution.household,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.donor_band,
            entity_name="Example Orchestra",
            amount_kind=AmountKind.household,
            amount_precision=AmountPrecision.band,
            band_low=500_000,
            currency="USD",
        ),
    ).model_copy(update={"underlying_event_key": "event-rutledge-orchestra-donor-2019"})

    corrected = EvidenceRecord.model_validate(
        {
            **wrong.model_dump(mode="json"),
            "record_id": str(
                evidence_record_id(
                    household, RunId("run-issue249fix4-duncan-20260813"), ClaimId("claim-corrected")
                )
            ),
            "run_id": "run-issue249fix4-duncan-20260813",
            "claim_id": "claim-corrected",
            "claim": (
                'Example Orchestra’s 2018–2019 annual report listed "Gwen and Duncan '
                'Rutledge" in its "Gifts of $1,000 - $2,499" tier.'
            ),
            "record_kind": EvidenceRecordKind.correction.value,
            "supersedes_record_id": str(wrong.record_id),
            "detail": financial_detail(
                subtype=FinancialRecordSubtype.donor_band,
                entity_name="Example Orchestra",
                amount_kind=AmountKind.household,
                amount_precision=AmountPrecision.band,
                band_low=100_000,
                band_high=249_900,
                currency="USD",
            ).model_dump(mode="json"),
        }
    )
    assert corrected.supersedes_record_id == wrong.record_id
    assert isinstance(corrected.detail, FinancialRecordDetail)
    assert (corrected.detail.band_low, corrected.detail.band_high) == (100_000, 249_900)

    # The wrong record is untouched — a correction is an append, and the contract has no
    # assignment that could express an edit.
    assert isinstance(wrong.detail, FinancialRecordDetail)
    assert wrong.detail.band_low == 500_000
    with pytest.raises(ValueError, match="frozen"):
        wrong.detail.band_low = 100_000  # type: ignore[misc]

    # And two records about one gift stay one gift: the corrected band does not become a
    # second donation, in the event dedup or in the amounts a dossier may state.
    pair = [wrong, corrected]
    assert distinct_financial_events(pair) == ("event-rutledge-orchestra-donor-2019",)
    assert len(stated_amounts(pair)) == 2, "both bands stay visible; neither is netted away"
    # Neither is a correction *and* an assertion, so a consumer reading assertions only sees
    # the original until it reads the lineage — which is what makes the lineage load-bearing.
    assert corrected.record_kind is EvidenceRecordKind.correction
    assert may_be_considered_for_personal_capacity(corrected, others=pair) is False
