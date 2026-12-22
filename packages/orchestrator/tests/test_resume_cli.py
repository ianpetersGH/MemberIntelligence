"""Slice S2.4 tests: mip resume CLI commands, PII redaction, and refusal reachability."""

from __future__ import annotations

import io
import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mip_contracts.domain import Person
from mip_contracts.enums import (
    CallSite,
    IdentityStatus,
    PersonKind,
    ReviewState,
    RunOutcome,
)
from mip_contracts.ids import HouseholdId, Money, PersonId, ProfileId, RunId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)
from mip_contracts.research import ResearchRunRecord
from mip_contracts.research_anchor import AnchorClass, AnchorOrigin, ResearchAnchor
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.bootstrap_research import plan_rerun_batch
from mip_orchestrator.cli import main

NOW = datetime(2026, 9, 3, 12, 0, 0, tzinfo=UTC)


def _setup_cli_parked_profile(
    store: InMemoryStore,
    *,
    household_id: str = "hh-cli-1",
    person_id: str = "person-cli-1",
    profile_id: str = "prof-cli-1",
    display_name: str = "Jordan Parked",
    posture: ProfileResearchPosture = ProfileResearchPosture.ambiguous,
    with_new_anchor: bool = True,
    anchor_value: str = "Brackett, NY",
    anchor_class: AnchorClass = AnchorClass.municipality,
) -> PersonProfile:
    hh = HouseholdId(household_id)
    p = PersonId(person_id)
    prof = ProfileId(profile_id)

    store.create_household(
        hh,
        "Jordan Household",
        people=[
            Person(
                person_id=p,
                household_id=hh,
                full_name=display_name,
                kind=PersonKind.member,
            )
        ],
    )
    store.instantiate_profile(
        PersonProfile(
            profile_id=prof,
            household_id=hh,
            person_id=p,
            display_name=display_name,
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="cli-setup",
            instantiated_at=NOW - timedelta(days=30),
        )
    )

    attempt_time = NOW - timedelta(days=5)
    store.record_profile_research_posture(
        str(prof),
        posture,
        attempted_at=attempt_time,
        next_refresh_due_at=attempt_time + timedelta(days=180),
    )

    cands = ["Candidate 1", "Candidate 2"]
    r1_run = ResearchRunRecord(
        run_id=RunId(f"run-r1-{profile_id}"),
        household_id=hh,
        call_site=CallSite.R1,
        identity_status=IdentityStatus.AMBIGUOUS,
        ambiguous_candidates=cands,
        prompt_version="12-v2.2",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"{hh}|{prof}|R1",
        claims=(),
        searches_used=1,
        tokens_in=100,
        tokens_out=100,
        cost=Decimal("0.05"),
        completed_at=attempt_time,
        profile_id=prof,
        person_id=p,
    )
    store.persist(r1_run)

    r2_run = ResearchRunRecord(
        run_id=RunId(f"run-r2-{profile_id}"),
        household_id=hh,
        call_site=CallSite.R2,
        identity_status=IdentityStatus.AMBIGUOUS,
        ambiguous_candidates=cands,
        prompt_version="12-v2.2",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"{hh}|{prof}|R2",
        claims=(),
        searches_used=2,
        tokens_in=200,
        tokens_out=200,
        cost=Decimal("0.10"),
        completed_at=attempt_time,
        profile_id=prof,
        person_id=p,
    )
    store.persist(r2_run)

    if with_new_anchor:
        store.append_research_anchor(
            ResearchAnchor(
                household_id=hh,
                person_id=p,
                profile_id=prof,
                anchor_class=anchor_class,
                anchor_value=anchor_value,
                origin=AnchorOrigin.operator,
                origin_ref="ref-cli-hint",
                recorded_by="operator@example.test",
                recorded_at=attempt_time + timedelta(days=1),
            )
        )

    return store.profile(prof)  # type: ignore[return-value]


@pytest.fixture
def mock_foundation(monkeypatch: pytest.MonkeyPatch) -> InMemoryStore:
    store = InMemoryStore()
    foundation = SimpleNamespace(store=store, config=SimpleNamespace())
    monkeypatch.setattr("mip_orchestrator.cli.resume.build_foundation", lambda **_: foundation)
    return store


# --- 1. mip resume list ----------------------------------------------------


def test_resume_list_pii_safe_text_and_json(mock_foundation: InMemoryStore) -> None:
    store = mock_foundation
    prof1 = _setup_cli_parked_profile(store, profile_id="prof-1", anchor_value="Brackett, NY")
    prof2 = _setup_cli_parked_profile(
        store,
        household_id="hh-2",
        person_id="p-2",
        profile_id="prof-2",
        with_new_anchor=False,
    )

    out_text = io.StringIO()
    code = main(["resume", "list"], out=out_text)
    assert code == 0
    raw_text = out_text.getvalue()
    # PII-safe: contains opaque IDs, but NO member names or anchor values
    assert str(prof1.profile_id) in raw_text
    assert str(prof2.profile_id) in raw_text
    assert "Brackett" not in raw_text
    assert "Jordan" not in raw_text

    # With --with-new-anchor filter
    out_filtered = io.StringIO()
    assert main(["resume", "list", "--with-new-anchor"], out=out_filtered) == 0
    assert str(prof1.profile_id) in out_filtered.getvalue()
    assert str(prof2.profile_id) not in out_filtered.getvalue()

    # With --json
    out_json = io.StringIO()
    assert main(["resume", "list", "--json"], out=out_json) == 0
    parsed = json.loads(out_json.getvalue())
    assert len(parsed) == 2
    assert parsed[0]["profile_id"] == str(prof1.profile_id)
    assert "Brackett" not in out_json.getvalue()


# --- 2. mip resume show ----------------------------------------------------


def test_resume_show_redacts_by_default_and_reveals_with_flag(
    mock_foundation: InMemoryStore, tmp_path: Path
) -> None:
    store = mock_foundation
    prof = _setup_cli_parked_profile(store, profile_id="prof-show-1", anchor_value="Brackett, NY")

    # Default show: values redacted
    out_default = io.StringIO()
    assert main(["resume", "show", "--profile", str(prof.profile_id)], out=out_default) == 0
    res_default = json.loads(out_default.getvalue())
    assert res_default["profile_id"] == str(prof.profile_id)
    assert res_default["effective_anchors"]["municipality"] == "[REDACTED]"
    assert res_default["candidates"] == ["candidate-1", "candidate-2"]
    assert "Brackett" not in out_default.getvalue()
    assert "Candidate 1" not in out_default.getvalue()
    assert "operator@example.test" not in out_default.getvalue()
    assert "ref-cli-hint" not in out_default.getvalue()
    assert res_default["anchor_rows"][0]["origin_ref"] == "[REDACTED]"

    # With --show-values: raw values revealed
    out_show = io.StringIO()
    assert (
        main(
            ["resume", "show", "--profile", str(prof.profile_id), "--show-values"],
            out=out_show,
        )
        == 0
    )
    res_show = json.loads(out_show.getvalue())
    assert res_show["effective_anchors"]["municipality"] == "Brackett, NY"
    assert res_show["candidates"] == ["Candidate 1", "Candidate 2"]
    assert res_show["anchor_rows"][0]["recorded_by"] == "operator@example.test"
    assert res_show["anchor_rows"][0]["origin_ref"] == "ref-cli-hint"

    # Export to --output file
    out_file = tmp_path / "show-report.json"
    assert (
        main(
            [
                "resume",
                "show",
                "--profile",
                str(prof.profile_id),
                "--output",
                str(out_file),
            ],
            out=io.StringIO(),
        )
        == 0
    )
    assert out_file.exists()
    file_data = json.loads(out_file.read_text(encoding="utf-8"))
    assert file_data["profile_id"] == str(prof.profile_id)

    # Unknown profile failure
    out_err = io.StringIO()
    assert main(["resume", "show", "--profile", "prof-unknown"], out=out_err) == 1
    assert out_err.getvalue().strip().endswith("profile does not exist")


def test_resume_show_never_reveals_candidates_from_a_failed_review(
    mock_foundation: InMemoryStore,
) -> None:
    store = mock_foundation
    prof = _setup_cli_parked_profile(store, profile_id="prof-failed-review")
    latest = store.latest_profile_run(prof.profile_id, CallSite.R2)
    assert latest is not None
    hidden_url = "https://private.example/member-name"
    store.persist(
        latest.model_copy(
            update={
                "review_state": ReviewState.rejected,
                "ambiguous_candidates": [hidden_url],
            }
        )
    )

    out = io.StringIO()
    assert (
        main(
            ["resume", "show", "--profile", str(prof.profile_id), "--show-values"],
            out=out,
        )
        == 0
    )
    report = json.loads(out.getvalue())
    assert report["candidates"] == ["candidate-1"]
    assert hidden_url not in out.getvalue()


# --- 3. mip resume anchor --------------------------------------------------


def test_resume_anchor_appends_and_validates(mock_foundation: InMemoryStore) -> None:
    store = mock_foundation
    prof = _setup_cli_parked_profile(store, profile_id="prof-anc-1", with_new_anchor=False)

    out = io.StringIO()
    cmd = [
        "resume",
        "anchor",
        "--profile",
        str(prof.profile_id),
        "--class",
        "occupation_hint",
        "--value",
        "Landscape Architect",
        "--operator",
        "operator@example.test",
        "--decision-ref",
        "ticket-429-1",
    ]
    assert main(cmd, out=out) == 0
    res = json.loads(out.getvalue())
    assert res["profile_id"] == str(prof.profile_id)
    assert res["anchor_class"] == "occupation_hint"
    assert res["anchor_value"] == "[REDACTED]"
    assert "operator@example.test" not in out.getvalue()
    assert "ticket-429-1" not in out.getvalue()
    assert res["origin_ref"] == "[REDACTED]"

    # Verify anchor exists in store
    anchors = store.research_anchors_for_profile(prof.profile_id)
    assert len(anchors) == 1
    assert anchors[0].anchor_value == "Landscape Architect"

    # Superseding anchor
    prior_id = anchors[0].anchor_id
    out_sup = io.StringIO()
    cmd_sup = [
        "resume",
        "anchor",
        "--profile",
        str(prof.profile_id),
        "--class",
        "occupation_hint",
        "--value",
        "Urban Planner",
        "--operator",
        "operator@example.test",
        "--decision-ref",
        "ticket-429-2",
        "--supersedes",
        prior_id,
        "--show-values",
    ]
    assert main(cmd_sup, out=out_sup) == 0
    res_sup = json.loads(out_sup.getvalue())
    assert res_sup["anchor_value"] == "Urban Planner"
    assert res_sup["supersedes_anchor_id"] == prior_id
    assert res_sup["recorded_by"] == "operator@example.test"

    shown = io.StringIO()
    assert (
        main(
            ["resume", "show", "--profile", str(prof.profile_id)],
            out=shown,
        )
        == 0
    )
    shown_rows = json.loads(shown.getvalue())["anchor_rows"]
    first = next(row for row in shown_rows if row["anchor_id"] == prior_id)
    assert first["superseded_by_anchor_id"] == res_sup["anchor_id"]


def test_resume_alias_anchor_mirrors_only_name_variants(mock_foundation: InMemoryStore) -> None:
    profile = _setup_cli_parked_profile(
        mock_foundation,
        profile_id="prof-alias",
        with_new_anchor=False,
    )
    before = mock_foundation.person_by_id(profile.person_id)
    assert before is not None
    before = before.model_copy(
        update={
            "spouse_name": "Morgan Parked",
            "age_band": "40s",
            "tier": "founding",
            "cohort": "winter",
            "crm_ref": "crm-42",
        }
    )
    mock_foundation.update_person_from_source(before)

    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "anchor",
                "--profile",
                str(profile.profile_id),
                "--class",
                "alias",
                "--value",
                "Jordy",
                "--operator",
                "operator@example.test",
                "--decision-ref",
                "ticket-alias",
            ],
            out=out,
        )
        == 0
    )

    after = mock_foundation.person_by_id(profile.person_id)
    assert after is not None
    assert after.name_variants == ["Jordy"]
    assert after.model_copy(update={"name_variants": before.name_variants}) == before
    anchors = mock_foundation.research_anchors_for_profile(profile.profile_id)
    assert [(anchor.anchor_class, anchor.anchor_value) for anchor in anchors] == [
        (AnchorClass.alias, "Jordy")
    ]
    assert "label" not in json.loads(out.getvalue())


def test_resume_phone_anchor_accepts_a_display_label(mock_foundation: InMemoryStore) -> None:
    profile = _setup_cli_parked_profile(
        mock_foundation,
        profile_id="prof-phone",
        with_new_anchor=False,
    )
    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "anchor",
                "--profile",
                str(profile.profile_id),
                "--class",
                "phone",
                "--value",
                "202-555-0142",
                "--label",
                "office",
                "--operator",
                "operator@example.test",
                "--decision-ref",
                "ticket-phone",
                "--show-values",
            ],
            out=out,
        )
        == 0
    )
    result = json.loads(out.getvalue())
    assert result["anchor_class"] == "phone"
    assert result["label"] == "office"
    persisted = mock_foundation.research_anchors_for_profile(profile.profile_id)
    assert len(persisted) == 1
    assert persisted[0].label == "office"


# --- 4. Refusals Reachability Through Public Entry Point -------------------


def test_resume_anchor_no_longer_rejects_contact_text_and_keeps_street_shape(
    mock_foundation: InMemoryStore,
) -> None:
    """Incidental contact text is admitted while municipality shape remains enforced."""
    store = mock_foundation
    prof = _setup_cli_parked_profile(store, profile_id="prof-ref-1")

    # 1. The retired general contact scan no longer rejects ordinary anchor text.
    out_email = io.StringIO()
    code_email = main(
        [
            "resume",
            "anchor",
            "--profile",
            str(prof.profile_id),
            "--class",
            "occupation_hint",
            "--value",
            "name@example.com",
            "--operator",
            "op",
            "--decision-ref",
            "ref",
        ],
        out=out_email,
    )
    assert code_email == 0
    assert json.loads(out_email.getvalue())["anchor_class"] == "occupation_hint"

    # 2. The same applies to incidental phone text; S3 owns typed contact CLI plumbing.
    out_phone = io.StringIO()
    code_phone = main(
        [
            "resume",
            "anchor",
            "--profile",
            str(prof.profile_id),
            "--class",
            "occupation_hint",
            "--value",
            "202-555-0142",
            "--operator",
            "op",
            "--decision-ref",
            "ref",
        ],
        out=out_phone,
    )
    assert code_phone == 0
    assert json.loads(out_phone.getvalue())["anchor_class"] == "occupation_hint"

    # 3. Street address in the municipality class -> refused as a municipality-shape error
    out_street = io.StringIO()
    code_street = main(
        [
            "resume",
            "anchor",
            "--profile",
            str(prof.profile_id),
            "--class",
            "municipality",
            "--value",
            "123 Main St, Brackett, NY",
            "--operator",
            "op",
            "--decision-ref",
            "ref",
        ],
        out=out_street,
    )
    assert code_street == 1
    assert "anchor input was refused: municipality" in out_street.getvalue()
    assert "123 Main St" not in out_street.getvalue()

    # 4. The same address in its own class -> accepted
    out_addr = io.StringIO()
    code_addr = main(
        [
            "resume",
            "anchor",
            "--profile",
            str(prof.profile_id),
            "--class",
            "street_address",
            "--value",
            "123 Main St, Brackett, NY",
            "--operator",
            "op",
            "--decision-ref",
            "ref",
        ],
        out=out_addr,
    )
    assert code_addr == 0
    appended = json.loads(out_addr.getvalue())
    assert appended["anchor_class"] == "street_address"
    assert appended["profile_id"] == str(prof.profile_id)


def test_resume_anchor_validation_never_echoes_name_or_decision_reference(
    mock_foundation: InMemoryStore,
) -> None:
    prof = _setup_cli_parked_profile(
        mock_foundation, profile_id="prof-redaction", with_new_anchor=False
    )
    out = io.StringIO()
    assert (
        main(
            [
                "resume",
                "anchor",
                "--profile",
                str(prof.profile_id),
                "--class",
                "spouse_name",
                "--value",
                "Alice7 Private",
                "--operator",
                "Private Operator",
                "--decision-ref",
                "Alice Private case 42",
            ],
            out=out,
        )
        == 1
    )
    text = out.getvalue()
    assert "Alice7 Private" not in text
    assert "Private Operator" not in text
    assert "Alice Private case 42" not in text


def test_resume_plan_all_refuses_instead_of_silently_dropping_profile_51(
    mock_foundation: InMemoryStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    eligible = [SimpleNamespace(profile_id=ProfileId(f"prof-{index}")) for index in range(51)]
    monkeypatch.setattr(
        mock_foundation,
        "parked_profiles",
        lambda **kwargs: (
            tuple(eligible) if kwargs["posture"] is ProfileResearchPosture.ambiguous else ()
        ),
    )
    out = io.StringIO()
    code = main(
        [
            "resume",
            "plan",
            "--all-with-new-anchor",
            "--operator",
            "op",
            "--decision-ref",
            "ref",
            "--output",
            str(tmp_path / "batch.json"),
        ],
        out=out,
    )
    assert code == 1
    assert "51 profiles are eligible" in out.getvalue()
    assert not (tmp_path / "batch.json").exists()


def test_resume_plan_and_plan_refusals(mock_foundation: InMemoryStore, tmp_path: Path) -> None:
    store = mock_foundation
    p1 = _setup_cli_parked_profile(store, profile_id="prof-plan-1")
    p2 = _setup_cli_parked_profile(
        store, household_id="hh-plan-2", person_id="p-plan-2", profile_id="prof-plan-2"
    )

    batch_file = tmp_path / "resume-batch-1.json"
    out_plan = io.StringIO()
    assert (
        main(
            [
                "resume",
                "plan",
                "--profiles",
                f"{p1.profile_id},{p2.profile_id}",
                "--operator",
                "op@example.test",
                "--decision-ref",
                "plan-ref-1",
                "--output",
                str(batch_file),
            ],
            out=out_plan,
        )
        == 0
    )
    assert batch_file.exists()
    plan_res = json.loads(out_plan.getvalue())
    assert plan_res["profiles"] == 2

    # Refusal: Output file already exists
    out_exists = io.StringIO()
    assert (
        main(
            [
                "resume",
                "plan",
                "--profiles",
                str(p1.profile_id),
                "--operator",
                "op",
                "--decision-ref",
                "ref",
                "--output",
                str(batch_file),
            ],
            out=out_exists,
        )
        == 1
    )
    assert "output already exists" in out_exists.getvalue()

    # Refusal: In-flight attempt
    dummy_batch = plan_rerun_batch(store, [p1.profile_id], planned_by="op", decision_ref="ref")
    store.register_bootstrap_research_batch(dummy_batch)
    store.start_bootstrap_research_attempt(dummy_batch.batch_id, p1.profile_id, started_at=NOW)

    out_inflight = io.StringIO()
    assert (
        main(
            [
                "resume",
                "plan",
                "--profiles",
                str(p1.profile_id),
                "--operator",
                "op",
                "--decision-ref",
                "ref",
                "--output",
                str(tmp_path / "batch-inflight.json"),
            ],
            out=out_inflight,
        )
        == 1
    )
    assert "in-flight bootstrap research attempt" in out_inflight.getvalue()


def test_resume_run_requires_local_llm_execution(
    mock_foundation: InMemoryStore, tmp_path: Path
) -> None:
    store = mock_foundation
    prof = _setup_cli_parked_profile(store, profile_id="prof-run-1")
    batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")
    batch_file = tmp_path / "batch-run.json"
    batch_file.write_text(batch.model_dump_json(), encoding="utf-8")

    # Promotion still refuses before composition without explicit local execution.
    out_promote = io.StringIO()
    code_promote = main(
        [
            "resume",
            "run",
            "--batch",
            str(batch_file),
            "--promote",
        ],
        out=out_promote,
    )
    assert code_promote == 1
    assert "--llm-execution local" in out_promote.getvalue()

    # The ordinary attended run has the same local-only rail.
    out_no_llm = io.StringIO()
    code_no_llm = main(
        [
            "resume",
            "run",
            "--batch",
            str(batch_file),
        ],
        out=out_no_llm,
    )
    assert code_no_llm == 1
    assert "--llm-execution local" in out_no_llm.getvalue()


def test_resume_status_and_transitions(mock_foundation: InMemoryStore, tmp_path: Path) -> None:
    store = mock_foundation
    prof = _setup_cli_parked_profile(store, profile_id="prof-stat-1")
    batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")
    batch_file = tmp_path / "batch-status.json"
    batch_file.write_text(batch.model_dump_json(), encoding="utf-8")

    # Unregistered batch
    out_unreg = io.StringIO()
    assert main(["resume", "status", "--batch", str(batch_file)], out=out_unreg) == 1
    assert "has not been registered" in out_unreg.getvalue()

    # Registered batch
    store.register_bootstrap_research_batch(batch)
    out_stat = io.StringIO()
    assert main(["resume", "status", "--batch", str(batch_file)], out=out_stat) == 0
    status_data = json.loads(out_stat.getvalue())
    assert status_data["batch_id"] == batch.batch_id
    assert len(status_data["transitions"]) == 1
    assert status_data["transitions"][0]["profile_id"] == str(prof.profile_id)
    assert status_data["transitions"][0]["posture_before"] == "ambiguous"
    assert status_data["transitions"][0]["posture_after"] == "ambiguous"


def test_resume_run_end_to_end(
    mock_foundation: InMemoryStore, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from mip_orchestrator.budget import BudgetBook

    store = mock_foundation
    prof = _setup_cli_parked_profile(store, profile_id="prof-run-e2e")
    batch = plan_rerun_batch(store, [prof.profile_id], planned_by="op", decision_ref="ref")
    batch_file = tmp_path / "batch-run-e2e.json"
    batch_file.write_text(batch.model_dump_json(), encoding="utf-8")

    composition = SimpleNamespace(
        store=store,
        config=SimpleNamespace(),
        llm=None,
        gates=None,
        budgets=BudgetBook(),
    )
    monkeypatch.setattr("mip_orchestrator.cli.resume.build", lambda **_: composition)

    r1_run = ResearchRunRecord(
        run_id=RunId("run-r1-new"),
        household_id=prof.household_id,
        call_site=CallSite.R1,
        identity_status=IdentityStatus.CONFIRMED,
        prompt_version="12-v2.2",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"{prof.household_id}|{prof.profile_id}|R1-new",
        claims=(),
        searches_used=1,
        tokens_in=10,
        tokens_out=10,
        cost=Decimal("0.01"),
        completed_at=NOW,
        profile_id=prof.profile_id,
        person_id=prof.person_id,
    )
    r2_run = ResearchRunRecord(
        run_id=RunId("run-r2-new"),
        household_id=prof.household_id,
        call_site=CallSite.R2,
        identity_status=IdentityStatus.CONFIRMED,
        prompt_version="12-v2.2",
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"{prof.household_id}|{prof.profile_id}|R2-new",
        claims=(),
        searches_used=1,
        tokens_in=10,
        tokens_out=10,
        cost=Decimal("0.01"),
        completed_at=NOW,
        profile_id=prof.profile_id,
        person_id=prof.person_id,
    )

    def fake_executor(*args: Any, **kwargs: Any) -> Any:
        return SimpleNamespace(
            profile=prof,
            r1=r1_run,
            r2=r2_run,
            r1_cached=False,
            r2_cached=False,
            marginal_spend=Money(0),
            resulting_posture=ProfileResearchPosture.confirmed,
            next_refresh_due_at=None,
        )

    monkeypatch.setattr(
        "mip_orchestrator.bootstrap_research.load_entrypoint",
        lambda _: fake_executor,
    )
    promoted: list[str] = []
    monkeypatch.setattr(
        "mip_orchestrator.cli.resume.promote_retrieval_evidence",
        lambda **kwargs: (
            promoted.append(kwargs["rerun_batch_id"])
            or SimpleNamespace(as_dict=lambda: {"statuses": {"promoted": 1}})
        ),
    )

    out = io.StringIO()
    code = main(
        [
            "--llm-execution",
            "local",
            "resume",
            "run",
            "--batch",
            str(batch_file),
            "--promote",
        ],
        out=out,
    )
    assert code == 0
    status_res = json.loads(out.getvalue())
    assert status_res["completed"] == 1
    assert status_res["outcomes"] == {"confirmed": 1}
    assert status_res["evidence_promotions"] == {"statuses": {"promoted": 1}}
    assert promoted == [batch.batch_id]


def test_resume_promote_selects_a_retrieval_batch_and_requires_local_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: list[str] = []
    monkeypatch.setattr(
        "mip_orchestrator.cli.resume.build",
        lambda **_: SimpleNamespace(store=object(), config=object(), llm=object(), gates=object()),
    )
    monkeypatch.setattr(
        "mip_orchestrator.cli.resume.promote_retrieval_evidence",
        lambda **kwargs: (
            called.append(kwargs["retrieval_batch_id"])
            or SimpleNamespace(as_dict=lambda: {"statuses": {"promoted": 1}})
        ),
    )
    refused = io.StringIO()
    assert (
        main(
            ["resume", "promote", "--retrieval-batch-id", "retrieval-batch-1"],
            out=refused,
        )
        == 1
    )
    assert "--llm-execution local" in refused.getvalue()

    out = io.StringIO()
    assert (
        main(
            [
                "--llm-execution",
                "local",
                "resume",
                "promote",
                "--retrieval-batch-id",
                "retrieval-batch-1",
            ],
            out=out,
        )
        == 0
    )
    assert json.loads(out.getvalue()) == {"statuses": {"promoted": 1}}
    assert called == ["retrieval-batch-1"]
