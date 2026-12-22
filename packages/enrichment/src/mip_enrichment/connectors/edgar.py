"""SEC EDGAR — full-text + Section 16 insider search by name (Phase 2 step 2.3).

EDGAR is the first of the two feeds Phase 2 §1 H6 rests on: a source that is *complete for
its coverage class*. Every Section 16 insider of every SEC registrant must file Forms 3/4/5,
and every affiliate proposing to sell restricted stock must file a Form 144. So when EDGAR
has been asked about a name it can actually check and answers nothing, that silence is
information — but only about the coverage class, and only for someone we had reason to
expect inside it. Everything else EDGAR's silence means is "we do not know".

Field → slot mapping
--------------------

===============================================================  =======================
EDGAR field                                                      Slot
===============================================================  =======================
Forms 3/4/5 reporting-owner match — ``_source.display_names``     ``exec_or_founder_role``
(issuer + owner), ``file_type``/``root_forms``, ``file_date``,
``ciks``, ``adsh``  → issuer tie + Section 16 insider role
Form 144 notice of proposed sale by an affiliate — issuer,        ``liquidity_event``
``file_date``, ``adsh``  → a dated, sourced disposition notice
===============================================================  =======================

No amount, no valuation, no characterisation: the value carries the issuer, the form, the
filing date and the accession number, and the dossier can cite it. Phase 2 adds no slots
(§4), so nothing else EDGAR knows has anywhere to land, and it is therefore not fetched.

The three answers this connector can give
-----------------------------------------

The waterfall reads a connector's return in three ways, and this connector uses all three
deliberately (:mod:`mip_enrichment.service`):

``Found``
    A filing matched. CONFIRMED, with the filing as the source.

``Miss``
    *Checked, and genuinely not there.* Because :attr:`EdgarConnector.completeness` is
    ``"complete"``, a MISS from this source resolves the slot **ABSENT** — the first
    production route to negative evidence in the system. It is therefore returned only
    where presence was likely (Functional §4, the ABSENT row): for
    ``exec_or_founder_role``, where the record already carries a public-company signal;
    for ``liquidity_event``, where this same pass established the person *is* a Section 16
    insider, which makes them exactly the population Form 144 covers. Both MISSes carry
    the **search URL** they ran and ``presence_likely=True``: an absence has no document
    and no publication date, so the query that was checked is its source and the day it was
    checked is its date (the service writes both), and "presence was likely" is precisely
    the condition Functional §4 attaches to reading an absence as slightly negative. Since
    this connector returns a MISS only where presence *was* likely, the flag is a constant
    True here — it is the entry gate, restated for the renderer.

*no entry for the field*
    Checked, nothing found, and **presence was not likely** — so the silence says nothing
    about the person. The service logs ``FieldOutcome.unknown`` ("connector returned no
    answer for this field"), the slot stays UNKNOWN and completeness stays lower. This is
    the ``else stays UNKNOWN`` half of the step 2.3 acceptance criterion, and it is the
    common case: most people are not SEC insiders, and EDGAR not knowing a name is not a
    finding about them. Ambiguity lands here too — two distinct reporting-owner CIKs
    answering to one name writes nothing at all (F3.12's discipline, applied to a
    deterministic feed).

A name the connector cannot check at all — no person, or no two-token name to search —
raises :class:`~mip_contracts.errors.ConnectorUnavailable`. A check that could not be
performed is not a finding: the planner degrades those fields to UNKNOWN (F3.7), which is
the same place an unanswered field lands. It must never be confused with a check that came
back empty.

Fair access
-----------

SEC requires a declared ``User-Agent`` carrying contact information and asks for no more
than ten requests a second. :class:`HttpxEdgarTransport` enforces both, and **refuses to
send a request at all** when no contact string is configured (``SEC_EDGAR_USER_AGENT``) —
which is also why CI cannot reach the network by accident: every test drives
:class:`CassetteEdgarTransport` over static fixtures, and the live transport would decline
even if one did not.
"""

from __future__ import annotations

import json
import os
import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlencode

from mip_contracts.connectors import FieldResult, Found, Miss
from mip_contracts.domain import CanonicalRecord
from mip_contracts.enums import TTLClass
from mip_contracts.errors import ConnectorUnavailable

#: EDGAR full-text search. The same endpoint serves the insider search — Forms 3/4/5 are
#: full-text indexed, so "find this person's filings" and "find this person named in a
#: filing" are one API with a different ``forms`` filter.
EFTS_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"

#: Section 16: initial statement of beneficial ownership (3), changes (4), annual (5).
INSIDER_FORMS = "3,4,5"

#: Notice of proposed sale of restricted securities by an affiliate.
LIQUIDITY_FORMS = "144"

#: Slots this connector maps onto. Both already exist in the frozen inventory.
SLOT_EXEC = "exec_or_founder_role"
SLOT_LIQUIDITY = "liquidity_event"

#: Record attributes that make EDGAR presence *likely* — the precondition for reading a
#: no-hit as ABSENT rather than UNKNOWN. Deliberately explicit and deliberately short: a
#: bare name never earns negative evidence, however thoroughly it was checked.
PUBLIC_COMPANY_ATTRIBUTES: tuple[str, ...] = (
    "public_company_affiliation",
    "public_company",
    "sec_registrant",
    "issuer",
    "employer_is_public",
)

_FALSEY = {"", "false", "no", "none", "null", "unknown", "0"}

#: Dropped before matching: they are not name evidence and EDGAR writes them irregularly.
_NAME_SUFFIXES = frozenset(
    {"JR", "SR", "II", "III", "IV", "MD", "PHD", "ESQ", "DR", "MR", "MRS", "MS", "MX"}
)

_CIK_RE = re.compile(r"\(CIK\s*(\d{4,10})\)")
_TICKER_RE = re.compile(r"\(([A-Z][A-Z0-9.\-]{0,5})\)\s*\(CIK")
_WORD_RE = re.compile(r"[A-Za-z]+")


# --------------------------------------------------------------------------------------
# Transport seam
# --------------------------------------------------------------------------------------


class EdgarTransport(Protocol):
    """The one seam between this connector and the network.

    Everything above it is parsing and judgement, which is why the tests can be cassette
    driven without a single mock of the connector's own logic.
    """

    def get_json(self, url: str, params: Mapping[str, str]) -> Any: ...


def search_params(name_query: str, forms: str) -> dict[str, str]:
    """The one query shape this connector issues. Named so the URL and the request cannot
    drift: :meth:`EdgarConnector._search` sends these and :func:`query_url` cites them."""
    return {"q": f'"{name_query}"', "forms": forms}


def query_url(params: Mapping[str, str], *, url: str = EFTS_SEARCH_URL) -> str:
    """The citable form of a search — what a MISS carries and a dossier prints.

    EDGAR's full-text endpoint takes no credential, so there is nothing here to strip; the
    URL still crosses ``enrichment.provenance.sanitize_query_url`` on its way to the store,
    because that rail is the service's and not a connector's to opt out of.
    """
    return f"{url}?{urlencode(dict(params))}"


def cassette_name(url: str, params: Mapping[str, str]) -> str:
    """Deterministic file name for one recorded request.

    The name is derived, never registered, so a fixture file and the call that replays it
    cannot drift apart: rename the query and the cassette is simply missing, loudly.
    """
    tail = url.rstrip("/").rsplit("/", 1)[-1]
    parts = [tail] + [f"{key}-{params[key]}" for key in sorted(params)]
    slug = "__".join(re.sub(r"[^a-z0-9]+", "-", part.lower()).strip("-") for part in parts)
    return f"{slug}.json"


@dataclass(frozen=True)
class CassetteEdgarTransport:
    """Replay recorded/static EDGAR responses from a directory of JSON files.

    A missing cassette raises :class:`ConnectorUnavailable` rather than returning an empty
    result set. An unrecorded query must never be indistinguishable from a query EDGAR
    answered with nothing — that is the difference between UNKNOWN and ABSENT, and it is
    not a difference a test-fixture gap gets to decide.
    """

    directory: Path

    def get_json(self, url: str, params: Mapping[str, str]) -> Any:
        path = self.directory / cassette_name(url, params)
        if not path.is_file():
            raise ConnectorUnavailable(f"no EDGAR cassette for {path.name}")
        return json.loads(path.read_text())


@dataclass
class HttpxEdgarTransport:
    """The live transport, held to SEC's fair-access policy.

    Two rules, both non-negotiable and both enforced here rather than trusted to callers:
    every request declares a contact ``User-Agent``, and requests are spaced to stay under
    ten a second. Without a contact string configured this transport does not send — an
    anonymous scrape of a public agency is not a thing this system does quietly (F9.x).
    """

    user_agent: str | None = None
    timeout_s: float = 20.0
    min_interval_s: float = 0.11
    _client: Any = field(default=None, init=False, repr=False)
    _last_request: float = field(default=0.0, init=False, repr=False)

    def _contact(self) -> str:
        agent = self.user_agent or os.environ.get("SEC_EDGAR_USER_AGENT", "")
        if not agent.strip():
            raise ConnectorUnavailable(
                "SEC fair access requires a contact User-Agent; set SEC_EDGAR_USER_AGENT "
                "(e.g. 'Membership Intelligence Program ops@example.org') before enabling "
                "the live EDGAR transport"
            )
        return agent.strip()

    def get_json(self, url: str, params: Mapping[str, str]) -> Any:
        headers = {"User-Agent": self._contact(), "Accept": "application/json"}
        try:
            import httpx
        except ImportError as exc:  # pragma: no cover - httpx is a declared dependency
            raise ConnectorUnavailable(f"httpx is unavailable: {exc}") from exc
        if self._client is None:
            self._client = httpx.Client(timeout=self.timeout_s)
        wait = self.min_interval_s - (time.monotonic() - self._last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            response = self._client.get(url, params=dict(params), headers=headers)
            response.raise_for_status()
            return response.json()
        except Exception as exc:  # every transport outcome is an outage, never a finding
            raise ConnectorUnavailable(f"EDGAR request failed: {exc}") from exc
        finally:
            self._last_request = time.monotonic()


# --------------------------------------------------------------------------------------
# Names and hits
# --------------------------------------------------------------------------------------


def name_tokens(name: str) -> tuple[str, ...]:
    """Alphabetic tokens, upper-cased, without honorifics, initials or generation suffixes."""
    return tuple(
        token
        for token in (word.upper() for word in _WORD_RE.findall(name))
        if len(token) > 1 and token not in _NAME_SUFFIXES
    )


@dataclass(frozen=True)
class CheckableName:
    """A name EDGAR can actually be asked about: at least a first and a last token."""

    query: str
    first: str
    last: str

    @property
    def anchors(self) -> frozenset[str]:
        return frozenset({self.first, self.last})


def checkable_names(record: CanonicalRecord) -> tuple[CheckableName, ...]:
    """Every distinct searchable name on the canonical record.

    Variants ride along because EDGAR indexes the name as filed, which is frequently not
    the name a CRM holds. A single-token name is not checkable: "Vanderbilt" is a query
    that would return other people's filings and call them this household's.
    """
    seen: set[str] = set()
    names: list[CheckableName] = []
    for person in record.people:
        for raw in (person.full_name, *person.name_variants):
            tokens = name_tokens(raw or "")
            if len(tokens) < 2:
                continue
            query = " ".join(tokens)
            if query in seen:
                continue
            seen.add(query)
            names.append(CheckableName(query=query, first=tokens[0], last=tokens[-1]))
    return tuple(names)


def presence_likely(record: CanonicalRecord) -> bool:
    """Would we have expected to find this household in EDGAR's coverage class?

    Read off declared record attributes only — never inferred from a name, a municipality
    or a score. This predicate is the whole difference between "checked a complete source
    and they are not there" and "checked a complete source that covers almost nobody",
    and it is the reason a private household cannot be marked ABSENT for being private.
    """
    for key in PUBLIC_COMPANY_ATTRIBUTES:
        value = record.attributes.get(key)
        if isinstance(value, bool):
            if value:
                return True
        elif value is not None and str(value).strip().lower() not in _FALSEY:
            return True
    return False


@dataclass(frozen=True)
class EdgarHit:
    """One full-text search hit, normalised."""

    form: str
    filed: date
    issuer: str
    owners: tuple[str, ...]
    owner_ciks: tuple[str, ...]
    accession: str
    url: str


def _display_cik(display: str) -> str:
    match = _CIK_RE.search(display)
    return match.group(1) if match else ""


def _display_label(display: str) -> str:
    """The name as EDGAR shows it, minus the CIK parenthetical. The ticker stays — it is
    part of how an issuer is cited in a dossier."""
    return _CIK_RE.sub("", display).strip()


def _is_issuer_entry(display: str) -> bool:
    return _TICKER_RE.search(display) is not None


def _parse_date(raw: Any) -> date | None:
    try:
        return date.fromisoformat(str(raw)[:10])
    except (TypeError, ValueError):
        return None


def _filing_url(accession: str, doc: str, cik: str) -> str:
    if not accession:
        return "https://www.sec.gov/cgi-bin/browse-edgar"
    plain = accession.replace("-", "")
    stem = f"https://www.sec.gov/Archives/edgar/data/{cik.lstrip('0') or cik}/{plain}"
    return f"{stem}/{doc}" if doc else f"{stem}/{accession}-index.htm"


def parse_hits(payload: Any) -> tuple[EdgarHit, ...]:
    """Normalise an EFTS response. A payload we cannot read yields no hits, never a guess.

    ``display_names`` puts the issuer first and the reporting owners after it; an entry
    carrying a ticker is an issuer whatever its position. Getting this backwards would let
    an issuer's name match a person's and manufacture an insider role.
    """
    if not isinstance(payload, Mapping):
        return ()
    raw_hits = payload.get("hits", {})
    entries = raw_hits.get("hits", []) if isinstance(raw_hits, Mapping) else []
    hits: list[EdgarHit] = []
    for entry in entries if isinstance(entries, Sequence) else []:
        if not isinstance(entry, Mapping):
            continue
        source = entry.get("_source", {})
        if not isinstance(source, Mapping):
            continue
        filed = _parse_date(source.get("file_date"))
        if filed is None:
            # F3.18's spirit: an undated filing is not a dated fact, and every claim this
            # connector makes is dated by construction.
            continue
        root_forms = source.get("root_forms") or []
        form = str(source.get("file_type") or (root_forms[0] if root_forms else "")).strip()
        displays = [str(name) for name in (source.get("display_names") or [])]
        issuer = _display_label(displays[0]) if displays else ""
        owners = tuple(
            _display_label(display)
            for index, display in enumerate(displays)
            if index > 0 and not _is_issuer_entry(display)
        )
        owner_ciks = tuple(
            _display_cik(display)
            for index, display in enumerate(displays)
            if index > 0 and not _is_issuer_entry(display)
        )
        accession = str(source.get("adsh") or "")
        doc = str(entry.get("_id") or "").partition(":")[2]
        issuer_cik = _display_cik(displays[0]) if displays else ""
        hits.append(
            EdgarHit(
                form=form,
                filed=filed,
                issuer=issuer,
                owners=owners,
                owner_ciks=owner_ciks,
                accession=accession,
                url=_filing_url(accession, doc, issuer_cik),
            )
        )
    return tuple(sorted(hits, key=lambda hit: (hit.filed, hit.accession)))


def owner_matches(hit: EdgarHit, name: CheckableName) -> tuple[str, ...]:
    """The reporting-owner CIKs on this hit whose name carries both of ours."""
    matched: list[str] = []
    for owner, cik in zip(hit.owners, hit.owner_ciks, strict=False):
        if name.anchors <= set(name_tokens(owner)):
            matched.append(cik or owner)
    return tuple(matched)


@dataclass(frozen=True)
class NameSearch:
    """What one name's search came back with, already judged for ambiguity."""

    hits: tuple[EdgarHit, ...]
    ciks: frozenset[str]
    #: Every query URL this search issued, in order. A MISS cites the first of them: when
    #: this feed's silence resolves a slot ABSENT, the query *is* the source (Functional §4).
    urls: tuple[str, ...] = ()

    @property
    def cited_url(self) -> str | None:
        return self.urls[0] if self.urls else None

    @property
    def ambiguous(self) -> bool:
        """Two distinct reporting owners answering to one name resolve nothing (F3.12).

        Not a halt — EDGAR is one connector among several and the household is not parked
        for having a common name — but not a finding either, in either direction.
        """
        return len(self.ciks) > 1


# --------------------------------------------------------------------------------------
# The connector
# --------------------------------------------------------------------------------------


@dataclass
class EdgarConnector:
    """SEC EDGAR, as an :class:`~mip_contracts.connectors.EnrichmentConnector`.

    ``completeness = "complete"`` is a statement about EDGAR's *coverage class* and nothing
    wider: everyone required to file has filed, or is in violation of federal law. Config
    may retract that authority (``feed_completeness``, downgrade-only); it can never widen
    it, and neither can this class at runtime — the declaration is a constant, checked by
    the conformance suite.
    """

    transport: EdgarTransport | None = None

    tier: str = "public"
    cost_per_call: float = 0.0
    license_confirmed: bool = True
    completeness: str = "complete"
    source_id: str = "sec_edgar"
    provides: tuple[str, ...] = (SLOT_EXEC, SLOT_LIQUIDITY)
    client_claims = {
        SLOT_EXEC: "A public-company filing records an executive or founder role.",
        SLOT_LIQUIDITY: "A public-company filing records a liquidity event.",
    }
    ttl_class: TTLClass = TTLClass.identity

    def __post_init__(self) -> None:
        if self.transport is None:
            # Constructed, not connected: the composition root builds every configured
            # connector at start-up and must not touch the network to do it.
            self.transport = HttpxEdgarTransport()

    # -- the seam ------------------------------------------------------------------------

    def fetch(self, record: CanonicalRecord, fields: set[str]) -> dict[str, FieldResult]:
        wanted = {name for name in fields if name in self.provides}
        if not wanted:
            return {}

        names = checkable_names(record)
        if not names:
            raise ConnectorUnavailable(
                "no checkable person name on the record; EDGAR search by name could not "
                "be performed (this is not a finding about the household)"
            )

        answers: dict[str, FieldResult] = {}
        insider = self._search_all(names, INSIDER_FORMS)

        if SLOT_EXEC in wanted:
            answer = self._exec_answer(record, insider)
            if answer is not None:
                answers[SLOT_EXEC] = answer

        if SLOT_LIQUIDITY in wanted:
            answer = self._liquidity_answer(names, insider)
            if answer is not None:
                answers[SLOT_LIQUIDITY] = answer

        return answers

    # -- searches ------------------------------------------------------------------------

    def _search(self, name: CheckableName, forms: str) -> tuple[tuple[EdgarHit, ...], str]:
        """Run one search; return its hits **and the URL that produced them**."""
        params = search_params(name.query, forms)
        payload = self.transport.get_json(EFTS_SEARCH_URL, params)  # type: ignore[union-attr]
        return parse_hits(payload), query_url(params)

    def _search_all(self, names: Sequence[CheckableName], forms: str) -> NameSearch:
        """Search every checkable name and pool the reporting-owner matches.

        A transport failure propagates: :class:`ConnectorUnavailable` from any one call
        takes this connector's fields down for this pass (F3.7) rather than letting a
        partial search masquerade as a complete one — which, for a source whose silence
        can resolve ABSENT, would be the single most dangerous shortcut in the package.
        """
        matched: list[EdgarHit] = []
        ciks: set[str] = set()
        urls: list[str] = []
        for name in names:
            hits, url = self._search(name, forms)
            urls.append(url)
            for hit in hits:
                owners = owner_matches(hit, name)
                if owners:
                    matched.append(hit)
                    ciks.update(owners)
        return NameSearch(hits=tuple(matched), ciks=frozenset(ciks), urls=tuple(urls))

    # -- answers -------------------------------------------------------------------------

    def _exec_answer(self, record: CanonicalRecord, insider: NameSearch) -> FieldResult | None:
        if insider.ambiguous:
            return None  # UNKNOWN: two people, one name — nothing is established
        if insider.hits:
            latest = insider.hits[-1]
            issuers = sorted({hit.issuer for hit in insider.hits if hit.issuer})
            forms = sorted({hit.form for hit in insider.hits if hit.form})
            return Found(
                value={
                    "role": "section_16_insider",
                    "detail": ("officer, director or ten-percent owner reporting under Section 16"),
                    "issuers": issuers,
                    "forms": forms,
                    "filings": len(insider.hits),
                    "latest_filing_date": latest.filed.isoformat(),
                    "accession": latest.accession,
                    "url": latest.url,
                },
                source=latest.url,
                as_of=datetime.combine(latest.filed, datetime.min.time(), tzinfo=UTC),
                confidence=0.9,
            )
        if presence_likely(record):
            # Checked a complete source where presence was likely and they are not there:
            # ABSENT (Functional §4). The service writes the negative evidence with its
            # provenance; this connector says what came back empty, and which query did.
            return Miss(
                reason="no_section_16_filings_on_a_checked_name",
                checked_url=insider.cited_url,
                presence_likely=True,
            )
        return None  # UNKNOWN: EDGAR covers a narrow class and says nothing about the rest

    def _liquidity_answer(
        self, names: Sequence[CheckableName], insider: NameSearch
    ) -> FieldResult | None:
        sales = self._search_all(names, LIQUIDITY_FORMS)
        if sales.ambiguous:
            return None
        if sales.hits:
            latest = sales.hits[-1]
            return Found(
                value={
                    "event": "affiliate_sale_notice",
                    "detail": "Form 144 notice of proposed sale of restricted securities",
                    "issuer": latest.issuer,
                    "form": latest.form or "144",
                    "notices": len(sales.hits),
                    "latest_filing_date": latest.filed.isoformat(),
                    "accession": latest.accession,
                    "url": latest.url,
                },
                source=latest.url,
                as_of=datetime.combine(latest.filed, datetime.min.time(), tzinfo=UTC),
                confidence=0.8,
            )
        if insider.hits and not insider.ambiguous:
            # An established Section 16 insider *is* the population Form 144 covers, so an
            # empty 144 search on that person is a real negative: no reported affiliate
            # sale on file. For everyone else the same silence means nothing.
            return Miss(
                reason="no_form_144_notices_for_an_established_insider",
                checked_url=sales.cited_url,
                presence_likely=True,
            )
        return None


__all__ = [
    "EFTS_SEARCH_URL",
    "INSIDER_FORMS",
    "LIQUIDITY_FORMS",
    "PUBLIC_COMPANY_ATTRIBUTES",
    "SLOT_EXEC",
    "SLOT_LIQUIDITY",
    "CassetteEdgarTransport",
    "CheckableName",
    "EdgarConnector",
    "EdgarHit",
    "EdgarTransport",
    "HttpxEdgarTransport",
    "NameSearch",
    "cassette_name",
    "checkable_names",
    "name_tokens",
    "owner_matches",
    "parse_hits",
    "presence_likely",
    "query_url",
    "search_params",
]
