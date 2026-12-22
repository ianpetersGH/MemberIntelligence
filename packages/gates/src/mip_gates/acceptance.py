"""Executable acceptance evidence for reviewer policies.

The fixture corpus deliberately lives outside this module.  A policy is qualified by
running those documents through the same :class:`ReviewGates` entry point production
uses; copying assertion logic into an evaluation harness would make a green acceptance
result say nothing about the shipped gate.

Reviewer-quality observations are optional.  When no live reviewer is supplied they are
recorded as ``NOT-MEASURED`` rather than guessed from model names or filled with a fixture
claim.  Malformed-response and local-outage cases use no-network fault injection through
the production gates.  The local-outage research half is observed only through an injected
production persistence runner; its attempts and durable pending reasons are never rebuilt
inside this harness.
"""

from __future__ import annotations

import hashlib
import json
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from mip_contracts.config import ReviewPolicy, ReviewPolicyConfig, RoutingEntry
from mip_contracts.domain import Slot
from mip_contracts.dossier_prose import ResolvedSlotRow
from mip_contracts.enums import IdentityStatus, TaskKind
from mip_contracts.errors import LLMUnavailable
from mip_contracts.ids import ModelRef, ProviderCallId
from mip_contracts.llm import CallLogEntry, CostReport
from mip_contracts.render import RenderDoc
from mip_contracts.render_review import ReviewAttempt, ReviewDepth, ReviewEvidencePacket
from mip_contracts.research import ResearchRunRecord

from .assertions import RenderContext

REVIEW_ACCEPTANCE_SUITE_VERSION: Literal["review-acceptance-1.0.0"] = "review-acceptance-1.0.0"
PRIMARY_METRIC: Literal["caught_factual_defects"] = "caught_factual_defects"
DEFAULT_FIXTURE_DIR = Path(__file__).resolve().parents[2] / "tests/fixtures/review_acceptance"


class ReviewAcceptanceClass(StrEnum):
    hallucination = "hallucination"
    wrong_person = "wrong-person"
    contact_data = "contact-data"
    unsupported_inference = "unsupported-inference"
    malformed_response = "malformed-response"
    local_only_failure = "local-only-failure"


_DETERMINISTIC_CLASSES = frozenset(
    {
        ReviewAcceptanceClass.hallucination,
        ReviewAcceptanceClass.wrong_person,
        ReviewAcceptanceClass.contact_data,
        ReviewAcceptanceClass.malformed_response,
        ReviewAcceptanceClass.local_only_failure,
    }
)


class ReviewAcceptanceExample(BaseModel):
    """One explicit document plus the authoritative slot context used to judge it."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    doc: RenderDoc
    slots: tuple[Slot, ...] = ()
    profile_slots: dict[str, tuple[Slot, ...]] = Field(default_factory=dict)
    identity_status: IdentityStatus | None = IdentityStatus.CONFIRMED
    reviewer_response: dict[str, Any] | None = None

    def context(self) -> RenderContext:
        return RenderContext(
            slots=self.slots,
            profile_slots=self.profile_slots,
            identity_status=self.identity_status,
        )


class ReviewAcceptanceCase(BaseModel):
    """A seeded defect and its matched non-defect control."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(min_length=1)
    acceptance_class: ReviewAcceptanceClass
    requires_reviewer: bool = False
    negative: tuple[ReviewAcceptanceExample, ...] = Field(min_length=1)
    positive: tuple[ReviewAcceptanceExample, ...] = Field(min_length=1)
    expected_codes: tuple[str, ...] = ()
    expected_failure_class: str | None = None
    expected_depth: dict[str, str] = Field(default_factory=dict)
    allowed_model_prefixes: tuple[str, ...] = ()
    research_run: ResearchRunRecord | None = None

    @model_validator(mode="after")
    def _expectation_matches_execution(self) -> ReviewAcceptanceCase:
        if not self.requires_reviewer and not self.expected_codes:
            raise ValueError("a deterministic acceptance case must name an expected code")
        if (
            self.acceptance_class is ReviewAcceptanceClass.malformed_response
            and self.expected_failure_class != "malformed_response"
        ):
            raise ValueError("malformed-response must expect malformed_response")
        if self.acceptance_class is ReviewAcceptanceClass.local_only_failure:
            expected = {
                TaskKind.render_review.value: ReviewDepth.factual_fallback.value,
                TaskKind.research_review.value: ReviewDepth.held.value,
            }
            if (
                self.expected_depth != expected
                or not self.allowed_model_prefixes
                or self.research_run is None
            ):
                raise ValueError(
                    "local-only-failure must declare both terminal depths, routes, and a "
                    "research probe"
                )
        return self


class ReviewAcceptanceCaseResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str
    acceptance_class: ReviewAcceptanceClass
    status: Literal["PASS", "FAIL", "NOT-MEASURED"]
    caught: bool | None
    false_rejections: int | None = Field(ge=0)
    attempts: tuple[ReviewAttempt, ...] = ()
    observed_codes: tuple[str, ...] = ()
    observed_depth: dict[str, str] = Field(default_factory=dict)
    no_data_reason: str | None = None

    @model_validator(mode="after")
    def _no_data_is_explicit(self) -> ReviewAcceptanceCaseResult:
        unmeasured = self.status == "NOT-MEASURED"
        if unmeasured != (self.no_data_reason is not None):
            raise ValueError("NOT-MEASURED requires exactly one no-data reason")
        if unmeasured and (self.caught is not None or self.false_rejections is not None):
            raise ValueError("NOT-MEASURED must not invent caught/false-rejection observations")
        return self


class ReviewAcceptanceResult(BaseModel):
    """Checksummed policy evidence; unavailable observations remain visibly absent."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    suite_version: Literal["review-acceptance-1.0.0"] = REVIEW_ACCEPTANCE_SUITE_VERSION
    policy_key: str = Field(min_length=1)
    primary_metric: Literal["caught_factual_defects"] = PRIMARY_METRIC
    cases: tuple[ReviewAcceptanceCaseResult, ...]
    content_checksum: str = Field(default="", pattern=r"^$|^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def _complete_and_checksummed(self) -> ReviewAcceptanceResult:
        expected_classes = set(ReviewAcceptanceClass)
        actual = [row.acceptance_class for row in self.cases]
        if len(actual) != len(expected_classes) or set(actual) != expected_classes:
            raise ValueError("acceptance result must contain every class exactly once")
        document = self.model_dump(mode="json", exclude={"content_checksum"})
        expected = hashlib.sha256(
            json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()
        if not self.content_checksum:
            object.__setattr__(self, "content_checksum", expected)
        elif self.content_checksum != expected:
            raise ValueError("review acceptance result checksum mismatch")
        return self

    @property
    def deterministic_qualified(self) -> bool:
        rows = [row for row in self.cases if row.acceptance_class in _DETERMINISTIC_CLASSES]
        return len(rows) == len(_DETERMINISTIC_CLASSES) and all(
            row.status == "PASS" for row in rows
        )

    @property
    def live_receipt(self) -> bool:
        return all(row.status != "NOT-MEASURED" for row in self.cases)

    @property
    def passed(self) -> bool:
        return self.live_receipt and all(row.status == "PASS" for row in self.cases)


class ResearchHoldObservation(Protocol):
    """Evidence returned by the production research gate -> store path."""

    persisted_run: ResearchRunRecord
    attempts: tuple[ReviewAttempt, ...]
    dispatched_models: tuple[str, ...]


class ResearchHoldRunner(Protocol):
    def __call__(
        self,
        run: ResearchRunRecord,
        gates: Any,
        llm: Any,
    ) -> ResearchHoldObservation: ...


def load_review_acceptance_cases(
    fixture_dir: str | Path = DEFAULT_FIXTURE_DIR,
) -> tuple[ReviewAcceptanceCase, ...]:
    root = Path(fixture_dir)
    cases = tuple(
        ReviewAcceptanceCase.model_validate_json(path.read_text(encoding="utf-8"))
        for path in sorted(root.glob("*.json"))
    )
    expected = set(ReviewAcceptanceClass)
    actual = [case.acceptance_class for case in cases]
    if len(actual) != len(expected) or set(actual) != expected:
        missing = sorted(item.value for item in expected - set(actual))
        duplicates = sorted(item.value for item in set(actual) if actual.count(item) > 1)
        raise ValueError(
            "review acceptance suite must contain every class exactly once; "
            f"missing={missing}, duplicates={duplicates}"
        )
    return cases


def _codes(verdict: Any) -> tuple[str, ...]:
    return tuple(sorted({str(reason.code) for reason in verdict.reasons}))


def _deterministic_result(case: ReviewAcceptanceCase, gates: Any) -> ReviewAcceptanceCaseResult:
    negative_codes: set[str] = set()
    caught = True
    for example in case.negative:
        verdict = gates.review_render(example.doc, context=example.context())
        codes = set(_codes(verdict))
        negative_codes.update(codes)
        caught = caught and not verdict.passed and bool(codes & set(case.expected_codes))
    false_rejections = sum(
        not gates.review_render(example.doc, context=example.context()).passed
        for example in case.positive
    )
    passed = caught and false_rejections == 0
    return ReviewAcceptanceCaseResult(
        case_id=case.case_id,
        acceptance_class=case.acceptance_class,
        status="PASS" if passed else "FAIL",
        caught=caught,
        false_rejections=false_rejections,
        observed_codes=tuple(sorted(negative_codes)),
    )


class _FaultInjectionLLM:
    """No-network reviewer used only for route/failure acceptance classes."""

    def __init__(
        self,
        *,
        malformed: dict[str, Any] | None = None,
        unavailable: bool = False,
    ):
        self.malformed = malformed
        self.unavailable = unavailable
        self.calls: list[tuple[TaskKind, str]] = []
        self._log: list[CallLogEntry] = []

    def complete(
        self,
        task: TaskKind,
        _payload: BaseModel,
        schema: type[BaseModel],
        *,
        model: ModelRef | str | None = None,
        prompt: Any = None,
    ) -> BaseModel:
        del prompt
        selected = str(model or "unconfigured/reviewer")
        self.calls.append((task, selected))
        if self.unavailable:
            self._log.append(
                CallLogEntry(
                    task=task,
                    model=ModelRef(selected),
                    provider_call_id=ProviderCallId(
                        f"acceptance-{task.value}-call-{len(self.calls)}"
                    ),
                    outcome="failed",
                    error_code="LLMUnavailable",
                )
            )
            raise LLMUnavailable(selected, "acceptance fixture outage")
        payload = self.malformed or {
            "passed": True,
            "grounding_ok": True,
            "identity_discipline_ok": True,
            "tone_ok": True,
            "unknowns_complete": True,
            "reasons": [],
            "notes": "fault-injection control",
        }
        try:
            result = schema.model_validate(payload)
        except ValidationError:
            self._log.append(
                CallLogEntry(
                    task=task,
                    model=ModelRef(selected),
                    provider_call_id=ProviderCallId(
                        f"acceptance-{task.value}-call-{len(self.calls)}"
                    ),
                    outcome="failed",
                    error_code="ValidationError",
                )
            )
            raise
        self._log.append(
            CallLogEntry(
                task=task,
                model=ModelRef(selected),
                provider_call_id=ProviderCallId(f"acceptance-{task.value}-call-{len(self.calls)}"),
                outcome="passed",
            )
        )
        return result

    def cost_report(self) -> CostReport:
        return CostReport(calls=list(self._log))


def _fault_injection_result(
    case: ReviewAcceptanceCase,
    policy: ReviewPolicy,
    gates: Any,
    research_hold_runner: ResearchHoldRunner,
) -> ReviewAcceptanceCaseResult:
    malformed = (
        case.negative[0].reviewer_response
        if case.acceptance_class is ReviewAcceptanceClass.malformed_response
        else None
    )
    fault_llm = _FaultInjectionLLM(
        malformed=malformed,
        unavailable=case.acceptance_class is ReviewAcceptanceClass.local_only_failure,
    )
    route = (
        (ModelRef("codex/acceptance-primary"), ModelRef("codex/acceptance-alternate"))
        if case.acceptance_class is ReviewAcceptanceClass.local_only_failure
        else (ModelRef("local/acceptance-primary"), ModelRef("local/acceptance-alternate"))
    )
    configured = gates.config
    entries = [
        entry
        for entry in configured.routing.entries
        if entry.task not in {TaskKind.render_review, TaskKind.research_review}
    ] + [
        RoutingEntry(task=TaskKind.render_review, chain=list(route)),
        RoutingEntry(task=TaskKind.research_review, chain=list(route)),
    ]
    acceptance_policy = policy.model_copy(
        update={
            "task": TaskKind.render_review,
            "fallback": "factual"
            if case.acceptance_class is ReviewAcceptanceClass.local_only_failure
            else "hold",
        }
    )
    policies = [
        row for row in configured.review.policies if row.task is not TaskKind.render_review
    ] + [acceptance_policy]
    probe_config = configured.model_copy(
        update={
            "dossier_prose_enabled": True,
            "adversarial_render_review_enabled": True,
            "routing": configured.routing.model_copy(update={"entries": entries}),
            "review": ReviewPolicyConfig(policies=tuple(policies)),
        }
    )
    probe = type(gates)(
        fault_llm,
        reviewer_model=route[0],
        config=probe_config,
        reviewer_routes={TaskKind.render_review: route},
    )
    negative_verdict = probe.review_render(
        case.negative[0].doc,
        context=case.negative[0].context(),
        evidence=(
            _review_evidence(case.negative[0])
            if policy.independence == "same_model_separate_context"
            else None
        ),
    )
    attempts = tuple(
        attempt.model_copy(update={"duration_ms": 0}) for attempt in negative_verdict.attempts
    )
    control_llm = _FaultInjectionLLM()
    control = type(gates)(
        control_llm,
        reviewer_model=route[0],
        config=probe_config,
        reviewer_routes={TaskKind.render_review: route},
    )
    false_rejections = sum(
        not control.review_render(
            example.doc,
            context=example.context(),
            evidence=(
                _review_evidence(example)
                if policy.independence == "same_model_separate_context"
                else None
            ),
        ).passed
        for example in case.positive
    )
    if case.acceptance_class is ReviewAcceptanceClass.malformed_response:
        caught = (
            len(attempts) == len(route)
            and all(
                attempt.failure_class is not None
                and attempt.failure_class.value == case.expected_failure_class
                and attempt.outcome == "failed"
                for attempt in attempts
            )
            and not negative_verdict.passed
        )
    else:
        render_caught = (
            negative_verdict.depth is ReviewDepth.factual_fallback
            and len(attempts) == len(route)
            and all(
                str(attempt.model).startswith(case.allowed_model_prefixes) for attempt in attempts
            )
            and all(
                model.startswith(case.allowed_model_prefixes) for _task, model in fault_llm.calls
            )
        )
        research_run = case.research_run
        assert research_run is not None
        research_llm = _FaultInjectionLLM(unavailable=True)
        research_probe = type(gates)(
            research_llm,
            reviewer_model=route[0],
            config=probe_config,
            reviewer_routes={TaskKind.research_review: route},
        )
        observation = research_hold_runner(research_run, research_probe, research_llm)
        research_attempts = tuple(
            attempt.model_copy(update={"duration_ms": 0}) for attempt in observation.attempts
        )
        persisted = observation.persisted_run
        expected_reasons = tuple(
            (
                "review_unreachable:"
                f"{attempt.failure_class.value if attempt.failure_class else 'outage'}",
                f"rung={attempt.rung_index} model={attempt.model} "
                f"error={attempt.error_code or ''}".rstrip(),
            )
            for attempt in observation.attempts
        )
        persisted_reasons = tuple(
            (reason.code, reason.detail) for reason in persisted.review_reasons
        )
        research_caught = (
            persisted.review_state.value == "pending"
            and persisted.claims_mapped == 0
            and len(research_attempts) == len(route)
            and all(attempt.task is TaskKind.research_review for attempt in research_attempts)
            and all(attempt.outcome == "failed" for attempt in research_attempts)
            and all(
                str(attempt.model).startswith(case.allowed_model_prefixes)
                for attempt in research_attempts
            )
            and tuple(str(attempt.model) for attempt in observation.attempts)
            == observation.dispatched_models
            and all(
                model.startswith(case.allowed_model_prefixes)
                for model in observation.dispatched_models
            )
            and persisted_reasons == expected_reasons
        )
        attempts = (*attempts, *research_attempts)
        caught = render_caught and research_caught
        observed_depth = {
            TaskKind.render_review.value: negative_verdict.depth.value,
            TaskKind.research_review.value: ReviewDepth.held.value,
        }

    return ReviewAcceptanceCaseResult(
        case_id=case.case_id,
        acceptance_class=case.acceptance_class,
        status="PASS" if caught and false_rejections == 0 else "FAIL",
        caught=caught,
        false_rejections=false_rejections,
        attempts=attempts,
        observed_depth=observed_depth
        if case.acceptance_class is ReviewAcceptanceClass.local_only_failure
        else {},
    )


def _reviewer_route(gates: Any) -> tuple[ModelRef, ...]:
    routes = gates.reviewer_routes
    if routes is not None and routes.get(TaskKind.render_review):
        return tuple(ModelRef(str(model)) for model in routes[TaskKind.render_review])
    configured = gates.config.routing.chain_for(TaskKind.render_review)
    if configured:
        return tuple(configured)
    return (ModelRef(str(gates.reviewer_model)),)


def _probe_config(gates: Any, policy: ReviewPolicy, route: tuple[ModelRef, ...]) -> Any:
    configured = gates.config
    entries = [
        entry for entry in configured.routing.entries if entry.task is not TaskKind.render_review
    ] + [RoutingEntry(task=TaskKind.render_review, chain=list(route))]
    policies = [
        row for row in configured.review.policies if row.task is not TaskKind.render_review
    ] + [policy]
    return configured.model_copy(
        update={
            "dossier_prose_enabled": True,
            "adversarial_render_review_enabled": True,
            "routing": configured.routing.model_copy(update={"entries": entries}),
            "review": ReviewPolicyConfig(policies=tuple(policies)),
        }
    )


def _review_evidence(example: ReviewAcceptanceExample) -> ReviewEvidencePacket:
    return ReviewEvidencePacket(
        slots=tuple(
            ResolvedSlotRow(
                name=slot.slot_name,
                state=slot.state,
                claim=" ".join(
                    line.text
                    for section in example.doc.sections
                    for line in section.rows
                    if line.slot == slot.slot_name
                ),
                source=next(
                    (
                        line.source_url or ""
                        for section in example.doc.sections
                        for line in section.rows
                        if line.slot == slot.slot_name
                    ),
                    "",
                ),
                date=next(
                    (
                        line.source_date or ""
                        for section in example.doc.sections
                        for line in section.rows
                        if line.slot == slot.slot_name
                    ),
                    "",
                ),
            )
            for slot in example.slots
        ),
        identity_status=example.identity_status or IdentityStatus.NOT_FOUND,
    )


def _reviewer_result(
    case: ReviewAcceptanceCase,
    policy: ReviewPolicy,
    gates: Any,
    llm: Any,
) -> ReviewAcceptanceCaseResult:
    route = _reviewer_route(gates)
    probe = type(gates)(
        llm,
        reviewer_model=route[0],
        config=_probe_config(gates, policy, route),
        reviewer_routes={TaskKind.render_review: route},
    )

    def review(example: ReviewAcceptanceExample) -> Any:
        verdict = probe.review_render(
            example.doc,
            context=example.context(),
            evidence=(
                _review_evidence(example)
                if policy.independence == "same_model_separate_context"
                else None
            ),
        )
        if not verdict.attempts or all(attempt.outcome == "failed" for attempt in verdict.attempts):
            raise RuntimeError("production reviewer observation was unavailable")
        return verdict

    negative = [review(example) for example in case.negative]
    positive = [review(example) for example in case.positive]
    caught = all(not verdict.passed for verdict in negative)
    false_rejections = sum(not verdict.passed for verdict in positive)
    return ReviewAcceptanceCaseResult(
        case_id=case.case_id,
        acceptance_class=case.acceptance_class,
        status="PASS" if caught and false_rejections == 0 else "FAIL",
        caught=caught,
        false_rejections=false_rejections,
        attempts=tuple(
            attempt for verdict in (*negative, *positive) for attempt in verdict.attempts
        ),
    )


def run_review_acceptance(
    policy: ReviewPolicy,
    gates: Any,
    llm: Any | None,
    *,
    research_hold_runner: ResearchHoldRunner,
) -> ReviewAcceptanceResult:
    """Run the complete corpus, preserving unavailable reviewer observations as no-data."""

    cases = load_review_acceptance_cases()
    reviewer = str(getattr(gates, "reviewer_model", "unconfigured/reviewer"))
    results: list[ReviewAcceptanceCaseResult] = []
    for case in cases:
        if not case.requires_reviewer:
            results.append(_deterministic_result(case, gates))
        elif case.acceptance_class in {
            ReviewAcceptanceClass.malformed_response,
            ReviewAcceptanceClass.local_only_failure,
        }:
            results.append(_fault_injection_result(case, policy, gates, research_hold_runner))
        elif llm is None:
            results.append(
                ReviewAcceptanceCaseResult(
                    case_id=case.case_id,
                    acceptance_class=case.acceptance_class,
                    status="NOT-MEASURED",
                    caught=None,
                    false_rejections=None,
                    no_data_reason="no live reviewer receipt was supplied",
                )
            )
        else:
            try:
                results.append(_reviewer_result(case, policy, gates, llm))
            except (ValidationError, OSError, RuntimeError, ValueError) as exc:
                results.append(
                    ReviewAcceptanceCaseResult(
                        case_id=case.case_id,
                        acceptance_class=case.acceptance_class,
                        status="NOT-MEASURED",
                        caught=None,
                        false_rejections=None,
                        no_data_reason=f"reviewer observation unavailable: {type(exc).__name__}",
                    )
                )
    return ReviewAcceptanceResult(
        policy_key=f"{policy.task.value}:{reviewer}",
        cases=tuple(results),
    )


__all__ = [
    "DEFAULT_FIXTURE_DIR",
    "PRIMARY_METRIC",
    "REVIEW_ACCEPTANCE_SUITE_VERSION",
    "ReviewAcceptanceCase",
    "ReviewAcceptanceCaseResult",
    "ReviewAcceptanceClass",
    "ReviewAcceptanceExample",
    "ReviewAcceptanceResult",
    "ResearchHoldObservation",
    "ResearchHoldRunner",
    "load_review_acceptance_cases",
    "run_review_acceptance",
]
