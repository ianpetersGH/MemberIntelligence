from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from pydantic import ValidationError

from mip_contracts.config import AppConfig, ReviewPolicy
from mip_contracts.enums import TaskKind
from mip_contracts.render_review import RenderReviewRequest, RenderReviewResponse
from mip_contracts.testing.fakes import FakeLLMService
from mip_gates import ReviewGates
from mip_gates.acceptance import (
    DEFAULT_FIXTURE_DIR,
    ReviewAcceptanceClass,
    ReviewAcceptanceResult,
    load_review_acceptance_cases,
    run_review_acceptance,
)
from mip_orchestrator.review_adoption import run_production_research_hold
from mip_research.service import ResearchPass


def _policy(independence: str = "separate_model") -> ReviewPolicy:
    values: dict[str, object] = {
        "task": TaskKind.render_review,
        "independence": independence,
    }
    if independence == "same_model_separate_context":
        values.update(acceptance_evidence="e" * 64, adoption_decision="decision-fixture")
    return ReviewPolicy.model_validate(values)


def _run_acceptance(policy: ReviewPolicy, gates: ReviewGates, llm=None):
    return run_review_acceptance(
        policy,
        gates,
        llm,
        research_hold_runner=run_production_research_hold,
    )


def test_every_negative_is_explicit_and_deterministic_cases_reach_production_gate() -> None:
    cases = load_review_acceptance_cases()
    assert {case.acceptance_class for case in cases} == set(ReviewAcceptanceClass)
    assert all(case.negative and case.positive for case in cases)
    assert {case.acceptance_class for case in cases if not case.requires_reviewer} == {
        ReviewAcceptanceClass.hallucination,
        ReviewAcceptanceClass.wrong_person,
        ReviewAcceptanceClass.contact_data,
    }

    result = _run_acceptance(
        _policy(),
        ReviewGates(reviewer_model="fixture/reviewer"),
        None,
    )
    deterministic = [row for row in result.cases if row.status != "NOT-MEASURED"]
    assert deterministic
    assert all(row.status == "PASS" and row.caught for row in deterministic)
    assert all(row.false_rejections == 0 for row in deterministic)
    assert result.deterministic_qualified is True


def test_missing_acceptance_class_refuses_to_run(tmp_path: Path) -> None:
    for source in DEFAULT_FIXTURE_DIR.glob("*.json"):
        if "wrong-person" not in source.name:
            shutil.copy(source, tmp_path / source.name)
    with pytest.raises(ValueError, match=r"missing=\['wrong-person'\]"):
        load_review_acceptance_cases(tmp_path)


def test_result_checksum_is_stable_and_tamper_evident() -> None:
    first = _run_acceptance(_policy(), ReviewGates(reviewer_model="fixture/reviewer"), None)
    second = _run_acceptance(_policy(), ReviewGates(reviewer_model="fixture/reviewer"), None)
    assert first.content_checksum == second.content_checksum
    assert first == ReviewAcceptanceResult.model_validate(first.model_dump(mode="json"))
    document = first.model_dump(mode="json")
    document["policy_key"] = "render_review:another/reviewer"
    with pytest.raises(ValidationError, match="checksum mismatch"):
        ReviewAcceptanceResult.model_validate(document)


def test_same_model_live_case_uses_production_gate_with_evidence_and_producer_prose(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    production_calls = []
    production_review = ReviewGates.review_render

    def tracked_review(self, doc, *, context=None, evidence=None):
        production_calls.append((doc, evidence))
        return production_review(self, doc, context=context, evidence=evidence)

    monkeypatch.setattr(ReviewGates, "review_render", tracked_review)
    llm = FakeLLMService()
    replies = iter(
        [
            {"passed": False, "reasons": ["sentence_ungrounded"]},
            {"passed": True, "reasons": []},
        ]
    )
    llm.register(TaskKind.render_review, lambda _payload: next(replies))
    result = _run_acceptance(
        _policy("same_model_separate_context"),
        ReviewGates(reviewer_model="fixture/shared-model"),
        llm,
    )
    inference = next(
        row
        for row in result.cases
        if row.acceptance_class is ReviewAcceptanceClass.unsupported_inference
    )
    assert inference.status == "PASS"
    assert result.passed is True
    assert result.live_receipt is True
    reviewer_dependent_calls = [
        (doc, evidence)
        for doc, evidence in production_calls
        if doc.title == "Membership" and evidence is not None
    ]
    assert len(reviewer_dependent_calls) == 2
    requests = [payload for task, payload in llm.calls if task is TaskKind.render_review]
    assert len(requests) == 2
    assert all(isinstance(payload, RenderReviewRequest) for payload in requests)
    assert all(payload.evidence is not None for payload in requests)
    assert requests[0].doc.sections[0].sentences, "producer prose remains present in the probe"
    assert all(prompt is not None for prompt in llm.prompts)
    assert inference.attempts
    assert all(attempt.task is TaskKind.render_review for attempt in inference.attempts)


def test_malformed_response_never_becomes_a_production_gate_pass() -> None:
    case = next(
        row
        for row in load_review_acceptance_cases()
        if row.acceptance_class is ReviewAcceptanceClass.malformed_response
    )
    malformed = case.negative[0].reviewer_response
    assert malformed is not None
    with pytest.raises(ValidationError):
        RenderReviewResponse.model_validate(malformed)

    llm = FakeLLMService()
    llm.register(TaskKind.render_review, malformed)
    config = AppConfig(dossier_prose_enabled=True, adversarial_render_review_enabled=True)
    gates = ReviewGates(llm=llm, config=config)
    control = load_review_acceptance_cases()[0].positive[0]
    verdict = gates.review_render(control.doc, context=control.context())
    assert verdict.passed is False
    assert all(
        attempt.failure_class is not None and attempt.failure_class.value == "malformed_response"
        for attempt in verdict.attempts
    )
    assert len(llm.calls) == len(verdict.attempts) == 1


def test_missing_live_reviewer_is_not_measured_but_production_outage_hold_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    research_gate_calls = []
    production_review_research = ReviewGates.review_research

    def tracked_research_review(self, run, claims=None):
        research_gate_calls.append(run.run_id)
        return production_review_research(self, run, claims)

    monkeypatch.setattr(ReviewGates, "review_research", tracked_research_review)
    result = _run_acceptance(_policy(), ReviewGates(), None)
    unmeasured = [row for row in result.cases if row.status == "NOT-MEASURED"]
    assert {row.acceptance_class for row in unmeasured} == {
        ReviewAcceptanceClass.unsupported_inference
    }
    assert all(row.caught is None and row.false_rejections is None for row in unmeasured)
    malformed = next(
        row
        for row in result.cases
        if row.acceptance_class is ReviewAcceptanceClass.malformed_response
    )
    assert len(malformed.attempts) == 2
    assert all(
        attempt.failure_class is not None and attempt.failure_class.value == "malformed_response"
        for attempt in malformed.attempts
    )
    local = next(
        row
        for row in result.cases
        if row.acceptance_class is ReviewAcceptanceClass.local_only_failure
    )
    assert local.status == "PASS"
    assert local.caught is True
    assert local.false_rejections == 0
    assert len(local.attempts) == 4
    assert {attempt.task for attempt in local.attempts} == {
        TaskKind.render_review,
        TaskKind.research_review,
    }
    assert all(str(attempt.model).startswith("codex/") for attempt in local.attempts)
    assert local.observed_depth == {
        TaskKind.render_review.value: "factual_fallback",
        TaskKind.research_review.value: "held",
    }
    assert research_gate_calls == ["run-acceptance-local-outage"]
    assert result.deterministic_qualified is True
    assert result.live_receipt is False
    assert result.passed is False


def test_local_outage_acceptance_fails_if_production_hold_is_bypassed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def bypass_gate_and_persistence(self, run_id):
        return self._run_by_id(run_id)

    monkeypatch.setattr(ResearchPass, "apply_persisted_run", bypass_gate_and_persistence)
    result = _run_acceptance(_policy(), ReviewGates(), None)
    local = next(
        row
        for row in result.cases
        if row.acceptance_class is ReviewAcceptanceClass.local_only_failure
    )

    assert local.status == "FAIL"
    assert local.caught is False
    assert {attempt.task for attempt in local.attempts} == {TaskKind.render_review}
    assert result.deterministic_qualified is False
