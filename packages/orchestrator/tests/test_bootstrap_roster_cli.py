from __future__ import annotations

import io
import json
from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace

import mip_orchestrator.cli.data_in as data_in
from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.testing import InMemoryStore
from mip_ingest.bootstrap_roster import (
    apply_manifest,
    approve_manifest,
    build_manifest,
    build_name_review,
    load_manifest,
    resolve_name_review,
)
from mip_orchestrator.cli import main

ROOT = Path(__file__).resolve().parents[3]
ROSTER = ROOT / "packages/ingest/tests/fixtures/roster/example-roster.csv"
ALIAS_SOURCE = b"""last_name,first_name_spouse_1,first_name_spouse_2,seasonal_membership,new_member,business_owner
Kessler,Buddy (Bernard),,No,No,No
"""


def test_roster_inspect_is_aggregate_only() -> None:
    output = io.StringIO()

    assert main(["roster", "inspect", str(ROSTER)], out=output) == 0

    document = json.loads(output.getvalue())
    assert document["household_count"] == 30
    assert document["profile_count"] == 54
    assert "Barbury" not in output.getvalue()


def test_roster_manifest_then_verify(tmp_path: Path) -> None:
    manifest = tmp_path / "bootstrap-roster-manifest.json"
    created = io.StringIO()

    assert (
        main(
            ["roster", "manifest", str(ROSTER), "--output", str(manifest)],
            out=created,
        )
        == 0
    )
    receipt = json.loads(created.getvalue())
    assert receipt["review_status"] == "proposed"
    assert receipt["households"] == 30
    assert receipt["profiles"] == 54
    assert manifest.exists()

    verified = io.StringIO()
    assert (
        main(
            ["roster", "verify", str(ROSTER), "--manifest", str(manifest)],
            out=verified,
        )
        == 0
    )
    assert json.loads(verified.getvalue())["status"] == "verified"


def test_roster_approval_requires_attended_confirmation(tmp_path: Path) -> None:
    proposed = tmp_path / "proposed.json"
    name_review = tmp_path / "name-review.json"
    name_resolved = tmp_path / "name-resolved.json"
    approved = tmp_path / "approved.json"
    assert (
        main(
            ["roster", "manifest", str(ROSTER), "--output", str(proposed)],
            out=io.StringIO(),
        )
        == 0
    )
    assert (
        main(
            [
                "roster",
                "name-review",
                str(ROSTER),
                "--manifest",
                str(proposed),
                "--output",
                str(name_review),
            ],
            out=io.StringIO(),
        )
        == 0
    )
    review_document = json.loads(name_review.read_text(encoding="utf-8"))
    for row in review_document["reviews"]:
        row["reviewed_display_name"] = row["proposed_display_name"]
        row["decision_ref"] = "operator-name-review:2026-08-23"
    name_review.write_text(json.dumps(review_document), encoding="utf-8")
    assert (
        main(
            [
                "roster",
                "resolve-names",
                str(ROSTER),
                "--manifest",
                str(proposed),
                "--review",
                str(name_review),
                "--output",
                str(name_resolved),
            ],
            out=io.StringIO(),
        )
        == 0
    )

    output = io.StringIO()
    assert (
        main(
            [
                "roster",
                "approve",
                str(ROSTER),
                "--manifest",
                str(name_resolved),
                "--output",
                str(approved),
                "--operator",
                "Test Operator",
                "--decision-ref",
                "operator-review:2026-08-23",
                "--effective-date",
                "2026-08-06",
                "--confirm",
                "approve 54 profiles",
            ],
            out=output,
        )
        == 0
    )
    receipt = json.loads(output.getvalue())
    assert receipt["review_status"] == "approved"
    assert receipt["source_effective_date"] == "2026-08-06"
    assert approved.exists()


def test_roster_reconcile_then_resolve_preserves_existing_ids(tmp_path: Path, monkeypatch) -> None:
    proposed_path = tmp_path / "proposed.json"
    reconciliation_path = tmp_path / "reconciliation.json"
    resolved_path = tmp_path / "resolved.json"
    assert (
        main(
            ["roster", "manifest", str(ROSTER), "--output", str(proposed_path)],
            out=io.StringIO(),
        )
        == 0
    )
    proposed = load_manifest(proposed_path.read_bytes())
    selected = proposed.households[0].profiles[0]
    store = InMemoryStore()
    existing_household = HouseholdId("existing-household")
    store.create_household(
        existing_household,
        "Existing Household",
        people=[
            Person(
                person_id=PersonId("existing-person"),
                household_id=existing_household,
                full_name=selected.display_name,
                kind=PersonKind.candidate,
            )
        ],
    )
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://read-only-test-double")
    monkeypatch.setattr(
        "mip_orchestrator.cli.data_in.build_foundation",
        lambda **_kwargs: SimpleNamespace(store=store),
    )
    assert (
        main(
            [
                "roster",
                "reconcile",
                str(ROSTER),
                "--manifest",
                str(proposed_path),
                "--output",
                str(reconciliation_path),
            ],
            out=io.StringIO(),
        )
        == 0
    )
    reconciliation = json.loads(reconciliation_path.read_text(encoding="utf-8"))
    reconciliation["overlaps"][0]["decision"] = "same_person"
    reconciliation["overlaps"][0]["decision_ref"] = "operator-match:existing-person"
    reconciliation_path.write_text(json.dumps(reconciliation), encoding="utf-8")

    output = io.StringIO()
    assert (
        main(
            [
                "roster",
                "resolve",
                str(ROSTER),
                "--manifest",
                str(proposed_path),
                "--reconciliation",
                str(reconciliation_path),
                "--output",
                str(resolved_path),
            ],
            out=output,
        )
        == 0
    )
    receipt = json.loads(output.getvalue())
    resolved = load_manifest(resolved_path.read_bytes())
    assert receipt["households_bound_existing"] == 1
    assert receipt["people_bound_existing"] == 1
    assert any(
        profile.person_id == "existing-person"
        for household in resolved.households
        for profile in household.profiles
    )


def test_roster_alias_sync_cli_supports_dry_run_and_apply(tmp_path: Path, monkeypatch) -> None:
    proposed = build_manifest(ALIAS_SOURCE)
    review = build_name_review(proposed.model_dump_json().encode())
    review_document = review.model_dump(mode="json")
    review_document["reviews"][0].update(
        {
            "reviewed_display_name": "Buddy Kessler",
            "decision_ref": "operator-name-review:alias",
            "alias_disposition": "attest",
        }
    )
    review_payload = json.dumps(review_document).encode()
    resolved = resolve_name_review(
        ALIAS_SOURCE,
        proposed.model_dump_json().encode(),
        review_payload,
    )
    approved = approve_manifest(
        ALIAS_SOURCE,
        resolved.model_dump_json().encode(),
        reviewed_by="Test Operator",
        decision_ref="operator-review:alias",
        source_effective_date=date(2026, 8, 6),
        reviewed_at=datetime(2026, 8, 23, 19, tzinfo=UTC),
    )
    store = InMemoryStore()
    apply_manifest(
        store,
        ALIAS_SOURCE,
        approved.model_dump_json().encode(),
        vault_path="vault/bootstrap/cli-alias.csv.enc",
    )
    profile = approved.households[0].profiles[0]
    person_id = PersonId(profile.person_id)
    person = store.person_by_id(person_id)
    assert person is not None
    store.update_person_from_source(person.model_copy(update={"name_variants": []}))
    manifest_path = tmp_path / "approved.json"
    review_path = tmp_path / "review.json"
    manifest_path.write_bytes(approved.model_dump_json().encode())
    review_path.write_bytes(review_payload)
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://test-double")
    opened: list[tuple[str, bool]] = []
    closed: list[bool] = []
    original_loader = data_in.load_entrypoint

    class ReadStore:
        def __getattr__(self, name: str):
            return getattr(store, name)

        def close(self) -> None:
            closed.append(True)

    read_store = ReadStore()

    def load(spec: str):
        if spec == "mip_store:open_store":

            def open_store(dsn: str, *, migrate: bool):
                opened.append((dsn, migrate))
                return read_store

            return open_store
        return original_loader(spec)

    monkeypatch.setattr(data_in, "load_entrypoint", load)
    monkeypatch.setattr(
        "mip_orchestrator.cli.data_in.build_foundation",
        lambda **kwargs: SimpleNamespace(store=kwargs["store"]),
    )

    dry_output = io.StringIO()
    assert (
        main(
            [
                "roster",
                "alias-sync",
                "--dry-run",
                "--manifest",
                str(manifest_path),
                "--review",
                str(review_path),
            ],
            out=dry_output,
        )
        == 0
    )
    assert json.loads(dry_output.getvalue())["person_update_count"] == 1
    assert store.person_by_id(person_id).name_variants == []

    apply_output = io.StringIO()
    assert (
        main(
            [
                "roster",
                "alias-sync",
                "--apply",
                "--manifest",
                str(manifest_path),
                "--review",
                str(review_path),
            ],
            out=apply_output,
        )
        == 0
    )
    assert json.loads(apply_output.getvalue())["person_update_count"] == 1
    assert store.person_by_id(person_id).name_variants == ["Bernard"]
    assert opened == [
        ("postgresql://test-double", False),
        ("postgresql://test-double", False),
    ]
    assert len(closed) == 2
