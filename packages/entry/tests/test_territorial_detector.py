"""Territorial deed detection (Phase 4.2)."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from types import SimpleNamespace

import pytest

from mip_contracts.config import AppConfig
from mip_contracts.enums import EntityTier, EntryKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_entry import TerritorialDeedDetector

FIRED = datetime(2026, 7, 15, 12, tzinfo=UTC)
HH = HouseholdId("hh-territorial")
PERSON = PersonId("person-territorial")
_STREET = re.compile(r"\b\d{1,6}(?:\s+\w+)+\s+(?:road|rd|street|st|avenue|ave)\b", re.I)


def _deed(*, entity: bool = False, address: str | None = "77 Summit Ridge Road"):
    return SimpleNamespace(
        deed_id="deed-fixture-1",
        instrument_ref="instrument-2026-1",
        grantee_name="Alder Ridge LLC" if entity else "Jordan Alder",
        grantee_kind="entity" if entity else "person",
        household_id=None if entity else HH,
        person_id=None if entity else PERSON,
        municipality="Alderbrook",
        consideration_band="$1m-$5m",
        recorded_on=date(2026, 7, 2),
        parcel_ref="parcel-hash-1",
        property_address=address,
        ingested_at=FIRED,
    )


class _ReadStore:
    def __init__(self, rows) -> None:
        self.rows = rows
        self.reads = []

    def read_territorial_deeds(self, *, since=None):
        self.reads.append(since)
        return list(self.rows)


def test_a_person_named_qualifying_deed_fires_a_territorial_event_naming_the_property() -> None:
    """ADR-0029: the street is admissible on the rendered line, beside the municipality."""
    detector = TerritorialDeedDetector(store=_ReadStore([_deed()]), config=AppConfig())

    (event,) = detector.detect(datetime(2026, 7, 1, tzinfo=UTC))

    assert event.kind is EntryKind.territorial
    assert event.household == HH
    assert event.surfaced_by == (
        "Territorial: high-value property purchase at 77 Summit Ridge Road, Alderbrook, July 2026"
    )
    assert _STREET.search(event.surfaced_by) is not None
    assert event.cooldown_until is not None and event.cooldown_until > event.fired_at


def test_a_deed_row_without_an_address_still_renders_the_municipality_form() -> None:
    """Rows ingested before migration 0011 and not yet backfilled carry no street."""
    detector = TerritorialDeedDetector(store=_ReadStore([_deed(address=None)]), config=AppConfig())

    (event,) = detector.detect(datetime(2026, 7, 1, tzinfo=UTC))

    assert event.surfaced_by == "Territorial: high-value property purchase in Alderbrook, July 2026"
    assert _STREET.search(event.surfaced_by) is None


@pytest.mark.parametrize(
    ("tier", "household", "fires"),
    [
        (EntityTier.confirmed, HH, True),
        (EntityTier.probable, None, False),
        (EntityTier.unresolved, None, False),
    ],
)
def test_an_entity_deed_fires_only_on_confirmed_resolution(
    tier: EntityTier, household: HouseholdId | None, fires: bool
) -> None:
    class Resolver:
        def resolve(self, grantee_name, instrument):
            assert grantee_name == "Alder Ridge LLC"
            assert instrument.instrument_id == "instrument-2026-1"

            class ResolutionFixture:
                @property
                def household(self):
                    # A non-confirmed Resolution has no household by contract. Making
                    # access itself fail proves the detector's tier gate is load-bearing:
                    # a loosened "anything except unresolved" check cannot be masked by a
                    # later `household is None` guard.
                    assert tier is EntityTier.confirmed
                    return household

            result = ResolutionFixture()
            result.tier = tier
            return result

    events = TerritorialDeedDetector(
        store=_ReadStore([_deed(entity=True)]), config=AppConfig(), resolver=Resolver()
    ).detect(datetime(2026, 7, 1, tzinfo=UTC))

    assert bool(events) is fires
    if fires:
        assert events[0].household == HH


def test_detectors_are_pure_over_store_reads() -> None:
    store = _ReadStore([_deed()])
    before = vars(store).copy()

    events = TerritorialDeedDetector(store=store).detect(datetime(2026, 7, 1, tzinfo=UTC))

    assert len(events) == 1
    assert store.rows == before["rows"]
    assert store.reads == [datetime(2026, 7, 1, tzinfo=UTC)]
