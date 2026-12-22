"""Vault-first deed + parcel write pipeline for the territorial Find inlet.

The staging row, the deed fact and the household geo anchor all carry the property's
street address as the source states it, beside the join-key hashes that entity resolution
joins on (ADR-0029, issue #589). The deed feed supplies the situs street; the assessment
roll supplies a fallback situs line and the tax-mailing address. Rows landed before
migration 0011 carry no address until :func:`backfill_addresses` re-parses their vaulted
payloads.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Protocol

from mip_contracts.config import TerritorialConfig
from mip_contracts.domain import NewFact, Person
from mip_contracts.enums import DateStatus, PersonKind, ResolvedBy, SlotState, SourceKind
from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.ids import DeedId, FactId, HouseholdId, PersonId
from mip_contracts.ingest import DateRange, IngestReport, TerritorialDeedRecord

from ..identity import IdentityResolutionStore, resolve_person, territorial_deed_source_ref
from .deeds import DeedFeedAdapter, salesweb_rows, street_address
from .parcel import PARCEL_BATCH_SIZE, ParcelFeedAdapter


class TerritorialStore(IdentityResolutionStore, Protocol):
    inventory: Sequence[Any]

    def snapshot(self, household: HouseholdId, as_of: datetime | None = None) -> Any: ...

    def create_household(
        self,
        household: HouseholdId,
        label: str,
        *,
        people: list[Person] | None = None,
        applicable: set[str] | None = None,
        municipality: str | None = None,
        geo_anchors: dict[str, Any] | None = None,
    ) -> HouseholdId: ...

    def update_household_geo(
        self, household: HouseholdId, *, municipality: str, geo_anchors: dict[str, object]
    ) -> None: ...

    def append(self, fact: NewFact) -> FactId: ...

    def facts_for(self, household: HouseholdId, as_of: datetime | None = None) -> list[Any]: ...

    def resolve(
        self,
        household: HouseholdId,
        slot: str,
        state: SlotState,
        fact_ref: FactId | None,
        resolved_by: ResolvedBy,
    ) -> None: ...

    def correct(self, household: HouseholdId, slot: str, *, reason: str) -> None: ...

    def write_territorial_deed(self, record: TerritorialDeedRecord) -> DeedId: ...

    def read_territorial_deeds(
        self, since: datetime | None = None
    ) -> list[TerritorialDeedRecord]: ...

    def link_fact_source_refs(self, fact_id: FactId, refs: list[Any]) -> None: ...


class TerritorialIngest:
    """One monthly area pull and canonical write pass."""

    def __init__(
        self,
        *,
        deeds: DeedFeedAdapter,
        parcel_factory: Callable[[Sequence[str]], ParcelFeedAdapter],
        config: TerritorialConfig,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.deeds = deeds
        self.parcel_factory = parcel_factory
        self.config = config
        self._now = now or (lambda: datetime.now(tz=UTC))

    def run(self, store: TerritorialStore, window: DateRange) -> IngestReport:
        deed_batch = self.deeds.pull(window)
        parsed = self.deeds.parse(deed_batch)

        kept = list(parsed)

        parcel_refs = sorted({row.body["parcel_ref"] for row in kept if row.body.get("parcel_ref")})
        parcels = {}
        for start in range(0, len(parcel_refs), PARCEL_BATCH_SIZE):
            parcel_adapter = self.parcel_factory(parcel_refs[start : start + PARCEL_BATCH_SIZE])
            parcel_batch = parcel_adapter.pull(window)
            parcels.update(
                {row.body["parcel_ref"]: row for row in parcel_adapter.parse(parcel_batch)}
            )

        existing = {row.deed_id: row for row in store.read_territorial_deeds()}
        entity_count = 0
        for row in kept:
            body = row.body
            deed_id = _deed_id(row.source_id, row.external_ref)
            parcel = parcels.get(body.get("parcel_ref"))
            if body["grantee_kind"] == "entity":
                entity_count += 1
                record = _record(
                    deed_id,
                    row.source_id,
                    body,
                    parcel.body if parcel else {},
                    ingested_at=self._now(),
                )
                store.write_territorial_deed(record)
                continue

            anchor = _geo_anchor(body, parcel.body if parcel else {})
            observed_at = self._now()
            source_ref = territorial_deed_source_ref(
                instrument_id=body["instrument_ref"],
                name=body["grantee_name"],
                municipality=body["municipality"],
                observed_at=observed_at,
            )
            identity = resolve_person(
                store,
                ref=source_ref,
                full_name=body["grantee_name"],
                municipality=body["municipality"],
                age_band="unknown",
                spouse_name=None,
                kind=PersonKind.candidate,
                label=f"{body['grantee_name']} Household",
                applicable={spec.slot_name for spec in store.inventory},
            )
            household = identity.household_id
            person = identity.person_id
            store.update_household_geo(
                household, municipality=body["municipality"], geo_anchors=anchor
            )

            prior = existing.get(deed_id)
            parcel_body = parcel.body if parcel else {}
            deed_fact_body = {
                "instrument_ref": body["instrument_ref"],
                "grantee_kind": "person",
                "consideration_band": body["consideration_band"],
                "municipality": body["municipality"],
                # The street as the deed states it, so the dossier's territorial line can
                # name the property (ADR-0029); the hash beside it is the join key.
                "property_address": _property_address(body, parcel_body),
                "parcel_ref": body.get("parcel_ref"),
                "property_address_hash": parcel_body.get("property_address_hash"),
            }
            if prior is not None and _same_person_deed(prior, body, parcel):
                fact_ref = prior.fact_ref
                assert fact_ref is not None
            else:
                fact_ref = store.append(
                    NewFact(
                        person_id=person,
                        household_id=household,
                        category=f"territorial_deed:{deed_id}",
                        body=deed_fact_body,
                        source_kind=SourceKind.enrichment,
                        source_ref=f"{row.source_id}:{body['instrument_ref']}",
                        # ASSUMPTION(Phase 4.1): a recorded deed is strong public-record
                        # evidence, but receives 0.90 rather than certainty because party
                        # name classification has not yet passed entity resolution.
                        confidence=0.9,
                        source_date=_date(body.get("recorded_on")),
                        date_status=(
                            DateStatus.dated
                            if _date(body.get("recorded_on"))
                            else DateStatus.undated
                        ),
                        created_by="ingest",
                    )
                )
                store.link_fact_source_refs(fact_ref, [source_ref])

            record = _record(
                deed_id,
                row.source_id,
                body,
                parcel.body if parcel else {},
                household=household,
                person=person,
                fact_ref=fact_ref,
                ingested_at=self._now(),
            )
            store.write_territorial_deed(record)
            self._write_second_home(store, household, person, parcel)

        total_raw = deed_batch.row_count
        return IngestReport(
            rows=len(kept),
            entity_grantees=entity_count,
            ignored=max(0, total_raw - len(parsed)),
            fill_rates={
                "parcel_ref": _fill(kept, "parcel_ref"),
                "parcel_match": (
                    sum(1 for row in kept if row.body.get("parcel_ref") in parcels) / len(kept)
                    if kept
                    else 0.0
                ),
            },
        )

    def _write_second_home(
        self, store: TerritorialStore, household: HouseholdId, person: PersonId, parcel: Any
    ) -> None:
        if parcel is None:
            return
        current = store.snapshot(household).slot("second_home_owner")
        if not parcel.body.get("second_home"):
            if current.state is not SlotState.UNKNOWN:
                # ASSUMPTION(Phase 4.1): an updated assessor row whose addresses now match
                # retracts the prior derived signal to UNKNOWN; it does not establish
                # ABSENT beyond this parcel's coverage.
                store.correct(
                    household,
                    "second_home_owner",
                    reason="parcel mailing/property addresses no longer differ",
                )
            return
        body = {
            "second_home": True,
            "basis": "tax_mailing_address_differs_from_property_address",
            "parcel_ref": parcel.body["parcel_ref"],
            "property_address": parcel.body.get("property_address"),
            "tax_mailing_address": parcel.body.get("tax_mailing_address"),
            "property_address_hash": parcel.body.get("property_address_hash"),
            "tax_mailing_address_hash": parcel.body.get("tax_mailing_address_hash"),
            "municipality": parcel.body.get("municipality"),
        }
        live = next(
            (
                fact
                for fact in store.facts_for(household)
                if fact.category == "second_home_owner" and fact.body == body
            ),
            None,
        )
        if live is not None and current.state is SlotState.CONFIRMED:
            return
        if current.state is not SlotState.UNKNOWN:
            store.correct(
                household,
                "second_home_owner",
                reason="new parcel row supersedes prior second-home derivation",
            )
        fact_ref = store.append(
            NewFact(
                person_id=person,
                household_id=household,
                category="second_home_owner",
                body=body,
                source_kind=SourceKind.enrichment,
                source_ref=f"nys_parcel_area:{parcel.body['parcel_ref']}",
                # ASSUMPTION(Phase 4.1): a direct assessor mismatch is high-confidence
                # evidence for this parcel, not certainty about the whole household.
                confidence=0.9,
                source_date=parcel.observed_at.date() if parcel.observed_at else None,
                date_status=DateStatus.dated if parcel.observed_at else DateStatus.undated,
                created_by="ingest",
            )
        )
        store.resolve(
            household,
            "second_home_owner",
            SlotState.CONFIRMED,
            fact_ref,
            ResolvedBy.deterministic,
        )


def _deed_id(source_id: str, external_ref: str) -> DeedId:
    digest = hashlib.sha256(f"{source_id}|{external_ref}".encode()).hexdigest()[:20]
    return DeedId(f"deed-{digest}")


def _record(
    deed_id: DeedId,
    source_id: str,
    body: dict[str, Any],
    parcel: dict[str, Any],
    *,
    household: HouseholdId | None = None,
    person: PersonId | None = None,
    fact_ref: FactId | None = None,
    ingested_at: datetime,
) -> TerritorialDeedRecord:
    """The staging row: the deed's own street first, the roll's situs line as fallback,
    and the roll's tax-mailing address, each beside its join-key hash."""
    return TerritorialDeedRecord(
        deed_id=deed_id,
        source_id=source_id,
        instrument_ref=body["instrument_ref"],
        grantee_name=body["grantee_name"],
        grantee_kind=body["grantee_kind"],
        household_id=household,
        person_id=person,
        fact_ref=fact_ref,
        consideration_band=body["consideration_band"],
        municipality=body["municipality"],
        recorded_on=_date(body.get("recorded_on")),
        parcel_ref=body.get("parcel_ref"),
        property_address=_property_address(body, parcel),
        tax_mailing_address=parcel.get("tax_mailing_address"),
        property_address_hash=parcel.get("property_address_hash"),
        tax_mailing_address_hash=parcel.get("tax_mailing_address_hash"),
        vault_path=body["vault_path"],
        ingested_at=ingested_at,
    )


def _property_address(body: Mapping[str, Any], parcel: Mapping[str, Any]) -> str | None:
    """The deed's street line, or the assessment roll's situs line when the deed had none."""
    return body.get("property_address") or parcel.get("property_address") or None


def _geo_anchor(body: dict[str, Any], parcel: dict[str, Any]) -> dict[str, object]:
    # ASSUMPTION(Phase 4.1): geo_anchors has no registered key vocabulary yet. A namespaced
    # object prevents collisions and lets later index builders consume the whole anchor.
    return {
        "territorial_property": {
            "municipality": body["municipality"],
            "property_address": _property_address(body, parcel),
            "latitude": parcel.get("latitude"),
            "longitude": parcel.get("longitude"),
            "address_hash": parcel.get("property_address_hash"),
            "parcel_ref": body.get("parcel_ref"),
        }
    }


def _same_person_deed(prior: TerritorialDeedRecord, body: dict[str, Any], parcel: Any) -> bool:
    """Same deed as last time, judged on the join-key hash rather than the plaintext.

    Hash-based on purpose: a backfilled row and a freshly parsed one carry the same hash
    whether or not the plaintext was present when the prior fact was appended, so a
    re-ingest after :func:`backfill_addresses` reuses the fact instead of duplicating it.
    """
    return (
        prior.grantee_kind == "person"
        and prior.grantee_name == body["grantee_name"]
        and prior.consideration_band == body["consideration_band"]
        and prior.municipality == body["municipality"]
        and prior.parcel_ref == body.get("parcel_ref")
        and prior.property_address_hash
        == ((parcel.body if parcel else {}).get("property_address_hash"))
    )


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(str(value)) if value else None
    except ValueError:
        return None


def _fill(rows: Sequence[Any], key: str) -> float:
    return (
        sum(1 for row in rows if row.body.get(key) not in (None, "")) / len(rows) if rows else 0.0
    )


# --------------------------------------------------------------------------------------
# One-off operator backfill for rows ingested before migration 0011 (ADR-0029)
# --------------------------------------------------------------------------------------


#: Retention replaces a purged artifact's path with this prefix (see the store's
#: ``apply_vault_retention``); there is no raw payload left to re-parse behind it.
TOMBSTONE_PREFIX = "deleted://"


class AddressBackfillStore(Protocol):
    def write_territorial_deed(self, record: TerritorialDeedRecord) -> DeedId: ...

    def read_territorial_deeds(
        self, since: datetime | None = None
    ) -> list[TerritorialDeedRecord]: ...


class VaultReader(Protocol):
    def read(self, path: str) -> bytes: ...


@dataclass(frozen=True)
class AddressBackfillReport:
    """What one ``mip backfill-addresses`` pass did, as counts.

    ``rows`` is every staging row read; the remaining counts partition it. ``filled`` rows
    were written (or would have been, on a dry run); ``already_filled`` rows carried both
    addresses and were left alone; ``unmatched`` rows had no re-parseable source row —
    the instrument is absent from the vaulted payload, or the artifact is not a SalesWeb
    envelope; ``tombstoned`` rows point at a retention-purged artifact; ``no_address``
    rows matched a source row that itself carries no street. ``parcels_pulled`` is the
    number of assessment-roll rows the optional parcel pull returned.
    """

    rows: int = 0
    filled: int = 0
    already_filled: int = 0
    unmatched: int = 0
    tombstoned: int = 0
    no_address: int = 0
    parcels_pulled: int = 0


def backfill_addresses(
    store: AddressBackfillStore,
    vault: VaultReader,
    *,
    parcel_factory: Callable[[Sequence[str]], ParcelFeedAdapter] | None = None,
    dry_run: bool = False,
    now: Callable[[], datetime] | None = None,
) -> AddressBackfillReport:
    """Fill ``property_address``/``tax_mailing_address`` on existing deed staging rows.

    Rows ingested before migration 0011 were parsed by an inlet that dropped the street
    at parse; the raw SalesWeb payload is still in the vault under the row's
    ``vault_path``. This re-reads that artifact, finds the row whose ``saleTranNmbr`` is
    the staging row's ``instrument_ref``, and derives ``property_address`` exactly as
    :meth:`DeedFeedAdapter.parse` does. With a ``parcel_factory`` the assessment roll is
    pulled in bounded batches for the distinct ``parcel_ref`` values still needing an address, and
    supplies ``tax_mailing_address`` plus a situs fallback.

    Only the staging row is rewritten. Facts are append-only and the pipeline's
    ``_same_person_deed`` check reuses the existing deed fact on a re-ingest, so no fact is
    appended or amended here; the digest's territorial line renders from the staging row
    through the entry detector, which is the surface the pitch needs. A row that already
    carries both addresses is skipped, so the pass is idempotent.
    """
    clock = now or (lambda: datetime.now(tz=UTC))
    rows = store.read_territorial_deeds()
    counts = {
        "rows": len(rows),
        "filled": 0,
        "already_filled": 0,
        "unmatched": 0,
        "tombstoned": 0,
        "no_address": 0,
        "parcels_pulled": 0,
    }

    pending: list[TerritorialDeedRecord] = []
    for row in rows:
        if row.property_address and row.tax_mailing_address:
            counts["already_filled"] += 1
        elif row.vault_path.startswith(TOMBSTONE_PREFIX):
            counts["tombstoned"] += 1
        else:
            pending.append(row)

    parcels: dict[str, Mapping[str, Any]] = {}
    if parcel_factory is not None:
        refs = sorted({row.parcel_ref for row in pending if row.parcel_ref})
        today = clock().date()
        for start in range(0, len(refs), PARCEL_BATCH_SIZE):
            adapter = parcel_factory(refs[start : start + PARCEL_BATCH_SIZE])
            batch = adapter.pull(DateRange(start=today, end=today))
            parcels.update(
                {parsed.body["parcel_ref"]: parsed.body for parsed in adapter.parse(batch)}
            )
        counts["parcels_pulled"] = len(parcels)

    artifacts: dict[str, dict[str, Mapping[str, Any]]] = {}
    for row in pending:
        by_instrument = artifacts.get(row.vault_path)
        if by_instrument is None:
            by_instrument = _vaulted_instruments(vault, row.vault_path)
            artifacts[row.vault_path] = by_instrument
        source = by_instrument.get(row.instrument_ref)
        if source is None:
            counts["unmatched"] += 1
            continue
        parcel = parcels.get(row.parcel_ref or "", {})
        update = {
            "property_address": (
                row.property_address or street_address(source) or parcel.get("property_address")
            ),
            "tax_mailing_address": row.tax_mailing_address or parcel.get("tax_mailing_address"),
        }
        if update == {
            "property_address": row.property_address,
            "tax_mailing_address": row.tax_mailing_address,
        }:
            counts["no_address"] += 1
            continue
        counts["filled"] += 1
        if not dry_run:
            store.write_territorial_deed(row.model_copy(update=update))

    return AddressBackfillReport(**counts)


def _vaulted_instruments(vault: VaultReader, path: str) -> dict[str, Mapping[str, Any]]:
    """The SalesWeb rows in one vault artifact, keyed by transaction number.

    An artifact that is not a SalesWeb envelope (an older clerk-shaped capture, say) has no
    instrument in it by definition, so its rows come back ``unmatched`` rather than
    aborting the whole pass.
    """
    try:
        payload = json.loads(vault.read(path).decode("utf-8"))
        rows = salesweb_rows(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, ConnectorUnavailable):
        return {}
    return {
        instrument: row
        for row in rows
        if (instrument := str(row.get("saleTranNmbr") or "").strip())
    }


__all__ = [
    "TOMBSTONE_PREFIX",
    "AddressBackfillReport",
    "AddressBackfillStore",
    "TerritorialIngest",
    "TerritorialStore",
    "backfill_addresses",
]
