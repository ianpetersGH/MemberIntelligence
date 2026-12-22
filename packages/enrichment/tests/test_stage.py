"""``enrich_free`` as a registered stage function (Architecture C.3, E.4).

The point of these tests is that the rung is *configuration*: the orchestrator resolves
``mip_enrichment.stages:enrich_free`` by name and hands it a ``StageContext``, exactly as it
already does for ``research_deep`` and ``score``. Step 2.9 then adds the rung with a config
edit and zero code.
"""

from __future__ import annotations

from importlib import import_module

from waterfall_doubles import HOUSEHOLD, config_with, free_connector, person

from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.enums import PersonStatus, SlotState, StageStatus
from mip_contracts.ids import Money
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing.conformance import check_stage_fn_conformance
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment.stages import enrich_free


def context(snapshot_of: InMemoryStore, **settings) -> StageContext:
    return StageContext(
        record=snapshot_of.snapshot(HOUSEHOLD),
        stage="enrich_free",
        budget=None,
        config=StageConfig(name="enrich_free", semantics="route", settings=settings),
    )


# --------------------------------------------------------------------------------------
# Registration by config-named entry point
# --------------------------------------------------------------------------------------


def test_the_stage_is_reachable_by_its_config_named_entry_point() -> None:
    """The orchestrator resolves ``"module:callable"`` from config through importlib and
    never imports a component. Resolved here the same way, so the string in a ladder config
    is verified against the thing it names."""
    spec = StageSpec(name="enrich_free", stage_fn_entrypoint="mip_enrichment.stages:enrich_free")
    module_name, _, attribute = spec.stage_fn_entrypoint.partition(":")
    assert getattr(import_module(module_name), attribute) is enrich_free


def test_stage_fn_conformance() -> None:
    check_stage_fn_conformance(enrich_free, stage="enrich_free")


# --------------------------------------------------------------------------------------
# Wiring: dependencies are carried by settings, never by process-global hooks
# --------------------------------------------------------------------------------------


def test_the_composition_roots_injected_store_is_enough(store: InMemoryStore) -> None:
    connector = free_connector(
        "parcel", ("second_home_owner",), answers={"second_home_owner": True}
    )
    result = enrich_free(
        context(
            store, store=store, app_config=AppConfig(), connector_registry={"parcel": connector}
        )
    )
    assert result.status is StageStatus.advanced
    assert result.detail["fields_resolved"] == {"second_home_owner": "CONFIRMED"}


def test_stage_settings_carry_the_same_dependencies_as_research(store: InMemoryStore) -> None:
    connector = free_connector(
        "parcel", ("second_home_owner",), answers={"second_home_owner": True}
    )
    result = enrich_free(
        context(
            store,
            store=store,
            app_config=AppConfig(),
            connector_registry={"parcel": connector},
        )
    )
    assert result.status is StageStatus.advanced
    assert store.snapshot(HOUSEHOLD).slot("second_home_owner").state is SlotState.CONFIRMED


def test_an_unconfigured_stage_is_an_error_status_not_an_exception() -> None:
    store_free = StageContext(
        record=InMemoryStore().snapshot(HOUSEHOLD),
        stage="enrich_free",
        budget=None,
        config=StageConfig(name="enrich_free"),
    )
    result = enrich_free(store_free)
    assert result.status is StageStatus.error
    assert result.detail["reason"] == "enrichment_not_configured"


# --------------------------------------------------------------------------------------
# Semantics: free is free and enrichment routes
# --------------------------------------------------------------------------------------


def test_the_free_rung_runs_only_zero_cost_connectors(store: InMemoryStore) -> None:
    paid = free_connector(
        "paid", ("capacity_band",), answers={"capacity_band": 4}, cost_per_call=0.35
    )
    result = enrich_free(
        context(store, store=store, app_config=AppConfig(), connector_registry={"paid": paid})
    )
    assert paid.calls == [], "a mis-tiered paid connector cannot ride the free stage"
    assert result.detail["connectors"] == []
    assert result.cost == Money(0)


def test_a_pass_that_finds_nothing_still_advances(store: InMemoryStore) -> None:
    """FR2/FR4: enrichment routes; it never cuts a record for being hard to enrich."""
    empty = free_connector("empty", ("second_home_owner",))
    result = enrich_free(
        context(store, store=store, app_config=AppConfig(), connector_registry={"empty": empty})
    )
    assert result.status is StageStatus.advanced
    assert result.cost == Money(0)


def test_a_lapsed_status_household_advances_and_calls_connectors(store: InMemoryStore) -> None:
    lapsed = person().model_copy(update={"status": PersonStatus.lapsed})
    store.people[lapsed.person_id] = lapsed
    connector = free_connector("parcel", ("second_home_owner",), answers={"second_home_owner": 1})

    result = enrich_free(
        context(
            store, store=store, app_config=AppConfig(), connector_registry={"parcel": connector}
        )
    )
    assert result.status is StageStatus.advanced
    assert connector.calls


def test_the_detail_payload_carries_the_per_field_provider_log(store: InMemoryStore) -> None:
    connector = free_connector("fec", ("philanthropic_capacity",), completeness="complete")
    result = enrich_free(
        context(
            store,
            store=store,
            app_config=config_with(fec="complete"),
            connector_registry={"fec": connector},
        )
    )
    log = result.detail["field_log"]
    assert log and log[0]["source_id"] == "fec"
    assert log[0]["outcome"] == "absent"
    assert result.detail["fields_resolved"] == {"philanthropic_capacity": "ABSENT"}
    assert result.detail["completeness_gain"] > 0.0
