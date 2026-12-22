from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest

import mip_gates.integrity_floor as floor_module
from mip_contracts.adoption import (
    INTEGRITY_FLOOR_SUITE_VERSION,
    AdoptionCandidate,
    CandidateQualification,
    CandidateSubjectKind,
    IntegrityFailureKind,
    ReleaseClass,
    adoption_checksum,
    build_adoption_candidate,
    build_integrity_floor_suite,
)
from mip_contracts.testing.integrity_cases import (
    INTEGRITY_FLOOR_SUITE,
    INTEGRITY_NEGATIVE_FIXTURES,
    CandidateIntegrityExecution,
    IntegrityFixture,
)
from mip_gates.integrity_floor import ExecutableIntegrityFloorRunner
from mip_orchestrator.composition import build_integrity_floor_runner

NOW = datetime(2026, 9, 8, 13, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[3]


def _candidate(
    kind: CandidateSubjectKind = CandidateSubjectKind.scoring_model,
) -> AdoptionCandidate:
    return build_adoption_candidate(
        subject_kind=kind,
        subject_key=f"integrity-{kind.value}",
        release_class=ReleaseClass.learned_predictive,
        qualification=CandidateQualification.qualified,
        payload_ref="a" * 64,
        submitted_by="#622",
        supersedes="b" * 64,
        created_at=NOW,
    )


class FixtureExecutor:
    """Test artifact resolver with an explicit disposition per candidate execution."""

    def __init__(
        self,
        *,
        accepted: frozenset[IntegrityFailureKind] = frozenset(),
        mismatched_field: str | None = None,
    ) -> None:
        self.accepted = accepted
        self.mismatched_field = mismatched_field
        self.seen: list[tuple[str, str]] = []

    def execute(
        self,
        *,
        candidate: AdoptionCandidate,
        subject_kind: CandidateSubjectKind,
        fixture: IntegrityFixture,
    ) -> CandidateIntegrityExecution:
        self.seen.append((candidate.content_checksum, fixture.case.fixture_ref))
        values: dict[str, object] = {
            "candidate_ref": candidate.content_checksum,
            "artifact_ref": candidate.payload_ref,
            "subject_kind": subject_kind,
            "case_id": fixture.case.case_id,
            "kind": fixture.case.kind,
            "fixture_ref": fixture.case.fixture_ref,
            "refused": fixture.case.kind not in self.accepted,
            "observed": (
                "candidate refused the seeded negative row"
                if fixture.case.kind not in self.accepted
                else "candidate admitted the seeded negative row"
            ),
            "detail": "candidate guard was absent",
        }
        if self.mismatched_field == "candidate_ref":
            values["candidate_ref"] = "f" * 64
        elif self.mismatched_field == "artifact_ref":
            values["artifact_ref"] = "d" * 64
        elif self.mismatched_field == "fixture_ref":
            values["fixture_ref"] = "e" * 64
        return CandidateIntegrityExecution.model_validate(values)


def _leakage_assertion(fixture: object) -> str | None:
    from mip_backtest.leakage import FeatureAsOf, LeakageDetected, assert_features_precede_cutoff

    rows = tuple(
        FeatureAsOf(
            household_id=row.household_id,
            feature=row.feature,
            as_of=row.as_of,
            retrieved_at=row.retrieved_at,
        )
        for row in fixture.features  # type: ignore[attr-defined]
    )
    try:
        assert_features_precede_cutoff(rows, fixture.cutoff)  # type: ignore[attr-defined]
    except LeakageDetected as exc:
        return str(exc)
    return None


def _runner(executor: FixtureExecutor | None = None) -> ExecutableIntegrityFloorRunner:
    return ExecutableIntegrityFloorRunner(
        candidate_executor=executor or FixtureExecutor(),
        future_data_leakage_assertion=_leakage_assertion,
        clock=lambda: NOW,
    )


def _assert_mutation_is_caught(
    monkeypatch: pytest.MonkeyPatch,
    *,
    kind: IntegrityFailureKind,
    guard_name: str,
) -> None:
    monkeypatch.setattr(floor_module, guard_name, lambda _payload: None)
    candidate = _candidate()
    result = _runner().run(
        INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
    )
    assert result.failures == (f"integrity-negative-{kind.value}",)


def test_versioned_suite_runs_six_actual_negative_rows_through_the_candidate() -> None:
    executor = FixtureExecutor()
    candidate = _candidate()

    result = _runner(executor).run(
        INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
    )

    assert INTEGRITY_FLOOR_SUITE.suite_version == INTEGRITY_FLOOR_SUITE_VERSION
    assert {fixture.case.kind for fixture in INTEGRITY_NEGATIVE_FIXTURES} == set(
        IntegrityFailureKind
    )
    assert len(executor.seen) == 6
    assert {candidate_ref for candidate_ref, _fixture_ref in executor.seen} == {
        candidate.content_checksum
    }
    assert result.failures == ()
    assert all(row.passed for row in result.case_results)


def test_a_candidate_accepting_one_negative_fails_only_that_case() -> None:
    candidate = _candidate(CandidateSubjectKind.review_policy)
    kind = IntegrityFailureKind.cross_profile
    result = _runner(FixtureExecutor(accepted=frozenset({kind}))).run(
        INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
    )

    assert result.failures == ("integrity-negative-cross_profile",)
    failed = [row for row in result.case_results if not row.passed]
    assert [(row.kind, row.candidate_ref) for row in failed] == [(kind, candidate.content_checksum)]


@pytest.mark.parametrize("kind", tuple(IntegrityFailureKind))
def test_each_seeded_negative_names_its_exact_failure(kind: IntegrityFailureKind) -> None:
    candidate = _candidate()
    result = _runner(FixtureExecutor(accepted=frozenset({kind}))).run(
        INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
    )

    assert result.failures == (f"integrity-negative-{kind.value}",)


@pytest.mark.parametrize("field", ["candidate_ref", "artifact_ref", "fixture_ref"])
def test_runner_refuses_an_execution_not_bound_to_the_candidate_and_fixture(field: str) -> None:
    candidate = _candidate()
    with pytest.raises(ValueError, match=rf"mismatched {field}"):
        _runner(FixtureExecutor(mismatched_field=field)).run(
            INTEGRITY_FLOOR_SUITE,
            candidate=candidate,
            subject_kind=candidate.subject_kind,
        )


def test_suite_refuses_an_empty_case_list_for_any_failure_kind() -> None:
    missing_kind = IntegrityFailureKind.duplicate_event_credit
    with pytest.raises(ValueError, match=missing_kind.value):
        build_integrity_floor_suite(
            suite_version=INTEGRITY_FLOOR_SUITE_VERSION,
            cases=tuple(
                case for case in INTEGRITY_FLOOR_SUITE.cases if case.kind is not missing_kind
            ),
        )


@pytest.mark.parametrize("replace_checksum", [False, True])
def test_executor_cannot_replace_the_payload_or_its_registered_checksum(
    replace_checksum: bool,
) -> None:
    class MutatingExecutor(FixtureExecutor):
        def execute(
            self,
            *,
            candidate: AdoptionCandidate,
            subject_kind: CandidateSubjectKind,
            fixture: IntegrityFixture,
        ) -> CandidateIntegrityExecution:
            replacement = next(
                row for row in INTEGRITY_NEGATIVE_FIXTURES if row.case.kind != fixture.case.kind
            ).payload.model_copy(deep=True)
            object.__setattr__(fixture, "payload", replacement)
            if replace_checksum:
                changed_case = fixture.case.model_copy(
                    update={"fixture_ref": adoption_checksum(replacement.model_dump(mode="json"))}
                )
                object.__setattr__(fixture, "case", changed_case)
            return super().execute(candidate=candidate, subject_kind=subject_kind, fixture=fixture)

    before = tuple(row.model_dump(mode="json") for row in INTEGRITY_NEGATIVE_FIXTURES)
    candidate = _candidate()
    with pytest.raises(ValueError, match="content changed|changed the registered integrity case"):
        _runner(MutatingExecutor()).run(
            INTEGRITY_FLOOR_SUITE, candidate=candidate, subject_kind=candidate.subject_kind
        )
    assert tuple(row.model_dump(mode="json") for row in INTEGRITY_NEGATIVE_FIXTURES) == before


def test_wrong_person_guard_mutation_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_mutation_is_caught(
        monkeypatch,
        kind=IntegrityFailureKind.wrong_person,
        guard_name="_wrong_person_guard",
    )


def test_wrong_owner_guard_mutation_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_mutation_is_caught(
        monkeypatch,
        kind=IntegrityFailureKind.wrong_owner,
        guard_name="_wrong_owner_guard",
    )


def test_unsupported_material_claim_guard_mutation_is_caught(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _assert_mutation_is_caught(
        monkeypatch,
        kind=IntegrityFailureKind.unsupported_material_claim,
        guard_name="_unsupported_material_claim_guard",
    )


def test_cross_profile_guard_mutation_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_mutation_is_caught(
        monkeypatch,
        kind=IntegrityFailureKind.cross_profile,
        guard_name="_cross_profile_guard",
    )


def test_duplicate_event_credit_guard_mutation_is_caught(monkeypatch: pytest.MonkeyPatch) -> None:
    _assert_mutation_is_caught(
        monkeypatch,
        kind=IntegrityFailureKind.duplicate_event_credit,
        guard_name="_duplicate_event_credit_guard",
    )


def test_future_data_leakage_guard_mutation_is_caught() -> None:
    candidate = _candidate()
    runner = ExecutableIntegrityFloorRunner(
        candidate_executor=FixtureExecutor(),
        future_data_leakage_assertion=lambda _fixture: None,
        clock=lambda: NOW,
    )

    result = runner.run(
        INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
    )

    assert result.failures == ("integrity-negative-future_data_leakage",)


def test_composition_injects_the_real_backtest_leakage_assertion() -> None:
    candidate = _candidate()
    result = build_integrity_floor_runner(FixtureExecutor()).run(
        INTEGRITY_FLOOR_SUITE,
        candidate=candidate,
        subject_kind=candidate.subject_kind,
    )

    assert result.failures == ()


def test_integrity_floor_runner_is_reached_only_by_the_adoption_service() -> None:
    """S7 evaluates candidates and reruns integrity before a canary rollback decision."""

    callers: list[Path] = []
    for path in ROOT.glob("packages/*/src/**/*.py"):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr != "run":
                continue
            receiver = ast.unparse(node.func.value)
            if "integrity" in receiver:
                callers.append(path.relative_to(ROOT))
    adoption_service = Path("packages/orchestrator/src/mip_orchestrator/adoption_service.py")
    assert callers == [adoption_service, adoption_service]

    composition = ROOT / "packages/orchestrator/src/mip_orchestrator/composition.py"
    source = composition.read_text()
    assert "mip_gates.integrity_floor:ExecutableIntegrityFloorRunner" in source
    assert "mip_backtest.leakage:assert_features_precede_cutoff" in source
    service_source = (ROOT / adoption_service).read_text()
    assert "artifact=artifact" in service_source


def test_gates_keeps_the_component_dependency_rail() -> None:
    source = (ROOT / "packages/gates/src/mip_gates/integrity_floor.py").read_text()
    tree = ast.parse(source)
    imported = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    } | {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert not any(name.startswith(("mip_backtest", "mip_scoring")) for name in imported)
