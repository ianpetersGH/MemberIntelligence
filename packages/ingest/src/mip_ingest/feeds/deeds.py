"""Larkspur County transfer area pull, via NYS ORPTS SalesWeb (Phase 4.1, issue #84).

Unlike the enrichment connector's per-person lookup, this adapter requests every
qualifying transfer in the configured catchment and leaves identity creation to the
territorial pipeline after parsing.

**The source is the state, not the county.** The Larkspur County Clerk's own land records
run on SearchIQS, which is indexed by name only — the Clerk's office does not index by
parcel or address — behind a session portal with per-document fees and no API. An *area*
pull cannot be expressed against it. Every deed filed there is accompanied by an RP-5217
transfer report, which the county forwards to the NYS Office of Real Property Tax
Services, and ORPTS republishes ten years of them through SalesWeb over an open,
unauthenticated JSON API. That is the feed this adapter reads.

What that choice costs, recorded here so it is not rediscovered as a bug:

* **Latency.** A county can take several weeks to transmit a sale. This feed answers
  "does this household own here?" well and "who just arrived?" late. The operator
  accepted that trade for issue #84.
* **One buyer per row.** SalesWeb flattens the RP-5217 buyer to a single first/last name
  pair, so co-purchasing spouses collapse to whichever name the form carried. The clerk's
  index would list both grantees; this feed does not, and no second grantee is invented.
* **Sales only.** These are transfer reports, not the full instrument index: no mortgages
  and no non-sale recordings.

Street numbers and names arrive on every row and travel with it (ADR-0029, issue #589):
``parse`` joins them into ``property_address`` exactly as the source states them, beside
the municipality name and the tax-map parcel id. The municipality stays its own field —
the address line is the street, not a full postal address — and the parcel join key that
entity resolution uses is derived downstream from the assessment roll, not from here.
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from datetime import UTC, date, datetime
from typing import Any

from mip_contracts.config import TerritorialConfig
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.ingest import CanonicalRow, DateRange, RawBatch

from ..vault import Vault
from .transport import JsonPostTransport, UrllibTransport

#: Environment variable naming the SalesWeb API root. Unset everywhere in CI: with no
#: endpoint configured this adapter raises before any socket exists, which is what keeps
#: the suite off the network even if a test forgets its cassette.
ENDPOINT_ENV = "MIP_COUNTY_DEEDS_BASE_URL"

#: The value ``MIP_COUNTY_DEEDS_BASE_URL`` is meant to hold. Named here so the runbook and
#: the operator's environment quote one constant rather than three copies of a URL.
SALESWEB_BASE_URL = "https://pad.tax.ny.gov/api/nimu-pad-sales-web"

#: The search endpoint on the SalesWeb API.
SEARCH_PATH = "/SALESWEBUC/fetchSalesWebData"

#: Rows per request. SalesWeb refuses to return a result set above 20,000 rows at all, and
#: a catchment month is three orders of magnitude below that; this is a paging convenience,
#: not a cap on the answer.
PAGE_SIZE = 500

#: Refuse to page forever if ``fullLength`` and the returned rows ever disagree.
MAX_PAGES = 100

#: SalesWeb's open upper bound for a price range — its own form uses this literal.
PRICE_CEILING = "999999999"


def consideration_band(amount: float) -> str:
    # ASSUMPTION(Phase 4.1): the plan requires a consideration band but does not define
    # boundaries. These coarse, monotone bands preserve the $1m inlet threshold and avoid
    # carrying an exact purchase price into the canonical store.
    if amount >= 5_000_000:
        return "5m_plus"
    if amount >= 2_000_000:
        return "2m_5m"
    if amount >= 1_000_000:
        return "1m_2m"
    if amount >= 500_000:
        return "500k_1m"
    if amount >= 250_000:
        return "250k_500k"
    return "under_250k"


def is_entity_grantee(name: str) -> bool:
    """Conservative lexical classification; resolution itself belongs to Step 4.3."""
    # ASSUMPTION(Phase 4.1): the public feed exposes no typed grantee classification, so
    # whole-token legal-form markers are used. False negatives remain person rows only if
    # the feed explicitly labels them as such; test fixtures pin the common LLC/trust forms.
    tokens = {token.strip(".,'").casefold() for token in name.split()}
    return bool(
        tokens
        & {
            "llc",
            "l.l.c",
            "inc",
            "corp",
            "corporation",
            "company",
            "trust",
            "trustee",
            "estate",
            "holdings",
            "properties",
            "realty",
            "foundation",
            "lp",
            "llp",
        }
    )


def buyer_name(row: Mapping[str, Any]) -> str:
    """The grantee as one string. SalesWeb carries exactly one buyer per transfer."""
    first = str(row.get("buyerFirstName") or "").strip()
    last = str(row.get("buyerLastName") or "").strip()
    return f"{first} {last}".strip()


def street_address(row: Mapping[str, Any]) -> str | None:
    """The situs street line as SalesWeb states it: ``stNmbr`` and ``stName`` joined with
    one space (``"77 Summit Ridge Road"``), or ``None`` when the row carries neither.

    A row with a name but no number (``"COUNTY ROUTE 900C"``) is a real rural address and is
    kept as the name alone. The municipality is not folded in; it stays its own field.
    """
    number = str(row.get("stNmbr") or "").strip()
    name = str(row.get("stName") or "").strip()
    return " ".join(part for part in (number, name) if part) or None


def salesweb_rows(payload: Any) -> list[Mapping[str, Any]]:
    """Every transfer row inside a vaulted SalesWeb artifact.

    ``pull`` vaults the list of page envelopes it received, so a stored artifact is a
    JSON list of ``app.data.oServiceResponse`` payloads; a single envelope is accepted too.
    Each page is unwrapped by :func:`_service_response`, so an envelope that has lost its
    shape raises :class:`ConnectorUnavailable` here exactly as it would on the wire.
    """
    pages = payload if isinstance(payload, list) else [payload]
    rows: list[Mapping[str, Any]] = []
    for page in pages:
        listed = _service_response(page).get("salesWebList") or []
        if not isinstance(listed, list):
            raise ConnectorUnavailable("SalesWeb returned a non-list result set")
        rows.extend(item for item in listed if isinstance(item, Mapping))
    return rows


def buyer_is_entity(row: Mapping[str, Any]) -> bool:
    """Entity-or-person for one SalesWeb row.

    Two signals, and the feed's own is the stronger one: SalesWeb leaves
    ``buyerFirstName`` empty when the buyer is an organisation, so an absent first name is
    a typed classification rather than a guess about spelling. Where a first name is
    present the lexicon decides. A row with neither a first name nor a lexicon hit is
    still treated as an entity, because the conservative direction here is to record the
    row and resolve nothing (I6) rather than mint a household from a partial name.
    """
    if not str(row.get("buyerFirstName") or "").strip():
        return True
    return is_entity_grantee(buyer_name(row))


class DeedFeedAdapter:
    source_id = "county_deeds_area"
    completeness = "unestablished"

    def __init__(
        self,
        *,
        vault: Vault,
        config: TerritorialConfig,
        transport: JsonPostTransport | None = None,
        base_url: str | None = None,
        now: Any = None,
    ) -> None:
        self.vault = vault
        self.config = config
        self.transport = transport
        self.base_url = base_url
        self._now = now or (lambda: datetime.now(tz=UTC))

    # -- the seam -------------------------------------------------------------------------

    def _resolved_base_url(self) -> str:
        return (self.base_url or os.environ.get(ENDPOINT_ENV, "")).rstrip("/")

    def _transport(self) -> JsonPostTransport:
        if self.transport is not None:
            return self.transport
        if not self._resolved_base_url():
            raise ConnectorUnavailable(
                f"no transfer endpoint configured (set {ENDPOINT_ENV}={SALESWEB_BASE_URL})"
            )
        self.transport = UrllibTransport()
        return self.transport

    def search_body(self, window: DateRange, *, offset: int) -> dict[str, Any]:
        """One SalesWeb request, built from operator policy alone.

        The wire names here are SalesWeb's, read off the live application: ``munis`` takes
        SWIS codes, and every other filter arrives as a ``criterias`` entry keyed by
        ``fieldName``. Keeping the shape behind this one method is what confines a vendor
        change to a single request-line test.
        """
        return {
            "data": {
                "counties": [],
                "munis": list(self.config.catchment_swis_codes),
                "schools": [],
                "criterias": [
                    {
                        "fieldName": "saleDateRange",
                        "saleFromDt": window.start.isoformat(),
                        "saleToDt": window.end.isoformat(),
                    },
                    {
                        "fieldName": "salePriceRange",
                        "rangeFrom": str(self.config.min_consideration_usd),
                        "rangeTo": PRICE_CEILING,
                    },
                ],
                "sortBy": [],
                "offset": offset,
                "limit": PAGE_SIZE,
            }
        }

    def pull(self, window: DateRange) -> RawBatch:
        transport = self._transport()
        url = f"{self._resolved_base_url()}{SEARCH_PATH}"

        rows: list[Any] = []
        pages: list[Any] = []
        expected: int | None = None
        for _ in range(MAX_PAGES):
            payload = transport.post_json(url, self.search_body(window, offset=len(rows)))
            service = _service_response(payload)
            page = service.get("salesWebList") or []
            if not isinstance(page, list):
                raise ConnectorUnavailable("SalesWeb returned a non-list result set")
            pages.append(payload)
            rows.extend(page)
            if expected is None:
                expected = _as_int(service.get("fullLength"))
            # No rows on a page means the feed has nothing further to give, whatever
            # fullLength claimed; stopping here is what prevents an infinite pull.
            if not page or expected is None or len(rows) >= expected:
                break

        encoded = json.dumps(pages, sort_keys=True).encode("utf-8")
        vault_path = self.vault.store(
            encoded,
            source_id=self.source_id,
            filename=f"salesweb-{window.start}-{window.end}.json",
            at=self._now(),
        )
        return RawBatch(
            source_id=self.source_id,
            window=window,
            vault_path=vault_path,
            row_count=len(rows),
            payload=rows,
        )

    # -- the narrowing --------------------------------------------------------------------

    def parse(self, raw: RawBatch) -> list[CanonicalRow]:
        """One SalesWeb transfer → at most one canonical row.

        At most *one*, not one per grantee: this feed carries a single buyer. Everything
        narrowing happens here — the sale price is banded and the SWIS code becomes a
        municipality name the catchment can vouch for. The street line is *not* narrowed:
        ``property_address`` carries it as the source states it (ADR-0029), so the staging
        row, the deed fact and the dossier's territorial line can all name the property.
        """
        canonical: list[CanonicalRow] = []
        for item in raw.payload:
            if not isinstance(item, Mapping):
                continue
            # An unrecognised SWIS code is a transfer outside the declared catchment. The
            # server-side muni filter should already have excluded it; re-checking here
            # means a widened query can never silently import a neighbouring town.
            municipality = self.config.municipality_for(str(item.get("swisCd") or "").strip())
            if municipality is None:
                continue

            consideration = _as_float(item.get("salePriceAmt"))
            if consideration is None or consideration < self.config.min_consideration_usd:
                continue

            instrument = str(item.get("saleTranNmbr") or "").strip()
            if not instrument:
                continue

            name = buyer_name(item)
            if not name:
                continue

            recorded = _sale_date(item.get("saleDt"))
            canonical.append(
                CanonicalRow(
                    source_id=self.source_id,
                    source_kind="enrichment",
                    # SalesWeb's transaction number is unique per transfer and stable
                    # across pulls, so no positional discriminator is needed — the reason
                    # the old "{instrument}#{index}" ref is gone with the grantee list.
                    external_ref=instrument,
                    observed_at=(
                        datetime.combine(recorded, datetime.min.time(), tzinfo=UTC)
                        if recorded
                        else None
                    ),
                    body={
                        "instrument_ref": instrument,
                        "grantee_name": name,
                        "grantee_kind": "entity" if buyer_is_entity(item) else "person",
                        # The dollar figure stops here: only the band travels (AC 2.2).
                        "consideration_band": consideration_band(consideration),
                        "municipality": municipality,
                        "property_address": street_address(item),
                        "recorded_on": recorded.isoformat() if recorded else None,
                        "parcel_ref": str(item.get("printKey") or "").strip() or None,
                        "vault_path": raw.vault_path,
                    },
                )
            )
        return canonical


def _service_response(payload: Any) -> Mapping[str, Any]:
    """Unwrap SalesWeb's ``app.data.oServiceResponse`` envelope, or call it an outage.

    Every level is required to be *present*, not merely defaultable: a body that has lost
    its envelope is a feed that did not answer, and defaulting the missing level to ``{}``
    would turn that into a clean empty result set — the exact silence F3.7 forbids
    manufacturing.
    """
    node: Any = payload
    for key in ("app", "data", "oServiceResponse"):
        if not isinstance(node, Mapping) or key not in node:
            raise ConnectorUnavailable(f"SalesWeb response carried no {key}")
        node = node[key]
    if not isinstance(node, Mapping):
        raise ConnectorUnavailable("SalesWeb oServiceResponse is not an object")
    service: Mapping[str, Any] = node
    status = str(service.get("status") or "").upper()
    if status and status != "SUCCESS":
        # A declared failure is an outage, never an empty result set (F3.7).
        raise ConnectorUnavailable(f"SalesWeb reported status {status}")
    return service


def _as_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _sale_date(value: Any) -> date | None:
    """``"2024-09-24T04:00:00Z[UTC]"`` → ``date(2024, 9, 24)``.

    SalesWeb appends a Joda-style ``[UTC]`` region suffix that ``fromisoformat`` will not
    accept, so it is trimmed. The instant itself is the sale's New York midnight expressed
    in UTC (04:00 in EDT, 05:00 in EST), which means the UTC calendar date already *is* the
    recorded sale date — no zone conversion is needed to read the day off it.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("]") and "[" in text:
        text = text[: text.rindex("[")]
    text = text.replace("Z", "+00:00")
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            return None


__all__ = [
    "DeedFeedAdapter",
    "ENDPOINT_ENV",
    "MAX_PAGES",
    "PAGE_SIZE",
    "SALESWEB_BASE_URL",
    "SEARCH_PATH",
    "buyer_is_entity",
    "buyer_name",
    "consideration_band",
    "is_entity_grantee",
    "salesweb_rows",
    "street_address",
]
