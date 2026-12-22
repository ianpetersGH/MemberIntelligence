"""Verified birth-date and life-stage evidence contracts (issue #616)."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .contact import ContactSourceKind
from .domain import Fact, Person
from .enums import SourceKind
from .ids import HouseholdId, PersonId


class BirthDatePrecision(StrEnum):
    exact = "exact"
    month = "month"
    year = "year"


_PARTIAL_BIRTH_DATE = re.compile(r"^(?P<year>\d{4})(?:-(?P<month>\d{2})(?:-(?P<day>\d{2}))?)?$")


def parse_birth_date(
    value: date | str,
    *,
    precision: BirthDatePrecision | str | None = None,
) -> tuple[date, BirthDatePrecision]:
    """Parse an ISO year, month, or date without overstating its precision.

    ``date`` needs concrete month/day values, so partial values use the lower boundary of
    their represented interval.  The returned precision is mandatory context: callers must
    use it for age derivation and must never describe that boundary as an observed day.
    """
    if isinstance(value, datetime):
        raise ValueError("birth date must not include a time")
    if isinstance(value, date):
        parsed = value
        inferred = BirthDatePrecision(precision or BirthDatePrecision.exact)
        if (inferred is BirthDatePrecision.year and (parsed.month, parsed.day) != (1, 1)) or (
            inferred is BirthDatePrecision.month and parsed.day != 1
        ):
            raise ValueError("birth date precision contradicts the supplied value")
    elif isinstance(value, str):
        raw = value.strip()
        match = _PARTIAL_BIRTH_DATE.fullmatch(raw)
        if match is None:
            raise ValueError("birth date must be YYYY, YYYY-MM, or YYYY-MM-DD")
        year = int(match.group("year"))
        month_text = match.group("month")
        day_text = match.group("day")
        if month_text is None:
            parsed = date(year, 1, 1)
            inferred = BirthDatePrecision.year
        elif day_text is None:
            parsed = date(year, int(month_text), 1)
            inferred = BirthDatePrecision.month
        else:
            parsed = date(year, int(month_text), int(day_text))
            inferred = BirthDatePrecision.exact
            # JSON stores a concrete interval boundary beside explicit precision.
            # Accept that replay shape only when the day/month are that boundary.
            if precision is not None and BirthDatePrecision(precision) is not inferred:
                return parse_birth_date(parsed, precision=precision)
    else:
        raise ValueError("birth date must be YYYY, YYYY-MM, or YYYY-MM-DD")

    if (
        not isinstance(value, date)
        and precision is not None
        and BirthDatePrecision(precision) is not inferred
    ):
        raise ValueError("birth date precision contradicts the supplied value")
    return parsed, inferred


def age_band_for(
    birth_date: date, *, on: date, precision: BirthDatePrecision = BirthDatePrecision.exact
) -> str:
    """Derive the stable age band while respecting the recorded date precision."""
    precision = BirthDatePrecision(precision)
    if (
        (precision is BirthDatePrecision.exact and birth_date > on)
        or (
            precision is BirthDatePrecision.month
            and (birth_date.year, birth_date.month) > (on.year, on.month)
        )
        or (precision is BirthDatePrecision.year and birth_date.year > on.year)
    ):
        raise ValueError("date of birth is in the future")
    if precision is BirthDatePrecision.exact:
        years = (
            on.year - birth_date.year - ((on.month, on.day) < (birth_date.month, birth_date.day))
        )
        return _band_for_years(years)
    if precision is BirthDatePrecision.month and on.month != birth_date.month:
        years = on.year - birth_date.year - (on.month < birth_date.month)
        return _band_for_years(years)
    younger = on.year - birth_date.year - 1
    older = on.year - birth_date.year
    younger_band = _band_for_years(younger)
    return younger_band if younger_band == _band_for_years(older) else "unknown"


def _band_for_years(years: int) -> str:
    if years < 20:
        return "under_20"
    if years >= 80:
        return "80_plus"
    return f"{(years // 10) * 10}s"


@dataclass(frozen=True)
class VerifiedBirthDate:
    person_id: PersonId
    household_id: HouseholdId
    birth_date: date
    precision: BirthDatePrecision
    verified_by: str
    source_kind: ContactSourceKind
    source_ref: str
    source_url: str | None
    source_date: date | None
    recorded_at: datetime

    def __post_init__(self) -> None:
        if not self.verified_by.strip() or not self.source_ref.strip():
            raise ValueError("verified birth date requires verifier and source provenance")
        if self.recorded_at.tzinfo is None:
            raise ValueError("verified birth date recorded_at must be timezone-aware")
        age_band_for(self.birth_date, on=self.recorded_at.date(), precision=self.precision)


class LifeStageRecordDetail(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    subtype: Literal["birth_date_statement", "age_statement"]
    birth_date: date | None = None
    age_years: int | None = Field(default=None, ge=0, le=130)
    stated_as_of: date
    precision: BirthDatePrecision

    @model_validator(mode="after")
    def _states_exactly_one_value(self) -> LifeStageRecordDetail:
        if (self.birth_date is None) == (self.age_years is None):
            raise ValueError("life-stage detail must carry exactly one of birth_date or age_years")
        if self.subtype == "birth_date_statement" and self.birth_date is None:
            raise ValueError("birth_date_statement requires birth_date")
        if self.subtype == "age_statement" and self.age_years is None:
            raise ValueError("age_statement requires age_years")
        if self.birth_date is not None and self.birth_date > self.stated_as_of:
            raise ValueError("birth_date cannot be later than stated_as_of")
        return self


def _source_kind(value: SourceKind) -> ContactSourceKind | None:
    if value is SourceKind.operator_seed:
        return ContactSourceKind.operator_seed
    if value is SourceKind.club_export:
        return ContactSourceKind.roster
    if value in {SourceKind.person_research, SourceKind.llm_research}:
        return ContactSourceKind.research
    return None


def verified_birth_date_for(person: Person, facts: Iterable[Fact]) -> VerifiedBirthDate | None:
    """Return the newest effective, well-formed ``identity.birth_date`` fact."""
    candidates = sorted(
        (
            fact
            for fact in facts
            if fact.person_id == person.person_id
            and fact.household_id in {None, person.household_id}
            and fact.category == "identity.birth_date"
            and fact.valid_to is None
        ),
        key=lambda fact: (fact.retrieved_at, str(fact.fact_id)),
        reverse=True,
    )
    for fact in candidates:
        value = fact.body.get("value")
        verified_by = fact.body.get("verified_by")
        if (
            not isinstance(value, str)
            or not isinstance(verified_by, str)
            or not verified_by.strip()
        ):
            continue
        try:
            birth_date = date.fromisoformat(value)
            precision = BirthDatePrecision(str(fact.body.get("precision", "exact")))
        except ValueError:
            continue
        source_kind = _source_kind(fact.source_kind)
        if not fact.source_ref or source_kind is None:
            continue
        recorded_on = fact.retrieved_at.date()
        try:
            age_band_for(birth_date, on=recorded_on, precision=precision)
        except ValueError:
            continue
        return VerifiedBirthDate(
            person_id=person.person_id,
            household_id=person.household_id,
            birth_date=birth_date,
            precision=precision,
            verified_by=verified_by,
            source_kind=source_kind,
            source_ref=fact.source_ref,
            source_url=fact.source_url,
            source_date=fact.source_date,
            recorded_at=fact.retrieved_at,
        )
    return None


__all__ = [
    "BirthDatePrecision",
    "LifeStageRecordDetail",
    "VerifiedBirthDate",
    "age_band_for",
    "parse_birth_date",
    "verified_birth_date_for",
]
