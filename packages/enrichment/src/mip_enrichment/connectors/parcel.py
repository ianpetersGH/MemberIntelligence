"""NYS GIS / Larkspur County parcel + assessor connector (Phase 2 step 2.1).

The cheapest useful source in the whole waterfall: the New York State GIS Program Office
republishes every county's assessment roll as a public feature service, keyed on the
parcel's tax map id (``PRINT_KEY``), carrying the assessor's owner name, the property
address, the **tax-mailing address**, the property class and the full market value, stamped
with the roll year. It costs nothing, it is dated at the source, and it answers the one
question the club most wants answered for free — *does this household own here and live
somewhere else?* (F3.4).

Field → slot mapping
--------------------

The slot inventory is frozen at fifteen and Phase 2 adds none (Phase 2 §4), so this is the
whole of what this source is allowed to mean:

===============================  ==========================  ==============================
Source field(s)                  Derivation                  Slot
===============================  ==========================  ==============================
``MAIL_ADDR``/``MAIL_CITY``/     normalised tax-mailing       ``second_home_owner``
``MAIL_STATE``/``MAIL_ZIP``      address **≠** normalised
vs ``LOC_STREET``/``LOC_CITY``/  property address ⇒ second
``LOC_ZIP``                      home (F3.4); equal ⇒ owner
                                 -occupied, resolved False
``PRINT_KEY`` + ``MUNI_NAME``    ownership of one or more     ``regional_property_tie``
+ ``COUNTY_NAME`` +              parcels in the county
``PROP_CLASS`` + ``ROLL_YR``
``FULL_MARKET_VAL`` (summed      banded — never a dollar      ``capacity_band``
over the household's parcels)    figure, never a guess
``PRIMARY_OWNER``                name matching only           *no slot* — a join key
``LOC_STREET`` / ``MAIL_ADDR``   ``property_address`` /       ``regional_property_tie`` /
                                 ``mailing_address`` as the   ``second_home_owner``, beside
                                 roll states them, plus a     the join-key hash
                                 SHA-256 join key
===============================  ==========================  ==============================

**The addresses travel twice, and the two forms do different jobs (ADR-0029, issue #589).**
The situs line rides on the property tie as ``property_address`` and the full mailing line
as ``mailing_address``, so the dossier can name the property and where the tax bill goes;
beside them the parcel reference and the SHA-256 ``property_address_hash`` are what entity
resolution joins on across the DOS, parcel and deed sources — the same contract as
``Household.primary_residence_parcel``. The hash is a join device, not a privacy device.
``mailing_locality`` (city + state) stays on the second-home value for the short form.

Completeness is ``unestablished`` and must stay that way. A household absent from the Larkspur
County roll owns no parcel *in Larkspur County*; it says nothing about what they own in
Boulder, Aspen or a trust's name, and the county roll is not a register of people. This
source therefore never reaches ABSENT — its silence lowers C and asserts nothing (FR8, H6).

Transport
---------

:class:`ParcelTransport` is the seam. Production is :class:`HttpxTransport`; tests replay
recorded responses through :class:`CassetteTransport`, so CI never touches the network.
Every transport-shaped failure — timeout, non-200, malformed body, an ArcGIS ``error``
envelope — raises :class:`~mip_contracts.errors.ConnectorUnavailable`, and the planner turns
that into UNKNOWN plus a completeness impact rather than into a finding (F3.7).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol, runtime_checkable
from urllib.parse import urlencode

from mip_contracts.address_join import address_join_key
from mip_contracts.address_join import normalize_address as _normalize_address
from mip_contracts.connectors import MISS, FieldResult, Found
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.enums import TTLClass
from mip_contracts.errors import ConnectorUnavailable
from mip_enrichment.provenance import sanitize_query_url

#: The NYS GIS Program Office's public tax-parcel service (statewide, county-partitioned).
NYS_PARCEL_QUERY_URL = (
    "https://gisservices.its.ny.gov/arcgis/rest/services/NYS_Tax_Parcels_Public/MapServer/1/query"
)

#: The county this deployment cares about. Config, in the sense that it is a constructor
#: argument; the default is the club's own county.
DEFAULT_COUNTY = "Larkspur"

#: Bound on how many name queries one record may generate. The service is free, which is a
#: reason to be polite rather than a reason to be unbounded.
MAX_QUERIES = 4

_WHITESPACE = re.compile(r"\s+")

#: Full-market-value bands. A band is what ``capacity_band`` holds; an exact assessed figure
#: is a number about someone's home and has no slot to land in.
VALUE_BANDS: tuple[tuple[float | None, str], ...] = (
    (250_000.0, "under_250k"),
    (500_000.0, "250k_500k"),
    (1_000_000.0, "500k_1m"),
    (2_500_000.0, "1m_2_5m"),
    (5_000_000.0, "2_5m_5m"),
    (None, "over_5m"),
)


def normalize_address(*parts: str | None) -> str:
    """Upper-cased, punctuation-free, abbreviation-folded — for **comparison only**.

    The output of this function is never a value: it exists so that F3.4's "≠" is a
    decision about addresses rather than about typography.
    """
    # This connector's owner-name query vocabulary predates the shared join-key contract
    # and is intentionally uppercase for its ArcGIS ``UPPER(...)`` predicate.  Hashing
    # itself always calls ``address_join_key`` below, so this presentation conversion
    # cannot create a second join-key algorithm.
    return _normalize_address(*parts).upper()


def address_hash(*parts: str | None) -> str:
    """The join key over an address — what entity resolution joins on across sources.
    Sixteen hex chars is plenty to join on."""
    return address_join_key(*parts) or ""


def value_band(total: float) -> str:
    for ceiling, name in VALUE_BANDS:
        if ceiling is None or total < ceiling:
            return name
    return VALUE_BANDS[-1][1]


# --------------------------------------------------------------------------------------
# The transport seam
# --------------------------------------------------------------------------------------


@runtime_checkable
class ParcelTransport(Protocol):
    """One method, so a cassette is a first-class implementation rather than a mock."""

    def query(self, url: str, params: Mapping[str, str]) -> Mapping[str, Any]: ...


def cassette_key(url: str, params: Mapping[str, str]) -> str:
    return f"{url}?{urlencode(sorted(params.items()))}"


def query_url(
    params: Mapping[str, str] | None = None,
    *,
    url: str = NYS_PARCEL_QUERY_URL,
) -> str | None:
    """Return the citable public roll URL for a parcel request.

    The ArcGIS ``where`` clause carries a surname or a parcel join key, neither of which
    belongs in rendered provenance. The remaining request parameters describe the public
    roll representation itself and are retained before the shared credential sanitizer
    makes the URL safe to persist.
    """
    public_params = {name: value for name, value in (params or {}).items() if name != "where"}
    candidate = url
    if public_params:
        candidate = f"{url}?{urlencode(sorted(public_params.items()))}"
    return sanitize_query_url(candidate)


def _query_params(where: str | None = None) -> dict[str, str]:
    params = {
        "outFields": "*",
        "returnGeometry": "false",
        "outSR": "4326",
        "f": "json",
    }
    if where is not None:
        params["where"] = where
    return params


@dataclass
class HttpxTransport:
    """Production transport. Every failure mode is an outage, never a finding (F3.7)."""

    timeout_s: float = 20.0
    user_agent: str = "MembershipIntelligenceProgram/0.1 (parcel connector)"

    def query(self, url: str, params: Mapping[str, str]) -> Mapping[str, Any]:
        try:
            import httpx
        except ModuleNotFoundError as exc:  # pragma: no cover - dependency is declared
            raise ConnectorUnavailable(f"httpx is unavailable: {exc}") from exc
        try:
            response = httpx.get(
                url,
                params=dict(params),
                timeout=self.timeout_s,
                headers={"User-Agent": self.user_agent},
            )
            response.raise_for_status()
            body = response.json()
        except Exception as exc:
            raise ConnectorUnavailable(f"nys parcel service: {exc}") from exc
        if not isinstance(body, Mapping):
            raise ConnectorUnavailable("nys parcel service returned a non-object body")
        return body


@dataclass
class CassetteTransport:
    """Recorded responses, replayed by request (Architecture §F A8–A9).

    A cassette file is ``{"request": {"url", "params"}, "response": {...}}`` — the recorded
    exchange, readable as a document. A request with no cassette raises
    :class:`~mip_contracts.errors.ConnectorUnavailable`, because "we have no recording of
    this call" is exactly the outage the planner is built to survive, and is never allowed
    to look like "the county has nothing on them".
    """

    directory: Path
    _index: dict[str, Mapping[str, Any]] = field(default_factory=dict, init=False)
    #: Every request this transport served, in order — the tests' evidence of the walk.
    calls: list[str] = field(default_factory=list, init=False)

    def __post_init__(self) -> None:
        self.directory = Path(self.directory)
        for path in sorted(self.directory.glob("*.json")):
            recorded = json.loads(path.read_text(encoding="utf-8"))
            request = recorded["request"]
            self._index[cassette_key(request["url"], request.get("params", {}))] = recorded[
                "response"
            ]

    def query(self, url: str, params: Mapping[str, str]) -> Mapping[str, Any]:
        key = cassette_key(url, params)
        self.calls.append(key)
        if key not in self._index:
            raise ConnectorUnavailable(f"no cassette recorded for {key}")
        return self._index[key]


# --------------------------------------------------------------------------------------
# The assessment-roll row
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Parcel:
    """One assessment-roll row, as this module is willing to hold it.

    The street addresses live here as the roll states them; the situs line and the full
    mailing line are copied onto the values (ADR-0029), the market value is banded first.
    """

    print_key: str
    county: str
    municipality: str
    owner: str
    property_class: str
    roll_year: int | None
    full_market_value: float
    situs_street: str
    situs_city: str
    situs_zip: str
    mail_street: str
    mail_city: str
    mail_state: str
    mail_zip: str

    @property
    def situs_normalized(self) -> str:
        return normalize_address(self.situs_street, self.situs_city, self.situs_zip)

    @property
    def mailing_normalized(self) -> str:
        return normalize_address(self.mail_street, self.mail_city, self.mail_zip)

    @property
    def mailing_locality(self) -> str:
        """City + state — the short form the second-home line uses."""
        return ", ".join(part for part in (self.mail_city, self.mail_state) if part)

    @property
    def property_address(self) -> str | None:
        """The situs street line as the roll states it (``LOC_STREET``), or ``None``."""
        return self.situs_street or None

    @property
    def mailing_address(self) -> str | None:
        """``"MAIL_ADDR, MAIL_CITY, MAIL_STATE MAIL_ZIP"`` with blank parts omitted."""
        region = " ".join(part for part in (self.mail_state, self.mail_zip) if part)
        parts = [part for part in (self.mail_street, self.mail_city, region) if part]
        return ", ".join(parts) or None

    @property
    def property_address_hash(self) -> str:
        return address_hash(self.situs_street, self.situs_city, self.situs_zip)

    @property
    def source_date(self) -> datetime | None:
        """The roll year's final-roll date — the *source's* publication date (F3.18)."""
        if not self.roll_year:
            return None
        return datetime(self.roll_year, 7, 1, tzinfo=UTC)

    def is_second_home(self) -> bool | None:
        """F3.4. ``None`` when either address is missing — an unanswerable question."""
        situs, mailing = self.situs_normalized, self.mailing_normalized
        if not situs or not mailing:
            return None
        return situs != mailing


def parse_parcel(attributes: Mapping[str, Any]) -> Parcel | None:
    """One ArcGIS ``attributes`` object -> a :class:`Parcel`. A row with no parcel id is not
    a parcel; it is a malformed row, and it is dropped rather than half-believed."""
    print_key = _text(attributes.get("PRINT_KEY") or attributes.get("SBL"))
    if not print_key:
        return None
    return Parcel(
        print_key=print_key,
        county=_text(attributes.get("COUNTY_NAME")),
        municipality=_text(attributes.get("MUNI_NAME")),
        owner=_text(attributes.get("PRIMARY_OWNER")),
        property_class=_text(attributes.get("PROP_CLASS")),
        roll_year=_int(attributes.get("ROLL_YR")),
        full_market_value=_float(attributes.get("FULL_MARKET_VAL")),
        situs_street=_text(attributes.get("LOC_STREET")),
        situs_city=_text(attributes.get("LOC_CITY") or attributes.get("MUNI_NAME")),
        situs_zip=_text(attributes.get("LOC_ZIP")),
        mail_street=_text(attributes.get("MAIL_ADDR")),
        mail_city=_text(attributes.get("MAIL_CITY")),
        mail_state=_text(attributes.get("MAIL_STATE")),
        mail_zip=_text(attributes.get("MAIL_ZIP")),
    )


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float(value: Any) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def owner_matches(owner: str, person: Person) -> bool:
    """Assessment rolls write owners "Last First & Spouse". Surname plus a first name or a
    first initial is the bar; a surname alone is not, or every Smith in the county matches."""
    owner_tokens = set(_WHITESPACE.split(normalize_address(owner)))
    name_tokens = [
        token for token in _WHITESPACE.split(normalize_address(person.full_name)) if token
    ]
    if not owner_tokens or not name_tokens:
        return False
    surname = name_tokens[-1]
    if surname not in owner_tokens:
        return False
    given = [token for token in name_tokens[:-1] if token]
    if not given:
        return True
    return any(_given_matches(token, owner_tokens, surname) for token in given)


def _given_matches(token: str, owner_tokens: set[str], surname: str) -> bool:
    """A given name matches the roll's owner string outright, or as an initial — rolls write
    "Lindahl M R" as often as they write the name out."""
    if token in owner_tokens:
        return True
    if token[0] in owner_tokens:
        return True
    return len(token) == 1 and any(
        other.startswith(token) and other != surname for other in owner_tokens
    )


def surname_of(person: Person) -> str:
    tokens = [token for token in _WHITESPACE.split(normalize_address(person.full_name)) if token]
    return tokens[-1] if tokens else ""


# --------------------------------------------------------------------------------------
# The connector
# --------------------------------------------------------------------------------------


@dataclass
class ParcelConnector:
    """NYS GIS / Larkspur County parcel + assessor (``source_id="nys_parcel"``).

    Free, public, dated at the source, and — as the module docstring insists —
    ``completeness="unestablished"`` forever: a household this roll has never heard of owns
    nothing *here*, which is not a fact about the household.
    """

    transport: ParcelTransport = field(default_factory=HttpxTransport)
    county: str = DEFAULT_COUNTY
    url: str = NYS_PARCEL_QUERY_URL
    max_queries: int = MAX_QUERIES

    # -- the declarations the planner routes on (EnrichmentConnector) ---------------------

    tier: str = "public"
    cost_per_call: float = 0.0
    license_confirmed: bool = True
    #: A CONSTANT, and never "complete": county coverage is not person coverage (FR8, H6).
    completeness: str = "unestablished"
    source_id: str = "nys_parcel"
    provides: tuple[str, ...] = (
        "second_home_owner",
        "regional_property_tie",
        "capacity_band",
    )
    client_claims = {
        "second_home_owner": "A residential parcel record supports a second-home indicator.",
        "regional_property_tie": "A residential parcel record confirms a regional property tie.",
        "capacity_band": "A residential parcel record supports the household's capacity picture.",
    }
    ttl_class: TTLClass = TTLClass.property

    # -- fetch ---------------------------------------------------------------------------

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        """Every requested field gets an answer; nothing else gets invented.

        No people are re-derived from anywhere: a record with no people arrives here with
        nothing to look up and leaves with MISSes, which is the correct shape of "we did
        not ask".
        """
        results: dict[str, FieldResult] = dict.fromkeys(fields, MISS)
        wanted = set(fields) & set(self.provides)
        if not wanted:
            return results

        parcels = self.lookup(record)
        if not parcels:
            return results

        primary = max(parcels, key=lambda parcel: (parcel.full_market_value, parcel.print_key))
        as_of = primary.source_date
        source = f"NYS GIS tax parcels — {self.county} County assessment roll"
        source_url = query_url(_query_params())
        event_material = json.dumps(
            {
                "county": self.county,
                "parcel_refs": sorted(parcel.print_key for parcel in parcels),
                "roll_years": sorted({parcel.roll_year for parcel in parcels}),
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        source_event_id = f"nys_parcel:{sha256(event_material.encode()).hexdigest()}"

        if "second_home_owner" in wanted:
            found = self._second_home(parcels, primary, source, source_url, source_event_id, as_of)
            if found is not None:
                results["second_home_owner"] = found

        if "regional_property_tie" in wanted:
            results["regional_property_tie"] = Found(
                value={
                    "tie": "property_owner",
                    "county": primary.county or self.county,
                    "municipality": primary.municipality,
                    "parcel_count": len(parcels),
                    # The lines as the roll states them (ADR-0029), beside the join keys
                    # entity resolution uses — the same contract as
                    # ``Household.primary_residence_parcel``.
                    "property_address": primary.property_address,
                    "mailing_address": primary.mailing_address,
                    "parcel_refs": sorted(parcel.print_key for parcel in parcels),
                    "property_address_hash": primary.property_address_hash,
                    "property_class": primary.property_class,
                    "roll_year": primary.roll_year,
                    "source_date": as_of.date().isoformat() if as_of else None,
                },
                source=source,
                as_of=as_of,
                confidence=0.9,
                source_url=source_url,
                source_event_id=source_event_id,
            )

        if "capacity_band" in wanted:
            total = sum(parcel.full_market_value for parcel in parcels)
            if total > 0:
                results["capacity_band"] = Found(
                    value={
                        "band": value_band(total),
                        "basis": "assessed_full_market_value",
                        "county": primary.county or self.county,
                        "parcel_count": len(parcels),
                        "roll_year": primary.roll_year,
                        "source_date": as_of.date().isoformat() if as_of else None,
                    },
                    source=source,
                    as_of=as_of,
                    # One county's roll is a contribution to capacity, not a capacity
                    # measurement — above the confident-hit bar, below certainty.
                    confidence=0.75,
                    source_url=source_url,
                    source_event_id=source_event_id,
                )

        return results

    def _second_home(
        self,
        parcels: Sequence[Parcel],
        primary: Parcel,
        source: str,
        source_url: str | None,
        source_event_id: str,
        as_of: datetime | None,
    ) -> Found | None:
        """F3.4, on the household's parcels: any parcel whose tax-mailing address differs
        from its property address is a second home, and the highest-valued such parcel is
        the one that gets to say so."""
        elsewhere = [parcel for parcel in parcels if parcel.is_second_home() is True]
        if elsewhere:
            subject = max(
                elsewhere, key=lambda parcel: (parcel.full_market_value, parcel.print_key)
            )
            return Found(
                value={
                    "second_home": True,
                    "basis": "tax_mailing_address_differs_from_property_address",
                    "parcel_ref": subject.print_key,
                    "property_municipality": subject.municipality,
                    "property_county": subject.county or self.county,
                    "property_address": subject.property_address,
                    # The short form and the full line, side by side (ADR-0029).
                    "mailing_locality": subject.mailing_locality,
                    "mailing_address": subject.mailing_address,
                    "roll_year": subject.roll_year,
                    "source_date": (
                        subject.source_date.date().isoformat() if subject.source_date else None
                    ),
                },
                source=source,
                as_of=subject.source_date or as_of,
                confidence=0.85,
                source_url=source_url,
                source_event_id=source_event_id,
            )

        if any(parcel.is_second_home() is False for parcel in parcels):
            owner_occupied = next(parcel for parcel in parcels if parcel.is_second_home() is False)
            return Found(
                value={
                    "second_home": False,
                    "basis": "tax_mailing_address_matches_property_address",
                    "parcel_ref": owner_occupied.print_key,
                    "property_municipality": owner_occupied.municipality,
                    "property_county": owner_occupied.county or self.county,
                    "roll_year": owner_occupied.roll_year,
                    "source_date": (
                        owner_occupied.source_date.date().isoformat()
                        if owner_occupied.source_date
                        else None
                    ),
                },
                source=source,
                as_of=owner_occupied.source_date or as_of,
                confidence=0.8,
                source_url=source_url,
                source_event_id=source_event_id,
            )
        # Both addresses missing on every parcel: an unanswerable question, so a MISS.
        return None

    # -- lookup --------------------------------------------------------------------------

    def lookup(self, record: CanonicalRecord) -> list[Parcel]:
        """The household's parcels in this county, de-duplicated by ``PRINT_KEY``.

        A record with no parcel reference and no people yields **no query at all** — there
        is nothing to ask about, and a query on an empty name would return the county.
        """
        found: dict[str, Parcel] = {}
        for where in self._where_clauses(record):
            for parcel in self._query(where):
                if parcel.print_key not in found:
                    found[parcel.print_key] = parcel
        matched = [parcel for parcel in found.values() if self._belongs(parcel, record)]
        return sorted(matched, key=lambda parcel: parcel.print_key)

    def _belongs(self, parcel: Parcel, record: CanonicalRecord) -> bool:
        """A row the service returned is only this household's if a person's name matches it
        — unless the operator handed us the parcel id, which is an identification."""
        if parcel.print_key in self._parcel_refs(record):
            return True
        return any(owner_matches(parcel.owner, person) for person in record.people)

    def _parcel_refs(self, record: CanonicalRecord) -> tuple[str, ...]:
        raw = record.attributes.get("primary_residence_parcel") or record.attributes.get(
            "parcel_id"
        )
        if not raw:
            return ()
        values = raw if isinstance(raw, (list, tuple)) else [raw]
        return tuple(_text(value) for value in values if _text(value))

    def _where_clauses(self, record: CanonicalRecord) -> list[str]:
        clauses: list[str] = []
        refs = self._parcel_refs(record)
        if refs:
            keys = ", ".join(f"'{_escape(ref)}'" for ref in refs)
            clauses.append(f"PRINT_KEY IN ({keys})")
        seen: set[str] = set()
        for person in record.people:
            surname = surname_of(person)
            if not surname or surname in seen:
                continue
            seen.add(surname)
            clauses.append(
                f"COUNTY_NAME = '{_escape(self.county)}' "
                f"AND UPPER(PRIMARY_OWNER) LIKE '%{_escape(surname)}%'"
            )
        return clauses[: self.max_queries]

    def _query(self, where: str) -> list[Parcel]:
        params = _query_params(where)
        body = self.transport.query(self.url, params)
        if "error" in body:
            # An ArcGIS error envelope arrives with HTTP 200. It is still an outage.
            raise ConnectorUnavailable(f"nys parcel service error: {body['error']}")
        features = body.get("features")
        if not isinstance(features, list):
            raise ConnectorUnavailable("nys parcel service returned no feature list")
        parcels: list[Parcel] = []
        for feature in features:
            attributes = feature.get("attributes") if isinstance(feature, Mapping) else None
            if not isinstance(attributes, Mapping):
                continue
            parcel = parse_parcel(attributes)
            if parcel is not None:
                parcels.append(parcel)
        return parcels


def _escape(value: str) -> str:
    """SQL-quote escaping for the ArcGIS ``where`` clause. O'Brien owns parcels too."""
    return value.replace("'", "''")


__all__ = [
    "DEFAULT_COUNTY",
    "MAX_QUERIES",
    "NYS_PARCEL_QUERY_URL",
    "VALUE_BANDS",
    "CassetteTransport",
    "HttpxTransport",
    "Parcel",
    "ParcelConnector",
    "ParcelTransport",
    "address_hash",
    "cassette_key",
    "normalize_address",
    "owner_matches",
    "parse_parcel",
    "query_url",
    "surname_of",
    "value_band",
]
