"""Phase 5.4's zero-model, zero-network operator health surface."""

from __future__ import annotations

import io
from datetime import UTC, datetime, timedelta
from pathlib import Path

import fixture_llm
import fixture_status_transport
import fixture_store
import pytest

from mip_contracts.domain import DialValue, Person
from mip_contracts.enums import AnchorKind, MatchState, PersonKind, RenderKind, StageStatus
from mip_contracts.ids import HouseholdId, Money, PersonId, RunId
from mip_contracts.render import RenderDoc
from mip_contracts.watch import AnchorIndexRow, Match, RawHit
from mip_orchestrator.cli import main
from mip_orchestrator.run_state import JsonFileRunStateStore, completion_row

GLOBAL = HouseholdId("cadence-global")
HOUSEHOLD = HouseholdId("hh-status")
PERSON = PersonId("person-status")

CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  llm: "fixture_llm:service"
  llm_config_builder: "fixture_llm:build_config"
  fastlane_transport: "fixture_status_transport:RefusingTransport"
llm:
  routing: []
"""


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    fixture_store.reset()
    fixture_llm.reset()
    fixture_status_transport.reset()
    (tmp_path / "config.yaml").write_text(CONFIG)
    return tmp_path


def _run() -> tuple[int, str]:
    out = io.StringIO()
    return main(["--config", "config.yaml", "status"], out=out), out.getvalue()


def _cadence_rows(now: datetime) -> None:
    state = JsonFileRunStateStore(Path(".mip/run_state.json"))
    state.record(
        completion_row(
            RunId("run-nightly-2026-06"), GLOBAL, "ingest", StageStatus.advanced, Money("0"), at=now
        )
    )
    state.record(
        completion_row(
            RunId("run-nightly-cycle-2026-07-01"),
            GLOBAL,
            "nightly",
            StageStatus.advanced,
            Money("0"),
            at=now,
        )
    )
    state.record(
        completion_row(
            RunId("run-weekly-2026-07-31"),
            GLOBAL,
            "weekly",
            StageStatus.advanced,
            Money("0"),
            at=now,
        )
    )


def test_status_reports_cadence_dials_rejections_watch_panel_fastlane_and_bench_sections() -> None:
    now = datetime.now(tz=UTC)
    _cadence_rows(now)
    store = fixture_store.shared_store()
    store.create_household(
        HOUSEHOLD,
        "Status Household",
        people=[
            Person(
                person_id=PERSON,
                household_id=HOUSEHOLD,
                full_name="Status Person",
                kind=PersonKind.member,
            )
        ],
    )
    store.set("surfacing_bar", 0.15, "fixture threshold")
    iso = now.isocalendar()
    store.dials[f"panel_week:{iso.year}-W{iso.week:02d}"] = DialValue(
        dial=f"panel_week:{iso.year}-W{iso.week:02d}", value=1, reason="fixture panel", set_at=now
    )
    store.record_fastlane_heartbeat(at=now)
    store.record_fastlane_latency(latency_seconds=27.0, at=now)
    rejected = store.create_draft(RenderDoc(kind=RenderKind.digest))
    store.record_render_rejection(rejected, ["fixture_rejection: fixture detail"])
    hit = RawHit(
        hit_id="status-hit",
        feed_id="fixture",
        url="https://fixture.test/status",
        fetched_at=now - timedelta(days=2),
        dedupe_hash="status-dedupe",
    )
    store.record_raw_hit(hit)
    store.record_match(
        Match(
            match_id="status-match",
            hit_id=hit.hit_id,
            person_id=PERSON,
            score=0.5,
            anchors_hit=[AnchorKind.employer],
            state=MatchState.possible,
        )
    )
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=PERSON,
                anchor_kind=AnchorKind.employer,
                value_normalized="fixture labs",
                confirmed_at=now.date(),
            )
        ]
    )
    Path("out").mkdir()
    Path("out/bench-2026-07-30.md").write_text("fixture bench")

    code, output = _run()

    assert code == 0, output
    for section in ("cadence", "dials", "rejections", "watch", "panel", "fastlane", "bench"):
        assert section in output
    assert f"last nightly       {now.isoformat()}" in output
    assert f"last weekly        {now.isoformat()}" in output
    assert "next deed window   2026-07" in output
    assert "value=0.15 floor=0.05 reason=fixture threshold" in output
    assert "fixture_rejection  1" in output
    assert "operator bucket    1" in output
    assert "last push latency  27.0s" in output
    assert "newest report      2026-07-30" in output


def test_status_on_an_empty_store_reports_absence_honestly_rather_than_raising() -> None:
    code, output = _run()

    assert code == 0, output
    assert "— no completed deed window recorded" in output
    assert "— no dial rows" in output
    assert "— none in the last 4 weeks" in output
    assert "operator bucket    0" in output
    assert "— never built (stale)" in output
    assert "newest report      never run" in output


def test_status_makes_zero_model_calls_and_zero_network_requests() -> None:
    code, output = _run()

    assert code == 0, output
    assert fixture_llm.last() is None, "Foundation must not construct a model service"
    assert fixture_status_transport.CONSTRUCTIONS == 0
    assert fixture_status_transport.REQUESTS == 0
