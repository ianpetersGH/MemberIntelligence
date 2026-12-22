from __future__ import annotations

from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError

from mip_contracts.birth_date import (
    BirthDatePrecision,
    LifeStageRecordDetail,
    age_band_for,
    parse_birth_date,
    verified_birth_date_for,
)
from mip_contracts.domain import Fact, Person
from mip_contracts.enums import DateStatus, PersonKind, SourceKind
from mip_contracts.ids import FactId, HouseholdId, PersonId
from mip_ingest.canonical import age_band_for_dob

NOW = datetime(2026, 9, 8, 12, tzinfo=UTC)
HH = HouseholdId("hh-birth")
PERSON_ID = PersonId("person-birth")
PERSON = Person(
    person_id=PERSON_ID, household_id=HH, full_name="Dana Vale", kind=PersonKind.candidate
)


def _fact(**changes: object) -> Fact:
    values: dict[str, object] = {
        "fact_id": FactId("fact-birth"),
        "person_id": PERSON_ID,
        "household_id": HH,
        "category": "identity.birth_date",
        "body": {"value": "1980-09-08", "precision": "exact", "verified_by": "operator"},
        "source_kind": SourceKind.operator_seed,
        "source_ref": "seed:person.yaml",
        "source_date": date(2026, 9, 1),
        "date_status": DateStatus.dated,
        "created_by": "operator",
        "valid_from": NOW,
        "retrieved_at": NOW,
    }
    values.update(changes)
    return Fact.model_validate(values)


@pytest.mark.parametrize("age", [0, 19, 20, 29, 30, 39, 40, 79, 80, 95])
def test_age_band_matches_ingest_on_exact_boundaries(age: int) -> None:
    on = date(2026, 9, 8)
    born = date(on.year - age, on.month, on.day)
    assert age_band_for(born, on=on, precision=BirthDatePrecision.exact) == age_band_for_dob(
        born, today=on
    )


def test_imprecise_date_does_not_assert_a_band_across_a_boundary() -> None:
    assert age_band_for(date(1986, 1, 1), on=date(2026, 1, 1), precision="year") == "unknown"
    assert age_band_for(date(1986, 9, 1), on=date(2026, 9, 8), precision="month") == "unknown"


def test_verified_birth_date_uses_newest_effective_owned_fact() -> None:
    old = _fact(fact_id=FactId("fact-old"), retrieved_at=NOW.replace(year=2025))
    latest = _fact(
        fact_id=FactId("fact-new"),
        body={"value": "1981-05-03", "precision": "exact", "verified_by": "roster"},
    )
    wrong_household = _fact(
        fact_id=FactId("fact-wrong"),
        household_id=HouseholdId("hh-other"),
        retrieved_at=NOW.replace(year=2027),
    )
    projected = verified_birth_date_for(PERSON, [old, wrong_household, latest])
    assert projected is not None
    assert projected.birth_date == date(1981, 5, 3)
    assert projected.household_id == HH


def test_verified_birth_date_skips_future_or_unprovenanced_fact() -> None:
    future = _fact(body={"value": "2030-01-01", "precision": "exact", "verified_by": "operator"})
    missing_ref = _fact(fact_id=FactId("fact-no-ref"), source_ref=None)
    assert verified_birth_date_for(PERSON, [future, missing_ref]) is None


def test_life_stage_detail_requires_exactly_one_value() -> None:
    common = {
        "subtype": "birth_date_statement",
        "stated_as_of": date(2026, 1, 1),
        "precision": "exact",
    }
    with pytest.raises(ValidationError, match="exactly one"):
        LifeStageRecordDetail(**common)
    with pytest.raises(ValidationError, match="exactly one"):
        LifeStageRecordDetail(**common, birth_date=date(1980, 1, 1), age_years=46)


@pytest.mark.parametrize(
    ("raw", "value", "precision"),
    [
        ("1980", date(1980, 1, 1), BirthDatePrecision.year),
        ("1980-05", date(1980, 5, 1), BirthDatePrecision.month),
        ("1980-05-03", date(1980, 5, 3), BirthDatePrecision.exact),
    ],
)
def test_partial_birth_date_parser_preserves_the_stated_precision(
    raw: str, value: date, precision: BirthDatePrecision
) -> None:
    assert parse_birth_date(raw) == (value, precision)


def test_partial_birth_date_parser_refuses_malformed_and_contradictory_values() -> None:
    with pytest.raises(ValueError, match="YYYY, YYYY-MM, or YYYY-MM-DD"):
        parse_birth_date("1980-5")
    with pytest.raises(ValueError, match="precision contradicts"):
        parse_birth_date("1980", precision=BirthDatePrecision.exact)
    with pytest.raises(ValueError, match="precision contradicts"):
        parse_birth_date(date(1980, 5, 3), precision=BirthDatePrecision.year)
