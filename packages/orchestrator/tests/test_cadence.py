"""Standing cadence order, replay, resume, and re-sweep proofs (Phase 4.7)."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event, RLock, Thread
from types import SimpleNamespace

import pytest

from mip_contracts.activation import (
    CapabilityKey,
    SourceUseTerms,
)
from mip_contracts.config import AppConfig
from mip_contracts.domain import Person, ScoreRow
from mip_contracts.entry import CandidateEvent
from mip_contracts.enums import (
    AnchorKind,
    CapabilityKind,
    CommercialBasis,
    EntryKind,
    PersonKind,
    Quadrant,
    RenderKind,
    RenderStatus,
    Tier,
)
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.ingest import DateRange
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.render import RenderDoc, RenderPeriod
from mip_contracts.research import ResearchRunRecord
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import AnchorIndexRow
from mip_orchestrator import InMemoryRunStateStore, cadence
from mip_orchestrator.activation import CapabilityContext, reconcile_capability
from mip_orchestrator.budget import BudgetBook

DSN_ENV_VAR = "MIP_PG_DSN"
NOW = datetime(2026, 7, 31, 12, tzinfo=UTC)


def test_weekly_scope_claims_every_provisional_effect_before_aggregate_spend() -> None:
    effect_id = "candidate-admission-" + "b" * 64

    class Store:
        def __init__(self) -> None:
            self.lock = RLock()
            self.spendable = True
            self.claimed = Event()

        def first_party_execution_authorizations(self):  # noqa: ANN201
            if not self.spendable:
                raise PermissionError("config drift made admission unspendable")
            return ((HouseholdId("hh-weekly-canonical"), effect_id),)

        @contextmanager
        def candidate_execution(self, household_id, requested_effect):  # noqa: ANN001,ANN201
            assert household_id == "hh-weekly-canonical"
            assert requested_effect == effect_id
            with self.lock:
                if not self.spendable:
                    raise PermissionError("config drift made admission unspendable")
                self.claimed.set()
                yield effect_id

        def drift_config(self) -> None:
            with self.lock:
                self.spendable = False

    store = Store()
    composition = SimpleNamespace(store=store)
    release = Event()
    scope_done = Event()

    def weekly_effects() -> None:
        with cadence._first_party_execution_scope(composition):
            assert release.wait(2)
        scope_done.set()

    weekly = Thread(target=weekly_effects)
    weekly.start()
    assert store.claimed.wait(2)
    drift_done = Event()

    def drift() -> None:
        store.drift_config()
        drift_done.set()

    mutation = Thread(target=drift)
    mutation.start()
    assert not drift_done.wait(0.05), "config drift must wait behind weekly's claimed effects"
    release.set()
    weekly.join(2)
    mutation.join(2)
    assert scope_done.is_set() and drift_done.is_set()

    with (
        pytest.raises(PermissionError, match="config drift"),
        cadence._first_party_execution_scope(composition),
    ):
        raise AssertionError("unspendable weekly scope must never be entered")


def test_nightly_runs_its_phases_in_order_and_reports_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    reports: list[str] = []

    class RunState(InMemoryRunStateStore):
        pass

    runtime = SimpleNamespace(
        anchor_rebuild="anchors",
        graph_rebuild="graph",
        affiliation_rebuild="affiliation",
    )
    composition = SimpleNamespace(
        run_state=RunState(),
        runtime=runtime,
        store=SimpleNamespace(fire=lambda event: None),
        config=AppConfig(),
        detect_entries=lambda since: calls.append("detectors") or [],
    )

    monkeypatch.setattr(
        cadence,
        "_run_territorial_ingest",
        lambda composition, window: calls.append("ingest") or SimpleNamespace(rows=0),
    )
    monkeypatch.setattr(cadence, "_queue_rows", lambda composition: [])
    monkeypatch.setattr(
        cadence,
        "_poll_feeds",
        lambda composition: calls.append("polls") or (0, 0),
    )
    monkeypatch.setattr(
        cadence,
        "maintain_queue",
        lambda **kwargs: calls.append("queue") or {"expired": 0, "requeued": 0},
    )
    monkeypatch.setattr(
        cadence,
        "run_retention",
        lambda *args, **kwargs: (
            calls.append("retention") or SimpleNamespace(summary=lambda: "dry-run")
        ),
    )

    def load(reference: str):
        if reference == "anchors":
            return lambda **kwargs: calls.append("anchors") or SimpleNamespace(anchor_count=0)
        if reference == "graph":
            return lambda **kwargs: (
                calls.append("graph")
                or SimpleNamespace(edge_count=0, expired_count=0, copresence_gated=True)
            )
        if reference == "affiliation":
            return lambda **kwargs: (
                calls.append("affiliation") or SimpleNamespace(edge_count=0, path_count=0)
            )
        raise AssertionError(reference)

    monkeypatch.setattr(cadence, "load_entrypoint", load)
    result = cadence.run_nightly(
        composition,
        clock=lambda: NOW,
        reporter=lambda phase: reports.append(phase.name),
    )

    assert calls == [
        "ingest",
        "detectors",
        "anchors",
        "graph",
        "affiliation",
        "polls",
        "queue",
        "retention",
    ]
    assert reports == [
        "ingest",
        "canonical-sources",
        "detectors",
        "anchors",
        "graph",
        "affiliation",
        "activation",
        "polls",
        "queue",
        "profile-refresh",
        "retention",
    ]
    assert [phase.name for phase in result.phases] == reports


def test_nightly_profile_refresh_runs_only_due_profiles_without_an_operator_trigger(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ADR-0023's scheduler is a real cadence effect, not an unused helper."""

    from mip_contracts.enums import CallSite, IdentityStatus, ReviewState, RunOutcome
    from mip_research import stages

    household = HouseholdId("hh-283-cadence-refresh")
    alice, bob = PersonId("alice-refresh"), PersonId("bob-refresh")
    store = InMemoryStore()
    store.create_household(
        household,
        "Cadence refresh household",
        people=[
            Person(
                person_id=alice,
                household_id=household,
                full_name="Alice Refresh",
                kind=PersonKind.candidate,
            ),
            Person(
                person_id=bob,
                household_id=household,
                full_name="Bob Refresh",
                kind=PersonKind.household_member,
            ),
        ],
    )
    profiles = {
        person: store.instantiate_profile(
            PersonProfile(
                profile_id=ProfileId(f"profile-{person}"),
                household_id=household,
                person_id=person,
                display_name=str(person).replace("-refresh", "").title(),
                instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
                instantiation_source_ref=f"patron_crm:{person}",
                instantiated_at=NOW - timedelta(days=180),
            )
        )
        for person in (alice, bob)
    }
    store.record_profile_research_posture(
        str(profiles[bob].profile_id),
        ProfileResearchPosture.ambiguous,
        attempted_at=NOW - timedelta(days=180),
        next_refresh_due_at=NOW,
    )
    calls: dict[PersonId, list[CallSite]] = {alice: [], bob: []}

    class _RefreshPass:
        last_cache_hit = False

        def __init__(self, *, profile: PersonProfile, **_kwargs: object) -> None:
            self.profile = profile

        def research(
            self,
            _seed: object,
            call_site: CallSite = CallSite.R2,
            _ttl_window: str = "current",
        ) -> ResearchRunRecord:
            calls[self.profile.person_id].append(call_site)
            return ResearchRunRecord(
                run_id=RunId(f"refresh-{self.profile.person_id}-{call_site.value}"),
                household_id=household,
                profile_id=self.profile.profile_id,
                person_id=self.profile.person_id,
                call_site=call_site,
                prompt_version="12-v2.2",
                identity_status=IdentityStatus.AMBIGUOUS,
                ambiguous_candidates=["same-name fixture"],
                outcome=RunOutcome.completed,
                review_state=ReviewState.passed,
                cost=Money("0.10"),
                cache_key=f"refresh|{self.profile.profile_id}|{call_site.value}",
                completed_at=NOW,
            )

    monkeypatch.setattr(stages, "ResearchPass", _RefreshPass)
    runtime = SimpleNamespace(
        anchor_rebuild="anchors",
        graph_rebuild="graph",
        affiliation_rebuild="affiliation",
        profile_refresh="profile-refresh",
    )
    composition = SimpleNamespace(
        run_state=InMemoryRunStateStore(),
        runtime=runtime,
        store=store,
        config=AppConfig(),
        llm=object(),
        gates=object(),
        budgets=BudgetBook(per_record_ceiling=Money("2.40")),
        first_party_sources=lambda: SimpleNamespace(apply=lambda _request: None),
        detect_entries=lambda _since: [],
    )
    monkeypatch.setattr(
        cadence,
        "_run_territorial_ingest",
        lambda _composition, _window: SimpleNamespace(rows=0),
    )
    monkeypatch.setattr(cadence, "_queue_rows", lambda _composition: [])
    monkeypatch.setattr(cadence, "_poll_feeds", lambda _composition: (0, 0))
    monkeypatch.setattr(
        cadence,
        "maintain_queue",
        lambda **_kwargs: {"expired": 0, "requeued": 0},
    )
    monkeypatch.setattr(
        cadence,
        "run_retention",
        lambda *_args, **_kwargs: SimpleNamespace(summary=lambda: "dry-run"),
    )

    def load(reference: str):
        if reference == "anchors":
            return lambda **_kwargs: SimpleNamespace(anchor_count=0)
        if reference == "graph":
            return lambda **_kwargs: SimpleNamespace(
                edge_count=0,
                expired_count=0,
                copresence_gated=True,
            )
        if reference == "affiliation":
            return lambda **_kwargs: SimpleNamespace(edge_count=0, path_count=0)
        if reference == "profile-refresh":
            return stages.run_due_profile_refreshes
        raise AssertionError(reference)

    monkeypatch.setattr(cadence, "load_entrypoint", load)
    first = cadence.run_nightly(composition, clock=lambda: NOW)
    second = cadence.run_nightly(composition, clock=lambda: NOW)

    assert calls == {alice: [], bob: [CallSite.R1, CallSite.R2]}
    assert store.queue == [], "the due profile was not manufactured as an operator/queue event"
    assert next(phase for phase in first.phases if phase.name == "profile-refresh").skipped is False
    assert next(phase for phase in second.phases if phase.name == "profile-refresh").skipped is True


def test_the_resweep_requeues_a_stale_household_and_respects_cooldowns() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-resweep")
    person = PersonId("person-resweep")
    store.create_household(
        household,
        "Re-sweep Household",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Re Sweep",
                kind=PersonKind.candidate,
            )
        ],
    )
    fired_at = NOW - timedelta(days=100)
    store.fire(
        CandidateEvent(
            household=household,
            person=person,
            kind=EntryKind.territorial,
            strength=0.65,
            surfaced_by="Territorial original",
            fired_at=fired_at,
            cooldown_until=fired_at + timedelta(days=30),
        )
    )
    store.record_score(
        ScoreRow(
            household_id=household,
            fit=50,
            evidence_strength=50,
            completeness=0.5,
            quadrant=Quadrant.strong,
            tier=Tier.B,
            model_version="test",
            computed_at=fired_at,
        )
    )
    composition = SimpleNamespace(
        store=store,
        config=AppConfig.model_validate({"cadence": {"resweep_days": 60}}),
        runtime=SimpleNamespace(queue_rows="mip_entry.queue:read_queue"),
    )

    first = cadence.maintain_queue(composition=composition, now=NOW)
    assert first == {"expired": 1, "requeued": 1}
    assert len(store.queue) == 2
    assert store.queue[-1].entry is EntryKind.territorial
    assert store.queue[-1].cooldown_until == NOW + timedelta(days=30)

    second = cadence.maintain_queue(composition=composition, now=NOW)
    assert second["requeued"] == 0
    assert len(store.queue) == 2


def test_resweep_requeues_without_separate_permission_state() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-resweep")
    person = PersonId("person-resweep")
    store.create_household(
        household,
        "Re-sweep Private",
        municipality="Alderbrook",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Re Sweep Private",
                kind=PersonKind.candidate,
            )
        ],
    )
    fired_at = NOW - timedelta(days=100)
    store.fire(
        CandidateEvent(
            household=household,
            person=person,
            kind=EntryKind.territorial,
            strength=0.65,
            surfaced_by="Territorial original",
            fired_at=fired_at,
            cooldown_until=fired_at + timedelta(days=30),
        )
    )
    composition = SimpleNamespace(
        store=store,
        config=AppConfig.model_validate({"cadence": {"resweep_days": 60}}),
        runtime=SimpleNamespace(queue_rows="mip_entry.queue:read_queue"),
    )

    assert cadence.maintain_queue(composition=composition, now=NOW) == {
        "expired": 1,
        "requeued": 1,
    }
    assert len(store.queue) == 2


def test_dry_run_touches_nothing() -> None:
    reports: list[str] = []
    result = cadence.run_nightly(
        object(),  # type: ignore[arg-type] - any attribute access would fail the proof
        dry_run=True,
        clock=lambda: NOW,
        reporter=lambda phase: reports.append(phase.name),
    )
    assert reports == [
        "ingest",
        "canonical-sources",
        "detectors",
        "anchors",
        "graph",
        "affiliation",
        "activation",
        "polls",
        "queue",
        "profile-refresh",
        "retention",
    ]
    assert all(phase.skipped for phase in result.phases)


@pytest.mark.parametrize("kind", list(RenderKind))
@pytest.mark.parametrize("status", list(RenderStatus))
def test_digest_period_boundary_enumerates_kind_and_status_complements(
    kind: RenderKind, status: RenderStatus
) -> None:
    store = InMemoryStore()
    period = DateRange(start=NOW.date() - timedelta(days=7), end=NOW.date())
    render_id = store.create_draft(RenderDoc(kind=kind, title=cadence.digest_title(period)))
    if status is not RenderStatus.draft:
        store.transition(render_id, RenderStatus.review_pending, "test")
    if status not in {RenderStatus.draft, RenderStatus.review_pending}:
        store.transition(render_id, RenderStatus.review_passed, "test")
    if status in {RenderStatus.delivered, RenderStatus.actioned, RenderStatus.dismissed}:
        store.transition(render_id, RenderStatus.delivered, "test")
    if status in {RenderStatus.actioned, RenderStatus.dismissed}:
        store.transition(render_id, status, "test")

    expected = (
        render_id
        if kind is RenderKind.digest
        and status in {RenderStatus.delivered, RenderStatus.actioned, RenderStatus.dismissed}
        else None
    )
    assert store.delivered_digest(period) == expected


def test_nightly_feed_poll_routes_confirmed_hits_and_dedupes_replay() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-watch-cadence")
    person = PersonId("person-watch-cadence")
    store.create_household(
        household,
        "Avery Stone Household",
        people=[
            Person(
                person_id=person,
                household_id=household,
                full_name="Avery Stone",
                kind=PersonKind.member,
            )
        ],
    )
    store.replace_anchor_index(
        [
            AnchorIndexRow(
                person_id=person,
                anchor_kind=AnchorKind.name_variant,
                value_normalized="avery stone",
                confirmed_at=NOW.date(),
            ),
            AnchorIndexRow(
                person_id=person,
                anchor_kind=AnchorKind.employer,
                value_normalized="northstar capital",
                confirmed_at=NOW.date(),
            ),
        ]
    )
    url = "https://example.test/feed.xml"
    xml = """<rss><channel><item><title>Avery Stone appointed at Northstar Capital</title>
    <link>https://example.test/story</link><description>Appointment announced.</description>
    </item></channel></rss>"""
    capability = CapabilityKey(kind=CapabilityKind.watch_feed, instance="fixture")
    config = AppConfig.model_validate(
        {
            "activation": {
                "capabilities": [{"capability": capability.model_dump(), "desired_state": "active"}]
            },
            "watch": {"feeds": [{"feed_id": "fixture", "url": url}]},
        }
    )
    store.append_source_use_terms(
        SourceUseTerms(
            capability=capability,
            terms_ref="terms:fixture-watch",
            permitted_uses=("research",),
            commercial_basis=CommercialBasis.none_required,
            recorded_by="operator",
            recorded_at=NOW,
        )
    )
    reconcile_capability(
        config,
        store,
        capability,
        credentials={},
        credential_references=(),
        now=NOW,
    )
    composition = SimpleNamespace(
        store=store,
        config=config,
        runtime=SimpleNamespace(
            feed_transport="mip_watch.feeds:RecordedFeedTransport",
            feed_ingest="mip_watch:ingest_hit",
            stage_settings={"cadence": {"feed_responses": {url: xml}}},
        ),
        capability_context=lambda requested: CapabilityContext.build(config, store, requested),
    )

    assert cadence._poll_feeds(composition) == (1, 1)
    assert len(store.events) == 1
    assert cadence._poll_feeds(composition) == (1, 0)
    assert len(store.events) == 1


def _dsn() -> str:
    if value := os.environ.get(DSN_ENV_VAR):
        return value
    pytest.skip("cadence process-boundary proofs require Postgres")


def _mip_command(config: Path, command: str) -> tuple[list[str], dict[str, str]]:
    mip = Path(sys.executable).with_name("mip")
    assert mip.is_file(), f"installed mip executable missing beside {sys.executable}"
    env = os.environ.copy()
    tests_dir = str(Path(__file__).parent)
    env["PYTHONPATH"] = os.pathsep.join(
        part for part in (tests_dir, env.get("PYTHONPATH", "")) if part
    )
    return [str(mip), "--config", str(config), command], env


def _clean_cadence_rows(dsn: str) -> None:
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        store._conn.execute("DELETE FROM household WHERE household_id = 'hh-cadence-kill'")
        store._conn.execute(
            "DELETE FROM run_state WHERE record_id IN ('cadence-global', 'hh-cadence-kill')"
        )
        store._conn.execute(
            "DELETE FROM render WHERE kind = 'digest' AND doc->>'title' LIKE "
            "'Member Intelligence Digest — %'"
        )
        store._conn.execute("DELETE FROM dial WHERE dial = 'fixture-cadence-killed'")
        store._conn.execute("DELETE FROM call_log WHERE model = 'fixture/cadence-research-spend'")
    finally:
        store.close()


@pytest.fixture
def cadence_pg(tmp_path: Path, destructive_postgres_guard):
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
    _clean_cadence_rows(dsn)
    try:
        yield tmp_path, dsn
    finally:
        _clean_cadence_rows(dsn)


@pytest.mark.postgres
def test_nightly_twice_in_one_day_causes_no_second_ingest_pull_and_no_duplicate_queue_rows(
    cadence_pg: tuple[Path, str],
) -> None:
    tmp_path, dsn = cadence_pg
    config = tmp_path / "nightly.yaml"
    # ConfigPaths.from_runtime resolves these against Path.cwd() when no root is passed,
    # so a config that leaves them at their defaults sends this subprocess into the
    # developer's real ./vault. The autouse conftest fixture hands every test a freshly
    # generated MIP_VAULT_KEY, which then cannot decrypt that vault's current-key
    # sentinel, and the nightly ingest fails closed. CI never saw it because a fresh
    # checkout has no vault/ at all. Absolute paths here keep the run hermetic.
    config.write_text(
        textwrap.dedent(
            f"""
            runtime:
              store: mip_store:open_store
              deed_feed: fixture_territorial:deed_feed
              parcel_feed: fixture_territorial:parcel_feed
              territorial_ingest: mip_ingest.feeds.territorial:TerritorialIngest
              vault_dir: {tmp_path / "vault"}
              state_dir: {tmp_path / ".mip"}
              out_dir: {tmp_path / "out"}
              entry_detectors:
                - mip_entry.detectors:TerritorialDeedDetector
            """
        )
    )
    command, env = _mip_command(config, "nightly")

    first = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert first.returncode == 0, first.stdout + first.stderr
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        queued_after_first = len(store.queue)
    finally:
        store.close()

    second = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "already pulled" in second.stdout
    store = PostgresStore.connect(dsn, migrate=False)
    try:
        assert len(store.queue) == queued_after_first
    finally:
        store.close()


@pytest.mark.postgres
def test_weekly_twice_does_not_deliver_a_second_digest_for_the_same_period(
    cadence_pg: tuple[Path, str],
) -> None:
    tmp_path, dsn = cadence_pg
    config = tmp_path / "weekly.yaml"
    config.write_text(
        textwrap.dedent(
            """
            runtime:
              store: mip_store:open_store
              queue_reader: fixture_cadence:no_queue
              digest_render: fixture_cadence:render_digest
              threshold_check: fixture_cadence:check_thresholds
              watch_sweep: fixture_cadence:run_sweep
            """
        )
    )
    command, env = _mip_command(config, "weekly")

    first = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert first.returncode == 0, first.stdout + first.stderr
    second = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert second.returncode == 0, second.stdout + second.stderr
    assert "already delivered" in second.stdout

    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        row = store._conn.execute(
            "SELECT count(*) AS n FROM render WHERE kind = 'digest'"
        ).fetchone()
        assert row is not None and row["n"] == 1
    finally:
        store.close()


@pytest.mark.postgres
def test_a_killed_weekly_resumes_without_duplicate_research_spend(
    cadence_pg: tuple[Path, str],
) -> None:
    tmp_path, dsn = cadence_pg
    from mip_store import PostgresStore

    store = PostgresStore.connect(dsn, migrate=False)
    try:
        household = HouseholdId("hh-cadence-kill")
        store.create_household(
            household,
            "Cadence Kill Household",
            people=[
                Person(
                    person_id=PersonId("person-cadence-kill"),
                    household_id=household,
                    full_name="Cadence Kill",
                    kind=PersonKind.candidate,
                )
            ],
        )
        store.fire(
            CandidateEvent(
                household=household,
                person=PersonId("person-cadence-kill"),
                kind=EntryKind.territorial,
                strength=0.65,
                surfaced_by="Cadence kill fixture",
                fired_at=NOW,
                cooldown_until=NOW + timedelta(days=90),
            )
        )
    finally:
        store.close()

    config = tmp_path / "killed-weekly.yaml"
    config.write_text(
        textwrap.dedent(
            """
            ladder:
              - name: cadence_paid
                stage_fn_entrypoint: fixture_cadence:metered_research
                semantics: route
            runtime:
              store: mip_store:open_store
              queue_reader: fixture_cadence:killed_test_queue
              digest_render: fixture_cadence:kill_once_then_render
              threshold_check: fixture_cadence:check_thresholds
              watch_sweep: fixture_cadence:run_sweep
              stage_configurators: {}
              stage_estimates: {}
              strict_stages: true
            """
        )
    )
    command, env = _mip_command(config, "weekly")
    killed = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert killed.returncode == 86, killed.stdout + killed.stderr

    resumed = subprocess.run(command, capture_output=True, text=True, env=env, check=False)
    assert resumed.returncode == 0, resumed.stdout + resumed.stderr
    store = PostgresStore.connect(dsn, migrate=False)
    try:
        row = store._conn.execute(
            "SELECT count(*) AS n FROM call_log WHERE model = 'fixture/cadence-research-spend'"
        ).fetchone()
        assert row is not None and row["n"] == 1
    finally:
        store.close()


@pytest.mark.parametrize("fails", [True, False])
def test_weekly_reports_ladder_outcomes_and_exits_only_for_errors(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fails: bool
) -> None:
    from argparse import Namespace
    from io import StringIO

    from fixture_cadence import check_thresholds, render_digest, run_sweep

    from mip_contracts.config import StageSpec
    from mip_contracts.enums import StageStatus
    from mip_contracts.stages import StageResult
    from mip_orchestrator import Runner, StageRegistry
    from mip_orchestrator.cli import cadence as cli_cadence

    store = InMemoryStore()
    states = {
        HouseholdId("done"): StageStatus.advanced,
        HouseholdId("held"): StageStatus.held_budget,
        HouseholdId("deferred"): StageStatus.deferred,
        HouseholdId("cut"): StageStatus.cut,
    }
    if fails:
        states[HouseholdId("failed")] = StageStatus.error

    def stage(ctx):
        status = states[ctx.record.household_id]
        if status is StageStatus.error:
            raise RuntimeError("household ladder step failed")
        return StageResult(status=status, cost=Money(0))

    run_state = InMemoryRunStateStore()
    runner = Runner(
        store=store,
        run_state=run_state,
        registry=StageRegistry(overrides={"fixture:stage": stage}),
        ladder=[StageSpec(name="test", stage_fn_entrypoint="fixture:stage")],
    )
    composition = SimpleNamespace(
        store=store,
        runner=runner,
        run_state=run_state,
        runtime=SimpleNamespace(
            digest_render="digest",
            threshold_check="thresholds",
            watch_sweep="sweep",
            stage_settings={},
        ),
        config=AppConfig(),
        paths=SimpleNamespace(out_dir=tmp_path),
        llm=None,
        gates=None,
        queue_reader=lambda: lambda _store: list(states),
    )
    monkeypatch.setattr(cli_cadence, "build", lambda **_kwargs: composition)
    monkeypatch.setattr(
        cadence,
        "load_entrypoint",
        {"digest": render_digest, "thresholds": check_thresholds, "sweep": run_sweep}.__getitem__,
    )
    reports = []

    def run_weekly(composition, **kwargs):
        report = cadence.run_weekly(composition, clock=lambda: NOW, **kwargs)
        reports.append(report)
        return report

    monkeypatch.setattr(cli_cadence, "run_weekly", run_weekly)
    out = StringIO()
    exit_code = cli_cadence.cmd_weekly(Namespace(config=None, send=False, dry_run=False), out)
    assert exit_code == int(fails)
    assert reports[0].completed is not fails
    ladder = next(phase for phase in reports[0].phases if phase.name == "ladder")
    assert ladder.detail == f"1 done, 1 held, 1 deferred, 1 cut, {int(fails)} failed"
    assert "queued households complete" not in out.getvalue()
    if fails:
        assert "complete" not in next(
            line for line in out.getvalue().splitlines() if "ladder" in line
        )
    assert store.delivered_digest(reports[0].period) is not None
    markers = run_state.completed(
        RunId(f"run-weekly-{RenderPeriod.from_date(NOW.date())}"), HouseholdId("cadence-global")
    )
    assert ("weekly" in markers) is not fails
