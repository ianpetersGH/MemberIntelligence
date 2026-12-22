"""The territorial inlet at the operator and process boundaries (Phase 4.1)."""

from __future__ import annotations

import io
import os
import subprocess
import sys
import textwrap
from collections.abc import Iterator
from pathlib import Path

import pytest
from fixture_territorial import INSTRUMENT

from mip_orchestrator.cli import main

DSN_ENV_VAR = "MIP_PG_DSN"
pytestmark = pytest.mark.postgres

CONFIG = textwrap.dedent(
    """
    runtime:
      store: "mip_store:open_store"
      deed_feed: "fixture_territorial:deed_feed"
      parcel_feed: "fixture_territorial:parcel_feed"
      territorial_ingest: "mip_ingest.feeds.territorial:TerritorialIngest"
      llm: "fixture_territorial:llm_must_not_build"
      llm_stub: "fixture_territorial:llm_must_not_build"
    """
).strip()


def _dsn() -> str:
    if value := os.environ.get(DSN_ENV_VAR):
        return value
    pytest.skip("the Phase 4.1 CLI persistence audit requires Postgres")


@pytest.fixture
def postgres_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, destructive_postgres_guard
) -> Iterator[tuple[Path, str]]:
    dsn = _dsn()
    from mip_store import PostgresStore

    migration_dsn = os.environ.get("MIP_PG_MIGRATE_DSN")
    prepared = destructive_postgres_guard.migrate(
        dsn,
        migration_dsn,
        lambda: PostgresStore.connect(dsn, migrate=True, migrate_dsn=migration_dsn),
        scope="primary",
    )
    prepared.close()
    # ``INSTRUMENT`` is a fixed, idempotent fixture source record.  Do not delete its
    # source-linked household between tests: provenance deliberately has a restrictive FK
    # and append-only rows must not gain a test-only delete path.  The Postgres CI service
    # is isolated, and each test asserts the same idempotent persisted fixture state.
    path = tmp_path / "territorial.yaml"
    path.write_text(CONFIG)
    monkeypatch.chdir(tmp_path)
    yield path, dsn


def _counts(dsn: str) -> tuple[int, int, int, int, int]:
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        row = store._conn.execute(
            """
            SELECT
                count(DISTINCT d.deed_id) AS deeds,
                count(DISTINCT h.household_id) AS households,
                count(DISTINCT p.person_id) AS people,
                count(DISTINCT f.fact_id) AS facts,
                count(DISTINCT s.slot_name) AS slots
            FROM territorial_deed d
            LEFT JOIN household h ON h.household_id = d.household_id
            LEFT JOIN person p ON p.household_id = h.household_id
            LEFT JOIN fact f ON f.household_id = h.household_id
            LEFT JOIN slot s ON s.household_id = h.household_id
            WHERE d.instrument_ref = %s
            """,
            (INSTRUMENT,),
        ).fetchone()
        assert row is not None
        return tuple(row.values())  # type: ignore[return-value]
    finally:
        store.close()


def _queue_count(dsn: str) -> int:
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        row = store._conn.execute(
            """
            SELECT count(*) AS queued
              FROM candidate_queue q
              JOIN territorial_deed d ON d.deed_id = q.evidence_ref
             WHERE d.instrument_ref = %s
            """,
            (INSTRUMENT,),
        ).fetchone()
        assert row is not None
        return int(row["queued"])
    finally:
        store.close()


def test_mip_ingest_uses_config_named_services_and_postgres_without_constructing_an_llm(
    postgres_config: tuple[Path, str],
) -> None:
    config, dsn = postgres_config
    out = io.StringIO()
    code = main(
        ["--config", str(config), "ingest", "--source", "deeds", "--window", "2026-01"],
        out=out,
    )

    assert code == 0, out.getvalue()
    assert "rows             1" in out.getvalue()
    deeds, households, people, facts, slots = _counts(dsn)
    assert (deeds, households, people, facts) == (1, 1, 1, 1)
    assert slots > 0


def test_reingesting_the_same_window_is_idempotent_across_two_mip_processes(
    postgres_config: tuple[Path, str],
) -> None:
    config, dsn = postgres_config
    mip = Path(sys.executable).with_name("mip")
    assert mip.is_file(), f"the installed mip executable is missing beside {sys.executable}"
    env = os.environ.copy()
    tests_dir = str(Path(__file__).parent)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (tests_dir, env.get("PYTHONPATH", "")) if part
    )
    command = [
        str(mip),
        "--config",
        str(config),
        "ingest",
        "--source",
        "deeds",
        "--window",
        "2026-01",
    ]

    first = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert first.returncode == 0, first.stdout + first.stderr
    after_first = _counts(dsn)

    second = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _counts(dsn) == after_first
    assert after_first[:4] == (1, 1, 1, 1)


def test_detecting_the_same_deed_is_idempotent_across_two_mip_processes(
    postgres_config: tuple[Path, str],
) -> None:
    ingest_config, dsn = postgres_config
    seeded = io.StringIO()
    assert (
        main(
            ["--config", str(ingest_config), "ingest", "--source", "deeds", "--window", "2026-01"],
            out=seeded,
        )
        == 0
    ), seeded.getvalue()

    # The ingest fixture intentionally makes every LLM constructor explode. Detection is
    # allowed to build the ordinary stub because entity deeds may need the composed R3
    # resolver, while this fixture's person deed never calls it.
    detect_config = ingest_config.with_name("detect.yaml")
    detect_config.write_text(
        "runtime:\n"
        "  store: mip_store:open_store\n"
        "  entry_detectors:\n"
        "    - mip_entry.detectors:TerritorialDeedDetector\n"
    )
    mip = Path(sys.executable).with_name("mip")
    assert mip.is_file(), f"the installed mip executable is missing beside {sys.executable}"
    command = [
        str(mip),
        "--config",
        str(detect_config),
        "detect",
        "--since",
        "2026-01-01T00:00:00Z",
    ]
    env = os.environ.copy()

    first = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert first.returncode == 0, first.stdout + first.stderr
    assert _queue_count(dsn) == 1

    second = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert second.returncode == 0, second.stdout + second.stderr
    assert _queue_count(dsn) == 1


# --------------------------------------------------------------------------------------
# --vault-only: capture the perishable raw history without interpreting it
# --------------------------------------------------------------------------------------


def test_vault_only_captures_the_raw_pull_and_writes_no_canonical_rows(
    postgres_config: tuple[Path, str],
) -> None:
    """The whole point of the mode: SalesWeb's ten-year window is rolling, so raw history
    is perishable. Capture it now, decide thresholds and identity later."""
    config, dsn = postgres_config
    before = _counts(dsn)
    out = io.StringIO()
    code = main(
        [
            "--config",
            str(config),
            "ingest",
            "--source",
            "deeds",
            "--window",
            "2026-01",
            "--vault-only",
        ],
        out=out,
    )

    printed = out.getvalue()
    assert code == 0, printed
    assert "(vault-only)" in printed
    assert "source rows       1" in printed
    assert "canonical writes  0" in printed

    # The fixture deliberately persists rows across tests, so the claim worth making is
    # that this command changed nothing — not that the database happened to be empty.
    assert _counts(dsn) == before, (
        "a capture-only pull must not create a household, and must not queue a candidate"
    )


def test_vault_only_still_lands_the_encrypted_artifact(
    postgres_config: tuple[Path, str],
) -> None:
    config, _ = postgres_config
    out = io.StringIO()
    main(
        [
            "--config",
            str(config),
            "ingest",
            "--source",
            "deeds",
            "--window",
            "2026-01",
            "--vault-only",
        ],
        out=out,
    )
    vault_line = next(
        line for line in out.getvalue().splitlines() if line.strip().startswith("vault ")
    )
    artifact = Path(vault_line.split(maxsplit=1)[1].strip())
    assert artifact.is_file(), "the raw pull must be recoverable for a later reprocess"
    assert artifact.read_bytes().startswith(b"gAAAAA"), "vault artifacts are encrypted"


def test_min_consideration_widens_a_capture_pull(postgres_config: tuple[Path, str]) -> None:
    config, _ = postgres_config
    out = io.StringIO()
    code = main(
        [
            "--config",
            str(config),
            "ingest",
            "--source",
            "deeds",
            "--window",
            "2026-01",
            "--vault-only",
            "--min-consideration",
            "1",
        ],
        out=out,
    )
    assert code == 0, out.getvalue()
    assert "min consideration 1" in out.getvalue()


def test_min_consideration_is_refused_on_a_pull_that_writes_canonical_rows(
    postgres_config: tuple[Path, str],
) -> None:
    """Otherwise the qualifying threshold is whatever the last command line said, and a
    household could be created below the floor the operator configured as policy."""
    config, dsn = postgres_config
    before = _counts(dsn)
    out = io.StringIO()
    code = main(
        [
            "--config",
            str(config),
            "ingest",
            "--source",
            "deeds",
            "--window",
            "2026-01",
            "--min-consideration",
            "1",
        ],
        out=out,
    )
    assert code == 2
    assert "requires --vault-only" in out.getvalue()
    assert _counts(dsn) == before, "a refused pull writes nothing"
