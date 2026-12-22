"""Issue #321 — the education payload on a claim, in Postgres.

The baseline's education column exists for one reason a unit test cannot state: ``mip remap`` re-maps a run
**read back from this database**, so a payload that lived only in memory between the
connector and the mapper would make the first mapping write a record carrying the schooling
and its replay write one carrying none. The tests below are that round trip, plus the two
CHECKs the column carries against raw SQL that goes past the API.
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import psycopg
import pytest
from psycopg.types.json import Jsonb

from mip_contracts.domain import Person
from mip_contracts.education import (
    DegreeLevel,
    EducationAnchorKind,
    EducationIdentityAnchor,
    EducationRecordSubtype,
    EducationSourceKind,
)
from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.person_profile import PersonProfile, ProfileInstantiationBasis
from mip_contracts.research import ResearchClaim, ResearchEducation, ResearchRunRecord

HH = HouseholdId("hh-issue-321")
RUN = RunId("run-issue-321")
DUNCAN = PersonId("person-321-duncan")
DUNCAN_PROFILE = ProfileId("profile-321-duncan")

ANCHOR = EducationIdentityAnchor(
    kind=EducationAnchorKind.employer,
    value="the Halyard Robotics leadership bio carrying this degree names Duncan Rutledge",
)


def _seed(store) -> None:
    store.create_household(
        HH,
        "Issue #321 household",
        people=[
            Person(
                person_id=DUNCAN,
                household_id=HH,
                full_name="Duncan Rutledge",
                kind=PersonKind.candidate,
            )
        ],
    )
    store.instantiate_profile(
        PersonProfile(
            profile_id=DUNCAN_PROFILE,
            household_id=HH,
            person_id=DUNCAN,
            display_name="Duncan Rutledge",
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="patron_crm:person-321-duncan",
            instantiated_at=datetime(2026, 8, 16, 12, tzinfo=UTC),
        )
    )


def _education() -> ResearchEducation:
    return ResearchEducation(
        subtype=EducationRecordSubtype.undergraduate_study,
        institution_name="Harvard College",
        identity_anchor=ANCHOR,
        degree_or_program="BA, Geology",
        degree_level=DegreeLevel.bachelor,
        graduation_year=1998,
        source_kind=EducationSourceKind.firm_or_company_bio,
    )


def _run(education: ResearchEducation | None) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=RUN,
        household_id=HH,
        profile_id=DUNCAN_PROFILE,
        person_id=DUNCAN,
        call_site=CallSite.R2,
        prompt_version="12-v2.4",
        identity_status=IdentityStatus.CONFIRMED,
        identity_anchors_used=["name+employer (Duncan Rutledge / Halyard Robotics co-founder)"],
        outcome=RunOutcome.completed,
        claims=[
            ResearchClaim(
                claim_id=ClaimId("claim-321-harvard"),
                run_id=RUN,
                category=ClaimCategory.education,
                state=ResearchClaimState.CONFIRMED,
                claim=(
                    "The leadership page says Duncan Rutledge holds a BA in geology from "
                    "Harvard College."
                ),
                source_url="https://halyardrobotics.example.org/leadership/duncan-rutledge",
                source_date=date(2026, 2, 1),
                date_status=DateStatus.dated,
                confidence=ClaimConfidence.high,
                education=education,
            )
        ],
        claims_returned=1,
        cache_key="hh-issue-321|r2|12-v2.4",
        started_at=datetime(2026, 8, 16, 12, tzinfo=UTC),
        completed_at=datetime(2026, 8, 16, 12, 5, tzinfo=UTC),
    )


def test_a_claims_education_payload_survives_the_round_trip_a_remap_reads(pg_store) -> None:
    """The whole reason the education payload is a column and not a variable.

    ``mip remap`` re-maps the run this read returns. If the payload did not come back, the
    replay would write a payload-less record where the first mapping wrote a full one, and
    ADR-0021's "append-only and re-entrant" would stop being true for exactly the category
    whose payload #256 could not measure.
    """
    _seed(pg_store)
    original = _run(_education())

    pg_store.persist(original)
    stored = pg_store.get_run(RUN)

    assert stored is not None
    (claim,) = stored.claims
    assert claim.education == original.claims[0].education
    # And the payload still types the same detail, key and precision included.
    assert claim.education is not None
    assert claim.education.to_detail() == original.claims[0].education.to_detail()
    assert claim.education.to_detail().institution_key == "harvard-college"


def test_a_claim_with_no_payload_reads_back_with_none(pg_store) -> None:
    """Every claim ever written before the payload column existed, and every non-education claim after it."""
    _seed(pg_store)

    pg_store.persist(_run(None))
    stored = pg_store.get_run(RUN)

    assert stored is not None
    assert stored.claims[0].education is None


def test_re_persisting_the_same_run_keeps_the_payload(pg_store) -> None:
    """``persist`` upserts, and the stamped claims a mapping writes back carry the payload.

    The service persists a run again after the mapping stamps its claims. An upsert that
    omitted this column would drop the payload on the second write — invisible until a
    remap, which is the worst place to find it.
    """
    _seed(pg_store)
    run = _run(_education())
    pg_store.persist(run)

    stamped = run.model_copy(
        update={"claims": [run.claims[0].model_copy(update={"corroborating_models": 2})]}
    )
    pg_store.persist(stamped)

    stored = pg_store.get_run(RUN)
    assert stored is not None
    assert stored.claims[0].education == run.claims[0].education
    assert stored.claims[0].corroborating_models == 2


def test_raw_sql_cannot_type_schooling_on_a_non_education_claim(pg_store, raw_conn) -> None:
    """The education column's first baseline CHECK, past the API.

    A career claim carrying an institution and a degree has no reading a consumer could
    trust: the record it produces is filed under the claim's own category, and the two would
    be reconciled by whichever field the reader looked at first.
    """
    _seed(pg_store)
    pg_store.persist(_run(None))

    with pytest.raises(psycopg.errors.CheckViolation), raw_conn.transaction():
        raw_conn.execute(
            """
            UPDATE research_claim
               SET category = 'career', education = %s
             WHERE claim_id = 'claim-321-harvard'
            """,
            (Jsonb(_education().model_dump(mode="json")),),
        )


def test_raw_sql_cannot_store_a_payload_with_no_institution_or_no_anchor(
    pg_store, raw_conn
) -> None:
    """The education column's second baseline CHECK. The two fields with no defensible default.

    An institution is the whole subject of the record. An anchor is §3.2 itself: a payload
    with none is precisely the bare alumni-list match #256 refuses to represent at all, and
    a database that accepted one would let it in behind the contract's back.
    """
    _seed(pg_store)
    pg_store.persist(_run(None))
    payload = _education().model_dump(mode="json")

    for broken in (
        {**payload, "institution_name": "   "},
        {**payload, "identity_anchor": {"kind": "employer", "value": ""}},
        {key: value for key, value in payload.items() if key != "identity_anchor"},
    ):
        with pytest.raises(psycopg.errors.CheckViolation), raw_conn.transaction():
            raw_conn.execute(
                "UPDATE research_claim SET education = %s WHERE claim_id = 'claim-321-harvard'",
                (Jsonb(broken),),
            )
