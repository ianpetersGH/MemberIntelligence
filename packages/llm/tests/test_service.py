"""The narrow ``complete()`` surface: routing, payload typing, schema discipline, cost.

Everything here runs against a faked transport plus the golden fixtures in ``contracts`` —
there is no provider key in this environment and there does not need to be one. The two
acceptance criteria that genuinely require a live provider ship as runnable artefacts
(``mip_llm.live``, ``pytest -m live``).
"""

from __future__ import annotations

import json

import pytest
from conftest import FALLBACK, PRODUCER, REVIEWER, RecordingAdapter, outage, refusal
from pydantic import BaseModel

from mip_contracts.enums import TaskKind
from mip_contracts.errors import (
    ConfigError,
    LLMRefused,
    LLMSchemaError,
    LLMUnavailable,
    NotInMVP,
)
from mip_contracts.ids import ModelRef, SearchBackendRef
from mip_contracts.llm import LLMService
from mip_contracts.research import (
    EntityHypothesesOutput,
    EntityHypothesisPayload,
    ResearchOutput,
    ResearchTaskPayload,
)
from mip_contracts.schemas import (
    entity_hypotheses_schema,
    research_output_schema,
    research_prompt_output_v4_schema,
)
from mip_contracts.testing.conformance import check_llm_service_conformance
from mip_contracts.testing.golden import (
    ADVERSARIAL_RESEARCH_RUNS,
    GOLDEN_RESEARCH_RUNS,
    GOLDEN_RESEARCH_SEED,
)
from mip_llm import MVP_TASK_KINDS, SERVED_TASK_KINDS, MipLLMService, StubLLMService
from mip_llm.prompts import RenderedPrompt
from mip_llm.settings import LLMConfig

CONFIRMED = json.dumps(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)
AMBIGUOUS = json.dumps(GOLDEN_RESEARCH_RUNS["ambiguous_common_name"].payload)


def _v2_9_output() -> dict[str, object]:
    return {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name+employer", "name+municipality"],
        "ambiguous_candidates": [],
        "claims": [
            {
                "category": "contact",
                "state": "CONFIRMED",
                "claim": "The company biography lists jordan@example.com.",
                "source_url": "https://example.com/team/jordan",
                "source_date": "2026-08-31",
                "confidence": "high",
                "contact": {
                    "kind": "email",
                    "value": "jordan@example.com",
                    "label": "company biography",
                },
            },
            {
                "category": "family",
                "state": "CONFIRMED",
                "claim": "The profile names Avery as Jordan's parent.",
                "source_url": "https://example.com/profile/jordan",
                "source_date": "2026-08-30",
                "confidence": "high",
                "family": {
                    "related_person_name": "Avery Example",
                    "relationship_type": "PARENT",
                    "direction": "related_is",
                },
            },
            {
                "category": "family",
                "state": "CONFIRMED",
                "claim": "The article describes a family gathering without stating a relationship.",
                "source_url": "https://example.com/community/jordan",
                "source_date": "undated",
                "confidence": "medium",
            },
        ],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }


def build(
    config: LLMConfig,
    *,
    replies: list[object] | None = None,
    reviewer_replies: list[object] | None = None,
    **kwargs: object,
) -> tuple[MipLLMService, RecordingAdapter, RecordingAdapter]:
    producer = RecordingAdapter(name="anthropic", replies=list(replies or [CONFIRMED]))
    reviewer = RecordingAdapter(name="google", replies=list(reviewer_replies or ["{}"]))
    service = MipLLMService(config, adapters={"anthropic": producer, "google": reviewer}, **kwargs)
    return service, producer, reviewer


class ReviewRequest(BaseModel):
    """Stands in for the payload ``gates`` will hand over at step 4. Its shape is the
    gate's business; all ``llm`` requires is that it be *typed*."""

    run_id: str
    rubric_version: str = "F8.2a"


class Verdict(BaseModel):
    """…and the schema the reviewer's reply is validated into."""

    passed: bool = True
    reasons: list[str] = []


VERDICT = json.dumps({"passed": False, "reasons": ["claim_missing_source_url"]})


# --------------------------------------------------------------------------------------
# Conformance + the narrow surface
# --------------------------------------------------------------------------------------


def test_the_real_service_is_contract_conformant(mvp_config: LLMConfig) -> None:
    service, *_ = build(mvp_config)
    check_llm_service_conformance(service)
    assert isinstance(service, LLMService)


def test_the_stub_is_still_contract_conformant() -> None:
    check_llm_service_conformance(StubLLMService())


def test_the_mvp_surface_is_narrow_by_design() -> None:
    """``research_r1`` joined the served surface at Phase 2 step 2.8; the rest still
    refuse, because a service that answered ``dossier_prose`` would be inventing prose
    nobody reviewed (MVP §2)."""
    assert MVP_TASK_KINDS == {TaskKind.research_r2, TaskKind.research_review}


def test_phase_2_widens_the_surface_one_audited_task_at_a_time() -> None:
    """Step 2.7 adds ``light_score`` and step 2.8 adds ``research_r1`` — and nothing else.
    The surface grows one audited task at a time, which is the only reason having a
    surface is worth anything."""
    assert SERVED_TASK_KINDS - MVP_TASK_KINDS == {
        TaskKind.light_score,
        TaskKind.research_r1,
        TaskKind.research_r2_panel,
        TaskKind.research_r3,
        TaskKind.research_r4,
        TaskKind.dossier_prose,
        TaskKind.render_review,
    }


def test_r3_uses_its_frozen_non_evidential_schema_and_never_searches(
    mvp_config: LLMConfig, prompt: RenderedPrompt
) -> None:
    payload = mvp_config.model_dump()
    payload["routing"]["entries"].append({"task": TaskKind.research_r3, "chain": [PRODUCER]})
    config = LLMConfig.model_validate(payload)
    reply = json.dumps(
        {
            "hypotheses": [
                {
                    "entity_name": "Hemlock Ridge Holdings LLC",
                    "hypothesized_link": "Ridge family",
                    "rationale": "test in parcel rows",
                }
            ]
        }
    )
    service, producer, _ = build(config, replies=[reply])

    output = service.complete(
        TaskKind.research_r3,
        EntityHypothesisPayload(
            entity_name="Hemlock Ridge Holdings LLC",
            prompt_version="r3-v1",
            max_tokens=1_200,
        ),
        EntityHypothesesOutput,
        prompt=prompt,
    )

    assert output.hypotheses[0].hypothesized_link == "Ridge family"
    assert producer.requests[0].max_searches == 0
    assert service._json_schema_for(TaskKind.research_r3, EntityHypothesesOutput) == (
        entity_hypotheses_schema()
    )


@pytest.mark.parametrize(
    "task",
    [t for t in TaskKind if t not in SERVED_TASK_KINDS],
)
def test_every_other_task_kind_routes_to_not_in_mvp(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, task: TaskKind
) -> None:
    """A stub that answered ``dossier_prose`` would be inventing prose nobody reviewed."""
    service, producer, _ = build(mvp_config)
    with pytest.raises(NotInMVP):
        service.complete(task, r2_payload, ResearchOutput)
    assert producer.requests == [], "an out-of-scope task must not reach a provider at all"


def test_standalone_search_is_honest_about_not_existing(mvp_config: LLMConfig) -> None:
    """Returning an empty ``SearchResults`` would say "nothing found" — a finding."""
    service, *_ = build(mvp_config)
    with pytest.raises(NotInMVP):
        service.search("alderbrook ny deed record", SearchBackendRef("brave"))


# --------------------------------------------------------------------------------------
# Payload typing (Tech §6 PII posture, F9.10)
# --------------------------------------------------------------------------------------


def test_a_dict_payload_is_rejected_for_a_research_task(mvp_config: LLMConfig) -> None:
    """ "Enforce by type, reject dict payloads for those kinds" (Architecture B.3)."""
    service, producer, _ = build(mvp_config)
    with pytest.raises(TypeError, match="typed payload"):
        service.complete(
            TaskKind.research_r2,
            {"seed": {"name": "Jane Doe"}, "spend": 42_000},  # type: ignore[arg-type]
            ResearchOutput,
        )
    assert producer.requests == []


def test_a_wrong_pydantic_model_is_rejected_for_a_research_task(
    mvp_config: LLMConfig,
) -> None:
    """Any BaseModel is not good enough: research kinds take ``ResearchTaskPayload``, whose
    ``seed`` has seven closed fields and nowhere for behavioural data to travel."""
    service, producer, _ = build(mvp_config)
    with pytest.raises(TypeError, match="ResearchTaskPayload"):
        service.complete(TaskKind.research_r2, ReviewRequest(run_id="run-1"), ResearchOutput)
    assert producer.requests == []


def test_the_review_task_takes_the_reviewers_own_typed_payload(
    mvp_config: LLMConfig, prompt: RenderedPrompt
) -> None:
    """``research_review`` is not a producer: its payload is the gate's, not a seed."""
    service, _, reviewer = build(mvp_config, reviewer_replies=[VERDICT])
    verdict = service.complete(
        TaskKind.research_review, ReviewRequest(run_id="run-1"), Verdict, prompt=prompt
    )
    assert isinstance(verdict, Verdict)
    assert verdict.reasons == ["claim_missing_source_url"]
    assert len(reviewer.requests) == 1


def test_no_seed_field_can_carry_behavioural_data() -> None:
    """The rail behind the type check: the seed has nowhere to put spend or visits, so
    the type check is not a filter — it is the absence of a route (F9.10)."""
    assert set(GOLDEN_RESEARCH_SEED.field_names()) == {
        "name",
        "spouse_name",
        "municipality",
        "age_band",
        "occupation_hint",
        "disambiguators",
        "street_address",
        "birth_date",
        "birth_date_precision",
        "contact_anchors",
        "aliases",
        "attributed_context",
    }


# --------------------------------------------------------------------------------------
# Prompt ownership (Architecture B.3: llm owns no prompt content)
# --------------------------------------------------------------------------------------


def test_without_a_prompt_the_service_refuses_rather_than_inventing_one(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload
) -> None:
    """The `12` §1 framing is simultaneously the refusal-hardening AND the compliance
    rail. ``llm`` will not improvise it."""
    service, producer, _ = build(mvp_config)
    with pytest.raises(NotInMVP, match="research owns"):
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput)
    assert producer.requests == []


def test_an_injected_renderer_supplies_the_prompt(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload
) -> None:
    def renderer(task: TaskKind, payload: object) -> RenderedPrompt:
        return RenderedPrompt(system="SYS", user="USER")

    service, producer, _ = build(mvp_config, prompt_renderer=renderer)
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput)
    assert producer.requests[0].system == "SYS"
    assert producer.requests[0].user.startswith("USER")


def test_the_service_contributes_only_the_schema_envelope(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, producer, _ = build(mvp_config)
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    sent = producer.requests[0].user
    assert sent.startswith(prompt.user)
    assert "identity_status" in sent, "the frozen `12` §4 schema travels with the request"


# --------------------------------------------------------------------------------------
# Structured output + bounded retry
# --------------------------------------------------------------------------------------


def test_a_valid_reply_validates_into_the_caller_s_model(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, producer, _ = build(mvp_config)
    output = service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert isinstance(output, ResearchOutput)
    assert output.identity_status.value == "CONFIRMED"
    assert len(output.claims) == 6
    assert len(producer.requests) == 1


def test_prompt_v2_9_direct_output_admits_typed_contacts_and_family_at_validation_seam(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    reply = _v2_9_output()
    payload = r2_payload.model_copy(update={"prompt_version": "12-v2.9"})
    service, producer, _ = build(mvp_config, replies=[json.dumps(reply)])

    output = service.complete(TaskKind.research_r2, payload, ResearchOutput, prompt=prompt)

    assert output.claims[0].contact is not None
    assert output.claims[1].family is not None
    assert output.claims[1].family.direction == "related_is"
    assert output.claims[2].category.value == "family"
    assert output.claims[2].family is None
    assert producer.requests[0].output_schema == research_prompt_output_v4_schema()


def test_prompt_v2_9_panel_uses_v4_while_old_prompt_replay_keeps_v1(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload
) -> None:
    service, *_ = build(mvp_config)
    current = r2_payload.model_copy(update={"prompt_version": "12-v2.9"})

    assert service._json_schema_for(TaskKind.research_r2_panel, ResearchOutput, current) == (
        research_prompt_output_v4_schema()
    )
    assert service._json_schema_for(TaskKind.research_r2_panel, ResearchOutput, r2_payload) == (
        research_output_schema()
    )


@pytest.mark.parametrize(
    "mutation,detail",
    [
        ({"identity_status": "AMBIGUOUS"}, "CONFIRMED"),
        ({"identity_anchors_used": ["name only"]}, "too short"),
    ],
)
def test_prompt_v2_9_refuses_claims_without_confirmed_identity_and_two_anchors(
    mvp_config: LLMConfig,
    r2_payload: ResearchTaskPayload,
    prompt: RenderedPrompt,
    mutation: dict[str, object],
    detail: str,
) -> None:
    reply = _v2_9_output()
    reply.update(mutation)
    payload = r2_payload.model_copy(update={"prompt_version": "12-v2.9"})
    service, _, _ = build(mvp_config, replies=[json.dumps(reply)] * 5)

    with pytest.raises(LLMSchemaError, match=detail):
        service.complete(TaskKind.research_r2, payload, ResearchOutput, prompt=prompt)


def test_prompt_v2_9_still_refuses_an_ungrounded_claim(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    reply = _v2_9_output()
    del reply["claims"][0]["source_date"]  # type: ignore[index]
    payload = r2_payload.model_copy(update={"prompt_version": "12-v2.9"})
    service, _, _ = build(mvp_config, replies=[json.dumps(reply)] * 5)

    with pytest.raises(LLMSchemaError, match="source_date"):
        service.complete(TaskKind.research_r2, payload, ResearchOutput, prompt=prompt)


def test_a_fenced_reply_is_recovered_rather_than_failed(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """Forgiving about shape, unforgiving about content: the fence is stripped, the schema
    still decides."""
    service, producer, _ = build(mvp_config, replies=[f"```json\n{CONFIRMED}\n```"])
    output = service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert output.identity_status.value == "CONFIRMED"
    assert len(producer.requests) == 1


def test_a_schema_mismatch_gets_a_bounded_repair_retry(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, producer, _ = build(mvp_config, replies=['{"identity_status": "MAYBE"}', CONFIRMED])
    output = service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert output.identity_status.value == "CONFIRMED"
    assert len(producer.requests) == 2
    assert "did not validate" in producer.requests[1].user
    assert "fix the shape, not the facts" in producer.requests[1].user


def test_the_retry_budget_is_bounded_and_then_raises(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """F3.14's spirit: no unbounded loops anywhere, including the repair loop."""
    service, producer, _ = build(mvp_config, replies=["not json"] * 10)
    with pytest.raises(LLMSchemaError) as caught:
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert caught.value.attempts == 1 + mvp_config.limits.max_schema_retries
    assert len(producer.requests) == caught.value.attempts


def test_validation_runs_against_the_frozen_schema_not_the_pydantic_mirror(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """A claim with no ``source_date`` FIELD is a broken run (F3.18/F8.2a). The pydantic
    mirror would happily coerce a missing optional; the frozen `12` §4 schema will not."""
    broken = ADVERSARIAL_RESEARCH_RUNS["reject_missing_date_field"]
    assert broken.payload_is_schema_valid is False
    service, _, _ = build(mvp_config, replies=[json.dumps(broken.payload)] * 5)
    with pytest.raises(LLMSchemaError, match="source_date"):
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)


def test_the_frozen_schema_is_the_one_from_contracts() -> None:
    """One source of truth for gate and bench alike (Functional §8)."""
    schema = research_output_schema()
    assert schema["$id"].endswith("/research_output/v1.json")
    assert schema["properties"]["claims"]["items"]["required"] == [
        "category",
        "state",
        "claim",
        "source_url",
        "source_date",
        "confidence",
    ]


# --------------------------------------------------------------------------------------
# Refusal / outage — F3.13
# --------------------------------------------------------------------------------------


def test_a_refusal_is_never_internally_retried(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """A refusal is operational, not evidential: the CALLER's routing chain advances, and
    the refusing model is never hammered again (F3.13, Core rail 3)."""
    service, producer, _ = build(mvp_config, replies=[refusal(), CONFIRMED])
    with pytest.raises(LLMRefused):
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert len(producer.requests) == 1


def test_a_refusal_does_not_silently_advance_the_chain_either(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """The chain has two rungs; ``llm`` walks neither on its own. Research decides."""
    service, producer, _ = build(mvp_config, replies=[refusal(), CONFIRMED])
    with pytest.raises(LLMRefused):
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert producer.requests[0].model.endswith("opus-5"), "only the first rung was tried"


def test_an_outage_propagates_as_llm_unavailable(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, producer, _ = build(mvp_config, replies=[outage(), CONFIRMED])
    with pytest.raises(LLMUnavailable):
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert len(producer.requests) == 1


def test_the_caller_may_pin_a_rung_of_the_configured_chain(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, producer, _ = build(mvp_config)
    service.complete(
        TaskKind.research_r2, r2_payload, ResearchOutput, model=FALLBACK, prompt=prompt
    )
    assert producer.requests[0].model == "claude-sonnet-5"


def test_a_caller_cannot_conjure_a_route_config_did_not_authorise(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, _, _ = build(mvp_config)
    with pytest.raises(ConfigError, match="not in the configured chain"):
        service.complete(
            TaskKind.research_r2,
            r2_payload,
            ResearchOutput,
            model=ModelRef("anthropic/claude-haiku-4-5"),
            prompt=prompt,
        )


# --------------------------------------------------------------------------------------
# Bounds and the reviewer's posture
# --------------------------------------------------------------------------------------


def test_the_search_ceiling_from_the_payload_reaches_the_provider(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """Every pass carries a search ceiling. No unbounded agent loops (F3.14)."""
    service, producer, _ = build(mvp_config)
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert producer.requests[0].max_searches == 25


def test_the_token_ceiling_is_the_tighter_of_payload_and_config(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, producer, _ = build(mvp_config)
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert producer.requests[0].max_output_tokens == mvp_config.limits.max_output_tokens


def test_run_token_budget_does_not_become_provider_output_cap(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """The payload budget is input-plus-output accounting, not provider output sizing."""
    small_budget = r2_payload.model_copy(update={"max_tokens": 100})
    service, producer, _ = build(mvp_config)
    service.complete(TaskKind.research_r2, small_budget, ResearchOutput, prompt=prompt)
    assert producer.requests[0].max_output_tokens == min(
        mvp_config.limits.provider_output_ceiling,
        mvp_config.limits.max_output_tokens,
    )
    assert producer.requests[0].max_output_tokens > small_budget.max_tokens


def test_the_reviewer_never_gets_a_search_tool(
    mvp_config: LLMConfig, prompt: RenderedPrompt
) -> None:
    """The reviewer checks what came back against the `12` §4 rubric. Letting it go and
    find more would make the gate a second producer."""
    service, _, reviewer = build(mvp_config, reviewer_replies=[VERDICT])
    service.complete(
        TaskKind.research_review, ReviewRequest(run_id="run-1"), Verdict, prompt=prompt
    )
    assert reviewer.requests[0].max_searches == 0


def test_requests_to_providers_carry_no_domain_policy(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """#465 (2026-08-29): Provider requests carry no domain exclusion policy."""
    service, producer, _ = build(mvp_config)
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    req = producer.requests[0]
    assert not hasattr(req, "blocked_domains")


# --------------------------------------------------------------------------------------
# Cost / call log — the FR7 substrate
# --------------------------------------------------------------------------------------


def test_every_call_lands_in_the_log_with_the_required_columns(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """``{task, model, gateway, search_engine, tokens_in/out, cost, duration}``
    (Architecture B.3)."""
    service, _, _ = build(mvp_config)
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    report = service.cost_report()
    assert len(report.calls) == 1
    entry = report.calls[0]
    assert entry.task is TaskKind.research_r2
    assert entry.model == PRODUCER
    assert entry.search_engine == "anthropic_web_search"
    assert (entry.tokens_in, entry.tokens_out) == (1_000, 400)
    assert entry.cost > 0
    assert entry.duration_ms >= 0
    assert entry.at is not None
    assert report.total_cost == entry.cost


def test_failed_attempts_are_logged_too_because_they_still_cost_money(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    service, _, _ = build(mvp_config, replies=["not json", CONFIRMED])
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    report = service.cost_report()
    assert len(report.calls) == 2
    assert report.total_cost == sum(e.cost for e in report.calls)


def test_a_refused_call_still_leaves_an_audit_row(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """Refusals are completeness information and prompt-tuning signal, not gaps."""
    service, _, _ = build(mvp_config, replies=[refusal()])
    with pytest.raises(LLMRefused):
        service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert len(service.cost_report().calls) == 1


def test_the_log_can_be_teed_to_a_store_shaped_sink(
    mvp_config: LLMConfig, r2_payload: ResearchTaskPayload, prompt: RenderedPrompt
) -> None:
    """Architecture B.3 wants these rows in a call-log table via ``store``; ``llm`` may not
    import ``store``, so the seam is duck-typed."""
    from mip_llm import sink_for_store

    class StoreLike:
        def __init__(self) -> None:
            self.rows: list[object] = []

        def record_call(self, entry: object) -> None:
            self.rows.append(entry)

    store = StoreLike()
    sink = sink_for_store(store)
    assert sink is not None
    service, _, _ = build(mvp_config, call_log=sink)
    service.complete(TaskKind.research_r2, r2_payload, ResearchOutput, prompt=prompt)
    assert len(store.rows) == 1
    assert len(service.cost_report().calls) == 1, "the service keeps its own copy"


def test_a_store_without_the_seam_is_not_an_error() -> None:
    from mip_llm import sink_for_store

    assert sink_for_store(object()) is None


def test_the_reviewer_call_is_logged_against_the_reviewer_model(
    mvp_config: LLMConfig, prompt: RenderedPrompt
) -> None:
    """Provenance, not metadata: the verdict's model has to be recoverable (F8.2b)."""
    service, _, _ = build(mvp_config, reviewer_replies=[VERDICT])
    service.complete(
        TaskKind.research_review, ReviewRequest(run_id="run-1"), Verdict, prompt=prompt
    )
    assert service.cost_report().calls[0].model == REVIEWER
