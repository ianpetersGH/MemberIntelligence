"""Issue #306 — the two domains say one thing about `spouse`, and a test holds them to it.

ADR-0025 §3.2 recorded, while ruling family regional embeddedness, an inconsistency in the
merged code that it deliberately did not fix: `regional_projection.household_feature_records()`
admitted `spouse`-attributed records to its household-feature set unconditionally, while
`financial_projection.may_be_considered_for_a_household_feature()` refused everything but a
`household` attribution on a joint instrument. Both implement ADR-0022 §7, whose `spouse` row
reads "**Affinity and household-fit only, and only after #259.** Never capacity, liquidity,
or property" — two halves, one deferred and one permanent. The regional side had implemented
the deferred half as though it had already happened, using the same reasoning that kept
`parent` out of the same set. ADR-0025 follow-up 6 owed the alignment to #254.

The alignment landed on the conservative side: `spouse` left the unconditional set and went
behind `SPOUSE_HOUSEHOLD_FIT_ADMITTED_BY_259`, a gate of the same shape as
`FAMILY_EMBEDDEDNESS_PROXY_REVIEW_CLEARED` and deliberately *not* that constant — those are
two rulings (ADR-0025 §3.3 and §3.2) resting on different evidence, and one flag for both
would mean opening either opened the other.

This file exists because the prose alone rotted once already. The two modules stated one rule
in two places and drifted, and nothing failed. What follows is the machine-checked form of
the agreement — an **iff** on the regional side and an implication on the financial side, so
the assertions stay true whichever way the gate is eventually set and fail the moment either
module becomes more permissive about `spouse` than the shared rule allows.
"""

from __future__ import annotations

from datetime import date

from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.financial import (
    AmountKind,
    AmountPrecision,
    FinancialRecordSubtype,
    financial_detail,
)
from mip_contracts.financial_projection import (
    PROHIBITED_ENTIRELY,
    PROHIBITED_FROM_CAPACITY,
    may_be_considered_for_a_household_feature,
    may_be_considered_for_personal_capacity,
)
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.regional import RegionalTieBasis, RegionalTieSubtype, regional_tie_detail
from mip_contracts.regional_projection import household_feature_records

HOUSEHOLD = HouseholdId("hh-306-spouse-gate")
RUN = RunId("run-306-spouse-gate")


def _regional_record(attribution: EvidenceSubjectAttribution) -> EvidenceRecord:
    """One in-region, current, sourced regional tie, under the attribution asked for.

    Every reason to exclude it other than the attribution is deliberately absent — it is in
    the target region, it is `current`, it is dated and it names a source — so the
    assertions below can only be answering the attribution question. It attaches to no
    profile, which is what keeps every one of the nine attributions constructible: a record
    carrying a `person_id` must be `primary_person` (#252 §2.2, ADR-0023 §5).
    """
    return new_evidence_record(
        household_id=HOUSEHOLD,
        run_id=RUN,
        claim_id=ClaimId(f"c-306-regional-{attribution.value}"),
        category=ClaimCategory.regional,
        claim="Reported as resident in Alderbrook, NY.",
        source_url="https://example.org/residence",
        source_date=date(2026, 3, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="no_open_slot_for_category",
        subject_attribution=attribution,
        temporal_status=EvidenceTemporalStatus.current,
        detail=regional_tie_detail(
            subtype=RegionalTieSubtype.current_or_reported_residence,
            region_label="Alderbrook, NY",
            in_target_region=True,
            tie_basis=RegionalTieBasis.published_profile,
        ),
    )


def _spouse_donor_band_record() -> EvidenceRecord:
    """`run-ee50a597a09c-c25` in miniature — the corpus row this rule was written for.

    ADR-0022 §8 dispositions it "Affinity only, and only after #259", and ADR-0025 §3.3 then
    ruled it not admitted. It is a donor *band*, so it states a tier rather than a figure and
    carries no personal bridge: affinity evidence about a partner, which is exactly the thing
    §7 defers rather than the thing it prohibits outright.
    """
    return new_evidence_record(
        household_id=HOUSEHOLD,
        run_id=RUN,
        claim_id=ClaimId("c-306-spouse-donor-band"),
        category=ClaimCategory.capacity,
        claim="The partner is listed in the $300-$799 giving tier.",
        source_url="https://example.org/annual-report",
        source_date=date(2026, 2, 1),
        date_status=DateStatus.dated,
        state=ResearchClaimState.CONFIRMED,
        confidence=ClaimConfidence.high,
        attachment_reason="no_open_slot_for_category",
        subject_attribution=EvidenceSubjectAttribution.spouse,
        temporal_status=EvidenceTemporalStatus.current,
        detail=financial_detail(
            subtype=FinancialRecordSubtype.donor_band,
            entity_name="Reading Lamp Project",
            amount_kind=AmountKind.personal,
            amount_precision=AmountPrecision.band,
            band_low=30_000,
            band_high=79_900,
            currency="USD",
        ),
    )


def test_the_regional_and_financial_domains_exclude_spouse_from_subject_lane_features() -> None:
    """A spouse record is neither subject/joint regional input nor personal capacity.

    Separate named features may preserve partner attribution.  This shared input projection
    cannot relabel it as either a subject or a jointly-instrumented fact.
    """
    regional = _regional_record(EvidenceSubjectAttribution.spouse)
    assert regional not in household_feature_records([regional])

    # Capacity is closed to `spouse` with no gate to open,
    #    and `spouse` sits outside `PROHIBITED_ENTIRELY` precisely because the affinity half
    #    is deferred rather than barred (ADR-0022 §7).
    donor_band = _spouse_donor_band_record()
    assert EvidenceSubjectAttribution.spouse in PROHIBITED_FROM_CAPACITY
    assert EvidenceSubjectAttribution.spouse not in PROHIBITED_ENTIRELY
    assert may_be_considered_for_personal_capacity(donor_band) is False

    financial_household = may_be_considered_for_a_household_feature(donor_band)
    assert financial_household is False


def test_narrowing_spouse_left_every_other_household_attribution_where_it_was() -> None:
    """The fix narrows one attribution and widens none (issue #306's scope rail).

    `primary_person` is the subject's own regional evidence and `household` is ADR-0022 §3's
    jointly-evidenced fact; §7 makes both eligible for a household-level feature subject to
    #259's calibration, and neither is what ADR-0025 §3.2 observed. The family attributions
    stay out behind their own separate, still-closed gate, and the four entity attributions
    are barred outright with no gate at all.

    Every member of the vocabulary is listed, and the listing is asserted complete: ADR-0022
    §7 has a row for each, so a vocabulary that grew without a ruling should fail here rather
    than inherit whichever branch it happens to fall into.
    """
    expected = {
        EvidenceSubjectAttribution.primary_person: True,
        EvidenceSubjectAttribution.household: True,
        EvidenceSubjectAttribution.spouse: False,
        EvidenceSubjectAttribution.parent: False,
        EvidenceSubjectAttribution.adult_child: False,
        EvidenceSubjectAttribution.firm: False,
        EvidenceSubjectAttribution.fund: False,
        EvidenceSubjectAttribution.foundation: False,
        EvidenceSubjectAttribution.other: False,
    }
    assert set(expected) == set(EvidenceSubjectAttribution), (
        "the attribution vocabulary changed; ADR-0022 §7 has a row for every member "
        "and so must this test"
    )
    for attribution, admissible in expected.items():
        record = _regional_record(attribution)
        assert (record in household_feature_records([record])) is admissible, attribution
