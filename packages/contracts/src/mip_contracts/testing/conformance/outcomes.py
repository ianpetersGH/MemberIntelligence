# ruff: noqa: F401, F403, F405, F811
"""Outcomes conformance checks for the split store surface."""

from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_appearances_are_append_only(factory: StoreFactory) -> None:
    """FR5: the attribution record is timestamps, not advocacy."""
    store, household = _seeded(factory)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    at = datetime.now(tz=UTC)
    store.record_appearance(household, render_id, at)
    with raises(AppearanceImmutable):
        store.record_appearance(household, render_id, at + timedelta(minutes=1))


def check_digest_appearance_records_multiple_households(factory: StoreFactory) -> None:
    """FR5 / F7.1: a digest delivery records appearance timestamps for all households."""
    store, hh1 = _seeded(factory)
    hh2 = HouseholdId("hh-conformance-2")
    store.create_household(hh2, "Test Household 2")
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    at = datetime.now(tz=UTC)
    store.record_appearance(hh1, render_id, at)
    store.record_appearance(hh2, render_id, at)
    with raises(AppearanceImmutable):
        store.record_appearance(hh1, render_id, at + timedelta(minutes=1))


__all__ = [
    "check_appearances_are_append_only",
    "check_digest_appearance_records_multiple_households",
]
