"""FEC itemized individual contributions — **amounts and dates only** (Phase 2 step 2.4).

The source is ``api.open.fec.gov`` ``/v1/schedules/schedule_a/``: itemized receipts from
individuals to federal committees. What this module takes from that feed is a list of
*dollar amounts with dates*, and what it takes from it is the whole of what it can take,
because there is nowhere else for anything else to go.

Field → slot mapping
--------------------

===============================  =========================  =========================
FEC ``schedule_a`` field         parsed into                 slot
===============================  =========================  =========================
``contribution_receipt_amount``  ``Contribution.amount``     ``philanthropic_capacity``
``contribution_receipt_date``    ``Contribution.on``         ``philanthropic_capacity``
(the two above, aggregated)      ``GivingHistory``           ``philanthropic_capacity``
(the two above, banded)          ``GivingBandEvidence``      ``capacity_band``
``contributor_name``             query + identity anchor     — (never emitted)
``contributor_state``            query + identity anchor     — (never emitted)
``contributor_city``             query + identity anchor     — (never emitted)
``committee.*``, ``party*``,
``recipient*``, ``candidate*``   *nothing*                   *nothing*
===============================  =========================  =========================

The last row is the point of the module. `12` §2 rule 2 — *"record donation amounts and
dates as financial-capacity evidence only — never characterize political affiliation or
views"* — is honoured here **structurally, not by filtering**: :class:`Contribution`,
:class:`GivingHistory` and :class:`GivingBandEvidence` are ``extra="forbid"`` models whose
only fields are money, counts and dates. There is no committee field to leave blank, no
party field to remember to strip, and no code path where a recipient string could be
carried forward by accident — it would have to be given a home first, and giving it one is
a visible schema change that a reviewer would have to approve. A filter can be forgotten on
the next edit; a type cannot.

Two registrations, because ``completeness`` is one constant per source
----------------------------------------------------------------------

FEC is *effectively complete for what it covers* (Phase 2 §1 H6): federal committees must
itemize individual receipts above the reporting threshold, so "this person does not appear"
is a real statement about federal political giving. It is **not** a statement about the
household's financial capacity in general — nobody's capacity band is established by the
absence of a campaign contribution. Since ``completeness`` is a constant of the *source*
and the waterfall applies it to every field that source answers (``service._apply``), the
two claims cannot ride on one registration:

``FecIndividualContributionsConnector`` (``fec_individual``, ``complete``)
    Answers ``philanthropic_capacity``. Its MISS is the H6 door: no itemized individual
    federal contributions on an anchored name resolves the slot **ABSENT**, with the
    checked source recorded — and, since an absence has no document and no publication
    date, its MISS carries the **query URL** it ran (:func:`query_url`, key-free by
    construction) so the service can stamp that URL and the check date as the ABSENT
    fact's provenance. ``presence_likely`` stays False: federal political giving is not
    something a household record makes *expected*, so the dossier reads the absence
    neutrally (Functional §4).

``FecCapacityBandConnector`` (``fec_giving_band``, ``unestablished``)
    Answers ``capacity_band`` and only ever *contributes* to it: the band evidence is
    emitted below :data:`~mip_enrichment.planner.CONFIDENT_HIT`, so it accrues as a sourced
    fact and leaves the slot open for a stronger resolver, and its silence is UNKNOWN
    forever.

Identity discipline (`12` §2 rule 3)
------------------------------------

FEC is full of common names, so a query is issued only with **two anchors**: a name plus a
geography (state and/or city, from the record's ``municipality``/``attributes``). Rows that
come back are filtered against the same geography before parsing. With no geography anchor
there is no query, and the two registrations answer that differently on purpose:

* the ``complete`` connector **raises** :class:`~mip_contracts.errors.ConnectorUnavailable`
  — the only return shape that yields UNKNOWN without a claim. Returning MISS would let
  *"we could not build a query"* resolve a slot ABSENT, which is the exact confusion the
  H6 rail exists to prevent;
* the ``unestablished`` connector returns MISS, which means UNKNOWN for it anyway.

Transport
---------

All HTTP goes through the :class:`FecTransport` seam. Tests use
:class:`CassetteTransport` over recorded fixtures, so CI never touches the network; the
default is :class:`HttpTransport`, constructed lazily and only once a query has survived
the anchor check. The public ``DEMO_KEY`` is used and is never logged, written to config,
or committed as a private credential.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Mapping, Protocol
from urllib.error import URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from mip_contracts.connectors import FieldResult, Found, Miss
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.enums import TTLClass
from mip_contracts.errors import ConnectorUnavailable
from pydantic import BaseModel, ConfigDict, Field

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------

#: The one endpoint this connector knows. Itemized receipts from individuals.
SCHEDULE_A_PATH = "/v1/schedules/schedule_a/"
FEC_BASE_URL = "https://api.open.fec.gov"
#: Human-readable provenance string that lands in every ``Found.source``.
SOURCE_LABEL = "FEC api.open.fec.gov /v1/schedules/schedule_a (itemized individual receipts)"

#: ASSUMPTION(Phase 4 V5): the public key is sufficient for the bounded MVP connector.
#: Production-rate FEC access remains an open deployment issue; it needs a planned,
#: explicitly configured credential seam rather than an undeclared environment override.
DEMO_API_KEY = "DEMO_KEY"

#: Bounds. No unbounded agent loops and no unbounded pagination (F3.14 in spirit).
MAX_SUBJECTS = 2
PAGE_SIZE = 100

#: A sourced aggregate of federal giving resolves the slot; a band derived from it only
#: *contributes* to ``capacity_band`` — below ``CONFIDENT_HIT`` (0.7) on purpose.
PHILANTHROPIC_CONFIDENCE = 0.85
CAPACITY_BAND_CONFIDENCE = 0.6

#: Observed-total bands. Descriptive ranges over money actually recorded — never a
#: judgement word, never an inference about wealth ("no speculation", `12` §2 rule 7).
GIVING_BANDS: tuple[tuple[Decimal, str], ...] = (
    (Decimal("100000"), "100k_plus"),
    (Decimal("25000"), "25k_100k"),
    (Decimal("5000"), "5k_25k"),
    (Decimal("1000"), "1k_5k"),
    (Decimal("0"), "under_1k"),
)


# --------------------------------------------------------------------------------------
# The output types — the structural rail
# --------------------------------------------------------------------------------------


class Contribution(BaseModel):
    """One itemized receipt, as this system is willing to hold it: an amount and a date.

    ``extra="forbid"`` is load-bearing. A recipient, committee, party or candidate cannot
    be attached to this object even by a caller who wants to — the model rejects it — which
    is what makes `12` §2 rule 2 a property of the type rather than of somebody's memory.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    amount: Decimal
    on: date


class GivingHistory(BaseModel):
    """The ``philanthropic_capacity`` payload: money and dates, aggregated."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    contributions: tuple[Contribution, ...] = Field(min_length=1)
    total: Decimal
    count: int
    largest: Decimal
    first_on: date
    last_on: date


class GivingBandEvidence(BaseModel):
    """The ``capacity_band`` contribution: a banded observed total, and what it is from."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    band: str
    basis: str = "fec_itemized_individual_contributions"
    observed_total: Decimal
    count: int
    first_on: date
    last_on: date


def band_for(total: Decimal) -> str:
    """The band an observed total falls in. Total ordering, no gaps, no judgement."""
    for floor, name in GIVING_BANDS:
        if total >= floor:
            return name
    return GIVING_BANDS[-1][1]


def summarise(contributions: list[Contribution]) -> GivingHistory | None:
    """Aggregate parsed receipts. ``None`` for an empty list — an empty history is a MISS,
    and a zero-dollar total is a value; they must never be confused."""
    if not contributions:
        return None
    ordered = sorted(contributions, key=lambda c: (c.on, c.amount))
    return GivingHistory(
        contributions=tuple(ordered),
        total=sum((c.amount for c in ordered), Decimal(0)),
        count=len(ordered),
        largest=max(c.amount for c in ordered),
        first_on=ordered[0].on,
        last_on=ordered[-1].on,
    )


# --------------------------------------------------------------------------------------
# Transport seam
# --------------------------------------------------------------------------------------


class FecTransport(Protocol):
    """One method, so the tests can be cassettes and CI never resolves a hostname."""

    def get(self, path: str, params: Mapping[str, Any]) -> Mapping[str, Any]: ...


def query_url(params: Mapping[str, Any], *, path: str = SCHEDULE_A_PATH) -> str:
    """The citable form of a query — the anchors, and **never** the credential.

    This is the URL a MISS carries and, when the feed's silence resolves a slot ABSENT, the
    URL the dossier prints as that line's source. The API key is added by
    :meth:`HttpTransport.get` at send time and is not a parameter of this function, so the
    citable URL cannot acquire one by an edit here; ``enrichment.provenance`` redacts
    credential-named parameters again on the way to the store, which is the belt to this
    braces.
    """
    return f"{FEC_BASE_URL}{path}?{urlencode(dict(params), doseq=True)}"


def _slug(value: str) -> str:
    keep = [ch.lower() if ch.isalnum() else "-" for ch in value.strip()]
    return "-".join(part for part in "".join(keep).split("-") if part)


def cassette_key(path: str, params: Mapping[str, Any]) -> str:
    """A readable, deterministic filename for a request. Only the anchor parameters take
    part, so a cassette is legible in a diff and a reviewer can see what was asked."""
    parts = [path.strip("/").replace("/", "-")]
    for name in ("contributor_name", "contributor_state", "contributor_city"):
        value = params.get(name)
        if value:
            parts.append(_slug(str(value)))
    return "__".join(parts)


@dataclass(frozen=True)
class CassetteTransport:
    """Recorded responses off disk. A missing cassette is an *outage*, not a MISS.

    That distinction is the whole reason this class exists rather than a dict of answers:
    "we have no recording for this request" must degrade to UNKNOWN (F3.7), never fabricate
    the absence of a contribution.
    """

    directory: Path

    def get(self, path: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        cassette = self.directory / f"{cassette_key(path, params)}.json"
        if not cassette.is_file():
            raise ConnectorUnavailable(f"no cassette recorded at {cassette.name}")
        try:
            return json.loads(cassette.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConnectorUnavailable(f"unreadable cassette {cassette.name}: {exc}") from exc


@dataclass(frozen=True)
class HttpTransport:
    """The real thing. Every failure mode is ``ConnectorUnavailable`` — a 500, a timeout and
    a malformed body all mean *we do not know*, and none of them mean *they did not give*."""

    base_url: str = FEC_BASE_URL
    timeout_s: float = 20.0

    @staticmethod
    def api_key() -> str:
        return DEMO_API_KEY

    def get(self, path: str, params: Mapping[str, Any]) -> Mapping[str, Any]:
        query = urlencode({**dict(params), "api_key": self.api_key()}, doseq=True)
        request = Request(  # noqa: S310 - fixed https base, no user-controlled scheme
            f"{self.base_url}{path}?{query}",
            headers={"Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=self.timeout_s) as response:  # noqa: S310  # nosec B310
                payload = json.loads(response.read().decode("utf-8"))
        except (URLError, OSError, ValueError, TimeoutError) as exc:
            # The key rides in the query string, so the URL never appears in the message.
            raise ConnectorUnavailable(f"FEC request failed: {type(exc).__name__}") from exc
        if not isinstance(payload, dict):
            raise ConnectorUnavailable("FEC returned a non-object body")
        return payload


# --------------------------------------------------------------------------------------
# Identity anchors
# --------------------------------------------------------------------------------------

#: Attribute keys a seed or an assembler may have used for the state anchor.
STATE_KEYS: tuple[str, ...] = ("state", "region_state", "contributor_state", "primary_state")
CITY_KEYS: tuple[str, ...] = ("city", "town", "municipality", "contributor_city")


@dataclass(frozen=True)
class Anchors:
    """Name plus geography. Neither alone is enough to record a claim (`12` §2 rule 3)."""

    name: str
    state: str | None
    city: str | None

    @property
    def sufficient(self) -> bool:
        return bool(self.name) and bool(self.state or self.city)


def _geography(record: CanonicalRecord) -> tuple[str | None, str | None]:
    attributes = record.attributes or {}
    state = next(
        (str(attributes[k]).strip().upper() for k in STATE_KEYS if attributes.get(k)), None
    )
    city = next((str(attributes[k]).strip() for k in CITY_KEYS if attributes.get(k)), None)
    if not city and record.municipality:
        city = record.municipality.strip()
    if state and len(state) != 2:
        # FEC wants a two-letter code; anything else is not an anchor we can query with.
        state = None
    return state, city or None


def subjects(record: CanonicalRecord) -> list[Anchors]:
    """The people this connector will look up, bounded at :data:`MAX_SUBJECTS`.

    ``record.build_record`` is the only place a ``CanonicalRecord`` is built.
    """
    state, city = _geography(record)
    out: list[Anchors] = []
    for person in record.people:
        if not isinstance(person, Person):
            continue
        name = (person.full_name or "").strip()
        if not name:
            continue
        out.append(Anchors(name=name, state=state, city=city))
        if len(out) >= MAX_SUBJECTS:
            break
    return out


# --------------------------------------------------------------------------------------
# Parsing — the only place raw FEC rows are touched
# --------------------------------------------------------------------------------------


def _decimal(value: Any) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        amount = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return amount if amount > 0 else None


def _date(value: Any) -> date | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date()
    except ValueError:
        try:
            return date.fromisoformat(value[:10])
        except ValueError:
            return None


def _matches_anchors(row: Mapping[str, Any], anchors: Anchors) -> bool:
    """Second-anchor check on the way *in*, on the raw row.

    The API's name search is fuzzy, so geography is re-checked per row: a same-name donor
    in another state is a different person, and a profile that blends two people is the
    worst possible output (`12` §2 rule 3).
    """
    if anchors.state:
        row_state = str(row.get("contributor_state") or "").strip().upper()
        if row_state and row_state != anchors.state:
            return False
        if not row_state:
            return False
    if anchors.city and not anchors.state:
        row_city = str(row.get("contributor_city") or "").strip().lower()
        if row_city != anchors.city.strip().lower():
            return False
    return True


def parse_contributions(payload: Mapping[str, Any], anchors: Anchors) -> list[Contribution]:
    """Raw FEC rows in, :class:`Contribution` objects out — and **nothing else out**.

    Exactly two keys are read off each row into the result. Committee, party, recipient and
    candidate keys are not filtered out here; they are simply never read, and could not be
    stored if they were.
    """
    results = payload.get("results")
    if not isinstance(results, list):
        return []
    contributions: list[Contribution] = []
    for row in results:
        if not isinstance(row, Mapping) or not _matches_anchors(row, anchors):
            continue
        amount = _decimal(row.get("contribution_receipt_amount"))
        on = _date(row.get("contribution_receipt_date"))
        if amount is None or on is None:
            continue
        contributions.append(Contribution(amount=amount, on=on))
    return contributions


# --------------------------------------------------------------------------------------
# The connectors
# --------------------------------------------------------------------------------------


class _FecBase:
    """Shared query/parse core. Subclasses declare what they answer and what silence means."""

    tier = "public"
    cost_per_call = 0.0
    license_confirmed = True
    ttl_class = TTLClass.identity  # federal filings; ~12mo (F3.2)

    #: True on the ``complete`` registration: its MISS can resolve ABSENT, so it may never
    #: return one it did not earn from an actual query.
    absent_capable = False
    provides: tuple[str, ...]

    def __init__(self, transport: FecTransport | None = None) -> None:
        # Zero-arg constructible: the composition root instantiates from a config string.
        self._transport = transport

    @property
    def transport(self) -> FecTransport:
        """Constructed lazily, so a fetch that never issues a query never builds a client."""
        if self._transport is None:
            self._transport = HttpTransport()
        return self._transport

    # -- the seam -----------------------------------------------------------------------

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        wanted = set(fields) & set(self.provides)
        if not wanted:
            # Asked for nothing this source provides. Answering anyway would be inventing
            # a field (conformance rule 3).
            return {}

        anchored = subjects(record)
        if not any(a.sufficient for a in anchored):
            return self._no_query(wanted)

        contributions, checked = self._collect(anchored)
        answer = self._answer(summarise(contributions), checked)
        return dict.fromkeys(wanted, answer)

    # -- steps --------------------------------------------------------------------------

    def _collect(self, anchored: list[Anchors]) -> tuple[list[Contribution], list[str]]:
        """Run the anchored queries. Returns what came back **and what was asked**.

        The queries are returned alongside the receipts because a MISS has to cite them:
        an ABSENT resolution's source is the query that was checked (Functional §4, H6),
        and the connector is the only thing that knows what it asked.
        """
        found: list[Contribution] = []
        checked: list[str] = []
        for anchors in anchored:
            if not anchors.sufficient:
                continue
            params = self._params(anchors)
            checked.append(query_url(params))
            payload = self.transport.get(SCHEDULE_A_PATH, params)
            found.extend(parse_contributions(payload, anchors))
        return found, checked

    @staticmethod
    def _params(anchors: Anchors) -> dict[str, Any]:
        params: dict[str, Any] = {
            "contributor_name": anchors.name,
            "is_individual": "true",
            "per_page": PAGE_SIZE,
            "sort": "-contribution_receipt_date",
        }
        if anchors.state:
            params["contributor_state"] = anchors.state
        if anchors.city:
            params["contributor_city"] = anchors.city
        return params

    def _no_query(self, wanted: set[str]) -> dict[str, FieldResult]:
        """No two-anchor query could be built. What that means depends on the declaration.

        For a source declared ``complete`` it must raise: MISS from this connector is the
        ABSENT door, and "we could not ask" is not "there is nothing there". For a source
        declared ``unestablished`` a MISS is UNKNOWN anyway, so it is the honest answer.
        """
        if self.absent_capable:
            raise ConnectorUnavailable(
                "no two-anchor FEC query could be built (name + geography required, `12` §2 rule 3)"
            )
        return dict.fromkeys(wanted, Miss(reason="identity_anchors_insufficient"))

    def _answer(self, history: GivingHistory | None, checked: list[str]) -> FieldResult:
        raise NotImplementedError

    @staticmethod
    def _as_of(history: GivingHistory) -> datetime:
        """The **source** date — the most recent receipt. Not the cache stamp: the cache
        stamps itself when it writes the row (``enrich_cache.as_of``)."""
        return datetime.combine(history.last_on, datetime.min.time(), tzinfo=UTC)


class FecIndividualContributionsConnector(_FecBase):
    """``philanthropic_capacity`` from itemized individual federal receipts.

    Declared ``complete``: federal committees itemize individual receipts above the
    reporting threshold, so an anchored name that returns nothing is evidence of absence
    *of federal political giving* — which is what the slot records as capacity evidence,
    and is the first legitimate ABSENT door in the system (Phase 2 §1 H6).
    """

    source_id = "fec_individual"
    provides: tuple[str, ...] = ("philanthropic_capacity",)
    client_claims = {
        "philanthropic_capacity": "Federal records show individual political contributions."
    }
    completeness = "complete"
    absent_capable = True

    def _answer(self, history: GivingHistory | None, checked: list[str]) -> FieldResult:
        if history is None:
            # The MISS cites the query it ran, because the service will write it as this
            # household's ABSENT provenance (Functional §4). ``presence_likely`` stays at
            # its default False on purpose: nothing on a household record makes *federal
            # political giving* likely, so this absence resolves the slot and is rendered
            # neutrally — it is not a mark against anybody.
            return Miss(
                reason="no_itemized_individual_contributions",
                checked_url=checked[0] if checked else None,
            )
        return Found(
            value=history.model_dump(mode="json"),
            source=SOURCE_LABEL,
            as_of=self._as_of(history),
            confidence=PHILANTHROPIC_CONFIDENCE,
        )


class FecCapacityBandConnector(_FecBase):
    """The ``capacity_band`` *contribution* — banded observed giving, and nothing more.

    Declared ``unestablished`` and emitted below ``CONFIDENT_HIT`` on purpose: a household's
    capacity band is not established by a campaign contribution, and it is certainly not
    established by the lack of one. This registration can add evidence to the slot and can
    never close it, in either direction.
    """

    source_id = "fec_giving_band"
    provides: tuple[str, ...] = ("capacity_band",)
    client_claims = {"capacity_band": "Federal records show an observed individual giving history."}
    completeness = "unestablished"
    absent_capable = False

    def _answer(self, history: GivingHistory | None, checked: list[str]) -> FieldResult:
        if history is None:
            # Declared ``unestablished``, so this MISS is UNKNOWN whatever it carries; the
            # URL rides along anyway so the two registrations cannot drift.
            return Miss(
                reason="no_itemized_individual_contributions",
                checked_url=checked[0] if checked else None,
            )
        evidence = GivingBandEvidence(
            band=band_for(history.total),
            observed_total=history.total,
            count=history.count,
            first_on=history.first_on,
            last_on=history.last_on,
        )
        return Found(
            value=evidence.model_dump(mode="json"),
            source=SOURCE_LABEL,
            as_of=self._as_of(history),
            confidence=CAPACITY_BAND_CONFIDENCE,
        )


__all__ = [
    "CAPACITY_BAND_CONFIDENCE",
    "DEMO_API_KEY",
    "FEC_BASE_URL",
    "GIVING_BANDS",
    "MAX_SUBJECTS",
    "PHILANTHROPIC_CONFIDENCE",
    "SCHEDULE_A_PATH",
    "SOURCE_LABEL",
    "Anchors",
    "CassetteTransport",
    "Contribution",
    "FecCapacityBandConnector",
    "FecIndividualContributionsConnector",
    "FecTransport",
    "GivingBandEvidence",
    "GivingHistory",
    "HttpTransport",
    "band_for",
    "cassette_key",
    "parse_contributions",
    "query_url",
    "subjects",
    "summarise",
]
