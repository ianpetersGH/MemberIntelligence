"""NYS parcel/assessor area join for qualifying deed parcels (Phase 4.1).

Each parsed row carries the situs and tax-mailing addresses twice: as plaintext
(``property_address``, ``tax_mailing_address``) for the staging row and the rendered
surfaces, and as join-key hashes (``*_address_hash``) that entity resolution joins on
across the DOS, parcel and deed sources (ADR-0029, issue #589). The hash is a join
device, not a privacy device; the plaintext travels beside it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from mip_contracts.address_join import address_join_key
from mip_contracts.address_join import normalize_address as _normalize_address
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.ingest import CanonicalRow, DateRange, RawBatch

from ..vault import Vault
from .transport import JsonTransport, UrllibTransport

NYS_PARCEL_QUERY_URL = (
    "https://gisservices.its.ny.gov/arcgis/rest/services/NYS_Tax_Parcels_Public/MapServer/1/query"
)


# A batch of 100 print keys produces a where-clause URL over 2,500 characters, and the
# parcel roll's ArcGIS host 404s once the request line gets that long (issue #824: the
# ten-year capture 404'd for every month with 95+ sales — 2020-11, 2020-12, 2021-03). At
# 40 keys, even long real-world print keys (16+ characters, quoted and comma-joined) keep
# the request under roughly 1,250 characters — well inside a ~2,000-character margin.
PARCEL_BATCH_SIZE = 40


def normalize_address(*parts: str | None) -> str:
    return _normalize_address(*parts)


def address_hash(*parts: str | None) -> str | None:
    return address_join_key(*parts)


def mailing_address_line(
    street: str | None, city: str | None, state: str | None, zip_code: str | None
) -> str | None:
    """``"MAIL_ADDR, MAIL_CITY, MAIL_STATE MAIL_ZIP"`` with blank parts omitted, or ``None``.

    The roll's mailing address is where the owner's tax bill goes — a Brooklyn apartment
    for an Alderbrook second home — so it is composed as one postal line rather than a street
    alone.
    """
    region = " ".join(part for part in (_text(state), _text(zip_code)) if part)
    parts = [part for part in (_text(street), _text(city), region) if part]
    return ", ".join(parts) or None


class ParcelFeedAdapter:
    source_id = "nys_parcel_area"
    completeness = "unestablished"

    def __init__(
        self,
        *,
        vault: Vault,
        parcel_refs: Sequence[str] = (),
        where: str | None = None,
        page_size: int = 1000,
        transport: JsonTransport | None = None,
        url: str = NYS_PARCEL_QUERY_URL,
        now: Any = None,
    ) -> None:
        if page_size < 1:
            raise ValueError("parcel page size must be positive")
        self.where = where
        self.page_size = page_size
        self.vault = vault
        self.parcel_refs = tuple(sorted(set(parcel_refs)))
        self.transport = transport or UrllibTransport()
        self.url = url
        self._now = now or (lambda: datetime.now(tz=UTC))

    def pull_pages(self, window: DateRange) -> Iterator[RawBatch]:
        """Capture each area-query page, ordered by the layer's unique object ID."""
        offset = 0
        while True:
            batch, more = self._pull_page(window, offset=offset)
            yield batch
            if not more:
                return
            if not batch.row_count:
                raise ConnectorUnavailable("NYS parcel paging made no progress")
            offset += batch.row_count

    def pull(self, window: DateRange) -> RawBatch:
        batch, _ = self._pull_page(window)
        return batch

    def _pull_page(self, window: DateRange, *, offset: int | None = None) -> tuple[RawBatch, bool]:
        escaped = [ref.replace("'", "''") for ref in self.parcel_refs]
        where = (
            "1=0" if not escaped else "PRINT_KEY IN (" + ",".join(f"'{r}'" for r in escaped) + ")"
        )
        # These are ArcGIS wire names, not the human-facing portal labels (Phase 2 PR #28).
        params = {
            "f": "json",
            "where": self.where if self.where is not None else where,
            # LOC_CITY is deliberately absent: the layer does not define it, and ArcGIS
            # rejects the *whole* query with a bare "Failed to execute query." when any
            # requested field is unknown — so one stale name takes the entire parcel pull
            # down. The situs city is read from MUNI_NAME at parse, which is where the
            # fallback already lived.
            "outFields": (
                "PRINT_KEY,COUNTY_NAME,MUNI_NAME,PRIMARY_OWNER,ROLL_YR,"
                "LOC_STREET,LOC_ZIP,MAIL_ADDR,MAIL_CITY,MAIL_STATE,MAIL_ZIP"
            ),
            "returnGeometry": "true",
            "outSR": "4326",
        }
        if offset is not None:
            params.update(
                resultOffset=str(offset),
                resultRecordCount=str(self.page_size),
                orderByFields="OBJECTID",
            )
        payload = self.transport.get_json(self.url, params)
        if not isinstance(payload, Mapping):
            raise ConnectorUnavailable("NYS parcel area pull returned a non-object body")
        if payload.get("error"):
            raise ConnectorUnavailable(f"NYS parcel area pull error: {payload['error']}")
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        vault_path = self.vault.store(
            encoded,
            source_id=self.source_id,
            filename=f"parcels-{window.start}-{window.end}.json",
            at=self._now(),
        )
        features = payload.get("features") or []
        if not isinstance(features, list):
            raise ConnectorUnavailable("NYS parcel area pull features are not a list")
        batch = RawBatch(
            source_id=self.source_id,
            window=window,
            vault_path=vault_path,
            row_count=len(features),
            payload=features,
        )

        return batch, bool(payload.get("exceededTransferLimit"))

    def parse(self, raw: RawBatch) -> list[CanonicalRow]:
        rows: list[CanonicalRow] = []
        for feature in raw.payload:
            attrs = feature.get("attributes") or {}
            parcel_ref = _text(attrs.get("PRINT_KEY") or attrs.get("SBL"))
            if not parcel_ref:
                continue
            property_parts = (
                _text(attrs.get("LOC_STREET")),
                _text(attrs.get("LOC_CITY") or attrs.get("MUNI_NAME")),
                _text(attrs.get("LOC_ZIP")),
            )
            mailing_parts = (
                _text(attrs.get("MAIL_ADDR")),
                _text(attrs.get("MAIL_CITY")),
                _text(attrs.get("MAIL_STATE")),
                _text(attrs.get("MAIL_ZIP")),
            )
            property_normalized = normalize_address(*property_parts)
            # ASSUMPTION(Phase 4.1): the public roll has MAIL_STATE but no LOC_STATE.
            # Compare equivalent street/city/ZIP shapes so "same address, NY supplied on
            # one side" is not a false second-home signal; retain state in the one-way hash.
            mailing_normalized = normalize_address(
                mailing_parts[0], mailing_parts[1], mailing_parts[3]
            )
            geometry = feature.get("geometry") or {}
            roll_year = _int(attrs.get("ROLL_YR"))
            rows.append(
                CanonicalRow(
                    source_id=self.source_id,
                    source_kind="enrichment",
                    external_ref=parcel_ref,
                    observed_at=(
                        datetime(roll_year, 7, 1, tzinfo=UTC) if roll_year is not None else None
                    ),
                    body={
                        "parcel_ref": parcel_ref,
                        "municipality": _text(attrs.get("MUNI_NAME")),
                        "owner_name": _text(attrs.get("PRIMARY_OWNER")),
                        # Plaintext beside the hash (ADR-0029): the line is what renders,
                        # the hash is what entity resolution joins on.
                        "property_address": property_parts[0] or None,
                        "tax_mailing_address": mailing_address_line(*mailing_parts),
                        "property_address_hash": address_hash(*property_parts),
                        "tax_mailing_address_hash": address_hash(*mailing_parts),
                        "second_home": bool(
                            property_normalized
                            and mailing_normalized
                            and property_normalized != mailing_normalized
                        ),
                        "latitude": _float_or_none(geometry.get("y")),
                        "longitude": _float_or_none(geometry.get("x")),
                        "roll_year": roll_year,
                        "vault_path": raw.vault_path,
                    },
                )
            )
        return rows


def _text(value: Any) -> str:
    return "" if value is None else str(value).strip()


def _int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "NYS_PARCEL_QUERY_URL",
    "ParcelFeedAdapter",
    "address_hash",
    "mailing_address_line",
    "normalize_address",
]
