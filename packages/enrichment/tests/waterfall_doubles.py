"""Shared doubles for the waterfall tests.

Everything here builds on the conformance-locked ``InMemoryStore``, so the invariants these
tests lean on — monotone slots, supersession, the research/ABSENT prohibition — are the
same ones Postgres enforces (Architecture E.3).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from mip_contracts.config import AppConfig, FeedCompleteness
from mip_contracts.domain import Person
from mip_contracts.enums import Completeness, PersonKind, TTLClass
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.fakes import FakeConnector
from mip_enrichment.registry import RegisteredConnector
from mip_enrichment.service import EnrichmentPass

HOUSEHOLD = HouseholdId("hh-waterfall")
NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)

#: "leave ``FakeConnector`` to derive one", so that an explicit ``checked_url=None`` can
#: mean a MISS that cites nothing — the case the ABSENT rail must refuse.
_DERIVE = "<derive>"


def person(household: HouseholdId = HOUSEHOLD, suffix: str = "1") -> Person:
    return Person(
        person_id=PersonId(f"person-{suffix}"),
        household_id=household,
        full_name=f"Test Person {suffix}",
        kind=PersonKind.candidate,
    )


def registered(**connectors: Any) -> list[RegisteredConnector]:
    """Registry entries in declaration order; the planner does its own ordering."""
    return [
        RegisteredConnector(name=name, connector=connector)
        for name, connector in connectors.items()
    ]


def run(
    store: InMemoryStore,
    *,
    config: AppConfig | None = None,
    now: datetime = NOW,
    **connectors: FakeConnector,
):
    pass_ = EnrichmentPass(
        store=store,
        config=config or AppConfig(),
        registered=registered(**connectors),
        now=now,
    )
    return pass_.run(store.snapshot(HOUSEHOLD))


def free_connector(
    source_id: str,
    provides: tuple[str, ...],
    *,
    answers: dict[str, Any] | None = None,
    completeness: str = "unestablished",
    ttl_class: TTLClass = TTLClass.property,
    raises: Exception | None = None,
    confidence: float = 0.8,
    cost_per_call: float = 0.0,
    checked_url: str | None = _DERIVE,
    presence_likely: bool = False,
) -> FakeConnector:
    if checked_url is _DERIVE:
        return FakeConnector(
            tier="public",
            cost_per_call=cost_per_call,
            license_confirmed=True,
            completeness=completeness,
            answers=answers or {},
            raises=raises,
            source_id=source_id,
            provides=provides,
            ttl_class=ttl_class,
            confidence=confidence,
            as_of=NOW,
            presence_likely=presence_likely,
        )
    return FakeConnector(
        tier="public",
        cost_per_call=cost_per_call,
        license_confirmed=True,
        completeness=completeness,
        answers=answers or {},
        raises=raises,
        source_id=source_id,
        provides=provides,
        ttl_class=ttl_class,
        confidence=confidence,
        as_of=NOW,
        checked_url=checked_url,
        presence_likely=presence_likely,
    )


def config_with(**feeds: str) -> AppConfig:
    """An ``AppConfig`` carrying per-feed completeness declarations (Phase 2 §4)."""
    return AppConfig(
        feed_completeness=[
            FeedCompleteness(source_id=source_id, completeness=Completeness(value))
            for source_id, value in feeds.items()
        ]
    )
