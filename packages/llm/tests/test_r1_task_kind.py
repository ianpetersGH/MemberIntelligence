"""``research_r1`` on the narrow ``complete()`` surface (Phase 2 step 2.8).

R1 is served like any other research producer — typed payload only, one attempt per model,
cost logged — with one difference that matters: it validates against the **R1** frozen
schema, because a triage answers a different question and returns a different shape (F3.9).
"""

from __future__ import annotations

import json

import pytest
from conftest import PRODUCER, REVIEWER, RecordingAdapter

from mip_contracts.enums import CallSite, TaskKind
from mip_contracts.errors import LLMSchemaError, ReviewPolicyUnqualified
from mip_contracts.ids import ModelRef
from mip_contracts.research import FootprintTriageOutput, ResearchTaskPayload
from mip_contracts.schemas import footprint_triage_schema, footprint_triage_v2_schema
from mip_contracts.testing import GOLDEN_R1_RUNS
from mip_contracts.testing.golden import GOLDEN_RESEARCH_SEED
from mip_llm import MipLLMService
from mip_llm.prompts import RenderedPrompt
from mip_llm.settings import LLMConfig, build_llm_config

TRIAGE_MODEL = ModelRef("google/gemini-2.5-flash")


@pytest.fixture
def r1_config() -> LLMConfig:
    """A routing table with an R1 row — cheap producer, third-vendor reviewer (F8.2b)."""
    return build_llm_config(
        {
            "routing": [
                {
                    "task": "research_r1",
                    "chain": [str(TRIAGE_MODEL)],
                    "search_backend": "provider_native",
                },
                {"task": "research_r2", "chain": [str(PRODUCER)]},
                {"task": "research_review", "chain": [str(REVIEWER)]},
            ],
            "pricing": {
                str(TRIAGE_MODEL): {"input_per_mtok": "0.30", "output_per_mtok": "2.50"},
                str(PRODUCER): {"input_per_mtok": "5.00", "output_per_mtok": "25.00"},
                str(REVIEWER): {"input_per_mtok": "1.25", "output_per_mtok": "10.00"},
            },
        }
    )


@pytest.fixture
def r1_payload() -> ResearchTaskPayload:
    return ResearchTaskPayload(
        seed=GOLDEN_RESEARCH_SEED,
        call_site=CallSite.R1,
        prompt_version="12-v1",
        max_searches=3,
        max_tokens=8_000,
    )


PROMPT = RenderedPrompt(system="[§2 system]", user="[§3 seed + R1 task block]")


def build(config: LLMConfig, replies: list[object]) -> tuple[MipLLMService, RecordingAdapter]:
    adapter = RecordingAdapter(name="google", replies=list(replies))
    return MipLLMService(config, adapters={"google": adapter}), adapter


@pytest.mark.parametrize("name", sorted(GOLDEN_R1_RUNS))
def test_every_golden_triage_answer_validates_and_returns(
    r1_config: LLMConfig, r1_payload: ResearchTaskPayload, name: str
) -> None:
    payload = json.dumps(GOLDEN_R1_RUNS[name].payload)
    service, adapter = build(r1_config, [payload])

    output = service.complete(
        TaskKind.research_r1, r1_payload, FootprintTriageOutput, prompt=PROMPT
    )

    assert output.footprint_verdict.value == GOLDEN_R1_RUNS[name].payload["footprint_verdict"]
    assert len(adapter.requests) == 1
    assert adapter.requests[0].max_searches == 3, "the triage's own bound rides the payload"


def test_a_deep_pass_answer_is_rejected_for_r1(
    r1_config: LLMConfig, r1_payload: ResearchTaskPayload
) -> None:
    """The `12` §4 shape has no verdict in it. Accepting it here would leave the routing
    decision unmade while looking like a successful triage."""
    from mip_contracts.testing import GOLDEN_RESEARCH_RUNS

    deep = json.dumps(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].payload)
    service, _ = build(r1_config, [deep] * 5)

    with pytest.raises(LLMSchemaError, match="footprint_verdict"):
        service.complete(TaskKind.research_r1, r1_payload, FootprintTriageOutput, prompt=PROMPT)


def test_r1_validates_against_its_own_frozen_artefact() -> None:
    schema = footprint_triage_schema()
    assert schema["$id"].endswith("/footprint_triage/v1.json")
    assert "footprint_verdict" in schema["required"]


def test_prompt_v2_9_r1_admits_typed_claims_with_the_new_triage_schema(
    r1_config: LLMConfig, r1_payload: ResearchTaskPayload
) -> None:
    reply = {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": ["name+employer", "name+municipality"],
        "claims": [
            {
                "category": "contact",
                "state": "CONFIRMED",
                "claim": "The staff page lists research@example.com.",
                "source_url": "https://example.com/staff/researcher",
                "source_date": "2026-09-01",
                "confidence": "high",
                "contact": {
                    "kind": "email",
                    "value": "research@example.com",
                    "label": "staff page",
                },
            },
            {
                "category": "family",
                "state": "CONFIRMED",
                "claim": "The article refers to a family gathering without naming the relation.",
                "source_url": "https://example.com/community/profile",
                "source_date": "undated",
                "confidence": "medium",
            },
        ],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
        "footprint_verdict": "thin",
        "source_leads": [
            {
                "url": "https://example.com/staff/researcher",
                "label": "staff page",
                "category": "contact",
                "as_of": "2026-09-01",
            }
        ],
    }
    current = r1_payload.model_copy(update={"prompt_version": "12-v2.9"})
    service, adapter = build(r1_config, [json.dumps(reply)])

    output = service.complete(TaskKind.research_r1, current, FootprintTriageOutput, prompt=PROMPT)

    assert output.claims[0].contact is not None
    assert output.claims[1].family is None
    assert adapter.requests[0].output_schema == footprint_triage_v2_schema()


def test_old_r1_prompt_metadata_keeps_the_frozen_v1_schema(
    r1_config: LLMConfig, r1_payload: ResearchTaskPayload
) -> None:
    service, _ = build(r1_config, ["{}"])
    assert (
        service._json_schema_for(TaskKind.research_r1, FootprintTriageOutput, r1_payload)
        == footprint_triage_schema()
    )


def test_a_dict_payload_is_still_refused_by_type(
    r1_config: LLMConfig,
) -> None:
    """R1 carries a person, so it accepts the typed ``ResearchSeed`` and nothing else — the
    cheap pass gets the same PII posture as the expensive one (F9.10)."""
    service, _ = build(r1_config, ["{}"])
    with pytest.raises(TypeError):
        service.complete(TaskKind.research_r1, {"name": "Jane Doe"}, FootprintTriageOutput)


def test_the_triage_reviewer_needs_a_qualified_policy() -> None:
    with pytest.raises(ReviewPolicyUnqualified):
        build_llm_config(
            {
                "routing": [
                    {"task": "research_r1", "chain": [str(TRIAGE_MODEL)]},
                    {"task": "research_r2", "chain": [str(PRODUCER)]},
                    {"task": "research_review", "chain": [str(TRIAGE_MODEL)]},
                ]
            }
        )
