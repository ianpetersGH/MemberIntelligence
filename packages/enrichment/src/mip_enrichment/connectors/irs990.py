"""IRS Form 990 ties, via the ProPublica Nonprofit Explorer API (Phase 2 step 2.5).

Free, public, unauthenticated, no licence to confirm: ``projects.propublica.org`` republishes
the IRS Exempt Organizations Business Master File and the annual 990 financial extracts. Two
endpoints, both v2, both JSON:

* ``GET /search.json?q=…`` — organisation search. The index covers **organisation names
  only**; it does not index officers, so a person's name reaches this API exactly one way,
  through the eponymous organisation ("Thornbury Family Foundation").
* ``GET /organizations/{ein}.json`` — the BMF record (including ``careofname``) plus every
  filing ProPublica holds, each with ``tax_prd_yr`` and a ``pdf_url``.

**Field → slot mapping** (the table Phase 2 §3 requires here; Phase 2 adds no slots, so both
targets come from the frozen fifteen):

===========================================  ==================================  =========================================
API field(s)                                 Derived                             Slot
===========================================  ==================================  =========================================
``organizations[].name``                     eponymous-organisation tie          ``club_or_membership_affiliation``
``organization.careofname``                  board seat / principal-officer tie  ``club_or_membership_affiliation``
``organization.{city,state}``                tie corroboration (state agreement) ``club_or_membership_affiliation``
``organization.{address,city,state,zipcode}`` ``organization_address``, one line   ``club_or_membership_affiliation``
``filings_*[].tax_prd_yr`` / ``tax_prd``     filing year, ``as_of``              both (provenance on every tie)
``filings_*[].pdf_url``                      source URL                          both (provenance on every tie)
``filings_with_data[].totassetsend``         banded capacity of the tied org     ``philanthropic_capacity``
``filings_with_data[].contrpdpbks``          grants paid (990-PF), banded input  ``philanthropic_capacity``
===========================================  ==================================  =========================================

The organisation's BMF address rides on the tie as ``organization_address`` — one line,
street, city, state and ZIP as the API gives them (ADR-0029, issue #589). Fields
deliberately **not** mapped anywhere: ``ntee_code``/``activity_codes`` — a mission category
is a characterisation of what somebody cares about, and this connector's output is
financial-capacity and affiliation evidence only (`12` §2 rule 2, and the
``philanthropic_capacity`` slot description says so in as many words).

**Two tie strengths, and why the weak one is deliberately weak.** ProPublica's search is
fuzzy: ``q=Thornbury`` returns *Thornton Association of America* and *Thornberry
Family Fund*. So a hard exact-token surname match is applied locally, and even then a mere
name match is not a board seat — it is a coincidence-shaped lead, recorded at a confidence
*below* the waterfall's confident-hit threshold so the evidence accrues while the slot stays
open to a better source (F3.1). A tie is promoted to ``board_seat`` only when the
organisation's IRS care-of name names *this person* (surname plus given name or initial),
which is a filed, dated, sourceable statement that they are the principal officer.

**Completeness is ``unestablished``, permanently.** 990 coverage is not complete for any
person: most board seats are inside a filing's Part VII and never reach this API, and most
people sit on no board at all. A MISS here therefore means "we do not know", never "they
have none" — this connector has no door to ABSENT (Functional §4, H6), and config cannot
open one.

**Transport is a seam.** Every HTTP call goes through :class:`Transport`; the default
:class:`HttpTransport` is the only thing in this module that touches a socket, and the tests
run :class:`CassetteTransport` over recorded responses. CI never reaches the network.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.parse
import urllib.request
from calendar import monthrange
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

from mip_contracts.connectors import MISS, FieldResult, Found
from mip_contracts.domain import CanonicalRecord, Person
from mip_contracts.enums import TTLClass
from mip_contracts.errors import ConnectorUnavailable

#: The API root. Host is on ``ComplianceConfig.fetcher_allowlist`` (propublica.org).
API_BASE = "https://projects.propublica.org/nonprofits/api/v2"
#: The human-readable organisation page — the fallback source URL when a tie has no filing PDF.
ORG_PAGE = "https://projects.propublica.org/nonprofits/organizations"
#: What lands in every ``Found.source``. The join key to config is ``source_id``, not this.
SOURCE_LABEL = "ProPublica Nonprofit Explorer (IRS Form 990)"
#: Only this host is reachable from here; there is no proxy layer anywhere (F9.10).
ALLOWED_HOST_SUFFIX = "propublica.org"

TIE_BOARD_SEAT = "board_seat"
TIE_NAME_MATCH = "eponymous_organization"

#: A care-of naming the person: filed, dated, and a real statement of office.
CONFIDENCE_BOARD_SEAT = 0.75
#: A name match alone. Below :data:`mip_enrichment.planner.CONFIDENT_HIT` on purpose.
CONFIDENCE_NAME_MATCH = 0.35

_TOKENS = re.compile(r"[A-Za-z]+")
_LEADING_CARE_OF = re.compile(r"^\s*%?\s*(c\s*/\s*o\b|care\s+of\b)?", re.IGNORECASE)
#: Name suffixes that are not surnames.
_SUFFIXES = frozenset({"JR", "SR", "II", "III", "IV", "V", "MD", "PHD", "ESQ", "DDS"})
#: A care-of that is an institution, not a person. Belt and braces over the given-name test.
_CORPORATE = frozenset(
    {
        "LLC",
        "LLP",
        "INC",
        "CORP",
        "COMPANY",
        "ASSOCIATES",
        "PARTNERS",
        "BANK",
        "TRUST",
        "ADVISORS",
        "ADVISERS",
        "MANAGEMENT",
        "FEDERATION",
        "FOUNDATION",
        "GROUP",
        "SERVICES",
        "OFFICE",
        "PC",
        "PLLC",
        "NA",
    }
)

#: Banding, not a dollar figure: the same discipline the deed feed applies to consideration.
_ASSET_BANDS: tuple[tuple[int, str], ...] = (
    (100_000, "under_100k"),
    (1_000_000, "100k_1m"),
    (10_000_000, "1m_10m"),
    (100_000_000, "10m_100m"),
)
_TOP_BAND = "100m_plus"


# --------------------------------------------------------------------------------------
# The transport seam
# --------------------------------------------------------------------------------------


class Transport(Protocol):
    """One JSON GET. The only surface in this connector that may touch a network."""

    def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]: ...


@dataclass(frozen=True)
class HttpTransport:
    """The live transport. Every failure mode is a :class:`ConnectorUnavailable`.

    That is the whole contract with the waterfall: a transport failure degrades the fields
    this connector was asked for and nothing else, and it can never be mistaken for a MISS
    (F3.7). A 404, a timeout, a truncated body and a proxy's HTML error page are all the same
    thing here — *we did not get an answer* — and none of them is evidence about a household.
    """

    base: str = API_BASE
    timeout_s: float = 15.0
    user_agent: str = "membership-intelligence-program/0.1 (+irs990 connector)"

    def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        url = f"{self.base}{path}"
        if params:
            url = f"{url}?{urllib.parse.urlencode(dict(params))}"
        host = urllib.parse.urlparse(url).hostname or ""
        if not (host == ALLOWED_HOST_SUFFIX or host.endswith(f".{ALLOWED_HOST_SUFFIX}")):
            raise ConnectorUnavailable(
                f"{host!r} is not the ProPublica host; this connector reaches one host only"
            )
        request = urllib.request.Request(url, headers={"User-Agent": self.user_agent})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout_s) as response:  # noqa: S310  # nosec B310
                payload = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
            raise ConnectorUnavailable(f"propublica {path}: {type(exc).__name__}: {exc}") from exc
        if not isinstance(payload, dict):
            raise ConnectorUnavailable(f"propublica {path}: expected a JSON object")
        return payload


def cassette_key(path: str, params: Mapping[str, str]) -> str:
    """The stable name of one recorded exchange: path plus its sorted query."""
    if not params:
        return path
    query = "&".join(f"{name}={params[name]}" for name in sorted(params))
    return f"{path}?{query}"


@dataclass
class CassetteTransport:
    """Replay recorded responses from a directory (``index.json`` maps key → filename).

    This ships in the module rather than in the tests because it is the thing that makes
    "CI must not hit the network" checkable rather than promised: the same seam the live
    transport plugs into is the one the cassettes plug into, so a test cannot accidentally
    exercise a code path the live client would not take. An unrecorded request raises
    :class:`ConnectorUnavailable` — a cassette with no tape for a household is exactly the
    outage the planner is built to survive.
    """

    directory: Path
    #: Requests replayed so far, in order — the assertion surface for "bounded fan-out".
    calls: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.directory = Path(self.directory)
        index = self.directory / "index.json"
        self._index: dict[str, str] = (
            json.loads(index.read_text(encoding="utf-8")) if index.exists() else {}
        )

    def get_json(self, path: str, params: Mapping[str, str]) -> dict[str, Any]:
        key = cassette_key(path, params)
        self.calls.append(key)
        filename = self._index.get(key)
        if filename is None:
            raise ConnectorUnavailable(f"no cassette recorded for {key!r}")
        return json.loads((self.directory / filename).read_text(encoding="utf-8"))


# --------------------------------------------------------------------------------------
# Name handling
# --------------------------------------------------------------------------------------


def tokens(value: str | None) -> list[str]:
    return [token.upper() for token in _TOKENS.findall(value or "")]


def split_name(full_name: str) -> tuple[str, str]:
    """``(given, surname)``, uppercased. Suffixes are not surnames."""
    parts = [token for token in tokens(full_name) if token not in _SUFFIXES]
    if not parts:
        return "", ""
    if len(parts) == 1:
        return "", parts[0]
    return parts[0], parts[-1]


def org_name_matches(org_name: str | None, surname: str) -> bool:
    """Exact surname **token** match, which is what stops the fuzzy search from lying.

    ``q=Thornbury`` returns *Thornton Association of America* and *Thornberry Family Fund* with
    respectable relevance scores. Neither is this family, and a substring or fuzzy test here
    would hand the household somebody else's foundation with a real source URL attached.
    """
    return bool(surname) and surname in tokens(org_name)


def careof_names_person(careofname: str | None, given: str, surname: str) -> bool:
    """Does the IRS care-of name name *this* person?

    Requires the surname **and** the given name or its initial. "% C/O THE EXAMPLE ADVISORY COMPANY" —
    a common care-of on a family foundation — names an advisory firm, not an officer, and
    fails here as it should.
    """
    if not careofname or not surname:
        return False
    cleaned = _LEADING_CARE_OF.sub("", careofname, count=1)
    parts = tokens(cleaned)
    if surname not in parts:
        return False
    if _CORPORATE & set(parts):
        return False
    if not given:
        # A surname with no given name to check is a coincidence, not an identification.
        return False
    # ``given[0] in parts`` is an initial match: ``parts`` holds whole tokens, so this is
    # true only of a standalone single letter ("% M VANDERMERE").
    return given in parts or given[0] in parts


def people_of(record: CanonicalRecord, limit: int) -> list[Person]:
    """The people this pass will look up, bounded by the canonical record builder."""
    return list(record.people)[:limit]


def state_of(record: CanonicalRecord) -> str | None:
    """The household's two-letter state, if the record carries one.

    ``municipality`` is a town, never a state, and the canonical record carries no state
    of its own — so this reads the declared attributes and nothing else.
    """
    for key in ("state", "region"):
        value = record.attributes.get(key)
        if isinstance(value, str) and len(value.strip()) == 2:
            return value.strip().upper()
    return None


# --------------------------------------------------------------------------------------
# Filing helpers
# --------------------------------------------------------------------------------------


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _period_end(row: Mapping[str, Any], year: int) -> datetime:
    """End of the filing's tax period — when the filed facts were true.

    Note what this is *not*: the fetch date. ``enrich_cache.as_of`` is the cache stamp; the
    source's own date rides here, inside the value (F3.18, and the ``EnrichCacheRow`` note).
    """
    raw = str(row.get("tax_prd") or "")
    if len(raw) == 6 and raw.isdigit():
        month = int(raw[4:])
        if 1 <= month <= 12:
            return datetime(year, month, monthrange(year, month)[1], tzinfo=UTC)
    return datetime(year, 12, 31, tzinfo=UTC)


def _dated_filings(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for key in ("filings_with_data", "filings_without_data"):
        for row in detail.get(key) or []:
            if isinstance(row, dict) and _int_or_none(row.get("tax_prd_yr")) is not None:
                rows.append(row)
    return sorted(rows, key=lambda row: int(row["tax_prd_yr"]), reverse=True)


def asset_band(amount: int | None) -> str | None:
    if amount is None or amount < 0:
        return None
    for ceiling, name in _ASSET_BANDS:
        if amount < ceiling:
            return name
    return _TOP_BAND


# --------------------------------------------------------------------------------------
# One tie
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class OrgTie:
    """One person→organisation tie, with the four things the AC demands on every one of
    them: organisation, role, source URL and filing year."""

    kind: str
    organization: str
    ein: str
    role: str
    role_basis: str
    source_url: str
    filing_year: int
    period_end: datetime
    state: str | None = None
    city: str | None = None
    #: The BMF address as one line — street, city, state ZIP as the API gives them.
    organization_address: str | None = None
    total_assets_end: int | None = None
    grants_paid: int | None = None
    #: The financial figures come from the most recent filing ProPublica holds *data* for,
    #: which is routinely a year behind the most recent filing it holds at all. Carrying one
    #: year for both would date the money to a filing it did not come from (F3.18).
    assets_filing_year: int | None = None
    assets_period_end: datetime | None = None

    def as_dict(self) -> dict[str, Any]:
        """JSON-safe, and carrying no mission category by construction."""
        return {
            "kind": self.kind,
            "organization": self.organization,
            "ein": self.ein,
            "role": self.role,
            "role_basis": self.role_basis,
            "source_url": self.source_url,
            "filing_year": self.filing_year,
            "state": self.state,
            "city": self.city,
            "organization_address": self.organization_address,
            "total_assets_end": self.total_assets_end,
            "grants_paid": self.grants_paid,
            "assets_filing_year": self.assets_filing_year,
        }


def organization_address(organization: Mapping[str, Any]) -> str | None:
    """``"address, city, state zipcode"`` from the BMF record, blank parts omitted."""
    street = str(organization.get("address") or "").strip()
    city = str(organization.get("city") or "").strip()
    region = " ".join(
        part
        for part in (
            str(organization.get("state") or "").strip(),
            str(organization.get("zipcode") or "").strip(),
        )
        if part
    )
    return ", ".join(part for part in (street, city, region) if part) or None


def _strein(ein: Any) -> str:
    digits = re.sub(r"\D", "", str(ein or ""))
    return f"{digits[:2]}-{digits[2:]}" if len(digits) == 9 else str(ein or "")


# --------------------------------------------------------------------------------------
# The connector
# --------------------------------------------------------------------------------------


@dataclass
class Irs990Connector:
    """``EnrichmentConnector`` over the ProPublica Nonprofit Explorer API.

    Instantiated by the composition root with no arguments (``runtime.connectors`` names
    ``mip_enrichment.connectors.irs990:Irs990Connector``), so every knob has a default and
    the live transport is the default transport.
    """

    transport: Transport = field(default_factory=HttpTransport)
    #: How many people on the household get a search. A household is not a mailing list.
    max_people: int = 2
    #: How many organisation lookups one person's search may trigger. Bounded fan-out.
    max_org_lookups: int = 5

    # -- the declarations the planner routes on ------------------------------------------
    source_id: str = "irs_990"
    provides: tuple[str, ...] = (
        "club_or_membership_affiliation",
        "philanthropic_capacity",
    )
    client_claims = {
        "club_or_membership_affiliation": "A nonprofit filing records an organizational affiliation.",
        "philanthropic_capacity": "A nonprofit filing supports the household's philanthropic capacity picture.",
    }
    ttl_class: TTLClass = TTLClass.identity
    tier: str = "public"
    cost_per_call: float = 0.0
    license_confirmed: bool = True
    #: A constant, and permanently ``unestablished``: 990 coverage of a person is not
    #: complete, so this source's silence never establishes absence (Functional §4, H6).
    completeness: str = "unestablished"

    # -- fetch ----------------------------------------------------------------------------

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        """Answer every requested field this connector provides, and invent none.

        Transport failures raise :class:`ConnectorUnavailable` out of here; MISS is returned
        as a value. Those are different answers and the waterfall treats them differently.
        """
        answered = [name for name in self.provides if name in set(fields)]
        if not answered:
            return {}

        ties = self._ties(record)
        results: dict[str, FieldResult] = {}
        for name in answered:
            if name == "club_or_membership_affiliation":
                results[name] = self._affiliation(ties)
            else:
                results[name] = self._philanthropic_capacity(ties)
        return results

    # -- the two slot payloads ------------------------------------------------------------

    def _affiliation(self, ties: list[OrgTie]) -> FieldResult:
        if not ties:
            return MISS
        return Found(
            value={
                "affiliations": [tie.as_dict() for tie in ties],
                "tie_count": len(ties),
                "board_seat_count": sum(1 for tie in ties if tie.kind == TIE_BOARD_SEAT),
            },
            source=SOURCE_LABEL,
            as_of=max(tie.period_end for tie in ties),
            confidence=self._confidence(ties),
        )

    def _philanthropic_capacity(self, ties: list[OrgTie]) -> FieldResult:
        funded = [
            tie
            for tie in ties
            if tie.total_assets_end is not None and tie.assets_period_end is not None
        ]
        if not funded:
            # A tie with no filed financials is affiliation evidence, not capacity evidence.
            return MISS
        band = asset_band(max(tie.total_assets_end or 0 for tie in funded))
        if band is None:
            return MISS
        return Found(
            value={
                "band": band,
                "basis": "filed total assets of the tied 990 organisation(s)",
                "ties": [tie.as_dict() for tie in funded],
            },
            source=SOURCE_LABEL,
            as_of=max(tie.assets_period_end for tie in funded if tie.assets_period_end),
            confidence=self._confidence(funded),
        )

    @staticmethod
    def _confidence(ties: list[OrgTie]) -> float:
        return (
            CONFIDENCE_BOARD_SEAT
            if any(tie.kind == TIE_BOARD_SEAT for tie in ties)
            else CONFIDENCE_NAME_MATCH
        )

    # -- the two API calls ----------------------------------------------------------------

    def _ties(self, record: CanonicalRecord) -> list[OrgTie]:
        household_state = state_of(record)
        found: dict[str, OrgTie] = {}
        for person in people_of(record, self.max_people):
            given, surname = split_name(person.full_name)
            if not surname:
                continue
            for candidate in self._candidates(surname):
                ein = _int_or_none(candidate.get("ein"))
                if ein is None:
                    continue
                detail = self.transport.get_json(f"/organizations/{ein}.json", {})
                tie = self._tie(detail, given, surname, household_state)
                if tie is not None:
                    # A board seat supersedes a name match on the same organisation.
                    existing = found.get(tie.ein)
                    if existing is None or (
                        existing.kind != TIE_BOARD_SEAT and tie.kind == TIE_BOARD_SEAT
                    ):
                        found[tie.ein] = tie
        return sorted(found.values(), key=lambda tie: (tie.kind != TIE_BOARD_SEAT, tie.ein))

    def _candidates(self, surname: str) -> list[dict[str, Any]]:
        """Search, then filter locally on an exact surname token (see :func:`org_name_matches`)."""
        payload = self.transport.get_json("/search.json", {"q": surname})
        organizations = payload.get("organizations") or []
        matches = [
            org
            for org in organizations
            if isinstance(org, dict) and org_name_matches(org.get("name"), surname)
        ]
        return matches[: self.max_org_lookups]

    def _tie(
        self,
        detail: Mapping[str, Any],
        given: str,
        surname: str,
        household_state: str | None,
    ) -> OrgTie | None:
        organization = detail.get("organization")
        if not isinstance(organization, dict):
            return None
        org_state = organization.get("state")
        board_seat = careof_names_person(organization.get("careofname"), given, surname)
        if not board_seat:
            # A name match alone binds to this household only where the state agrees. An
            # out-of-state eponymous foundation with nothing else behind it is a namesake.
            if not household_state or not org_state:
                return None
            if str(org_state).upper() != household_state:
                return None
            if not org_name_matches(organization.get("name"), surname):
                return None

        filings = _dated_filings(detail)
        if not filings:
            # No filing means no year and no filed URL: undated evidence is not recorded
            # here at all (F3.18).
            return None
        latest = filings[0]
        year = int(latest["tax_prd_yr"])
        ein = _strein(organization.get("ein"))
        ein_digits = re.sub(r"\D", "", ein)
        financial = next(
            (
                row
                for row in _dated_filings({"filings_with_data": detail.get("filings_with_data")})
                if _int_or_none(row.get("totassetsend")) is not None
            ),
            None,
        )
        assets_year = _int_or_none((financial or {}).get("tax_prd_yr"))
        return OrgTie(
            kind=TIE_BOARD_SEAT if board_seat else TIE_NAME_MATCH,
            organization=str(organization.get("name") or "").strip(),
            ein=ein,
            role="principal_officer" if board_seat else "named_organization",
            role_basis=(
                "IRS Form 990 care-of name (EO Business Master File)"
                if board_seat
                else "organisation name carries the household surname; officer not filed here"
            ),
            source_url=str(latest.get("pdf_url") or f"{ORG_PAGE}/{ein_digits}"),
            filing_year=year,
            period_end=_period_end(latest, year),
            state=str(org_state).upper() if org_state else None,
            city=str(organization.get("city")) if organization.get("city") else None,
            organization_address=organization_address(organization),
            total_assets_end=_int_or_none((financial or {}).get("totassetsend")),
            grants_paid=_int_or_none((financial or {}).get("contrpdpbks")),
            assets_filing_year=assets_year,
            assets_period_end=(
                _period_end(financial, assets_year)
                if financial is not None and assets_year is not None
                else None
            ),
        )


__all__ = [
    "API_BASE",
    "CONFIDENCE_BOARD_SEAT",
    "CONFIDENCE_NAME_MATCH",
    "SOURCE_LABEL",
    "TIE_BOARD_SEAT",
    "TIE_NAME_MATCH",
    "CassetteTransport",
    "HttpTransport",
    "Irs990Connector",
    "OrgTie",
    "Transport",
    "asset_band",
    "careof_names_person",
    "organization_address",
    "cassette_key",
    "org_name_matches",
    "people_of",
    "split_name",
    "state_of",
    "tokens",
]
