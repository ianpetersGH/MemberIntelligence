"""Issue #619 S1 review, fallback, persistence, and reader-status contracts."""

from __future__ import annotations

import ast
import inspect
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from mip_contracts.config import (
    ReviewPolicy,
    ReviewPolicyConfig,
    RoutingEntry,
    RoutingTable,
    assert_review_policies_valid,
)
from mip_contracts.dossier_prose import ResolvedSlotRow
from mip_contracts.enums import IdentityStatus, RenderKind, RenderStatus, SlotState, TaskKind
from mip_contracts.errors import ReviewPolicyUnqualified
from mip_contracts.gates import GateVerdict
from mip_contracts.ids import HouseholdId, ModelRef, ProviderCallId, RenderId
from mip_contracts.render import FACTUAL_FALLBACK_NOTICE, RenderDoc, ReviewStatus
from mip_contracts.render_review import (
    ExcludedLine,
    FactualFallbackPacket,
    FallbackFact,
    RenderReviewRequest,
    ReviewAttempt,
    ReviewDepth,
    ReviewEvidencePacket,
    ReviewFailureClass,
    ReviewVerdictRecord,
)
from mip_contracts.store import FACTUAL_FALLBACK_ACTOR, RENDER_TRANSITIONS, RenderStore
from mip_orchestrator.config_io import load_config

NOW = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)
SHA_A = "a" * 64
SHA_B = "b" * 64


def _attempt() -> ReviewAttempt:
    return ReviewAttempt(
        task=TaskKind.render_review,
        model=ModelRef("provider/reviewer"),
        rung_index=0,
        outcome="passed",
        provider_call_id=ProviderCallId("call-1"),
        duration_ms=17,
    )


def _fact(**overrides: Any) -> FallbackFact:
    values: dict[str, Any] = {
        "section": "Capacity",
        "slot": "capacity_band",
        "text": "A source-backed capacity fact.",
        "source_url": "https://example.test/source",
        "source_title": "Source",
        "source_date": "2026-09-01",
        "provenance": "research",
        "uncertainty": "confirmed",
    }
    values.update(overrides)
    return FallbackFact(**values)


def _packet() -> FactualFallbackPacket:
    return FactualFallbackPacket(
        render_id=RenderId("render-1"),
        household=HouseholdId("household-1"),
        facts=(_fact(),),
        excluded=(ExcludedLine(line_ref="section:0/line:1", reason_code="unsupported"),),
        built_from_assertions=("sentence_ungrounded",),
        suite_version="review-fallback-v1",
    )


def _verdict(depth: ReviewDepth = ReviewDepth.full, **overrides: Any) -> ReviewVerdictRecord:
    values: dict[str, Any] = {
        "depth": depth,
        "policy_key": "render_review:producer:reviewer",
        "policy_version": "review-policy-v1",
        "attempts": (_attempt(),),
        "reviewer_class": "remote_model",
        "excluded_line_count": 0,
        "recorded_at": NOW,
    }
    if depth is ReviewDepth.factual_fallback:
        values.update(
            fallback_packet_checksum=SHA_A,
            projection_checksum=SHA_B,
            reviewer_class="deterministic",
        )
    if depth is ReviewDepth.held:
        values.update(held_reason="no qualified review route")
    values.update(overrides)
    return ReviewVerdictRecord(**values)


def _new_models() -> tuple[BaseModel, ...]:
    doc = RenderDoc(kind=RenderKind.dossier, household=HouseholdId("household-1"))
    evidence = ReviewEvidencePacket(
        slots=(
            ResolvedSlotRow(
                name="capacity_band",
                state=SlotState.CONFIRMED,
                claim="confirmed",
                source="https://example.test/source",
                date="2026-09-01",
            ),
        ),
        identity_status=IdentityStatus.CONFIRMED,
    )
    return (
        _attempt(),
        _verdict(),
        _fact(),
        ExcludedLine(line_ref="section:0/line:1", reason_code="unsupported"),
        _packet(),
        evidence,
        ReviewPolicy(task=TaskKind.render_review, independence="separate_model"),
        ReviewPolicyConfig(),
        ReviewStatus(
            state="factual_fallback",
            notice=FACTUAL_FALLBACK_NOTICE,
            reviewer_class="deterministic",
        ),
        RenderReviewRequest(rubric="source-backed only", doc=doc, evidence=evidence),
    )


@pytest.mark.parametrize("model", _new_models(), ids=lambda model: type(model).__name__)
def test_every_new_review_model_round_trips(model: BaseModel) -> None:
    assert type(model).model_validate_json(model.model_dump_json()) == model


@pytest.mark.parametrize("model", _new_models(), ids=lambda model: type(model).__name__)
def test_every_new_review_model_forbids_extra_fields(model: BaseModel) -> None:
    payload = model.model_dump(mode="json")
    payload["not_in_contract"] = True
    with pytest.raises(ValidationError, match="extra_forbidden"):
        type(model).model_validate(payload)


def test_review_failure_classes_are_closed_and_stable() -> None:
    assert {failure.value for failure in ReviewFailureClass} == {
        "outage",
        "timeout",
        "malformed_response",
        "refusal",
        "route_forbidden",
        "evidence_failure",
    }


@pytest.mark.parametrize(
    ("depth", "overrides", "match"),
    (
        (
            ReviewDepth.factual_fallback,
            {"fallback_packet_checksum": None},
            "fallback_packet_checksum",
        ),
        (ReviewDepth.full, {"fallback_packet_checksum": SHA_A}, "fallback_packet_checksum"),
        (
            ReviewDepth.factual_fallback,
            {"projection_checksum": None},
            "projection_checksum",
        ),
        (ReviewDepth.full, {"projection_checksum": SHA_B}, "projection_checksum"),
        (ReviewDepth.held, {"held_reason": None}, "held_reason"),
        (ReviewDepth.full, {"held_reason": "must not be here"}, "held_reason"),
    ),
)
def test_review_verdict_terminal_fields_are_biconditional(
    depth: ReviewDepth, overrides: dict[str, Any], match: str
) -> None:
    with pytest.raises(ValidationError, match=match):
        _verdict(depth, **overrides)


@pytest.mark.parametrize("model", (_verdict(), _packet()))
def test_checksummed_review_models_reject_tampering(model: BaseModel) -> None:
    payload = model.model_dump(mode="json")
    payload["suite_version" if isinstance(model, FactualFallbackPacket) else "policy_version"] = (
        "tampered"
    )
    with pytest.raises(ValidationError, match="content checksum mismatch"):
        type(model).model_validate(payload)


def test_fallback_fact_requires_a_non_null_source_date() -> None:
    with pytest.raises(ValidationError, match="source_date"):
        _fact(source_date=None)


def test_staff_note_fallback_fact_requires_qualification() -> None:
    with pytest.raises(ValidationError, match="note_qualification_ref"):
        _fact(provenance="staff_note:context_only:verified")

    qualified = _fact(
        provenance="staff_note",
        source_url=f"vault://note-source/{SHA_A}",
        note_qualification_ref="note-measurement-receipt:1",
    )
    assert qualified.note_qualification_ref == "note-measurement-receipt:1"

    with pytest.raises(ValidationError, match="note_qualification_ref"):
        _fact(note_qualification_ref="not-valid-for-research")


def test_research_review_policy_is_always_hold() -> None:
    defaulted = ReviewPolicy(
        task=TaskKind.research_review,
        independence="same_model_separate_context",
    )
    assert defaulted.fallback == "hold"
    with pytest.raises(ValidationError, match="fixed to hold"):
        ReviewPolicy(
            task=TaskKind.research_review,
            independence="same_model_separate_context",
            fallback="factual",
        )


def test_review_policy_only_accepts_reviewer_tasks_and_unique_keys() -> None:
    with pytest.raises(ValidationError, match="reviewer task"):
        ReviewPolicy(task=TaskKind.dossier_prose, independence="separate_model")
    render = ReviewPolicy(task=TaskKind.render_review, independence="separate_model")
    with pytest.raises(ValidationError, match="unique tasks"):
        ReviewPolicyConfig(policies=(render, render))


def test_legacy_gate_verdict_and_render_doc_still_validate() -> None:
    verdict = GateVerdict(
        passed=True,
        reviewer_model="provider/reviewer",
        at=NOW,
    )
    assert verdict.depth is ReviewDepth.full
    assert verdict.attempts == ()

    legacy_json = '{"kind":"dossier","household":"household-1"}'
    doc = RenderDoc.model_validate_json(legacy_json)
    assert doc.review_status is None
    assert "review_status" not in doc.model_dump(mode="json")


@pytest.mark.parametrize("profile", ("low", "mid", "local"))
def test_checked_in_profiles_declare_qualified_review_policies(profile: str) -> None:
    root = Path(__file__).parents[3]
    config, _runtime, _components = load_config(root / "config.yaml", llm_cost_profile=profile)
    assert {policy.task: policy.fallback for policy in config.review.policies} == {
        TaskKind.research_review: "hold",
        TaskKind.render_review: "factual",
    }


def test_review_policy_refuses_an_overlapping_route_without_a_declared_policy() -> None:
    routing = RoutingTable(
        entries=[
            RoutingEntry(task=TaskKind.research_r2, chain=[ModelRef("test/shared")]),
            RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("test/shared")]),
        ]
    )
    with pytest.raises(ReviewPolicyUnqualified, match="missing for configured reviewer"):
        assert_review_policies_valid(routing, ReviewPolicyConfig(policies=()))


def test_same_model_policy_requires_both_evidence_and_adoption_decision() -> None:
    routing = RoutingTable(
        entries=[
            RoutingEntry(task=TaskKind.research_r2, chain=[ModelRef("test/shared")]),
            RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("test/shared")]),
        ]
    )
    policy = ReviewPolicy(
        task=TaskKind.research_review,
        independence="same_model_separate_context",
        acceptance_evidence="not-a-real-checksum",
    )
    with pytest.raises(ReviewPolicyUnqualified, match="acceptance_evidence and adoption_decision"):
        assert_review_policies_valid(routing, ReviewPolicyConfig(policies=(policy,)))


def test_qualified_same_model_policy_is_legal() -> None:
    routing = RoutingTable(
        entries=[
            RoutingEntry(task=TaskKind.research_r2, chain=[ModelRef("test/shared")]),
            RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("test/shared")]),
        ]
    )
    policy = ReviewPolicy(
        task=TaskKind.research_review,
        independence="same_model_separate_context",
        acceptance_evidence="acceptance:fixture-checksum",
        adoption_decision="decision:fixture-promote",
    )
    assert_review_policies_valid(routing, ReviewPolicyConfig(policies=(policy,)))


def test_local_reviewer_routes_cannot_name_remote_rungs() -> None:
    routing = RoutingTable(
        entries=[RoutingEntry(task=TaskKind.research_review, chain=[ModelRef("remote/reviewer")])]
    )
    with pytest.raises(ReviewPolicyUnqualified, match="non-local reviewer"):
        assert_review_policies_valid(
            routing,
            ReviewPolicyConfig(
                policies=(
                    ReviewPolicy(task=TaskKind.research_review, independence="separate_model"),
                )
            ),
            local_execution=True,
        )


def test_review_policy_reachability_is_limited_to_the_declared_registry_surface() -> None:
    root = Path(__file__).parents[3]
    source_files = tuple(root.glob("packages/*/src/**/*.py"))
    references: dict[str, set[Path]] = {"SelfGradingForbidden": set(), "REVIEWER_OF": set()}
    for path in source_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)} | {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.ClassDef, ast.FunctionDef))
        }
        imported = {
            alias.name
            for node in ast.walk(tree)
            if isinstance(node, ast.ImportFrom)
            for alias in node.names
        }
        for symbol in references:
            if symbol in names | imported:
                references[symbol].add(path.relative_to(root))

    assert references["SelfGradingForbidden"] == {
        Path("packages/contracts/src/mip_contracts/errors.py")
    }
    assert references["REVIEWER_OF"] <= {
        Path("packages/contracts/src/mip_contracts/config.py"),
        Path("packages/llm/src/mip_llm/__init__.py"),
        Path("packages/research/src/mip_research/routing.py"),
    }


def test_factual_fallback_notice_is_the_reader_contract() -> None:
    assert FACTUAL_FALLBACK_NOTICE == (
        "Checked against sources; narrative review unavailable for this run."
    )


def test_render_store_protocol_and_transitions_publish_the_persistence_seam() -> None:
    source = Path(inspect.getfile(RenderStore)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    render_store = next(
        node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "RenderStore"
    )
    declared_methods = {
        node.name for node in ast.walk(render_store) if isinstance(node, ast.FunctionDef)
    }
    assert {"render_status", "record_review_verdict", "review_verdict"} <= declared_methods
    assert "fallback_checksum" in inspect.signature(RenderStore.transition).parameters
    assert RENDER_TRANSITIONS[RenderStatus.review_pending] == (
        RenderStatus.review_passed,
        RenderStatus.review_passed_fallback,
        RenderStatus.review_held,
        RenderStatus.draft,
    )
    assert RENDER_TRANSITIONS[RenderStatus.review_passed_fallback] == (RenderStatus.delivered,)
    assert RENDER_TRANSITIONS[RenderStatus.review_held] == (
        RenderStatus.review_pending,
        RenderStatus.dismissed,
    )
    assert FACTUAL_FALLBACK_ACTOR == "factual_fallback_gate"


def test_render_context_carries_note_qualifications_without_reinterpreting_keys() -> None:
    from mip_gates.assertions import RenderContext

    context = RenderContext(note_qualifications={})
    assert context.note_qualifications == {}
    assert RenderContext().note_qualifications is None


def test_render_review_contract_has_no_component_imports() -> None:
    source = Path(inspect.getfile(RenderReviewRequest)).read_text(encoding="utf-8")
    tree = ast.parse(source)
    imports = {
        alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    imports.update(node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom))
    assert not any(
        name == prefix or name.startswith(f"{prefix}.")
        for name in imports
        for prefix in ("mip_gates", "mip_assembler")
    )
