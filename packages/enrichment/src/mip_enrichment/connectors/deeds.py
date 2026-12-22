"""RP-5217 transfer reports, via NYS ORPTS SalesWeb (Phase 2 step 2.2, issue #84).

The transfer record is the one free feed that says, with a date and a transaction number,
*this household is tied to this place*. It is also the feed most able to do harm if it is
read loosely, so three rules shape everything below.

**The source is the state, not the county.** Larkspur County's own index (SearchIQS) is
name-indexed, portal-gated, fee-bearing and has no API. Every deed filed there carries an
RP-5217 that the county forwards to ORPTS, and ORPTS republishes ten years of them over an
open JSON API. Two consequences worth stating before the rules:

* ``as_of`` is the RP-5217 **sale** date, not the clerk's recording date. They sit days to
  weeks apart, and the sale date is the earlier and more meaningful of the two — but it is
  not the field this module used to promise, and nothing downstream should read it as a
  recording stamp.
* The feed carries exactly **one buyer** per transfer. Where a clerk's index would list
  both spouses as grantees, this carries whichever name the form did. A second grantee is
  never invented, so a household can be tied through one partner and silent on the other.

**1. Consideration is recorded in bands, never in dollars.** RP-5217 item 20 is a
full-sale-price field on a public form; a dossier line reading "paid $1,450,000 for a house
in Alderbrook" is a different artifact from "recorded a residential transfer in Alderbrook in the
$1M–$2M band", and only the second one is what this system is for. The banding happens at
*parse*, in :func:`consideration_band` — no raw figure is carried past it, into a fact, or
into the cache. A named test walks the returned payload recursively and fails on any bare
amount.

**2. Entity grantees land raw and resolve nothing.** A deed to "Hemlock Ridge Holdings LLC"
or "the Osgood Family Trust" is a real row of the county index and the future territorial
detector will want it. Deciding that the LLC *is* the household is entity resolution — I6,
explicitly out of scope for this phase (Phase 2 §5), and below Confirmed nothing may be
presented as fact (F3.8). So an entity-grantee row is carried verbatim, tagged
``resolution: "not_attempted"``, at a confidence *below* the waterfall's confident-hit
threshold: the fact is recorded, the evidence accrues, and the slot stays open for a source
that can actually attribute it. An entity row never contributes to ``capacity_band`` at all.

**3. The street address travels as the source states it.** Every SalesWeb row carries a
street number and name; :func:`parse_row` joins them into ``street_address`` and every
transaction and entity-grantee payload carries it beside the municipality, county and
parcel id (ADR-0029, issue #589). The parcel id remains the join key entity resolution
uses; the address is what the dossier's territorial line renders from.

Field → slot mapping
--------------------

============================  ==================================  ==========================
Source field (SalesWeb)        Derived value                       Slot
============================  ==================================  ==========================
``buyerFirstName`` +            ``tie: deed_recorded`` + the        ``regional_property_tie``
``buyerLastName`` matching a    transaction list (id, sale date,
person on the record            municipality, county, parcel id,
``swisCd`` → municipality       consideration *band*)
``swisCo`` → county
``printKey`` → parcel id
``saleDt``
----------------------------  ----------------------------------  --------------------------
a buyer that is an entity       ``entity_grantees[]``, verbatim,    ``regional_property_tie``
  (LLC / trust / corp / est.)   ``resolution: "not_attempted"``      *(sub-confident: lands as
                                                                     a fact, resolves no slot)*
----------------------------  ----------------------------------  --------------------------
``salePriceAmt`` on             ``band`` (one of                    ``capacity_band``
person-buyer rows               :data:`CONSIDERATION_BANDS`),        *(person-buyer rows
                                ``basis: deed_consideration``        only)*
----------------------------  ----------------------------------  --------------------------
``stNmbr`` / ``stName``         ``street_address`` on every         ``regional_property_tie``
                                transaction / entity-grantee row     *(rendered line)*
``sellerFirstName`` /           *not used* — a sale away from the   —
``sellerLastName``               household is not a tie to it
============================  ==================================  ==========================

``as_of`` on every ``Found`` is the **sale date** of the most recent transfer behind it —
the source's own publication date (F3.18), which is what ``enrichment`` writes as the
fact's ``source_date``. The ``enrich_cache`` stamp is a separate thing and not ours.

Completeness is ``unestablished``, and the SalesWeb move makes that *more* obviously right
rather than less. A transfer recorded under a trust, an LLC, a spouse's maiden name or a
neighbouring county is invisible to a surname search, this connector attempts no entity
resolution, and the feed now also drops the second buyer on a joint purchase. So its
silence means we do not know (FR8), and no ABSENT is reachable through it.

Transport is a cassette in tests and an operator-configured endpoint in production; with no
endpoint configured ``fetch`` raises ``ConnectorUnavailable`` before any socket exists,
which is why CI cannot reach the network (see :mod:`.transport`).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time
from typing import Any

from mip_contracts.connectors import MISS, FieldResult, Found
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.enums import TTLClass
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.timeutil import to_utc

from .transport import JsonPostTransport, UrllibTransport

#: Environment variable naming the SalesWeb API root. Unset everywhere in CI.
ENDPOINT_ENV = "MIP_COUNTY_DEEDS_BASE_URL"

#: The value ``MIP_COUNTY_DEEDS_BASE_URL`` is meant to hold.
SALESWEB_BASE_URL = "https://pad.tax.ny.gov/api/nimu-pad-sales-web"

#: The search path on the SalesWeb API.
SEARCH_PATH = "/SALESWEBUC/fetchSalesWebData"

#: Rows per request; a surname in one county never approaches this.
PAGE_LIMIT = 200

#: Counties this connector claims coverage of. A transfer outside them is not a regional
#: tie — it is somebody else's county, and saying nothing is the honest answer. Keyed by
#: the two-digit county prefix SalesWeb returns in ``swisCo``.
COUNTY_CODES: Mapping[str, str] = {"99": "Larkspur"}

DEFAULT_COUNTIES: tuple[str, ...] = tuple(COUNTY_CODES.values())

#: SWIS code → municipality name for the covered counties, from SalesWeb's own reference
#: table (``getRefTbls``). A returned row is stamped with the finest subdivision the feed
#: knows, so the village and part-of-town codes have to be here or a Coopersfield transfer
#: arrives unnamed. An unlisted code leaves ``municipality`` empty rather than guessing —
#: the row still lands and still ties, it just contributes no place name.
LARKSPUR_SWIS_MUNICIPALITIES: Mapping[str, str] = {
    "991200": "Stonewick",
    "991400": "Quarryton",
    "991800": "Ferrydale",
    "991802": "Ferrydale",
    "991880": "Ferrydale",
    "992200": "Brackett",
    "992202": "Brackett",
    "992205": "Coopersfield",
    "992280": "Brackett",
    "992600": "Netherby",
    "992800": "Alderbrook",
    "993000": "Pinehurst",
    "993400": "Fallowdale",
    "994000": "Thistledown",
    "994800": "Millbrae",
    "995600": "Harrowgate",
}

#: The **only** vocabulary in which consideration is ever expressed (AC 2.2). Ordered.
CONSIDERATION_BANDS: tuple[str, ...] = (
    "nominal",
    "under_250k",
    "250k_500k",
    "500k_1m",
    "1m_2m",
    "2m_5m",
    "5m_plus",
)

#: At or below this, a transfer is non-arms-length on its face: RP-5217 $0/$1 family,
#: divorce and correction deeds. It is a band, not a capacity reading.
NOMINAL_CEILING = 100.0

#: Half-open band floors, in dollars — ``floor <= amount < next floor``. These numbers exist
#: here and nowhere downstream: past this function, consideration is a band.
_BAND_FLOORS: tuple[tuple[float, str], ...] = (
    (5_000_000.0, "5m_plus"),
    (2_000_000.0, "2m_5m"),
    (1_000_000.0, "1m_2m"),
    (500_000.0, "500k_1m"),
    (250_000.0, "250k_500k"),
)

#: What a missing or unreported RP-5217 sale price bands to. Not a zero, not a low band.
UNDISCLOSED = "undisclosed"

#: A grantee whose name carries one of these is an organisation, not a person. Matching is
#: on whole tokens, so "Trustman" is a person and "Trust" is not.
ENTITY_TOKENS: frozenset[str] = frozenset(
    {
        "llc",
        "l.l.c",
        "llp",
        "lp",
        "inc",
        "incorporated",
        "corp",
        "corporation",
        "co",
        "company",
        "trust",
        "trustee",
        "trustees",
        "trustees'",
        "foundation",
        "fund",
        "ltd",
        "limited",
        "partnership",
        "partners",
        "holdings",
        "properties",
        "realty",
        "associates",
        "association",
        "estate",
        "bank",
        "na",
        "plc",
        "gmbh",
        "ventures",
        "capital",
        "enterprises",
        "group",
        "church",
        "town",
        "village",
        "county",
        "city",
        "authority",
        "district",
    }
)

#: Dropped before a name is compared: they carry no identity.
_NAME_NOISE: frozenset[str] = frozenset({"jr", "sr", "ii", "iii", "iv", "v", "md", "esq", "phd"})

_WORD = re.compile(r"[a-z0-9'.]+")

#: Confidence of a person-grantee match — above ``planner.CONFIDENT_HIT``: an instrument
#: number, a recording date and a matched name is about as deterministic as this gets.
PERSON_MATCH_CONFIDENCE = 0.85

#: Confidence of an entity-grantee row — deliberately **below** ``CONFIDENT_HIT`` (0.7).
#: The row is recorded; the attribution is not made. That is I6's job, not this one's.
ENTITY_ROW_CONFIDENCE = 0.3

#: Consideration is weaker capacity evidence than the tie itself: one house is one house.
CAPACITY_CONFIDENCE = 0.75


def consideration_band(amount: float | int | str | None) -> str:
    """A dollar figure in, a band out. The only function that sees the number (AC 2.2)."""
    if amount is None or amount == "":
        return UNDISCLOSED
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return UNDISCLOSED
    if value < 0:
        return UNDISCLOSED
    if value <= NOMINAL_CEILING:
        return "nominal"
    for floor, band in _BAND_FLOORS:
        if value >= floor:
            return band
    return "under_250k"


def name_tokens(name: str) -> frozenset[str]:
    """Identity-bearing tokens of a name, lowercased, suffixes and initials dropped."""
    tokens = _WORD.findall(name.lower())
    return (
        frozenset(token.strip(".'") for token in tokens if len(token.strip(".'")) > 1) - _NAME_NOISE
    )


def is_entity_name(name: str) -> bool:
    """Is this grantee an organisation? A lexicon check, never a resolution (I6)."""
    tokens = {token.strip(".'") for token in _WORD.findall(name.lower())}
    return bool(tokens & ENTITY_TOKENS)


def matches_person(name: str, people: Sequence[Person]) -> str | None:
    """The ``person_id`` of the person this grantee name denotes, or ``None``.

    Clerk indexes write "OSGOOD, FREDERICK R" and applications write "Freddie Osgood", so
    the comparison is on token sets, not strings — but it requires the *person's* tokens to
    be covered, so "SMITH, JOHN" never matches "John Smithson" and a single shared surname
    never matches anybody.
    """
    deed = name_tokens(name)
    if len(deed) < 2:
        return None
    for person in people:
        for candidate in (person.full_name, *person.name_variants):
            wanted = name_tokens(candidate)
            if len(wanted) >= 2 and wanted <= deed:
                return str(person.person_id)
    return None


@dataclass(frozen=True)
class DeedRow:
    """One parsed instrument. **No dollar figure** exists on it — only the band. The street
    address does, as the source states it (ADR-0029)."""

    instrument_id: str
    recorded_on: str
    document_type: str
    municipality: str
    county: str
    parcel_id: str | None
    consideration_band: str
    grantee_name_raw: str
    grantee_is_entity: bool
    matched_person_id: str | None = None
    #: ``stNmbr`` and ``stName`` joined with one space; ``None`` when the row carried neither.
    street_address: str | None = None

    def as_transaction(self) -> dict[str, Any]:
        return {
            "instrument_id": self.instrument_id,
            "recorded_on": self.recorded_on,
            "document_type": self.document_type,
            "municipality": self.municipality,
            "county": self.county,
            "parcel_id": self.parcel_id,
            "street_address": self.street_address,
            "consideration_band": self.consideration_band,
            "grantee_name": self.grantee_name_raw,
            "matched_person_id": self.matched_person_id,
        }

    def as_entity_grantee(self) -> dict[str, Any]:
        """The raw row the future territorial detector reads (I6 input, not I6 output)."""
        return {
            "grantee_name_raw": self.grantee_name_raw,
            "instrument_id": self.instrument_id,
            "recorded_on": self.recorded_on,
            "document_type": self.document_type,
            "municipality": self.municipality,
            "county": self.county,
            "parcel_id": self.parcel_id,
            "street_address": self.street_address,
            "consideration_band": self.consideration_band,
            "resolution": "not_attempted",
        }


def surname(name: str) -> str:
    """The surname to hand SalesWeb's "last name includes" filter.

    Two spellings reach this: an application's "Freddie Osgood" and a clerk-style
    "OSGOOD, FREDERICK R". A comma means the surname leads; otherwise it trails, after any
    generational suffix is dropped. Returning the surname alone is deliberate — the filter
    is a substring match on the last-name column, so sending a full name matches nothing.
    """
    text = name.strip()
    if "," in text:
        return text.split(",", 1)[0].strip()
    parts = [token for token in text.split() if token.strip(".'").lower() not in _NAME_NOISE]
    return parts[-1].strip() if parts else ""


def buyer_name(raw: Mapping[str, Any]) -> str:
    """The single buyer on a SalesWeb row, as one string."""
    first = str(raw.get("buyerFirstName") or "").strip()
    last = str(raw.get("buyerLastName") or "").strip()
    return f"{first} {last}".strip()


def street_address(raw: Mapping[str, Any]) -> str | None:
    """``stNmbr`` and ``stName`` joined with one space, or ``None`` when both are blank.

    A name with no number (``"COUNTY ROUTE 900C"``) is a real rural address and is kept as
    the name alone. The municipality stays its own field and is never folded in.
    """
    number = str(raw.get("stNmbr") or "").strip()
    name = str(raw.get("stName") or "").strip()
    return " ".join(part for part in (number, name) if part) or None


def parse_row(raw: Mapping[str, Any], people: Sequence[Person]) -> DeedRow | None:
    """One SalesWeb transfer → a :class:`DeedRow`.

    Everything narrowing happens here: the sale price is banded and the buyer is
    classified as person-or-entity. Nothing downstream of this function can reintroduce a
    dollar figure. The street line is *not* narrowed — it travels as the source states it
    (ADR-0029).
    """
    instrument_id = str(raw.get("saleTranNmbr") or "").strip()
    if not instrument_id:
        return None
    grantee = buyer_name(raw)
    if not grantee:
        return None
    # An organisation reaches this feed two ways: SalesWeb leaves the first name empty, or
    # it splits the name oddly ("REVOCABLE TRUST" / "THE EXAMPLEWOOD FAMILY") and the lexicon
    # catches it. Either signal is enough; neither resolves anything (I6).
    is_entity = not str(raw.get("buyerFirstName") or "").strip() or is_entity_name(grantee)
    swis = str(raw.get("swisCd") or "").strip()
    sale_date = _sale_date(raw.get("saleDt"))
    return DeedRow(
        instrument_id=instrument_id,
        recorded_on=sale_date.isoformat() if sale_date else "",
        # SalesWeb carries no document type: every row is an RP-5217 transfer report, and
        # saying so is more honest than defaulting the word "deed" onto it.
        document_type="rp5217_transfer",
        municipality=LARKSPUR_SWIS_MUNICIPALITIES.get(swis, ""),
        county=COUNTY_CODES.get(str(raw.get("swisCo") or "").strip(), ""),
        parcel_id=(str(raw.get("printKey")).strip() or None if raw.get("printKey") else None),
        consideration_band=consideration_band(raw.get("salePriceAmt")),
        grantee_name_raw=grantee,
        grantee_is_entity=is_entity,
        matched_person_id=None if is_entity else matches_person(grantee, people),
        street_address=street_address(raw),
    )


def _sale_date(value: Any) -> date | None:
    """``"2024-09-24T04:00:00Z[UTC]"`` → ``date(2024, 9, 24)``.

    The Joda-style region suffix is trimmed because ``fromisoformat`` rejects it. The
    instant is the sale's New York midnight expressed in UTC, so the UTC calendar date
    already is the sale date.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("]") and "[" in text:
        text = text[: text.rindex("[")]
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


def _as_of(rows: Iterable[DeedRow]) -> datetime | None:
    """The most recent recording date behind a finding — the *source's* date (F3.18)."""
    dates: list[datetime] = []
    for row in rows:
        try:
            parsed = datetime.fromisoformat(row.recorded_on)
            if parsed.tzinfo is None:
                # County feeds commonly publish a date-only recording date. That value is
                # explicitly a UTC day boundary; a timestamp without an offset is rejected.
                parsed = datetime.combine(date.fromisoformat(row.recorded_on), time.min, tzinfo=UTC)
            dates.append(to_utc(parsed))
        except ValueError:
            continue
    return max(dates) if dates else None


def _band_index(band: str) -> int:
    return CONSIDERATION_BANDS.index(band) if band in CONSIDERATION_BANDS else -1


@dataclass
class DeedsConnector:
    """County clerk deeds + RP-5217. Free, public, and unable to establish absence."""

    tier: str = "public"
    cost_per_call: float = 0.0
    license_confirmed: bool = True
    #: A CONSTANT (Tech §3). See the module docstring for why it is not ``complete``.
    completeness: str = "unestablished"
    source_id: str = "county_deeds"
    provides: tuple[str, ...] = ("regional_property_tie", "capacity_band")
    client_claims = {
        "regional_property_tie": "A recorded property transfer supports a regional property tie.",
        "capacity_band": "A recorded property transfer supports the household's capacity picture.",
    }
    ttl_class: TTLClass = TTLClass.property

    #: Injected in tests (a :class:`~.transport.Cassette`); built from the environment in
    #: production. Never constructed implicitly — see :meth:`_transport`.
    transport: JsonPostTransport | None = None
    counties: tuple[str, ...] = DEFAULT_COUNTIES
    base_url: str | None = None
    #: Set after :meth:`fetch` — the rows this pass saw, for tests and debugging.
    last_rows: list[DeedRow] = field(default_factory=list)

    # -- the seam -------------------------------------------------------------------------

    def _transport(self) -> JsonPostTransport:
        if self.transport is not None:
            return self.transport
        base_url = self.base_url or os.environ.get(ENDPOINT_ENV, "")
        if not base_url:
            # No endpoint, no socket. The planner degrades this connector's fields to
            # UNKNOWN and every other connector keeps resolving (F3.7).
            raise ConnectorUnavailable(
                f"no transfer endpoint configured (set {ENDPOINT_ENV}={SALESWEB_BASE_URL})"
            )
        self.transport = UrllibTransport(base_url)
        return self.transport

    def _body(self, criteria: Mapping[str, Any]) -> dict[str, Any]:
        """One SalesWeb request around a single criterion.

        No date range is sent: SalesWeb holds ten years, and the question this connector
        asks — does this household hold property here at all — has no window. The county
        filter is server-side so a surname common outside the catchment does not drag a
        result set across the state before :meth:`_covered` narrows it.
        """
        return {
            "data": {
                "counties": [f"{code}0000" for code in COUNTY_CODES],
                "munis": [],
                "schools": [],
                "criterias": [dict(criteria)],
                "sortBy": [],
                "offset": 0,
                "limit": PAGE_LIMIT,
            }
        }

    def _search(self, criteria: Mapping[str, Any]) -> list[Mapping[str, Any]]:
        payload = self._transport().post_json(SEARCH_PATH, self._body(criteria))
        node: Any = payload
        for key in ("app", "data", "oServiceResponse"):
            if not isinstance(node, Mapping) or key not in node:
                # A body that lost its envelope is a feed that did not answer. Defaulting
                # the level to {} would turn that into a clean "owns nothing" (F3.7).
                raise ConnectorUnavailable(f"SalesWeb response carried no {key}")
            node = node[key]
        if not isinstance(node, Mapping):
            raise ConnectorUnavailable("SalesWeb oServiceResponse is not an object")
        status = str(node.get("status") or "").upper()
        if status and status != "SUCCESS":
            raise ConnectorUnavailable(f"SalesWeb reported status {status}")
        results = node.get("salesWebList") or []
        if not isinstance(results, list):
            raise ConnectorUnavailable("SalesWeb returned a non-list result set")
        return [row for row in results if isinstance(row, Mapping)]

    # -- the fetch ------------------------------------------------------------------------

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        """Every requested field gets an answer; only transport failures raise (Tech §3)."""
        wanted = {name for name in fields if name in self.provides}
        if not wanted:
            return {}

        queries = self._queries(record)
        if not queries:
            # Nothing to look up is not an outage and not a finding: a household with no
            # person and no parcel anchor simply has no deed question to ask.
            return dict.fromkeys(wanted, MISS)

        rows = self._collect(queries, record.people)
        self.last_rows = list(rows)
        in_region = [row for row in rows if self._covered(row)]

        answers: dict[str, FieldResult] = {}
        if "regional_property_tie" in wanted:
            answers["regional_property_tie"] = self._tie(in_region)
        if "capacity_band" in wanted:
            answers["capacity_band"] = self._capacity(in_region)
        return answers

    def _queries(self, record: CanonicalRecord) -> list[dict[str, Any]]:
        """Surname searches for every person on the canonical record, plus tax-map
        searches for any parcel anchor the record already carries.

        SalesWeb's buyer filter is a substring match on the last-name column, so a surname
        is what goes over the wire — sending "Freddie Osgood" would match nothing. Several
        name variants of one person usually collapse to a single surname, which is why the
        list is de-duplicated rather than one query per variant.

        The people list is whatever ``record.build_record`` handed over. This module
        does not re-derive people from anywhere — that rule is the whole point of there
        being one record builder (Phase 2 §3 shared AC).
        """
        queries: list[dict[str, Any]] = []
        # De-duplicated case-insensitively: "Freddie Osgood" and "OSGOOD, FRITZ" are the
        # same surname in different spellings, and the filter is case-insensitive at the
        # far end. Sending both would ask a free public service the same question twice.
        seen: set[str] = set()

        def remember(query: dict[str, Any]) -> None:
            key = f"{query['fieldName']}:{str(query['value']).casefold()}"
            if query["value"] and key not in seen:
                seen.add(key)
                queries.append(query)

        for person in record.people:
            for name in (person.full_name, *person.name_variants):
                remember({"fieldName": "buyer", "value": surname(name)})
        attributes = record.attributes or {}
        parcels = attributes.get("parcel_ids") or attributes.get("parcel_id") or []
        if isinstance(parcels, str):
            parcels = [parcels]
        for parcel in parcels:
            remember(
                {"fieldName": "taxMapId", "operator": "BEGIN_WITH", "value": str(parcel).strip()}
            )
        return queries

    def _collect(self, queries: list[dict[str, Any]], people: Sequence[Person]) -> list[DeedRow]:
        """Run the searches and flatten to one row per (transaction, buyer).

        De-duplicated on that pair, because the same transfer comes back from a surname
        search and a parcel search and counting it twice would inflate every downstream
        count.
        """
        rows: dict[tuple[str, str], DeedRow] = {}
        for criteria in queries:
            for raw in self._search(criteria):
                row = parse_row(raw, people)
                if row is None:
                    continue
                key = (row.instrument_id, row.grantee_name_raw.lower())
                existing = rows.get(key)
                if existing is None or (
                    existing.matched_person_id is None and row.matched_person_id
                ):
                    rows[key] = row
        return sorted(rows.values(), key=lambda row: (row.recorded_on, row.instrument_id))

    def _covered(self, row: DeedRow) -> bool:
        if not self.counties:
            return True
        return row.county.casefold() in {county.casefold() for county in self.counties}

    # -- the two slots --------------------------------------------------------------------

    def _tie(self, rows: list[DeedRow]) -> FieldResult:
        """A regional tie, or an entity row that is *not* one yet.

        Three outcomes, and the middle one is the AC: matched person rows resolve the slot;
        entity rows are carried raw at sub-confident strength so they are recorded and
        nothing is inferred from them; nothing at all is a MISS, which — this source being
        ``unestablished`` — leaves the slot UNKNOWN.
        """
        matched = [row for row in rows if row.matched_person_id]
        entities = [row for row in rows if row.grantee_is_entity]

        if not matched and not entities:
            return MISS

        entity_payload = [row.as_entity_grantee() for row in entities]
        if not matched:
            # No entity resolution is attempted — that is I6 (Phase 2 §5). The row lands,
            # the slot stays open, and nothing about this household is asserted.
            return Found(
                value={
                    "tie": "unresolved_entity_grantee",
                    "attribution": "not_attempted",
                    "counties": sorted({row.county for row in entities if row.county}),
                    "municipalities": sorted(
                        {row.municipality for row in entities if row.municipality}
                    ),
                    "transactions": [],
                    "entity_grantees": entity_payload,
                },
                source=self.source_id,
                as_of=_as_of(entities),
                confidence=ENTITY_ROW_CONFIDENCE,
            )

        return Found(
            value={
                "tie": "deed_recorded",
                "attribution": "matched_person_grantee",
                "counties": sorted({row.county for row in matched if row.county}),
                "municipalities": sorted({row.municipality for row in matched if row.municipality}),
                "transaction_count": len(matched),
                "transactions": [row.as_transaction() for row in matched],
                # Entity rows travel alongside a confirmed tie too, still unresolved.
                "entity_grantees": entity_payload,
            },
            source=self.source_id,
            as_of=_as_of(matched),
            confidence=PERSON_MATCH_CONFIDENCE,
        )

    def _capacity(self, rows: list[DeedRow]) -> FieldResult:
        """Capacity from consideration — bands only, person-grantee rows only.

        An entity row contributes nothing here on purpose: attributing an LLC's purchase
        price to a household is exactly the inference this phase refuses to make.
        """
        priced = [
            row
            for row in rows
            if row.matched_person_id and _band_index(row.consideration_band) >= 0
        ]
        if not priced:
            return MISS
        top = max(priced, key=lambda row: _band_index(row.consideration_band))
        return Found(
            value={
                "band": top.consideration_band,
                "basis": "deed_consideration",
                "bands_observed": sorted(
                    {row.consideration_band for row in priced}, key=_band_index
                ),
                "transaction_count": len(priced),
                "instrument_ids": [row.instrument_id for row in priced],
                "counties": sorted({row.county for row in priced if row.county}),
            },
            source=self.source_id,
            as_of=_as_of(priced),
            confidence=CAPACITY_CONFIDENCE,
        )


__all__ = [
    "CONSIDERATION_BANDS",
    "COUNTY_CODES",
    "DEFAULT_COUNTIES",
    "ENDPOINT_ENV",
    "ENTITY_ROW_CONFIDENCE",
    "LARKSPUR_SWIS_MUNICIPALITIES",
    "PAGE_LIMIT",
    "PERSON_MATCH_CONFIDENCE",
    "SALESWEB_BASE_URL",
    "SEARCH_PATH",
    "UNDISCLOSED",
    "DeedRow",
    "DeedsConnector",
    "buyer_name",
    "consideration_band",
    "is_entity_name",
    "matches_person",
    "name_tokens",
    "parse_row",
    "street_address",
    "surname",
]
