"""**AC 1 — planner conformance against ``FakeConnector``** (Phase 2 §3 step 2.0).

The planner's four decisions, each with its own test: field needs from open applicable
slots, coverage, cheapest-first ordering with the F3.5 tiebreak, and stop-at-first-
confident-hit.
"""

from __future__ import annotations

from waterfall_doubles import HOUSEHOLD, free_connector, registered

from mip_contracts.enums import ResolvedBy, SlotState, TTLClass
from mip_contracts.ids import Money
from mip_contracts.testing.conformance import connector_conformance
from mip_contracts.testing.fakes import FakeConnector
from mip_contracts.testing.memory_store import InMemoryStore
from mip_enrichment import NullConnector
from mip_enrichment.planner import (
    applicable_weight,
    current_strength,
    open_needs,
    plan,
    walk,
)
from mip_enrichment.registry import RegisteredConnector, is_free, may_run, order

# --------------------------------------------------------------------------------------
# AC 1: the conformance suite itself
# --------------------------------------------------------------------------------------


def test_planner_conformance_against_fake_connector() -> None:
    """AC 1. The suite the six connector agents build against, run on the fake."""
    connector_conformance(
        FakeConnector(
            source_id="fake_parcel",
            provides=("second_home_owner", "regional_property_tie"),
            answers={"second_home_owner": True},
            ttl_class=TTLClass.property,
        )
    )


def test_the_null_connector_still_conforms() -> None:
    connector_conformance(NullConnector())


def test_conformance_rejects_a_connector_that_invents_a_slot() -> None:
    """Phase 2 adds no slots, so ``provides`` naming one is a silently dead connector."""
    bad = FakeConnector(source_id="typo", provides=("capacity_bnad",))
    try:
        connector_conformance(bad)
    except AssertionError as exc:
        assert "not slots in the inventory" in str(exc)
    else:  # pragma: no cover - the assertion above is the test
        raise AssertionError("a connector providing an unknown slot must not conform")


def test_conformance_rejects_a_connector_that_leaves_a_field_unanswered() -> None:
    class Partial(FakeConnector):
        def fetch(self, record, fields):  # type: ignore[no-untyped-def]
            return {}

    try:
        connector_conformance(Partial(source_id="partial", provides=("capacity_band",)))
    except AssertionError as exc:
        assert "silent zero" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("an unanswered field is indistinguishable from a silent zero")


# --------------------------------------------------------------------------------------
# Field needs
# --------------------------------------------------------------------------------------


def test_needs_are_the_open_applicable_slots(store: InMemoryStore) -> None:
    snapshot = store.snapshot(HOUSEHOLD)
    names = {need.slot_name for need in open_needs(snapshot)}
    assert "capacity_band" in names
    assert len(names) == len(snapshot.slots)


def test_a_resolved_slot_is_not_a_need(store: InMemoryStore) -> None:
    """A resolved slot is not re-bought — the cheapest possible saving (F3.1)."""
    store.resolve(HOUSEHOLD, "capacity_band", SlotState.CONFIRMED, None, ResolvedBy.deterministic)
    names = {need.slot_name for need in open_needs(store.snapshot(HOUSEHOLD))}
    assert "capacity_band" not in names


def test_an_inapplicable_slot_is_not_a_gap() -> None:
    store = InMemoryStore()
    store.create_household(
        HOUSEHOLD, "Narrow", people=[], applicable={"capacity_band", "second_home_owner"}
    )
    snapshot = store.snapshot(HOUSEHOLD)
    names = {need.slot_name for need in open_needs(snapshot)}
    assert names == {"capacity_band", "second_home_owner"}
    assert applicable_weight(snapshot) == 1.0 + 0.9


# --------------------------------------------------------------------------------------
# Ordering (F3.1) and the F3.5 tiebreak
# --------------------------------------------------------------------------------------


def test_cheapest_first_regardless_of_what_a_connector_promises(store: InMemoryStore) -> None:
    expensive = free_connector(
        "wealth_vendor", ("capacity_band", "liquidity_event"), cost_per_call=2.50
    )
    cheap = free_connector("parcel", ("second_home_owner",))
    ordered = walk(store.snapshot(HOUSEHOLD), registered(expensive=expensive, cheap=cheap))
    assert [item.name for item in ordered] == ["cheap", "expensive"]


def test_equal_cost_breaks_on_expected_gain_times_current_strength(
    store: InMemoryStore,
) -> None:
    """F3.5. Both are free; the one that would close more of the picture goes first."""
    broad = free_connector("broad", ("capacity_band", "liquidity_event", "second_home_owner"))
    narrow = free_connector("narrow", ("recent_life_milestone",))
    ordered = walk(store.snapshot(HOUSEHOLD), registered(narrow=narrow, broad=broad))
    assert [item.name for item in ordered] == ["broad", "narrow"]


def test_current_strength_is_floored_so_a_fresh_seed_is_reachable(
    store: InMemoryStore,
) -> None:
    """A zero here would switch the free waterfall off for exactly the records H4 exists
    to move."""
    assert current_strength(store.snapshot(HOUSEHOLD)) > 0.0


def test_current_strength_rises_with_confirmed_evidence(store: InMemoryStore) -> None:
    before = current_strength(store.snapshot(HOUSEHOLD))
    for slot in ("capacity_band", "liquidity_event", "exec_or_founder_role", "visit_frequency"):
        store.resolve(HOUSEHOLD, slot, SlotState.CONFIRMED, None, ResolvedBy.deterministic)
    assert current_strength(store.snapshot(HOUSEHOLD)) > before


def test_a_connector_covering_no_open_need_is_not_in_the_walk(store: InMemoryStore) -> None:
    store.resolve(HOUSEHOLD, "capacity_band", SlotState.CONFIRMED, None, ResolvedBy.deterministic)
    only_capacity = free_connector("capacity_only", ("capacity_band",))
    assert walk(store.snapshot(HOUSEHOLD), registered(only=only_capacity)) == []


def test_an_unlicensed_paid_connector_never_enters_the_walk(store: InMemoryStore) -> None:
    """F9.3: a paid connector refuses to run in production until ``license_confirmed``."""
    unlicensed = FakeConnector(
        tier="paid_append",
        cost_per_call=0.35,
        license_confirmed=False,
        source_id="paid_append",
        provides=("capacity_band",),
    )
    assert may_run(unlicensed) == (False, "license_not_confirmed")
    assert walk(store.snapshot(HOUSEHOLD), registered(paid=unlicensed)) == []


def test_free_is_measured_in_dollars_not_declared_by_tier() -> None:
    assert is_free(free_connector("f", ("capacity_band",)))
    assert not is_free(free_connector("p", ("capacity_band",), cost_per_call=0.01))


def test_ordering_is_total_and_deterministic() -> None:
    items = [
        RegisteredConnector(name=name, connector=free_connector(name, ("capacity_band",)))
        for name in ("gamma", "alpha", "beta")
    ]
    assert [item.name for item in order(items)] == ["alpha", "beta", "gamma"]


# --------------------------------------------------------------------------------------
# plan(): the intent, before any spend (Architecture C.4)
# --------------------------------------------------------------------------------------


def test_a_plan_claims_each_field_once_for_the_cheapest_provider(
    store: InMemoryStore,
) -> None:
    """Two calls claiming the same field would make both budget inputs nonsense."""
    primary = free_connector("primary", ("capacity_band", "liquidity_event"))
    fallback = free_connector("fallback", ("capacity_band",), cost_per_call=1.0)
    calls = plan(
        store.snapshot(HOUSEHOLD), registered=registered(primary=primary, fallback=fallback)
    )
    claimed = [field for call in calls for field in call.fields]
    assert claimed.count("capacity_band") == 1
    assert calls[0].connector == "primary"
    assert calls[0].expected_cost == Money("0.0")


def test_a_plan_spends_nothing_and_calls_nothing(store: InMemoryStore) -> None:
    connector = free_connector("parcel", ("second_home_owner",), answers={"second_home_owner": 1})
    plan(store.snapshot(HOUSEHOLD), registered=registered(parcel=connector))
    assert connector.calls == [], "plan() is intent; it never reaches a provider"


def test_expected_completeness_gain_is_a_share_of_the_denominator(
    store: InMemoryStore,
) -> None:
    snapshot = store.snapshot(HOUSEHOLD)
    connector = free_connector("parcel", ("second_home_owner",))
    (call,) = plan(snapshot, registered=registered(parcel=connector))
    assert call.expected_completeness_gain == 0.9 / applicable_weight(snapshot)


def test_an_empty_registry_plans_nothing(store: InMemoryStore) -> None:
    assert plan(store.snapshot(HOUSEHOLD), registered=[]) == []
