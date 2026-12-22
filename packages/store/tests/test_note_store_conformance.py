"""The two note stores obey one immutable-history/import contract (#598 S2)."""

from __future__ import annotations

from threading import Barrier, Thread

import pytest
from psycopg import DatabaseError

from mip_contracts.testing.conformance.notes import (
    HH,
    check_note_import_atomicity,
    check_note_store_history,
    check_plural_resolution_history,
    note_pair,
)
from mip_contracts.testing.memory_store import InMemoryStore
from mip_store.postgres import PostgresStore


def _memory_store() -> InMemoryStore:
    store = InMemoryStore()
    store.create_household(HH, "Note conformance household")
    return store


@pytest.mark.parametrize(
    "check",
    [check_note_store_history, check_note_import_atomicity],
    ids=["history", "atomic-import"],
)
def test_memory_note_store_conformance(check) -> None:
    check(_memory_store())


@pytest.mark.parametrize(
    "check",
    [check_note_store_history, check_note_import_atomicity],
    ids=["history", "atomic-import"],
)
def test_postgres_note_store_conformance(pg_store, check) -> None:
    pg_store.create_household(HH, "Note conformance household")
    check(pg_store)


def test_memory_plural_resolution_parents_are_durable() -> None:
    def inject_fork(store, note) -> None:
        store._note_revisions[note.note_id] = note

    check_plural_resolution_history(_memory_store(), inject_fork)


def _prepare_cas_race(store):
    root, root_evidence = note_pair("a", source_revision="race-root")
    first, first_evidence = note_pair("b", source_revision="race-first", predecessor=root)
    second, second_evidence = note_pair("c", source_revision="race-second", predecessor=root)
    for evidence in (root_evidence, first_evidence, second_evidence):
        store.append_evidence_record(evidence)
    store.append_note(root)
    return root, first, second


def test_memory_note_revision_compare_and_set_has_one_winner() -> None:
    store = _memory_store()
    root, first, second = _prepare_cas_race(store)
    barrier = Barrier(2)
    outcomes: list[object] = []

    def append(note) -> None:
        barrier.wait(timeout=5)
        try:
            outcomes.append(store.append_note_revision(note, expected_current_id=root.note_id))
        except BaseException as exc:  # noqa: BLE001 - asserted by the parent thread
            outcomes.append(exc)

    threads = [Thread(target=append, args=(first,)), Thread(target=append, args=(second,))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(not isinstance(row, BaseException) for row in outcomes) == 1
    assert sum(isinstance(row, ValueError) for row in outcomes) == 1
    assert len(store.note_history(root.subject).revisions) == 2


def test_postgres_note_revision_compare_and_set_has_one_winner(pg_store, dsn: str) -> None:
    pg_store.create_household(HH, "Note conformance household")
    root, first, second = _prepare_cas_race(pg_store)
    barrier = Barrier(2)
    outcomes: list[object] = []

    def append(note) -> None:
        store = PostgresStore.connect(dsn, migrate=False)
        try:
            barrier.wait(timeout=5)
            outcomes.append(store.append_note_revision(note, expected_current_id=root.note_id))
        except BaseException as exc:  # noqa: BLE001 - asserted by the parent thread
            outcomes.append(exc)
        finally:
            store.close()

    threads = [Thread(target=append, args=(first,)), Thread(target=append, args=(second,))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert all(not thread.is_alive() for thread in threads)
    assert sum(not isinstance(row, BaseException) for row in outcomes) == 1
    assert sum(isinstance(row, ValueError) for row in outcomes) == 1
    assert len(pg_store.note_history(root.subject).revisions) == 2


def test_postgres_plural_resolution_parents_are_durable(pg_store) -> None:
    pg_store.create_household(HH, "Note conformance household")

    def inject_fork(store, note) -> None:
        with store._write("ingest"):
            store._insert_note(note)

    check_plural_resolution_history(pg_store, inject_fork)
    rows = pg_store._fetchall(
        """SELECT parent_resolution_id FROM note_lineage_resolution_parent
            WHERE resolution_id=%s ORDER BY parent_resolution_id""",
        (f"note-resolution-{'3' * 64}",),
    )
    assert [row["parent_resolution_id"] for row in rows] == [
        f"note-resolution-{'1' * 64}",
        f"note-resolution-{'2' * 64}",
    ]
    with (
        pytest.raises(DatabaseError, match="immutable") as caught,
        pg_store._conn.transaction(),
    ):
        pg_store._conn.execute(
            """DELETE FROM note_lineage_resolution_parent
                    WHERE resolution_id=%s AND parent_resolution_id=%s""",
            (f"note-resolution-{'3' * 64}", f"note-resolution-{'1' * 64}"),
        )
    assert caught.value.sqlstate == "MI018"
