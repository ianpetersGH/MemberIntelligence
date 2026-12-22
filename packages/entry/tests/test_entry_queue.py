"""``entry`` at STUB+ depth: no detectors, one pushed event, real queue plumbing."""

from __future__ import annotations

from datetime import UTC, datetime

from mip_contracts.domain import Person
from mip_contracts.entry import MANUAL_SEED_SURFACED_BY
from mip_contracts.enums import EntryKind, PersonKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.conformance import check_detector_conformance
from mip_entry import (
    DETECTOR_REGISTRY,
    PLANNED_DETECTORS,
    ManualSeedDetector,
    fire_manual_seed,
    manual_seed_event,
    queued_households,
    read_queue,
    run_detectors,
)
from mip_entry.queue import queued_executions

NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)


def test_manual_seed_detector_conformance() -> None:
    check_detector_conformance(ManualSeedDetector())


def test_no_detectors_are_registered_in_the_mvp() -> None:
    assert DETECTOR_REGISTRY == {}
    assert run_detectors(datetime(2020, 1, 1, tzinfo=UTC)) == []
    assert len(PLANNED_DETECTORS) == 8, "Functional §2 lists eight v1 entries"


def test_the_seed_event_carries_its_reason_to_the_dossier() -> None:
    event = manual_seed_event("hh-1", fired_at=NOW)
    assert event.kind is EntryKind.manual_seed
    assert event.surfaced_by == MANUAL_SEED_SURFACED_BY


def test_firing_a_manual_seed_writes_a_real_queue_row() -> None:
    """The detector registry waits; the queue plumbing does not (MVP §2)."""
    store = InMemoryStore()
    household = HouseholdId("hh-1")
    person = Person(
        person_id=PersonId("person-1"),
        household_id=household,
        full_name="Queue Fixture",
        kind=PersonKind.candidate,
    )
    store.create_household(household, "Queue Fixture", people=[person])
    event = fire_manual_seed(store, household, person=person.person_id, fired_at=NOW)

    rows = read_queue(store)
    assert len(rows) == 1
    row = rows[0]
    assert row.household_id == "hh-1"
    assert row.person_id == "person-1"
    assert row.entry is EntryKind.manual_seed
    assert row.surfaced_by == MANUAL_SEED_SURFACED_BY == event.surfaced_by
    assert row.status == "queued"


def test_the_queue_write_is_audited() -> None:
    store = InMemoryStore()
    fire_manual_seed(store, "hh-1", fired_at=NOW)
    assert any(row.object_kind == "candidate_queue" and row.actor == "entry" for row in store.audit)


def test_queued_households_are_distinct_and_newest_first() -> None:
    """``mip run --all-queued`` reads this: a household seeded twice runs once."""
    store = InMemoryStore()
    fire_manual_seed(store, "hh-old", fired_at=NOW)
    fire_manual_seed(store, "hh-new", fired_at=NOW.replace(hour=13))
    fire_manual_seed(store, "hh-old", fired_at=NOW.replace(hour=14))

    assert queued_households(store) == ["hh-old", "hh-new"]


def test_reading_an_empty_queue_is_an_answer_not_an_error() -> None:
    assert read_queue(InMemoryStore()) == []
    assert queued_households(InMemoryStore()) == []


def test_roster_household_queues_without_permission_state() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-private-queue")
    store.create_household(
        household,
        "Private Queue",
        municipality="Alderbrook",
        people=[
            Person(
                person_id=PersonId("person-private-queue"),
                household_id=household,
                full_name="Private Queue",
                kind=PersonKind.member,
            )
        ],
    )
    fire_manual_seed(store, household, fired_at=NOW)

    assert [row.household_id for row in read_queue(store)] == [household]
    assert queued_households(store) == [str(household)]


def test_the_queue_reader_prefers_a_stores_own_method_when_it_grows_one() -> None:
    """The named seam: the Postgres store is expected to expose ``queued_candidates()``."""

    class StoreWithReader(InMemoryStore):
        asked = False

        def queued_candidates(self):  # noqa: ANN201 - duck-typed on purpose
            self.asked = True
            return list(self.queue)

    store = StoreWithReader()
    fire_manual_seed(store, "hh-1", fired_at=NOW)
    assert [row.household_id for row in read_queue(store)] == ["hh-1"]
    assert store.asked is True


def test_all_queued_retains_and_revalidates_the_exact_first_party_effect() -> None:
    class ExactEffectStore(InMemoryStore):
        allowed = True

        def validate_candidate_execution(self, household_id, effect_id):  # noqa: ANN001,ANN201
            return household_id == "hh-canonical" and effect_id == candidate_effect

    candidate_effect = "candidate-admission-" + "a" * 64
    store = ExactEffectStore()
    event = manual_seed_event("hh-canonical", fired_at=NOW).model_copy(
        update={"evidence_ref": candidate_effect}
    )
    store.fire(event)

    assert queued_executions(store) == [(HouseholdId("hh-canonical"), candidate_effect)]
    store.validate_candidate_execution = lambda _household, _effect: False  # type: ignore[method-assign]
    assert queued_executions(store) == []
