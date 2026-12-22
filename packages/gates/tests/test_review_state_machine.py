"""Operational failures advance; content failures stop; original prose never ships."""

from __future__ import annotations

import pytest
from test_render_review import context, dossier

from mip_contracts.config import AppConfig, ReviewPolicy, ReviewPolicyConfig
from mip_contracts.enums import IdentityStatus, RenderStatus, TaskKind
from mip_contracts.errors import LLMPreDispatchFailure, LLMRefused, LLMSchemaError, LLMUnavailable
from mip_contracts.render_review import RenderReviewResponse, ReviewDepth, ReviewFailureClass
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.fakes import FakeLLMService
from mip_gates import ReviewGates, persist_render_verdict


class ScriptedLLM(FakeLLMService):
    def __init__(self, script):
        super().__init__()
        self.script = iter(script)
        self.models = []

    def complete(self, task, payload, schema, *, model=None, **kwargs):
        self.models.append(str(model))
        value = next(self.script)
        if isinstance(value, Exception):
            raise value
        return value


def gate(llm, *, fallback="factual", route=("codex/primary", "codex/alternate")):
    return ReviewGates(
        llm,
        config=AppConfig(
            dossier_prose_enabled=True,
            adversarial_render_review_enabled=True,
            review=ReviewPolicyConfig(
                policies=(
                    ReviewPolicy(
                        task=TaskKind.render_review,
                        independence="separate_model",
                        fallback=fallback,
                    ),
                )
            ),
        ),
        reviewer_routes={TaskKind.render_review: route},
    )


FAILURES = [
    (LLMUnavailable("fixture"), ReviewFailureClass.outage),
    (TimeoutError(), ReviewFailureClass.timeout),
    (LLMSchemaError(1), ReviewFailureClass.malformed_response),
    (LLMRefused("fixture", "refused"), ReviewFailureClass.refusal),
    (LLMPreDispatchFailure("fixture"), ReviewFailureClass.route_forbidden),
]


@pytest.mark.parametrize("failure,kind", FAILURES)
def test_each_operational_failure_advances_one_rung(failure, kind):
    llm = ScriptedLLM([failure, RenderReviewResponse(passed=True)])
    verdict = gate(llm).review_render(dossier(), context=context())
    assert verdict.passed and verdict.depth is ReviewDepth.alternate
    assert llm.models == ["codex/primary", "codex/alternate"]
    assert [attempt.outcome for attempt in verdict.attempts] == ["failed", "passed"]
    assert verdict.attempts[0].failure_class is kind


@pytest.mark.parametrize("failure,kind", FAILURES)
def test_content_rejection_never_shops_another_rung(failure, kind):
    llm = ScriptedLLM(
        [RenderReviewResponse(passed=False, reasons=["sentence_ungrounded"]), failure]
    )
    verdict = gate(llm).review_render(dossier(), context=context())
    assert not verdict.passed
    assert len(verdict.attempts) == 1 and verdict.attempts[0].outcome == "rejected"
    assert llm.models == ["codex/primary"]


def test_exhausted_route_projects_new_row_and_holds_original():
    store = InMemoryStore()
    render_id = store.create_draft(dossier())
    doc = store.render_doc(render_id)
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    reviewer = gate(FakeLLMService(unavailable_tasks={TaskKind.render_review}))
    verdict = reviewer.review_render(doc, context=context())
    assert verdict.passed and verdict.depth is ReviewDepth.factual_fallback
    projected_id = reviewer.persist_render_verdict(store, render_id, verdict)
    assert projected_id != render_id
    assert store.render_status(render_id) is RenderStatus.review_held
    assert store.render_status(projected_id) is RenderStatus.review_passed_fallback
    record = store.review_verdict(projected_id)
    assert reviewer.last_render_review.record == record
    assert len(record.attempts) == 2
    assert all(attempt.failure_class is ReviewFailureClass.outage for attempt in record.attempts)
    assert all(not section.sentences for section in store.render_doc(projected_id).sections)
    persist_render_verdict(store, projected_id, verdict, record)
    assert store.review_verdict(projected_id) == record


def test_hold_policy_is_durable_and_never_deliverable():
    store = InMemoryStore()
    render_id = store.create_draft(dossier())
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    reviewer = gate(ScriptedLLM([]), fallback="hold", route=())
    verdict = reviewer.review_render(store.render_doc(render_id), context=context())
    assert not verdict.passed and verdict.depth is ReviewDepth.held
    reviewer.persist_render_verdict(store, render_id, verdict)
    assert store.review_verdict(render_id).held_reason == "route_forbidden"
    assert store.render_status(render_id) is RenderStatus.review_held


def test_wrong_person_never_reaches_fallback(monkeypatch):
    def forbidden(*args):
        pytest.fail("identity failure reached factual fallback")

    monkeypatch.setattr("mip_gates.review.build_factual_fallback", forbidden)
    reviewer = gate(ScriptedLLM([]), route=())
    ctx = context()
    ctx.identity_status = IdentityStatus.AMBIGUOUS
    store = InMemoryStore()
    render_id = store.create_draft(dossier())
    verdict = reviewer.review_render(store.render_doc(render_id), context=ctx)
    assert not verdict.passed and verdict.depth is ReviewDepth.full
    assert not verdict.attempts
    assert "render_below_confirmed_identity" in [reason.code for reason in verdict.reasons]


def test_empty_fallback_is_held_for_evidence_failure():
    store = InMemoryStore()
    render_id = store.create_draft(dossier(rows=[]))
    reviewer = gate(ScriptedLLM([]), route=())
    verdict = reviewer.review_render(store.render_doc(render_id), context=context())
    assert verdict.depth is ReviewDepth.held
    assert reviewer.last_render_review.record.held_reason == "evidence_failure"


@pytest.mark.parametrize(
    "injected,configured_task",
    [("remote/injected", TaskKind.render_review), ("codex/primary", TaskKind.dossier_prose)],
)
def test_forbidden_remote_rung_is_recorded_without_dispatch(injected, configured_task):
    from mip_contracts.config import RoutingEntry, RoutingTable

    llm = ScriptedLLM([])
    reviewer = gate(llm, route=(injected,))
    reviewer.config = reviewer.config.model_copy(
        update={
            "routing": RoutingTable(
                entries=[RoutingEntry(task=configured_task, chain=["codex/primary"])]
            )
        }
    )
    verdict = reviewer.review_render(dossier(), context=context())
    assert not llm.models
    assert verdict.attempts[0].failure_class is ReviewFailureClass.route_forbidden


def test_assembler_production_call_creates_only_projected_passed_row():
    from mip_assembler import review_dossier

    class ContextualReview(ReviewGates):
        def review_render(self, doc):
            return super().review_render(doc, context=context())

    store = InMemoryStore()
    original_id = store.create_draft(dossier())
    reviewer = ContextualReview(
        FakeLLMService(unavailable_tasks={TaskKind.render_review}),
        config=gate(ScriptedLLM([])).config,
    )
    verdict = review_dossier(store.render_doc(original_id), store=store, gates=reviewer)
    assert verdict.depth is ReviewDepth.factual_fallback
    assert store.render_status(original_id) is RenderStatus.review_held
    projected = [
        (rid, doc)
        for rid, (doc, status) in store.renders.items()
        if status is RenderStatus.review_passed_fallback
    ]
    assert len(projected) == 1
    assert projected[0][0] != original_id
    assert store.review_verdict(projected[0][0]).depth is ReviewDepth.factual_fallback


def test_assembler_delegates_terminal_transition_to_gate():
    import ast
    import inspect

    from mip_assembler import review_dossier

    calls = [
        node
        for node in ast.walk(ast.parse(inspect.getsource(review_dossier)))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]
    transitions = [call for call in calls if call.func.attr == "transition"]
    assert len(transitions) == 1
    assert transitions[0].args[1].attr == "review_pending"
    assert any(call.func.attr == "persist_render_verdict" for call in calls)
