"""Canonicalisation and typed identity preparation (F2.2, F2.4, F2.5).

Three jobs, all of them boring on purpose:

* **normalise** a name into a comparison key, so ingest can propose possible matches;
* **derive legacy deterministic ids** only for pre-identity-spine call sites. New ingest
  resolves immutable source records first and uses a name key only as a candidate proposal;
* **retain a verified DOB at its stated precision and derive the client-facing age band**.
  Legacy DOB key spellings are normalized before the typed seed model is validated.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from datetime import date
from typing import Any

from mip_contracts.birth_date import BirthDatePrecision, age_band_for, parse_birth_date
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.name_forms import SUFFIXES
from mip_contracts.timeutil import utc_today

#: The bands the canonical store speaks. They remain a derived client-facing cache.
AGE_BANDS: tuple[str, ...] = (
    "under_20",
    "20s",
    "30s",
    "40s",
    "50s",
    "60s",
    "70s",
    "80_plus",
)

#: Keys an operator might reach for out of habit. They normalize to ``birth_date``.
DOB_KEYS: tuple[str, ...] = ("dob", "date_of_birth", "birth_date", "birthdate", "born")

#: The candidate-match proposal reported in seed receipts (F2.4).
MATCH_KEY = "normalized_name+municipality"


class FutureDOBError(ValueError):
    """A DOB after the ingest reference date is not usable canonical evidence."""


_PUNCTUATION = re.compile(r"[^\w\s]", flags=re.UNICODE)
_WHITESPACE = re.compile(r"\s+")
_SUFFIXES = SUFFIXES


def normalize_name(name: str) -> str:
    """Casefold, strip accents, drop punctuation and honorific suffixes, collapse space."""
    decomposed = unicodedata.normalize("NFKD", name)
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    cleaned = _PUNCTUATION.sub(" ", stripped).casefold()
    tokens = [t for t in _WHITESPACE.split(cleaned) if t and t not in SUFFIXES]
    return " ".join(tokens)


def normalize_municipality(municipality: str) -> str:
    return _WHITESPACE.sub(" ", _PUNCTUATION.sub(" ", municipality).casefold()).strip()


def person_key(name: str, municipality: str) -> str:
    """The normalized name/municipality identity-candidate key."""
    return f"{normalize_name(name)}|{normalize_municipality(municipality)}"


def _digest(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:12]


def household_id_for(name: str, municipality: str) -> HouseholdId:
    """Legacy deterministic household id for callers outside source-record resolution.

    New ingest must instead call :func:`household_id_for_source`; this helper does not
    grant a name key authority to attach people.
    """
    return HouseholdId(f"hh-{_digest(person_key(name, municipality))}")


def person_id_for(name: str, municipality: str) -> PersonId:
    return PersonId(f"person-{_digest(person_key(name, municipality))}")


def household_id_for_source(ref: SourceRecordRef) -> HouseholdId:
    """A source-record-derived household id for a newly unlinked candidate.

    A name+municipality comparison is a proposal, not household authority.  In particular,
    a conflict hold must never reuse an existing household id merely because the names
    normalize alike.
    """
    return HouseholdId(f"hh-source-{_digest(f'{ref.source_kind.value}|{ref.upstream_id}')}")


def person_id_for_source(ref: SourceRecordRef) -> PersonId:
    """A source-record-derived person id, stable for re-observation of that source."""
    return PersonId(f"person-source-{_digest(f'{ref.source_kind.value}|{ref.upstream_id}')}")


def candidate_name_key(name: str) -> str:
    """First+last-name proposal key used before distinguishing-field conflict checks.

    Middle tokens are intentionally omitted here so ``Jane A. Doe`` and ``Jane B. Doe``
    reach the explicit hold path instead of becoming two unrelated records that evade the
    wrong-person rail.  A single-token name stays single-token and is still only a
    proposal; it cannot be an automatic merge authority.
    """
    tokens = normalize_name(name).split()
    if len(tokens) <= 2:
        return " ".join(tokens)
    return f"{tokens[0]} {tokens[-1]}"


def age_band_for_dob(
    dob: date | str,
    *,
    today: date | None = None,
    precision: BirthDatePrecision | str | None = None,
) -> str:
    """Compatibility wrapper over the shared precision-aware age-band contract."""
    dob, inferred = parse_birth_date(dob, precision=precision)
    reference = today or utc_today()
    try:
        return age_band_for(dob, on=reference, precision=inferred)
    except ValueError as error:
        raise FutureDOBError("date of birth is in the future") from error


def minimize_person(
    raw: dict[str, Any], *, today: date | None = None, errors: list[str] | None = None
) -> dict[str, Any]:
    """Normalize one DOB spelling, retain its precision, and derive ``age_band``."""
    person = dict(raw)
    supplied_precision = person.pop("birth_date_precision", None)
    parsed_values: list[tuple[date, BirthDatePrecision]] = []
    for key in DOB_KEYS:
        if key in person:
            value = person.pop(key)
            if value:
                parsed_values.append(parse_birth_date(value, precision=supplied_precision))
    if not parsed_values:
        if supplied_precision is not None:
            person["birth_date_precision"] = supplied_precision
        return person
    if len(set(parsed_values)) != 1:
        raise ValueError("conflicting birth-date values or precisions in seed person")
    birth_date, precision = parsed_values[0]
    try:
        derived = age_band_for(birth_date, on=today or utc_today(), precision=precision)
    except ValueError as error:
        detail = "future DOB rejected during ingest; birth-date fact not written"
        if errors is not None:
            errors.append(detail)
            return person
        raise FutureDOBError(detail) from error
    person["birth_date"] = birth_date
    person["birth_date_precision"] = precision.value
    person["age_band"] = derived
    return person


def minimize_seed_document(
    raw: dict[str, Any], *, today: date | None = None, errors: list[str] | None = None
) -> dict[str, Any]:
    """Apply :func:`minimize_person` to a whole seed document before validation."""
    document = dict(raw)
    person = document.get("person")
    if isinstance(person, dict):
        document["person"] = minimize_person(person, today=today, errors=errors)
    return document


__all__ = [
    "AGE_BANDS",
    "candidate_name_key",
    "DOB_KEYS",
    "MATCH_KEY",
    "age_band_for_dob",
    "FutureDOBError",
    "household_id_for",
    "household_id_for_source",
    "minimize_person",
    "minimize_seed_document",
    "normalize_municipality",
    "normalize_name",
    "person_id_for",
    "person_id_for_source",
    "person_key",
]
