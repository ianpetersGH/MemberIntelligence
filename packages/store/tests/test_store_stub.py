"""``StubStore`` and store configuration — the parts that need no database.

``StubStore`` survives step 1 because a caller with no Postgres still deserves an honest
answer: reads answer with empty-but-correctly-shaped values, writes refuse. What it must
never do is accept a write, because a caller who believes a row landed is worse off than a
caller who got an exception.
"""

from __future__ import annotations

import pytest

from mip_contracts.domain import NewFact
from mip_contracts.enums import DateStatus, SlotState, SourceKind
from mip_contracts.errors import NotInMVP
from mip_contracts.ids import HouseholdId
from mip_contracts.testing.conformance import check_store_protocol_conformance
from mip_store import (
    DOCUMENTED_DIVERGENCES,
    StoreNotConfigured,
    StubStore,
    resolve_dsn,
    resolve_migrate_dsn,
)


def test_stub_store_conformance() -> None:
    check_store_protocol_conformance(StubStore())


def test_reads_answer_with_unknown_slots() -> None:
    snapshot = StubStore().snapshot(HouseholdId("hh-1"))
    assert snapshot.slots
    assert all(slot.state is SlotState.UNKNOWN for slot in snapshot.slots)


def test_writes_raise_rather_than_pretending_a_row_landed() -> None:
    store = StubStore()
    with pytest.raises(NotInMVP):
        store.append(
            NewFact(
                household_id=HouseholdId("hh-1"),
                category="capacity_band",
                body={},
                source_kind=SourceKind.operator_seed,
                source_date=None,
                date_status=DateStatus.undated,
                created_by="test",
            )
        )


def test_a_missing_dsn_is_a_refusal_to_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """Configuration the system refuses to start with, rather than a silent in-memory
    fallback that loses a night's writes."""
    monkeypatch.delenv("MIP_PG_DSN", raising=False)
    with pytest.raises(StoreNotConfigured):
        resolve_dsn()


def test_an_explicit_dsn_wins_over_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://from-env")
    assert resolve_dsn("postgresql://explicit") == "postgresql://explicit"
    assert resolve_dsn() == "postgresql://from-env"


def test_migration_dsn_never_falls_back_to_runtime_dsn(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://runtime")
    monkeypatch.delenv("MIP_PG_MIGRATE_DSN", raising=False)

    assert resolve_migrate_dsn() is None
    assert resolve_migrate_dsn("postgresql://migration") == "postgresql://migration"


def test_legacy_database_url_names_no_longer_select_a_store(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("MIP_PG_DSN", raising=False)
    monkeypatch.setenv("MIP_DATABASE_URL", "postgresql://legacy-namespaced")
    monkeypatch.setenv("DATABASE_URL", "postgresql://legacy-generic")
    with pytest.raises(StoreNotConfigured):
        resolve_dsn()


def test_divergences_from_the_fake_are_written_down_not_discovered() -> None:
    """Other components unit-test against ``InMemoryStore``. Where Postgres deliberately
    behaves differently, that belongs in a list somebody can read — not in a surprise."""
    assert DOCUMENTED_DIVERGENCES
    assert all(len(note) > 40 for note in DOCUMENTED_DIVERGENCES)
