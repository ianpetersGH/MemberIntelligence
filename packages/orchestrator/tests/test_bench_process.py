"""Phase 4.8 process-boundary audit for cache, persistence and marginal spend."""

from __future__ import annotations

import os
import re
import subprocess
import sys
import textwrap
import uuid
from pathlib import Path

import pytest

DSN_ENV_VAR = "MIP_PG_DSN"


def _config(household: str, base_producer: str, producer: str, reviewer: str) -> str:
    return textwrap.dedent(
        f"""
        runtime:
          store: "mip_store:open_store"
          llm: "fixture_bench_process:recorded_llm"
          state_dir: ".mip"
          vault_dir: "vault"
          out_dir: "out"
        routing:
          entries:
            - task: research_r2
              chain: [{base_producer}]
            - task: research_review
              chain: [{reviewer}]
        llm:
          routing:
            - task: research_r2
              chain: [{base_producer}]
            - task: research_review
              chain: [{reviewer}]
          pricing:
            {base_producer}: {{input_per_mtok: "1", output_per_mtok: "1"}}
            {producer}: {{input_per_mtok: "1", output_per_mtok: "1"}}
            {reviewer}: {{input_per_mtok: "1", output_per_mtok: "1"}}
        bench:
          roster:
            - household_id: "{household}"
              anchor_provenance: operator
              truth_anchors:
                - {{value: "Example Geography", kind: proper_noun}}
              rank: 1
          tiers:
            - name: recorded-production-r2
              chain: [{producer}]
              rank: 1
          ceiling_usd_total: "1.00"
          reserve_usd_per_run: "0.01"
          citation_sample_size: 1
        """
    ).strip()


def _counts(dsn: str, household: str, producer: str, reviewer: str) -> tuple[int, int, str]:
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        runs = store._conn.execute(
            "SELECT count(*) AS n FROM research_run WHERE household_id = %s", (household,)
        ).fetchone()["n"]
        calls = store._conn.execute(
            "SELECT count(*) AS n, COALESCE(sum(cost), 0) AS cost "
            "FROM call_log WHERE model IN (%s, %s)",
            (producer, reviewer),
        ).fetchone()
        return int(runs), int(calls["n"]), str(calls["cost"])
    finally:
        store.close()


def _cleanup(dsn: str, producer: str, reviewer: str) -> None:
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        # The fixture's seed has an immutable source_record.  Deleting its household would
        # either violate the restrictive provenance FK or weaken that rail, so source-linked
        # fixture data remains in the isolated test database.  The random probe keeps each
        # process test independent; call logs are ordinary derived test telemetry and safe
        # to clear narrowly.
        store._conn.execute("DELETE FROM call_log WHERE model IN (%s, %s)", (producer, reviewer))
    finally:
        store.close()


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get(DSN_ENV_VAR),
    reason="two-process bench cache audit requires the Postgres leg",
)
def test_bench_cache_and_zero_marginal_spend_survive_two_mip_processes(
    tmp_path: Path, destructive_postgres_guard
) -> None:
    """V4: two installed CLI processes share the production R2 cache through Postgres."""
    from mip_store import PostgresStore

    dsn = os.environ[DSN_ENV_VAR]
    migration_dsn = os.environ.get("MIP_PG_MIGRATE_DSN")
    prepared = destructive_postgres_guard.migrate(
        dsn,
        migration_dsn,
        lambda: PostgresStore.connect(dsn, migrate=True, migrate_dsn=migration_dsn),
        scope="primary",
    )
    prepared.close()
    probe = uuid.uuid4().hex[:12]
    producer = f"fixture/bench-producer-{probe}"
    base_producer = f"fixture/base-producer-{probe}"
    reviewer = f"fixture/bench-reviewer-{probe}"
    config = tmp_path / "config.yaml"
    seed = tmp_path / "member.yaml"
    config.write_text(_config("hh-before-seed", base_producer, producer, reviewer))
    seed.write_text(
        textwrap.dedent(
            f"""
            person:
              name: "Bench Process {probe}"
              municipality: "Alderbrook, NY"
              age_band: "50s"
            kind: member
            """
        ).strip()
    )

    mip = Path(sys.executable).with_name("mip")
    assert mip.is_file(), f"the installed mip executable is missing beside {sys.executable}"
    env = os.environ.copy()
    env.pop("MIP_LLM_GATEWAY_API_KEY", None)
    env.pop("OPENROUTER_API_KEY", None)
    tests_dir = str(Path(__file__).parent)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (tests_dir, env.get("PYTHONPATH", "")) if part
    )

    household: str | None = None
    try:
        seeded = subprocess.run(
            [str(mip), "--config", str(config), "seed", str(seed), "--kind", "member"],
            cwd=tmp_path,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )
        assert seeded.returncode == 0, seeded.stdout + seeded.stderr
        match = re.search(r"^seeded\s+(hh-\S+)", seeded.stdout, flags=re.MULTILINE)
        assert match is not None, seeded.stdout
        household = match.group(1)
        config.write_text(_config(household, base_producer, producer, reviewer))
        command = [str(mip), "--config", str(config), "bench"]

        first = subprocess.run(
            command, cwd=tmp_path, env=env, text=True, capture_output=True, check=False
        )
        assert first.returncode == 0, first.stdout + first.stderr
        first_report = next((tmp_path / "out").glob("bench-*.md")).read_text()
        after_first = _counts(dsn, household, producer, reviewer)

        second = subprocess.run(
            command, cwd=tmp_path, env=env, text=True, capture_output=True, check=False
        )
        assert second.returncode == 0, second.stdout + second.stderr
        second_report = next((tmp_path / "out").glob("bench-*.md")).read_text()
        after_second = _counts(dsn, household, producer, reviewer)

        assert after_first[0] == 1, "the first bench persisted one ordinary research_run"
        assert after_first[1] == 2, "one producer and one production reviewer call were logged"
        assert after_second == after_first, (
            "the second process wrote no run and spent no model money"
        )
        # The measured marginal cost is the complete producer + production-reviewer path.
        assert "| no |" in first_report and "$0.0200 |" in first_report
        assert "| yes |" in second_report and "$0.0000 |" in second_report
        assert "spend       $0 / $1.00" in second.stdout
    finally:
        _cleanup(dsn, producer, reviewer)
