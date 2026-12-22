"""``backfill_addresses``: restoring street addresses on pre-0011 deed rows (ADR-0029).

Rows landed before migration 0011 were parsed by an inlet that dropped the street; the raw
SalesWeb payload is still in the vault. Each test runs the real pipeline once to land rows
with addresses, blanks the addresses on the stored rows to simulate the pre-0011 state, and
then asserts what one backfill pass does to them.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_territorial_feeds import NOW, STREET, FeedTransport, _deed, _parcel, _run

from mip_contracts.ingest import TerritorialDeedRecord
from mip_contracts.testing import InMemoryStore
from mip_ingest.feeds import AddressBackfillReport, ParcelFeedAdapter, backfill_addresses
from mip_ingest.feeds.territorial import TOMBSTONE_PREFIX
from mip_ingest.vault import Vault

MAILING = "10 East 71st Street, New York, NY 10021"


def _blank(store: InMemoryStore) -> None:
    """Turn every stored row into what a pre-0011 ingest would have written."""
    for deed_id, row in list(store.territorial_deeds.items()):
        store.territorial_deeds[deed_id] = row.model_copy(
            update={"property_address": None, "tax_mailing_address": None}
        )


def _landed(
    tmp_path: Path,
    *,
    deeds: list[dict[str, Any]] | None = None,
    parcels: list[dict[str, Any]] | None = None,
) -> tuple[InMemoryStore, Vault, Any]:
    deeds = [_deed()] if deeds is None else deeds
    parcels = [_parcel(mailing="10 East 71st Street")] if parcels is None else parcels
    store, _, transport = _run(tmp_path, deeds=deeds, parcels=parcels)
    _blank(store)
    for row in store.territorial_deeds.values():
        assert row.property_address is None and row.tax_mailing_address is None
    return store, Vault(tmp_path / "vault"), transport


def _parcel_factory(vault: Vault, transport: Any) -> Any:
    return lambda refs: ParcelFeedAdapter(
        vault=vault, parcel_refs=refs, transport=transport, now=lambda: NOW
    )


def _rows(store: InMemoryStore) -> list[TerritorialDeedRecord]:
    return list(store.territorial_deeds.values())


def test_the_street_comes_back_from_the_vaulted_payload(tmp_path: Path) -> None:
    store, vault, _ = _landed(tmp_path)

    report = backfill_addresses(store, vault)

    assert report == AddressBackfillReport(rows=1, filled=1)
    [row] = _rows(store)
    assert row.property_address == STREET
    assert row.tax_mailing_address is None, "the mailing line needs the parcel roll"
    assert row.property_address_hash, "the join-key hash is untouched"


def test_with_parcels_the_mailing_address_comes_back_too(tmp_path: Path) -> None:
    store, vault, transport = _landed(tmp_path)

    report = backfill_addresses(store, vault, parcel_factory=_parcel_factory(vault, transport))

    assert report == AddressBackfillReport(rows=1, filled=1, parcels_pulled=1)
    [row] = _rows(store)
    assert (row.property_address, row.tax_mailing_address) == (STREET, MAILING)


def test_a_dry_run_reports_the_fill_and_writes_nothing(tmp_path: Path) -> None:
    store, vault, transport = _landed(tmp_path)
    before = {deed_id: row.model_dump() for deed_id, row in store.territorial_deeds.items()}

    report = backfill_addresses(
        store, vault, parcel_factory=_parcel_factory(vault, transport), dry_run=True
    )

    assert report.filled == 1
    assert {deed_id: row.model_dump() for deed_id, row in store.territorial_deeds.items()} == before


def test_a_second_pass_finds_every_row_already_filled(tmp_path: Path) -> None:
    store, vault, transport = _landed(tmp_path)
    factory = _parcel_factory(vault, transport)
    backfill_addresses(store, vault, parcel_factory=factory)

    report = backfill_addresses(store, vault, parcel_factory=factory)

    assert report == AddressBackfillReport(rows=1, already_filled=1)


def test_a_row_with_only_the_street_is_still_pending_until_the_roll_supplies_the_rest(
    tmp_path: Path,
) -> None:
    """Without the parcel roll a pass fills the street alone; with it the same row is
    pending again — ``already_filled`` means both lines, not one."""
    store, vault, transport = _landed(tmp_path)
    backfill_addresses(store, vault)

    report = backfill_addresses(store, vault, parcel_factory=_parcel_factory(vault, transport))

    assert report == AddressBackfillReport(rows=1, filled=1, parcels_pulled=1)
    assert _rows(store)[0].tax_mailing_address == MAILING


def test_a_retention_tombstoned_row_is_skipped_and_counted(tmp_path: Path) -> None:
    store, vault, _ = _landed(tmp_path)
    [(deed_id, row)] = store.territorial_deeds.items()
    store.territorial_deeds[deed_id] = row.model_copy(
        update={"vault_path": f"{TOMBSTONE_PREFIX}retention/territorial_deed/{deed_id}"}
    )

    report = backfill_addresses(store, vault)

    assert report == AddressBackfillReport(rows=1, tombstoned=1)
    assert _rows(store)[0].property_address is None


def test_an_instrument_missing_from_the_payload_is_unmatched(tmp_path: Path) -> None:
    store, vault, _ = _landed(tmp_path)
    [(deed_id, row)] = store.territorial_deeds.items()
    store.territorial_deeds[deed_id] = row.model_copy(update={"instrument_ref": "9999999999"})

    report = backfill_addresses(store, vault)

    assert report == AddressBackfillReport(rows=1, unmatched=1)
    assert _rows(store)[0].property_address is None


def test_a_source_row_with_no_street_is_counted_rather_than_written(tmp_path: Path) -> None:
    bare = _deed()
    bare["stNmbr"], bare["stName"] = "", ""
    store, vault, _ = _landed(tmp_path, deeds=[bare])

    report = backfill_addresses(store, vault)

    assert report == AddressBackfillReport(rows=1, no_address=1)


def test_a_parcel_situs_line_fills_a_deed_that_carried_no_street(tmp_path: Path) -> None:
    bare = _deed()
    bare["stNmbr"], bare["stName"] = "", ""
    store, vault, transport = _landed(tmp_path, deeds=[bare])

    report = backfill_addresses(store, vault, parcel_factory=_parcel_factory(vault, transport))

    assert report.filled == 1
    [row] = _rows(store)
    assert (row.property_address, row.tax_mailing_address) == (STREET, MAILING)


def test_the_parcel_roll_is_pulled_once_for_the_distinct_pending_parcels(tmp_path: Path) -> None:
    deeds = [
        _deed(transaction="2050516040", parcel="P-1"),
        _deed(transaction="2050516041", parcel="P-1", first="Jo", last="Sample"),
    ]
    store, vault, transport = _landed(tmp_path, deeds=deeds)
    calls_before = len(transport.calls)
    pulled: list[list[str]] = []

    def factory(refs: Any) -> ParcelFeedAdapter:
        pulled.append(list(refs))
        return ParcelFeedAdapter(
            vault=vault, parcel_refs=refs, transport=transport, now=lambda: NOW
        )

    report = backfill_addresses(store, vault, parcel_factory=factory)

    assert pulled == [["P-1"]]
    assert len(transport.calls) == calls_before + 1
    assert report == AddressBackfillReport(rows=2, filled=2, parcels_pulled=1)
    assert all(row.tax_mailing_address == MAILING for row in _rows(store))


def test_entity_grantee_rows_are_backfilled_like_person_rows(tmp_path: Path) -> None:
    store, vault, _ = _landed(tmp_path, deeds=[_deed(first="", last="Hemlock Holdings LLC")])

    report = backfill_addresses(store, vault)

    assert report.filled == 1
    [row] = _rows(store)
    assert row.grantee_kind == "entity" and row.property_address == STREET


def test_the_backfill_appends_no_fact_and_leaves_the_binding_alone(tmp_path: Path) -> None:
    store, vault, transport = _landed(tmp_path)
    facts_before = dict(store.facts)
    [row_before] = _rows(store)

    backfill_addresses(store, vault, parcel_factory=_parcel_factory(vault, transport))

    assert dict(store.facts) == facts_before
    [row_after] = _rows(store)
    assert (row_after.household_id, row_after.person_id, row_after.fact_ref) == (
        row_before.household_id,
        row_before.person_id,
        row_before.fact_ref,
    )


def test_an_artifact_that_is_not_a_salesweb_envelope_leaves_its_rows_unmatched(
    tmp_path: Path,
) -> None:
    store, vault, _ = _landed(tmp_path)
    odd = vault.store(
        b'{"results": []}', source_id="county_deeds_area", filename="clerk.json", at=NOW
    )
    [(deed_id, row)] = store.territorial_deeds.items()
    store.territorial_deeds[deed_id] = row.model_copy(update={"vault_path": odd})

    report = backfill_addresses(store, vault)

    assert report == AddressBackfillReport(rows=1, unmatched=1)


def test_a_re_ingest_after_the_backfill_reuses_the_deed_fact(tmp_path: Path) -> None:
    """The hash-based ``_same_person_deed`` check is what makes the backfill safe to
    follow with an ordinary monthly pull."""
    store, vault, transport = _landed(tmp_path)
    backfill_addresses(store, vault, parcel_factory=_parcel_factory(vault, transport))
    facts = len(store.facts)

    _run(
        tmp_path,
        deeds=[_deed()],
        parcels=[_parcel(mailing="10 East 71st Street")],
        store=store,
        transport=FeedTransport([_deed()], [_parcel(mailing="10 East 71st Street")]),
    )

    assert len(store.facts) == facts
    [row] = _rows(store)
    assert (row.property_address, row.tax_mailing_address) == (STREET, MAILING)


def test_the_report_is_frozen() -> None:
    report = AddressBackfillReport(rows=1)
    with pytest.raises(AttributeError):
        report.rows = 2  # type: ignore[misc]
