"""Stored-claim name report for issue #314 S4."""

from __future__ import annotations

import argparse
import ast
import io
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

import mip_research.mapper as mapper_module
from mip_contracts.domain import Person
from mip_contracts.enums import (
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
from mip_contracts.errors import ConfigError
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, ProfileId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord
from mip_contracts.testing.memory_store import InMemoryStore
from mip_orchestrator.cli import identity_linking
from mip_orchestrator.name_report import NameMapper, build_name_report
from mip_research.mapper import apply_plan_to_claims, plan_mapping
from mip_research.routing import mvp_research_config

ROOT = Path(__file__).resolve().parents[3]
CONFIG = mvp_research_config()


def _mapper() -> NameMapper:
    return NameMapper(
        check_semantics=mapper_module.check_named_slot_semantics,
        subject_names=mapper_module.subject_and_relative_names,
        profile_names=mapper_module.subject_and_relative_names_for_profile,
        identity_prompt_versions=mapper_module.SUBJECT_IDENTITY_PROMPT_VERSIONS,
    )


def _claim(
    run_id: str,
    claim_id: str,
    text: str,
    *,
    category: ClaimCategory = ClaimCategory.regional,
    slot: str = "regional_property_tie",
    quarantine_reason: str | None = "named_slot_semantic_mismatch",
    mapped_slot: str | None = None,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId(claim_id),
        run_id=RunId(run_id),
        category=category,
        state=ResearchClaimState.CONFIRMED,
        claim=text,
        source_url="https://example.org/source",
        source_date=date(2026, 1, 1),
        date_status=DateStatus.dated,
        confidence=ClaimConfidence.high,
        slot=slot,
        quarantine_reason=quarantine_reason,
        mapped_slot=mapped_slot,
    )


def _run(household: HouseholdId, claim: ResearchClaim) -> ResearchRunRecord:
    return ResearchRunRecord(
        run_id=claim.run_id,
        household_id=household,
        call_site=CallSite.R2,
        prompt_version="12-v2.8",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        review_state=ReviewState.passed,
        cache_key=f"cache-{claim.run_id}",
        claims=[claim],
        claims_returned=1,
        claims_mapped=1 if claim.mapped_slot else 0,
    )


def _person(
    household: HouseholdId,
    person_id: str,
    name: str,
    kind: PersonKind,
    *,
    variants: list[str] | None = None,
) -> Person:
    return Person(
        person_id=PersonId(person_id),
        household_id=household,
        full_name=name,
        name_variants=variants or [],
        kind=kind,
    )


def _matrix_store(*, freddie_variants: list[str] | None = None) -> InMemoryStore:
    store = InMemoryStore()
    phil = HouseholdId("hh-phil")
    freddie = HouseholdId("hh-freddie")
    store.create_household(
        phil,
        "Phil Thornbury",
        people=[
            _person(phil, "phil", "Phil Thornbury", PersonKind.candidate),
            _person(phil, "stanley", "Stanley Thornbury", PersonKind.household_member),
            _person(phil, "miriam", "Miriam V. Thornbury", PersonKind.household_member),
        ],
    )
    store.create_household(
        freddie,
        "Freddie Osgood",
        people=[
            _person(
                freddie,
                "freddie",
                "Freddie Osgood",
                PersonKind.candidate,
                variants=freddie_variants,
            )
        ],
    )

    row51 = _claim(
        "run-row51",
        "claim-row51",
        "The Ohio business register lists Philip W. Thornbury as manager of Heron Cove LLC.",
    )
    row62 = _claim(
        "run-row62",
        "claim-row62",
        "The 2012 Larkspur County assessment roll lists Stanley and Miriam V. Thornbury as owners of an Alderbrook parcel.",
        quarantine_reason=None,
    )
    row89 = _claim(
        "run-row89",
        "claim-row89",
        "Larkspur County's roll lists Osgood Frederick and Osgood Nell as co-owners.",
    )
    row94 = _claim(
        "run-row94",
        "claim-row94",
        "Larkspur County identified Freddy Osgood with Copperline Print Shop.",
    )
    row95 = _claim(
        "run-row95",
        "claim-row95",
        "The Fieldstone Library lists Frederick Osgood on its Board of Directors.",
        category=ClaimCategory.affiliation,
        slot="club_or_membership_affiliation",
        quarantine_reason=None,
        mapped_slot="club_or_membership_affiliation",
    )
    store.persist(_run(phil, row51))
    relative_run = _run(phil, row62)
    relative_plan = plan_mapping(
        relative_run,
        snapshot=store.snapshot(phil),
        facts=store.facts_for(phil),
        config=CONFIG,
    )
    relative_plan.commit(store)
    store.persist(
        relative_run.model_copy(
            update={"claims": apply_plan_to_claims(relative_run, relative_plan)}
        )
    )
    for claim in (row89, row94, row95):
        store.persist(_run(freddie, claim))
    return store


def _by_claim(report) -> dict[str, object]:
    return {row.claim_id: row for row in report.claims}


def test_report_matches_current_claim_matrix_ground_truth() -> None:
    report = build_name_report(_matrix_store(), _mapper())
    rows = _by_claim(report)

    assert rows["claim-row51"].reason_after == "none"
    assert rows["claim-row51"].would_change is True
    assert rows["claim-row62"].reason_after == "named_slot_identifies_relative_not_subject"
    assert rows["claim-row62"].would_change is False
    assert rows["claim-row89"].reason_after == "named_slot_semantic_mismatch"
    assert rows["claim-row89"].would_change is False
    assert rows["claim-row94"].reason_after == "named_slot_semantic_mismatch"
    assert rows["claim-row94"].would_change is False
    assert "claim-row95" not in rows  # this affiliation claim already resolved before #314


def test_attested_frederick_changes_row89_but_never_guesses_freddy() -> None:
    report = build_name_report(_matrix_store(freddie_variants=["Frederick"]), _mapper())
    rows = _by_claim(report)

    assert rows["claim-row89"].reason_after == "none"
    assert rows["claim-row89"].would_change is True
    assert rows["claim-row94"].reason_after == "named_slot_semantic_mismatch"
    assert rows["claim-row94"].would_change is False


def test_persisted_relative_reason_is_reported_without_an_evidence_lookup() -> None:
    store = _matrix_store()
    run = store.get_run(RunId("run-row62"))
    assert run is not None
    claim = run.claims[0].model_copy(
        update={
            "evidence_record_id": None,
            "quarantine_reason": "named_slot_identifies_relative_not_subject",
        }
    )
    store.persist(run.model_copy(update={"claims": [claim]}))

    row = _by_claim(build_name_report(store, _mapper()))["claim-row62"]

    assert row.reason_before == "named_slot_identifies_relative_not_subject"
    assert row.reason_after == "named_slot_identifies_relative_not_subject"
    assert row.would_change is False


def test_report_does_not_claim_full_admission_when_the_source_guard_would_refuse() -> None:
    store = _matrix_store()
    run = store.get_run(RunId("run-row51"))
    assert run is not None
    claim = run.claims[0].model_copy(update={"source_url": ""})
    store.persist(run.model_copy(update={"claims": [claim]}))

    report = build_name_report(store, _mapper())
    row = _by_claim(report)["claim-row51"]

    assert row.reason_after == "none"
    assert row.would_change is True
    assert "source" in report.admission_note
    assert "mip remap" in report.admission_note


def test_report_does_not_bypass_the_run_identity_gate() -> None:
    store = _matrix_store()
    run = store.get_run(RunId("run-row51"))
    assert run is not None
    store.persist(
        run.model_copy(
            update={
                "identity_status": IdentityStatus.AMBIGUOUS,
                "ambiguous_candidates": ["Phil Thornbury", "Philip Thornbury"],
            }
        )
    )

    report = build_name_report(store, _mapper())
    row = _by_claim(report)["claim-row51"]

    assert row.reason_after == "none"
    assert row.would_change is True
    assert "identity" in report.admission_note


def test_report_finds_an_older_all_quarantined_run_with_a_cleaner_newer_run() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-history")
    store.create_household(
        household,
        "Phil Thornbury",
        people=[_person(household, "phil-history", "Phil Thornbury", PersonKind.candidate)],
    )
    older = _claim(
        "run-a-older",
        "claim-older",
        "The filing lists Philip W. Thornbury as manager.",
    )
    newer = _claim(
        "run-z-newer",
        "claim-newer",
        "Phil Thornbury manages the company.",
        quarantine_reason=None,
        mapped_slot="regional_property_tie",
    )
    store.persist(_run(household, older))
    store.persist(_run(household, newer))

    report = build_name_report(store, _mapper())

    assert report.runs_scanned == 2
    assert [row.claim_id for row in report.claims] == ["claim-older"]


def test_report_lists_unattested_forms_and_never_folds_a_spouse_into_aliases() -> None:
    store = _matrix_store()
    report = build_name_report(store, _mapper())
    candidates = {row.claim_id: row for row in report.unattested_candidates}

    assert "Freddy Osgood" in candidates["claim-row94"].candidate_forms
    assert "Frederick Osgood" in candidates["claim-row95"].candidate_forms
    assert candidates["claim-row95"].stored_subject_full_name == "Freddie Osgood"


@pytest.mark.parametrize(
    "benign_text",
    (
        "Philip Thornbury owns the company.",
        "Philip Thornbury works as an executive.",
    ),
)
def test_unattested_candidate_detection_is_case_independent_and_rejects_post_surname_verbs(
    benign_text: str,
) -> None:
    store = _matrix_store()
    run = store.get_run(RunId("run-row94"))
    assert run is not None
    lowercase = run.claims[0].model_copy(
        update={"claim": "the source identified freddy osgood with the print shop."}
    )
    store.persist(run.model_copy(update={"claims": [lowercase]}))
    row51 = store.get_run(RunId("run-row51"))
    assert row51 is not None
    benign = row51.claims[0].model_copy(update={"claim": benign_text})
    store.persist(row51.model_copy(update={"claims": [benign]}))

    candidates = {
        row.claim_id: row for row in build_name_report(store, _mapper()).unattested_candidates
    }

    assert "freddy osgood" in candidates["claim-row94"].candidate_forms
    assert "claim-row51" not in candidates


def test_missing_explicit_run_profile_never_falls_back_to_another_household_person() -> None:
    store = _matrix_store()
    run = store.get_run(RunId("run-row51"))
    assert run is not None
    repaired = run.model_copy(
        update={
            "profile_id": ProfileId("missing-profile"),
            "person_id": PersonId("stanley"),
        }
    )
    store.persist(repaired)

    row = _by_claim(build_name_report(store, _mapper()))["claim-row51"]

    assert row.stored_subject_full_name == "Stanley Thornbury"
    assert row.context_status == "run_person_profile_unavailable"
    assert row.would_change is False


def test_report_writes_nothing_and_is_deterministic() -> None:
    store = _matrix_store()
    before = {
        household: (
            store.snapshot(household).model_dump(mode="json"),
            [run.model_dump(mode="json") for run in store.research_runs_for_household(household)],
            [row.model_dump(mode="json") for row in store.evidence_records_for(household)],
        )
        for household in store.list_households()
    }

    first = build_name_report(store, _mapper()).as_dict()
    second = build_name_report(store, _mapper()).as_dict()

    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert before == {
        household: (
            store.snapshot(household).model_dump(mode="json"),
            [run.model_dump(mode="json") for run in store.research_runs_for_household(household)],
            [row.model_dump(mode="json") for row in store.evidence_records_for(household)],
        )
        for household in store.list_households()
    }


def test_report_never_constructs_the_llm_component_and_has_stable_exit_codes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _matrix_store()
    monkeypatch.setenv("MIP_PG_DSN", "postgresql://report-reader.invalid/mip")
    opened: dict[str, object] = {"closed": False}
    original_loader = identity_linking.load_entrypoint

    class ReadStore:
        def __getattr__(self, name: str):
            return getattr(store, name)

        def close(self) -> None:
            opened["closed"] = True

    read_store = ReadStore()

    def load(spec: str):
        if spec == "mip_store:open_store":

            def open_store(dsn: str, *, migrate: bool):
                opened.update({"dsn": dsn, "migrate": migrate})
                return read_store

            return open_store
        return original_loader(spec)

    monkeypatch.setattr(identity_linking, "load_entrypoint", load)
    monkeypatch.setattr(
        identity_linking,
        "build_foundation",
        lambda **kwargs: SimpleNamespace(store=kwargs["store"]),
    )
    from mip_llm.service import MipLLMService

    monkeypatch.setattr(
        MipLLMService,
        "__init__",
        lambda *_args, **_kwargs: pytest.fail("name-report constructed the LLM component"),
    )
    out = io.StringIO()
    args = argparse.Namespace(config=None, household=None, output=None)

    assert identity_linking.cmd_identity_name_report(args, out) == 3
    payload = json.loads(out.getvalue())
    assert payload["claims"][0]["run_id"] == "run-row51"
    assert opened == {
        "closed": True,
        "dsn": "postgresql://report-reader.invalid/mip",
        "migrate": False,
    }

    no_change = io.StringIO()
    args.household = "hh-freddie"
    assert identity_linking.cmd_identity_name_report(args, no_change) == 0


def test_cli_refuses_to_report_from_an_ephemeral_store(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MIP_PG_DSN", raising=False)
    monkeypatch.setattr(
        identity_linking,
        "build_foundation",
        lambda **_kwargs: pytest.fail("the ephemeral foundation must not be built"),
    )

    with pytest.raises(ConfigError, match="requires durable MIP_PG_DSN"):
        identity_linking.cmd_identity_name_report(
            argparse.Namespace(config=None, household=None, output=None), io.StringIO()
        )


def test_exhaustive_read_is_reached_only_from_the_read_only_report() -> None:
    tree = ast.parse(
        (ROOT / "packages/orchestrator/src/mip_orchestrator/name_report.py").read_text()
    )
    calls = {
        node.func.attr
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    }
    assert "research_runs_for_household" in calls
    assert "persist" not in calls
    assert "append_evidence_record" not in calls
    assert "resolve" not in calls
