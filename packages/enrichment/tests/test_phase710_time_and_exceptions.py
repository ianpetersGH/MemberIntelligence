from datetime import UTC, datetime

import pytest
from waterfall_doubles import HOUSEHOLD, free_connector, person, run

from mip_contracts.errors import ConnectorUnavailable
from mip_contracts.testing import InMemoryStore
from mip_enrichment.connectors.deeds import DeedRow, _as_of


def _store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HOUSEHOLD, "Waterfall Household", people=[person()])
    return store


def test_deed_offset_is_converted_not_overwritten() -> None:
    row = DeedRow(
        instrument_id="offset-deed",
        recorded_on="2026-08-04T12:00:00+02:00",
        document_type="deed",
        municipality="Alderbrook",
        county="Larkspur",
        parcel_id=None,
        consideration_band="undisclosed",
        grantee_name_raw="Test Person",
        grantee_is_entity=False,
    )
    assert _as_of([row]) == datetime(2026, 8, 4, 10, tzinfo=UTC)


def test_expected_connector_outage_still_degrades() -> None:
    store = _store()
    report = run(
        store,
        down=free_connector(
            "county", ("regional_property_tie",), raises=ConnectorUnavailable("outage")
        ),
    )
    assert report.degraded == ["regional_property_tie"]


def test_programming_error_in_a_connector_propagates() -> None:
    store = _store()
    with pytest.raises(TypeError, match="connector bug"):
        run(
            store,
            broken=free_connector(
                "broken", ("regional_property_tie",), raises=TypeError("connector bug")
            ),
        )


def test_degradation_emits_a_redacted_health_event() -> None:
    store = _store()
    run(
        store,
        down=free_connector(
            "county", ("regional_property_tie",), raises=ConnectorUnavailable("Jane Subject")
        ),
    )
    assert store.health_events
    assert store.health_events[-1]["error_type"] == "ConnectorUnavailable"
    assert "Jane Subject" not in repr(store.health_events)
