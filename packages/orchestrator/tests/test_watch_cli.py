"""Phase 4.5 watch data at the operator and digest composition seams."""

from __future__ import annotations

import io
from datetime import UTC, datetime
from pathlib import Path

import fixture_store
import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import AnchorKind, EventKind, MatchState, PersonKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.watch import Match, RawHit, WatchEvent
from mip_orchestrator.cli import main

HH = HouseholdId("hh-watch-cli")
PERSON = PersonId("person-watch-cli")

CONFIG = """
runtime:
  store: "fixture_store:shared_store"
"""


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    fixture_store.reset()
    (tmp_path / "config.yaml").write_text(CONFIG)
    store = fixture_store.shared_store()
    store.create_household(
        HH,
        "Watch CLI Household",
        people=[
            Person(
                person_id=PERSON,
                household_id=HH,
                full_name="Jordan Vale",
                kind=PersonKind.member,
            )
        ],
    )


def _run(*args: str) -> tuple[int, str]:
    out = io.StringIO()
    return main(["--config", "config.yaml", *args], out=out), out.getvalue()


def test_mip_status_watch_lists_only_the_operator_bucket() -> None:
    store = fixture_store.shared_store()
    hit = RawHit(
        hit_id="hit-cli",
        feed_id="fixture",
        url="https://news.test/cli",
        dedupe_hash="dedupe-cli",
    )
    store.record_raw_hit(hit)
    store.record_match(
        Match(
            match_id="match-cli",
            hit_id=hit.hit_id,
            person_id=PERSON,
            score=0.5,
            anchors_hit=[AnchorKind.employer],
            state=MatchState.possible,
        )
    )
    code, output = _run("status", "--watch")
    assert code == 0
    assert "watch operator bucket" in output and "match-cli" in output


def test_mip_digest_reads_watch_events_and_renders_their_source() -> None:
    store = fixture_store.shared_store()
    store.record(
        WatchEvent(
            person_id=PERSON,
            kind=EventKind.milestone,
            occurred_at=datetime(2026, 7, 30, tzinfo=UTC),
            summary="Appointed chair of Synthetic Labs",
            evidence={"source_url": "https://news.test/synthetic-appointment"},
        )
    )
    code, output = _run("digest")
    assert code == 0, output
    [written] = list((Path.cwd() / "out").glob("digest-*.md"))
    body = written.read_text()
    assert "Appointed chair of Synthetic Labs" in body
    assert "https://news.test/synthetic-appointment" in body
