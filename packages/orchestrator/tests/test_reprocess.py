"""Issue #616 S8 command orchestration and crash-safe raw-hit recovery."""

from __future__ import annotations

import ast
import io
import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from packages.orchestrator.tests.fixtures.reprocess_population import (
    EXPECTED_TOTALS,
    POPULATION_ROWS,
)

from mip_contracts.domain import Person
from mip_contracts.enums import (
    AnchorKind,
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    PersonKind,
    ResearchClaimState,
    ReviewState,
    RunOutcome,
)
from mip_contracts.ids import ClaimId, HitId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.retention import RetentionBackfillReport
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import (
    AnchorIndexRow,
    IncidentLocation,
    RawHit,
    RecordedFeedObservation,
    recorded_observation_checksum,
    recorded_observation_id,
)
from mip_orchestrator.cli import build_parser
from mip_orchestrator.cli import reprocess as reprocess_cli
from mip_orchestrator.cli.reprocess import (
    cmd_reprocess_held_evidence,
    cmd_reprocess_retention_classification,
)
from mip_orchestrator.reprocess import (
    HandoffScan,
    HeldEvidenceOwnerUnavailable,
    HeldEvidenceReprocessor,
)
from mip_research import ResearchPass, mvp_research_config
from mip_watch.service import classify_and_route, match_hit

NOW = datetime(2026, 9, 8, 19, 0, tzinfo=UTC)


@dataclass(frozen=True)
class _EmptyOutcome:
    rows: tuple[object, ...] = ()


class _EmptyPass:
    def recover_held_claims(self, *_args: object, **_kwargs: object) -> _EmptyOutcome:
        return _EmptyOutcome()


class _PopulationStore(InMemoryStore):
    def __init__(self) -> None:
        super().__init__()
        self.fixture_runs: list[object] = []

    def research_runs_for_household(self, household: HouseholdId) -> tuple[object, ...]:
        return tuple(run for run in self.fixture_runs if run.household_id == household)

    def unavailable_evidence(self) -> tuple[object, ...]:
        return (SimpleNamespace(subject_kind="raw_hit", unavailable_count=2),)


def test_retention_classification_command_writes_and_reports_stable_json(monkeypatch) -> None:
    report = RetentionBackfillReport(
        operation_key="retention-v1",
        completed_at=NOW,
        raw_hits_seen=2,
        vault_references_seen=1,
        captured_artifacts_seen=1,
        decisions_written=3,
        decisions_already_present=1,
        unavailable_written=2,
    )
    calls: list[dict[str, object]] = []

    class Store:
        def backfill_retention_classifications(self, **kwargs):
            calls.append(kwargs)
            return report

    monkeypatch.setattr(
        reprocess_cli,
        "build_foundation",
        lambda **_kwargs: SimpleNamespace(store=Store()),
    )
    output = io.StringIO()

    assert (
        cmd_reprocess_retention_classification(
            SimpleNamespace(config=Path("config.toml"), operation_key="retention-v1", json=True),
            output,
        )
        == 0
    )

    assert json.loads(output.getvalue()) == report.model_dump(mode="json")
    assert calls[0]["operation_key"] == "retention-v1"
    assert calls[0]["decided_by"] == "mip-reprocess-retention-classification"


def test_retention_classification_text_identifies_immutable_operation_receipt(monkeypatch) -> None:
    report = RetentionBackfillReport(
        operation_key="retention-v1",
        completed_at=NOW,
        raw_hits_seen=2,
        vault_references_seen=1,
        captured_artifacts_seen=1,
        decisions_written=3,
        decisions_already_present=1,
        unavailable_written=2,
    )

    class Store:
        def backfill_retention_classifications(self, **_kwargs):
            return report

    monkeypatch.setattr(
        reprocess_cli,
        "build_foundation",
        lambda **_kwargs: SimpleNamespace(store=Store()),
    )
    output = io.StringIO()

    assert (
        cmd_reprocess_retention_classification(
            SimpleNamespace(config=Path("config.toml"), operation_key="retention-v1", json=False),
            output,
        )
        == 0
    )

    rendered = output.getvalue()
    assert "retention classification receipt" in rendered
    assert "completed_at=2026-09-08T19:00:00+00:00" in rendered
    assert "recorded_decisions_written=3" in rendered
    assert "new --operation-key" in rendered


def _store() -> tuple[InMemoryStore, HouseholdId, HouseholdId]:
    store = InMemoryStore()
    household = HouseholdId("hh-reprocess-target")
    unrelated = HouseholdId("hh-reprocess-unrelated")
    for current, suffix in ((household, "target"), (unrelated, "unrelated")):
        store.create_household(current, f"{suffix} household")
        person = Person(
            person_id=PersonId(f"person-{suffix}"),
            household_id=current,
            full_name=f"{suffix.title()} Person",
            kind=PersonKind.candidate,
        )
        store.add_person(person)
        store.anchor_index.extend(
            [
                AnchorIndexRow(
                    person_id=person.person_id,
                    household_id=current,
                    anchor_kind=AnchorKind.name_variant,
                    value_normalized=f"{suffix} person",
                    confirmed_at=date(2026, 9, 1),
                ),
                AnchorIndexRow(
                    person_id=person.person_id,
                    household_id=current,
                    anchor_kind=AnchorKind.employer,
                    value_normalized=f"{suffix} holdings",
                    confirmed_at=date(2026, 9, 1),
                ),
            ]
        )
    return store, household, unrelated


def _hit(hit_id: str, suffix: str, **updates: object) -> RawHit:
    values: dict[str, object] = {
        "hit_id": HitId(hit_id),
        "feed_id": "held-feed",
        "url": f"https://example.org/{hit_id}",
        "title": f"{suffix.title()} Person appointed",
        "body_snippet": f"{suffix.title()} Holdings announced an award",
        "published_at": NOW,
        "fetched_at": NOW,
        "dnt_class": True,
        "dedupe_hash": ("a" if suffix == "target" else "b") * 64,
    }
    values.update(updates)
    return RawHit.model_validate(values)


def _runner(
    store: InMemoryStore, *, after_write=None, clock=lambda: NOW
) -> HeldEvidenceReprocessor:
    missing = HandoffScan(None, False, "not configured")
    return HeldEvidenceReprocessor(
        store=store,
        research_pass_factory=lambda _run: _EmptyPass(),
        match_hit=match_hit,
        classify_and_route=classify_and_route,
        note_scan=missing,
        retrieval_scan=missing,
        clock=clock,
        after_write=after_write,
    )


def test_dry_run_is_immutable_and_household_scope_excludes_unrelated_hits(tmp_path) -> None:
    store, household, _unrelated = _store()
    target = _hit("hit-target", "target")
    other = _hit("hit-unrelated", "unrelated")
    store.record_raw_hit(target)
    store.record_raw_hit(other)
    checkpoint = tmp_path / "dry.json"
    before_audit = tuple(store.audit)

    report = _runner(store).run(household=household, dry_run=True, checkpoint_path=checkpoint)

    assert report.recovered == 1
    assert report.processed_items == 1
    assert store.matches == {}
    assert store.events == []
    assert tuple(store.audit) == before_audit
    assert not checkpoint.exists()


def test_write_before_checkpoint_resume_and_second_apply_do_not_rewrite(tmp_path) -> None:
    store, household, _unrelated = _store()
    hit = _hit("hit-crash", "target")
    store.record_raw_hit(hit)
    store.record_raw_hit(_hit("hit-later", "target", dedupe_hash="9" * 64))
    checkpoint = tmp_path / "resume.json"
    crashed = False

    def fail_once(key: str) -> None:
        nonlocal crashed
        if key == "raw_hit:hit-crash" and not crashed:
            crashed = True
            raise RuntimeError("injected crash before checkpoint")

    with pytest.raises(RuntimeError, match="injected crash"):
        _runner(store, after_write=fail_once).run(household=household, checkpoint_path=checkpoint)
    assert checkpoint.exists()
    assert json.loads(checkpoint.read_text())["rows"] == {}
    assert len(store.matches) == 1
    assert len(store.events) == 1
    first_match = next(iter(store.matches.values()))

    resumed = _runner(store, clock=lambda: NOW + timedelta(days=1)).run(
        household=household, checkpoint_path=checkpoint
    )
    audit_after_resume = tuple(store.audit)
    repeated = _runner(store, clock=lambda: NOW + timedelta(days=2)).run(
        household=household, checkpoint_path=checkpoint
    )

    assert resumed == repeated
    assert resumed.recovered == 2
    assert len(store.matches) == 2
    assert len(store.events) == 2
    assert store.matches_for_hit(hit.hit_id) == (first_match,)
    assert all(match.confirmed_at == first_match.confirmed_at for match in store.matches.values())
    assert tuple(store.audit) == audit_after_resume


def test_checkpoint_rejects_foreign_rows_and_naive_timestamp(tmp_path) -> None:
    store, household, _unrelated = _store()
    store.record_raw_hit(_hit("hit-checkpoint", "target"))
    checkpoint = tmp_path / "checkpoint.json"
    _runner(store).run(household=household, checkpoint_path=checkpoint)
    payload = json.loads(checkpoint.read_text())
    payload["rows"]["raw_hit:not-in-inventory"] = {
        "key": "raw_hit:not-in-inventory",
        "source": "raw_hit",
        "disposition": "recovered",
        "reason": "",
    }
    checkpoint.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="invalid recovery row"):
        _runner(store).run(household=household, checkpoint_path=checkpoint)

    payload["rows"].pop("raw_hit:not-in-inventory")
    payload["recovered_at"] = "2026-09-08T19:00:00"
    checkpoint.write_text(json.dumps(payload))
    with pytest.raises(ValueError, match="timezone-aware"):
        _runner(store).run(household=household, checkpoint_path=checkpoint)


def test_checkpoint_is_bound_to_immutable_source_bytes(tmp_path) -> None:
    store, household, _unrelated = _store()
    hit = _hit("hit-checkpoint-source", "target")
    store.record_raw_hit(hit)
    checkpoint = tmp_path / "checkpoint-source.json"
    _runner(store).run(household=household, checkpoint_path=checkpoint)

    store.raw_hits[str(hit.hit_id)].title = "different bytes under the same source identity"

    with pytest.raises(ValueError, match="source inventory does not match"):
        _runner(store).run(household=household, checkpoint_path=checkpoint)


def test_retired_profile_owner_marks_only_its_held_rows_unsupported_and_continues() -> None:
    store = _PopulationStore()
    household = HouseholdId("hh-retired-profile")
    store.create_household(household, "Retired profile")
    old_claim = SimpleNamespace(
        claim_id="claim-old-owner", quarantine_reason="contact_detail_present"
    )
    good_claim = SimpleNamespace(
        claim_id="claim-current-owner", quarantine_reason="contact_detail_present"
    )
    old_run = SimpleNamespace(run_id="run-old-owner", household_id=household, claims=[old_claim])
    good_run = SimpleNamespace(
        run_id="run-current-owner", household_id=household, claims=[good_claim]
    )
    store.fixture_runs.extend((old_run, good_run))

    def factory(run: object) -> object:
        if run.run_id == "run-old-owner":
            raise HeldEvidenceOwnerUnavailable("historical profile owner is unavailable")

        class GoodPass:
            def recover_held_claims(self, *_args: object, **_kwargs: object) -> object:
                row = SimpleNamespace(
                    claim_id=good_claim.claim_id,
                    population="contact_claim",
                    disposition="recovered",
                    reason="",
                )
                return SimpleNamespace(rows=(row,))

        return GoodPass()

    missing = HandoffScan(None, False, "not configured")
    report = HeldEvidenceReprocessor(
        store=store,
        research_pass_factory=factory,
        match_hit=match_hit,
        classify_and_route=classify_and_route,
        note_scan=missing,
        retrieval_scan=missing,
        clock=lambda: NOW,
    ).run()

    assert report.recovered == 1
    assert report.unsupported == 1


def _observation(
    *, revision: str, operation: str, parent: str | None, at: datetime
) -> RecordedFeedObservation:
    values: dict[str, object] = {
        "observation_id": "placeholder",
        "replay_id": "held-replay",
        "feed_id": "held-feed",
        "upstream_event_id": "event-one",
        "upstream_revision_id": revision,
        "operation": operation,
        "supersedes_revision_id": parent,
        "published_at": at,
        "available_at": at,
        "captured_at": at,
        "source_url": "https://example.org/revision",
        "title": "" if operation == "deletion" else "Target Person appointed",
        "body_snippet": "" if operation == "deletion" else "Target Holdings announced an award",
        "dnt_class": operation != "deletion",
    }
    values["content_sha256"] = recorded_observation_checksum(values)
    values["observation_id"] = recorded_observation_id(values)
    return RecordedFeedObservation.model_validate(values)


def test_recorded_revision_head_prevents_late_old_revision_resurrection() -> None:
    store, _household, _unrelated = _store()
    old = _hit(
        "hit-old",
        "target",
        url="https://example.org/revision",
        upstream_event_id="event-one",
        upstream_revision_id="root",
    )
    store.record_raw_hit(old)
    root = _observation(revision="root", operation="upsert", parent=None, at=NOW)
    deleted = _observation(
        revision="deleted", operation="deletion", parent="root", at=NOW + timedelta(minutes=1)
    )
    store.append_recorded_feed_observation(root)
    store.append_recorded_feed_observation(deleted)

    report = _runner(store).run()

    assert report.recovered == 0
    assert report.unchanged == 1
    assert store.matches == {}
    assert store.events == []


def test_upstream_identity_without_revision_ledger_is_unsupported() -> None:
    store, _household, _unrelated = _store()
    store.record_raw_hit(
        _hit(
            "hit-ledger-missing",
            "target",
            upstream_event_id="event-without-ledger",
            upstream_revision_id="revision-without-ledger",
        )
    )

    report = _runner(store).run()

    assert report.recovered == 0
    assert report.unsupported == 1
    assert report.by_source["raw_hit"]["unsupported"] == 1
    assert store.matches == {}
    assert store.events == []


def test_current_recorded_correction_can_recover() -> None:
    store, _household, _unrelated = _store()
    corrected = _hit(
        "hit-current-correction",
        "target",
        url="https://example.org/revision",
        upstream_event_id="event-one",
        upstream_revision_id="corrected",
        operation="correction",
        published_at=NOW + timedelta(minutes=1),
        fetched_at=NOW + timedelta(minutes=1),
    )
    store.record_raw_hit(corrected)
    store.append_recorded_feed_observation(
        _observation(revision="root", operation="upsert", parent=None, at=NOW)
    )
    store.append_recorded_feed_observation(
        _observation(
            revision="corrected",
            operation="correction",
            parent="root",
            at=NOW + timedelta(minutes=1),
        )
    )

    report = _runner(store).run()

    assert report.recovered == 1
    assert report.unsupported == 0
    assert len(store.matches) == 1
    assert len(store.events) == 1


@pytest.mark.parametrize(
    "source_update",
    [
        {"published_at": NOW},
        {
            "published_at": NOW + timedelta(minutes=1),
            "incident_location": IncidentLocation(
                latitude=40.299,
                longitude=-100.304,
                label="Alderbrook",
            ),
        },
    ],
    ids=("published-at", "incident-location"),
)
def test_current_recorded_correction_refuses_mismatched_source_fields(
    source_update: dict[str, object],
) -> None:
    store, _household, _unrelated = _store()
    hit = _hit(
        "hit-mismatched-correction",
        "target",
        url="https://example.org/revision",
        upstream_event_id="event-one",
        upstream_revision_id="corrected",
        operation="correction",
        fetched_at=NOW + timedelta(minutes=1),
        **source_update,
    )
    store.record_raw_hit(hit)
    store.append_recorded_feed_observation(
        _observation(revision="root", operation="upsert", parent=None, at=NOW)
    )
    store.append_recorded_feed_observation(
        _observation(
            revision="corrected",
            operation="correction",
            parent="root",
            at=NOW + timedelta(minutes=1),
        )
    )

    report = _runner(store).run()

    assert report.recovered == 0
    assert report.unsupported == 1
    assert store.matches == {}
    assert store.events == []


def test_cli_inventory_exposes_exact_command() -> None:
    args = build_parser().parse_args(
        ["reprocess", "held-evidence", "--dry-run", "--household", "hh-one", "--json"]
    )
    assert args.reprocess_action == "held-evidence"
    assert args.dry_run is True
    assert args.household == "hh-one"
    assert args.json is True


def test_reprocess_module_has_no_model_or_provider_reachability() -> None:
    source = (Path(__file__).parents[1] / "src/mip_orchestrator/reprocess.py").read_text()
    tree = ast.parse(source)
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, (ast.Import, ast.ImportFrom))
        for alias in node.names
    }
    assert not any("llm" in name or "provider" in name for name in imports)


def test_population_report_matrix_counts_each_bucket_and_handoff_owner() -> None:
    store = _PopulationStore()
    household = HouseholdId("hh-reprocess-population")
    store.create_household(household, "Population household")
    person = Person(
        person_id=PersonId("person-population"),
        household_id=household,
        full_name="Population Person",
        kind=PersonKind.candidate,
    )
    store.add_person(person)
    store.anchor_index.extend(
        [
            AnchorIndexRow(
                person_id=person.person_id,
                household_id=household,
                anchor_kind=AnchorKind.name_variant,
                value_normalized="population person",
                confirmed_at=date(2026, 9, 1),
            ),
            AnchorIndexRow(
                person_id=person.person_id,
                household_id=household,
                anchor_kind=AnchorKind.employer,
                value_normalized="population holdings",
                confirmed_at=date(2026, 9, 1),
            ),
        ]
    )
    dispositions: dict[str, list[object]] = {}
    for name, source, disposition in POPULATION_ROWS:
        run_id = f"run-{name}"
        claim = SimpleNamespace(claim_id=f"claim-{name}")
        store.fixture_runs.append(
            SimpleNamespace(run_id=run_id, household_id=household, claims=[claim])
        )
        dispositions[run_id] = [
            SimpleNamespace(
                claim_id=claim.claim_id,
                population=source,
                disposition=disposition,
                reason="fixture",
            )
        ]
    store.record_raw_hit(
        RawHit(
            hit_id=HitId("hit-population-match"),
            feed_id="held-feed",
            url="https://example.org/population-match",
            title="Population Person appointed",
            body_snippet="Population Holdings announced an award",
            published_at=NOW,
            fetched_at=NOW,
            dnt_class=True,
            dedupe_hash="c" * 64,
        )
    )
    store.record_raw_hit(
        RawHit(
            hit_id=HitId("hit-population-no-match"),
            feed_id="held-feed",
            url="https://example.org/population-no-match",
            title="Unrelated public item",
            body_snippet="No stored anchor appears here",
            published_at=NOW,
            fetched_at=NOW,
            dnt_class=True,
            dedupe_hash="d" * 64,
        )
    )

    class PopulationPass:
        def __init__(self, run_id: str) -> None:
            self.run_id = run_id

        def recover_held_claims(self, *_args: object, **_kwargs: object) -> object:
            return SimpleNamespace(rows=tuple(dispositions[self.run_id]))

    runner = HeldEvidenceReprocessor(
        store=store,
        research_pass_factory=lambda run: PopulationPass(run.run_id),
        match_hit=match_hit,
        classify_and_route=classify_and_route,
        note_scan=HandoffScan(1, True, "fixture vault inventory"),
        retrieval_scan=HandoffScan(2, True, "fixture retrieval inventory"),
        clock=lambda: NOW,
    )

    first = runner.run()
    second = runner.run()

    assert first.json() == second.json()
    assert {name: getattr(first, name) for name in EXPECTED_TOTALS} == EXPECTED_TOTALS
    assert first.handed_to == {"#598": 1, "#617": 2}
    assert first.population_coverage["claim_history"]["available"] is False
    assert set(first.by_source) == {
        "contact_claim",
        "ambiguous_claim",
        "relative_attribution",
        "raw_hit",
    }


def _historical_contact_run(
    household: HouseholdId, run_id: str, *, ambiguous_identity: bool = False
) -> ResearchRunRecord:
    claim = ResearchClaim(
        claim_id=ClaimId(f"claim-{run_id}"),
        run_id=RunId(run_id),
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim="Target Person was promoted to chief executive; call +1 212 555 0100.",
        source_url=f"https://example.org/{run_id}",
        source_date=date(2026, 8, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot="recent_life_milestone",
        quarantine_reason="contact_detail_present",
    )
    return ResearchRunRecord(
        run_id=RunId(run_id),
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v2.9",
        identity_status=(
            IdentityStatus.AMBIGUOUS if ambiguous_identity else IdentityStatus.CONFIRMED
        ),
        identity_anchors_used=["name+employer", "name+geography"],
        ambiguous_candidates=(
            ["Target Person at Alpha", "Target Person at Beta"] if ambiguous_identity else []
        ),
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=run_id,
        claims=[claim],
        claims_returned=1,
        started_at=NOW,
        completed_at=NOW,
    )


def test_actual_research_pass_population_and_cli_use_no_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store, household, _unrelated = _store()
    store.persist(_historical_contact_run(household, "run-actual-contact"))
    store.persist(
        _historical_contact_run(household, "run-actual-identity-ambiguous", ambiguous_identity=True)
    )
    store.persist(
        _historical_contact_run(household, "run-actual-retired-profile").model_copy(
            update={
                "profile_id": ProfileId("profile-retired"),
                "person_id": PersonId("person-target"),
            }
        )
    )
    store.record_raw_hit(_hit("hit-actual-match", "target"))
    store.record_raw_hit(
        RawHit(
            hit_id=HitId("hit-actual-no-match"),
            feed_id="held-feed",
            url="https://example.org/no-match",
            title="Unrelated item",
            body_snippet="No known anchors",
            published_at=NOW,
            fetched_at=NOW,
            dnt_class=True,
            dedupe_hash="f" * 64,
        )
    )

    class EmptyVault:
        root = tmp_path

        @staticmethod
        def expired_paths(*, before: datetime) -> list[Path]:
            assert before.tzinfo is not None
            return []

    foundation = SimpleNamespace(
        store=store,
        config=mvp_research_config(),
        runtime=SimpleNamespace(stage_settings={"research_deep": {}}),
        vault=lambda: EmptyVault(),
    )
    monkeypatch.setattr("mip_orchestrator.cli.reprocess.build_foundation", lambda **_kw: foundation)
    monkeypatch.setattr(
        "mip_orchestrator.cli.reprocess.bridge_entrypoint", lambda *_args, **_kwargs: ResearchPass
    )

    def only_zero_provider_entrypoints(name: str):
        if name.endswith(":match_hit"):
            return match_hit
        if name.endswith(":classify_and_route"):
            return classify_and_route
        raise AssertionError(f"provider/model entrypoint reached: {name}")

    monkeypatch.setattr(
        "mip_orchestrator.cli.reprocess.load_entrypoint", only_zero_provider_entrypoints
    )
    monkeypatch.delenv("MIP_RETRIEVAL_PG_DSN", raising=False)
    out = io.StringIO()
    args = build_parser().parse_args(
        [
            "reprocess",
            "held-evidence",
            "--checkpoint",
            str(tmp_path / "actual-checkpoint.json"),
            "--json",
        ]
    )

    assert args.func is cmd_reprocess_held_evidence
    assert args.func(args, out) == 0
    report = json.loads(out.getvalue())
    assert report["recovered"] == 2
    assert report["unchanged"] == 1
    assert report["unsupported"] == 2
    assert report["handed_to"] == {"#598": 0, "#617": None}
    assert all(
        claim.claim == before.claim
        for run in (
            store.get_run(RunId("run-actual-contact")),
            store.get_run(RunId("run-actual-identity-ambiguous")),
            store.get_run(RunId("run-actual-retired-profile")),
        )
        if run is not None
        for claim, before in zip(
            run.claims,
            _historical_contact_run(
                household,
                str(run.run_id),
                ambiguous_identity=run.identity_status is IdentityStatus.AMBIGUOUS,
            ).claims,
            strict=True,
        )
    )
