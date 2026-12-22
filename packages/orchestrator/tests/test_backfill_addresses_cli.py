"""``mip backfill-addresses`` at the operator boundary (ADR-0029, issue #589).

The command is exercised through ``main`` with the same config-named fixture feeds the
``mip ingest`` audit uses; only the store is swapped for the in-memory one, by handing it
to ``build_foundation`` where the command builds its foundation, so no DSN is needed.
"""

from __future__ import annotations

import io
import textwrap
from pathlib import Path

import pytest
from fixture_territorial import INSTRUMENT

from mip_contracts.testing import InMemoryStore
from mip_orchestrator.cli import data_in, main
from mip_orchestrator.composition import build_foundation

STREET = "41 FIXTURE RIDGE RD"
MAILING = "41 Fixture Ridge Road, Alderbrook, NY 00041"


@pytest.fixture
def cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, InMemoryStore]:
    config = tmp_path / "territorial.yaml"
    config.write_text(
        textwrap.dedent(
            f"""
            runtime:
              store: "mip_contracts.testing.memory_store:InMemoryStore"
              deed_feed: "fixture_territorial:deed_feed"
              parcel_feed: "fixture_territorial:parcel_feed"
              territorial_ingest: "mip_ingest.feeds.territorial:TerritorialIngest"
              llm: "fixture_territorial:llm_must_not_build"
              llm_stub: "fixture_territorial:llm_must_not_build"
              vault_dir: {tmp_path / "vault"}
              state_dir: {tmp_path / ".mip"}
              out_dir: {tmp_path / "out"}
            """
        ).strip()
    )
    store = InMemoryStore()

    def foundation_over_the_shared_store(**kwargs: object) -> object:
        return build_foundation(store=store, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(data_in, "build_foundation", foundation_over_the_shared_store)
    return config, store


def _blank(store: InMemoryStore) -> None:
    for deed_id, row in list(store.territorial_deeds.items()):
        store.territorial_deeds[deed_id] = row.model_copy(
            update={"property_address": None, "tax_mailing_address": None}
        )


def _ingest(config: Path) -> None:
    out = io.StringIO()
    code = main(
        ["--config", str(config), "ingest", "--source", "deeds", "--window", "2026-01"], out=out
    )
    assert code == 0, out.getvalue()


def test_backfill_restores_the_street_from_the_vault_and_prints_the_counts(
    cli: tuple[Path, InMemoryStore],
) -> None:
    config, store = cli
    _ingest(config)
    _blank(store)
    out = io.StringIO()

    code = main(["--config", str(config), "backfill-addresses"], out=out)

    printed = out.getvalue()
    assert code == 0, printed
    assert "rows             1" in printed
    assert "filled           1" in printed
    assert "parcels-pulled   0" in printed
    [row] = store.territorial_deeds.values()
    assert row.instrument_ref == INSTRUMENT
    assert row.property_address == STREET
    assert row.tax_mailing_address is None


def test_with_parcels_fills_the_mailing_line_from_the_config_named_parcel_feed(
    cli: tuple[Path, InMemoryStore],
) -> None:
    config, store = cli
    _ingest(config)
    _blank(store)
    out = io.StringIO()

    code = main(["--config", str(config), "backfill-addresses", "--with-parcels"], out=out)

    assert code == 0, out.getvalue()
    assert "parcels-pulled   1" in out.getvalue()
    [row] = store.territorial_deeds.values()
    assert (row.property_address, row.tax_mailing_address) == (STREET, MAILING)


def test_dry_run_prints_the_plan_and_writes_nothing(cli: tuple[Path, InMemoryStore]) -> None:
    config, store = cli
    _ingest(config)
    _blank(store)
    out = io.StringIO()

    code = main(
        ["--config", str(config), "backfill-addresses", "--dry-run", "--with-parcels"], out=out
    )

    printed = out.getvalue()
    assert code == 0, printed
    assert "(dry-run)" in printed
    assert "filled           1" in printed
    assert "canonical writes 0" in printed
    [row] = store.territorial_deeds.values()
    assert row.property_address is None and row.tax_mailing_address is None


def test_a_second_run_is_idempotent(cli: tuple[Path, InMemoryStore]) -> None:
    config, store = cli
    _ingest(config)
    _blank(store)
    main(["--config", str(config), "backfill-addresses", "--with-parcels"], out=io.StringIO())
    out = io.StringIO()

    code = main(["--config", str(config), "backfill-addresses", "--with-parcels"], out=out)

    assert code == 0, out.getvalue()
    assert "already-filled   1" in out.getvalue()
    assert "filled           0" in out.getvalue()
