# ruff: noqa: F401, F403, F405, F811
"""Queue conformance checks for the split store surface."""

from __future__ import annotations

from ._shared import *  # noqa: F401,F403
from ._shared import _fact_by_id, _seeded


def check_queue_writes_carry_surfaced_by(factory: StoreFactory) -> None:
    """The entry reason rides to the dossier header (Functional §2)."""
    store, household = _seeded(factory)
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.manual_seed,
            strength=0.5,
            fired_at=datetime.now(tz=UTC),
            surfaced_by=MANUAL_SEED_SURFACED_BY,
        )
    )
    assert store.queue[-1].surfaced_by == MANUAL_SEED_SURFACED_BY


def check_the_same_entry_inside_its_cooldown_does_not_refire(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    for offset in (0, 1):
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.territorial,
                strength=0.65,
                evidence_ref=f"deed-{offset}",
                fired_at=fired + timedelta(days=offset),
                cooldown_until=fired + timedelta(days=90 + offset),
                surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
            )
        )
    territorial = [row for row in store.queue if row.entry is EntryKind.territorial]
    assert len(territorial) == 1


def check_a_stronger_different_entry_overrides_the_cooldown(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.territorial,
            strength=0.65,
            evidence_ref="deed-stronger-1",
            fired_at=fired,
            cooldown_until=fired + timedelta(days=90),
            surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
        )
    )
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.inbound_lead,
            strength=0.95,
            evidence_ref="crm-stronger-1",
            fired_at=fired + timedelta(days=1),
            cooldown_until=fired + timedelta(days=31),
            surfaced_by="Inbound lead",
        )
    )
    assert [row.entry for row in store.queue[-2:]] == [
        EntryKind.territorial,
        EntryKind.inbound_lead,
    ]


def check_manual_seed_bypasses_an_active_detector_cooldown(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.territorial,
            strength=0.95,
            evidence_ref="deed-before-manual",
            fired_at=fired,
            cooldown_until=fired + timedelta(days=90),
            surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
        )
    )
    store.fire(
        CandidateEvent(
            household=household,
            kind=EntryKind.manual_seed,
            strength=0.1,
            fired_at=fired + timedelta(days=1),
            surfaced_by=MANUAL_SEED_SURFACED_BY,
        )
    )
    assert [row.entry for row in store.queue[-2:]] == [
        EntryKind.territorial,
        EntryKind.manual_seed,
    ]


def check_weaker_or_equal_different_entries_do_not_override_cooldown(
    factory: StoreFactory,
) -> None:
    for strength in (0.65, 0.64):
        store, household = _seeded(factory)
        fired = datetime(2026, 7, 1, tzinfo=UTC)
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.territorial,
                strength=0.65,
                evidence_ref=f"deed-baseline-{strength}",
                fired_at=fired,
                cooldown_until=fired + timedelta(days=90),
                surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
            )
        )
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.inbound_lead,
                strength=strength,
                evidence_ref=f"crm-weaker-{strength}",
                fired_at=fired + timedelta(days=1),
                cooldown_until=fired + timedelta(days=31),
                surfaced_by="Inbound lead",
            )
        )
        assert [row.entry for row in store.queue] == [EntryKind.territorial]


def check_evidence_replay_after_cooldown_never_duplicates(factory: StoreFactory) -> None:
    store, household = _seeded(factory)
    fired = datetime(2026, 7, 1, tzinfo=UTC)
    for at in (fired, fired + timedelta(days=91)):
        store.fire(
            CandidateEvent(
                household=household,
                kind=EntryKind.territorial,
                strength=0.65,
                evidence_ref="deed-stable-evidence",
                fired_at=at,
                cooldown_until=at + timedelta(days=90),
                surfaced_by="Territorial: high-value property purchase in Alderbrook, July 2026",
            )
        )
    assert len(store.queue) == 1


__all__ = [
    "check_queue_writes_carry_surfaced_by",
    "check_the_same_entry_inside_its_cooldown_does_not_refire",
    "check_a_stronger_different_entry_overrides_the_cooldown",
    "check_manual_seed_bypasses_an_active_detector_cooldown",
    "check_weaker_or_equal_different_entries_do_not_override_cooldown",
    "check_evidence_replay_after_cooldown_never_duplicates",
]
