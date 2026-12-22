"""The `mip backtest` commands are real, offline, and cannot be talked into a claim."""

from __future__ import annotations

import argparse
import io
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "packages" / "backtest" / "tests"))

from golden_corpus import golden_corpus, install_golden_corpus  # noqa: E402

from mip_contracts.config import AppConfig  # noqa: E402
from mip_contracts.testing import InMemoryStore  # noqa: E402
from mip_orchestrator.cli import build_parser  # noqa: E402
from mip_orchestrator.cli.backtest import cmd_backtest, load_cohort_spec  # noqa: E402


@pytest.fixture
def wired(monkeypatch, tmp_path):
    corpus = golden_corpus()
    store = InMemoryStore()
    install_golden_corpus(store, corpus)

    class Foundation:
        def __init__(self, store):
            self.store = store
            self.config = AppConfig()

    foundation = Foundation(store)
    monkeypatch.setattr("mip_orchestrator.cli.backtest.build_foundation", lambda **_: foundation)

    document = corpus.spec.model_dump(mode="json")
    path = tmp_path / "cohort.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    return corpus, store, path


def test_the_backtest_cli_parses_run_report_and_tune() -> None:
    parser = build_parser()
    run = parser.parse_args(
        ["backtest", "run", "--cohort", "spec.json", "--store-scope", "fixture"]
    )
    assert (run.command, run.backtest_action, run.store_scope) == ("backtest", "run", "fixture")
    report = parser.parse_args(["backtest", "report", "run-1", "--format", "markdown"])
    assert (report.backtest_action, report.format) == ("report", "markdown")
    tune = parser.parse_args(["backtest", "tune", "run-1"])
    assert tune.backtest_action == "tune"

    # No flag skips the rails, relabels origin, or promotes a candidate.
    for forbidden in ("--skip-leakage", "--origin", "--promote", "--no-rails"):
        with pytest.raises(SystemExit):
            parser.parse_args(["backtest", "run", "--cohort", "s.json", forbidden, "x"])


def test_backtest_run_report_and_tune_are_offline_and_honestly_labelled(wired, monkeypatch) -> None:
    def forbidden_network(*args, **kwargs):
        del args, kwargs
        raise AssertionError("the backtest CLI attempted network access")

    monkeypatch.setattr("socket.create_connection", forbidden_network)
    corpus, store, path = wired

    out = io.StringIO()
    code = cmd_backtest(
        argparse.Namespace(
            config=None,
            backtest_action="run",
            cohort=str(path),
            store_scope="fixture",
            claim_token="c" * 64,
        ),
        out,
    )
    assert code == 0
    run_document = json.loads(out.getvalue())
    run_id = run_document["receipt"]["run_id"]
    assert run_document["receipt"]["state"] == "complete"
    assert len(run_document["results"]) == 2

    out = io.StringIO()
    assert (
        cmd_backtest(
            argparse.Namespace(
                config=None, backtest_action="report", run_id=run_id, format="markdown"
            ),
            out,
        )
        == 0
    )
    markdown = out.getvalue()
    assert "**This backtest ran on synthetic data.**" in markdown
    assert markdown.index("synthetic — not club evidence") < markdown.index("## Measurements")

    out = io.StringIO()
    assert (
        cmd_backtest(argparse.Namespace(config=None, backtest_action="tune", run_id=run_id), out)
        == 0
    )
    tuned = json.loads(out.getvalue())
    assert tuned["promoted"] is False
    assert "Phase 8.7" in tuned["promotion_surface"]


def test_a_cohort_file_cannot_carry_a_hand_edited_checksum(wired) -> None:
    corpus, _store, path = wired
    document = json.loads(path.read_text())
    document["content_checksum"] = "0" * 64
    document["cohort_id"] = "backtest-cohort-" + "0" * 64
    path.write_text(json.dumps(document), encoding="utf-8")
    # The loader derives identity rather than trusting the file, so the forged pair is
    # simply discarded and the honest identity is recomputed.
    assert load_cohort_spec(path).cohort_id == corpus.spec.cohort_id


def test_a_scope_mismatch_refuses_the_run(wired) -> None:
    _corpus, _store, path = wired
    out = io.StringIO()
    code = cmd_backtest(
        argparse.Namespace(
            config=None,
            backtest_action="run",
            cohort=str(path),
            store_scope="production",
            claim_token="d" * 64,
        ),
        out,
    )
    assert code == 2
    assert "declares evidence scope fixture" in out.getvalue()
