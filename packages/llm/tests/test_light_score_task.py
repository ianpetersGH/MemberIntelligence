"""``light_score`` through the real service (Phase 2 step 2.7).

Three acceptance criteria have a home here: the payload type is the PII enforcement, the
frozen schema is the fail-closed boundary, and every provider call — including the ones
that failed validation — writes a priced call-log row.
"""

from __future__ import annotations

import json

import pytest
from conftest import PRODUCER, REVIEWER, RecordingAdapter, outage, refusal

from mip_contracts.enums import LightScoreVerdict, SignalFamily, SlotState, TaskKind
from mip_contracts.errors import LLMRefused, LLMSchemaError, LLMUnavailable
from mip_contracts.ids import HouseholdId, ModelRef
from mip_contracts.light_score import (
    LightScoreFactor,
    LightScoreOutput,
    LightScorePayload,
    LightScoreRecord,
)
from mip_contracts.research import ResearchOutput
from mip_contracts.schemas import light_score_output_schema
from mip_llm import MipLLMService
from mip_llm.prompts import RenderedPrompt
from mip_llm.settings import LLMConfig, build_llm_config

SCREEN = ModelRef("google/gemini-2.5-flash-lite")

VALID_REPLY = json.dumps(
    {
        "scores": [
            {
                "household_id": "hh-1",
                "verdict": "advance",
                "signal_strength": 0.72,
                "families_of_interest": ["capacity", "affinity"],
            }
        ]
    }
)


@pytest.fixture
def screen_config() -> LLMConfig:
    """The MVP surface plus the step-2.7 row — the shape ``config.yaml`` now carries."""
    return build_llm_config(
        {
            "routing": [
                {"task": "light_score", "chain": [str(SCREEN)]},
                {"task": "research_r2", "chain": [str(PRODUCER)]},
                {"task": "research_review", "chain": [str(REVIEWER)]},
            ],
            "limits": {"max_schema_retries": 1, "max_output_tokens": 16_000},
            "pricing": {
                str(SCREEN): {"input_per_mtok": "0.10", "output_per_mtok": "0.40"},
                str(PRODUCER): {"input_per_mtok": "5.00", "output_per_mtok": "25.00"},
                str(REVIEWER): {"input_per_mtok": "1.25", "output_per_mtok": "10.00"},
            },
        }
    )


def build(config: LLMConfig, replies: list[object]) -> tuple[MipLLMService, RecordingAdapter]:
    adapter = RecordingAdapter(name="google", replies=list(replies))
    service = MipLLMService(
        config,
        adapters={"google": adapter, "anthropic": RecordingAdapter(name="anthropic")},
    )
    return service, adapter


def payload(household: str = "hh-1") -> LightScorePayload:
    return LightScorePayload(
        records=(
            LightScoreRecord(
                household_id=HouseholdId(household),
                applicable_slots=12,
                factors=(
                    LightScoreFactor(
                        slot_name="capacity_band",
                        family=SignalFamily.capacity,
                        state=SlotState.CONFIRMED,
                        value_weight=1.0,
                    ),
                ),
            ),
        )
    )


PROMPT = RenderedPrompt(system="[enrichment owns the screen prompt]", user="[the batch]")


# --------------------------------------------------------------------------------------
# The surface, and the payload type that guards it
# --------------------------------------------------------------------------------------


def test_light_score_is_served(screen_config: LLMConfig) -> None:
    service, adapter = build(screen_config, [VALID_REPLY])
    out = service.complete(TaskKind.light_score, payload(), LightScoreOutput, prompt=PROMPT)
    assert out.scores[0].verdict is LightScoreVerdict.advance
    assert out.scores[0].signal_strength == pytest.approx(0.72)
    # Direct-adapter path sends the provider-native id; the gateway path sends the full ref.
    assert adapter.requests[0].model in {str(SCREEN), str(SCREEN).split("/", 1)[1]}, (
        "routed to the config-named cheap model"
    )


def test_the_screen_is_given_no_search_budget(screen_config: LLMConfig) -> None:
    """A screen that could search would be an unbudgeted research pass over 100% of the
    pool — the one thing the ladder exists to prevent (Architecture B.7)."""
    service, adapter = build(screen_config, [VALID_REPLY])
    service.complete(TaskKind.light_score, payload(), LightScoreOutput, prompt=PROMPT)
    assert adapter.requests[0].max_searches == 0


@pytest.mark.parametrize(
    "bad",
    [
        {"records": [{"household_id": "hh-1", "factors": []}]},  # a dict, not the type
        "hh-1",
    ],
)
def test_an_untyped_bag_never_reaches_the_screen(screen_config: LLMConfig, bad: object) -> None:
    """The payload type IS the PII posture. An untyped bag is how spend or a folio note
    eventually travels (Tech §6, F9.10)."""
    service, adapter = build(screen_config, [VALID_REPLY])
    with pytest.raises(TypeError, match="typed payload"):
        service.complete(TaskKind.light_score, bad, LightScoreOutput, prompt=PROMPT)  # type: ignore[arg-type]
    assert adapter.requests == []


def test_a_typed_but_wrong_payload_never_reaches_the_screen(screen_config: LLMConfig) -> None:
    """Typed is necessary, not sufficient: it must be *this* type, whose fields are the
    whole of what the pool-wide pass is permitted to say."""
    from pydantic import BaseModel

    class Whatever(BaseModel):
        household_label: str = "The Thornbury Household"

    service, adapter = build(screen_config, [VALID_REPLY])
    with pytest.raises(TypeError, match="LightScorePayload"):
        service.complete(TaskKind.light_score, Whatever(), LightScoreOutput, prompt=PROMPT)
    assert adapter.requests == []


def test_a_research_payload_is_not_a_light_score_payload(
    screen_config: LLMConfig, r2_payload: object
) -> None:
    """The research seed carries a name. It has no business on the pool-wide pass."""
    service, adapter = build(screen_config, [VALID_REPLY])
    with pytest.raises(TypeError, match="LightScorePayload"):
        service.complete(TaskKind.light_score, r2_payload, LightScoreOutput, prompt=PROMPT)  # type: ignore[arg-type]
    assert adapter.requests == []


def test_the_payload_has_no_field_free_text_could_travel_in() -> None:
    """Not a name, not a label, not a municipality, not a fact body, not a URL."""
    with pytest.raises(ValueError):
        LightScoreRecord(
            household_id=HouseholdId("hh-1"),
            label="The Thornbury Household",  # type: ignore[call-arg]
        )
    with pytest.raises(ValueError):
        LightScoreFactor(
            slot_name="capacity_band",
            family=SignalFamily.capacity,
            state=SlotState.CONFIRMED,
            value_weight=1.0,
            evidence="sold his company in 2021",  # type: ignore[call-arg]
        )


def test_an_unknown_slot_cannot_be_expressed_as_a_factor() -> None:
    """A screen that could see absence could punish it (FR8, F2.6)."""
    with pytest.raises(ValueError, match="resolved slots only"):
        LightScoreFactor(
            slot_name="capacity_band",
            family=SignalFamily.capacity,
            state=SlotState.UNKNOWN,
            value_weight=1.0,
        )


# --------------------------------------------------------------------------------------
# Frozen schema — fail closed, never corrupt scoring
# --------------------------------------------------------------------------------------


def test_the_frozen_schema_is_what_validates_not_the_callers_model(
    screen_config: LLMConfig,
) -> None:
    """``LooseOutput`` would happily accept anything. The frozen artefact is the boundary,
    so the fail-closed rail cannot be relaxed by passing a permissive schema class."""
    from pydantic import BaseModel

    class LooseOutput(BaseModel):
        scores: list[dict] = []

    service, adapter = build(
        screen_config,
        [json.dumps({"scores": [{"household_id": "hh-1", "verdict": "maybe"}]})] * 2,
    )
    with pytest.raises(LLMSchemaError):
        service.complete(TaskKind.light_score, payload(), LooseOutput, prompt=PROMPT)
    assert len(adapter.requests) == 2, "one bounded repair retry, then it fails closed"


@pytest.mark.parametrize(
    "reply",
    [
        # signal_strength out of bounds: a mis-scaled feature would dominate scoring.
        {"scores": [{"household_id": "hh-1", "verdict": "advance", "signal_strength": 7}]},
        # a verdict outside the frozen enum
        {"scores": [{"household_id": "hh-1", "verdict": "reject", "signal_strength": 0.5}]},
        # the feature missing altogether
        {"scores": [{"household_id": "hh-1", "verdict": "advance"}]},
        # prose where a row belongs
        {"scores": "this household looks promising"},
        # an extra key nobody agreed to
        {
            "scores": [
                {"household_id": "hh-1", "verdict": "hold", "signal_strength": 0.1},
            ],
            "notes": "…",
        },
    ],
)
def test_invalid_output_fails_closed(screen_config: LLMConfig, reply: dict) -> None:
    service, _ = build(screen_config, [json.dumps(reply)] * 2)
    with pytest.raises(LLMSchemaError):
        service.complete(TaskKind.light_score, payload(), LightScoreOutput, prompt=PROMPT)


def test_the_frozen_schema_is_a_real_artefact() -> None:
    schema = light_score_output_schema()
    assert schema["properties"]["scores"]["items"]["required"] == [
        "household_id",
        "verdict",
        "signal_strength",
    ]
    assert schema["properties"]["scores"]["items"]["additionalProperties"] is False


@pytest.mark.parametrize("failure", [refusal("google"), outage("google")])
def test_provider_failures_propagate_rather_than_defaulting(
    screen_config: LLMConfig, failure: Exception
) -> None:
    """No default row, no zero. The caller decides what "we did not get an answer" means,
    and for the screen the answer is "no feature", never "no signal"."""
    service, _ = build(screen_config, [failure])
    with pytest.raises((LLMRefused, LLMUnavailable)):
        service.complete(TaskKind.light_score, payload(), LightScoreOutput, prompt=PROMPT)


# --------------------------------------------------------------------------------------
# Cost logged per call
# --------------------------------------------------------------------------------------


def test_cost_is_logged_per_call(screen_config: LLMConfig) -> None:
    service, _ = build(screen_config, [VALID_REPLY])
    service.complete(TaskKind.light_score, payload(), LightScoreOutput, prompt=PROMPT)

    report = service.cost_report()
    assert len(report.calls) == 1
    entry = report.calls[0]
    assert entry.task is TaskKind.light_score
    assert entry.model == SCREEN
    # 1000 in @ $0.10/Mtok + 400 out @ $0.40/Mtok = $0.00026. Pennies per hundred records.
    assert entry.cost > 0
    assert report.total_cost == entry.cost


def test_every_provider_call_is_priced_including_the_failed_ones(
    screen_config: LLMConfig,
) -> None:
    """Money spent is money spent: a schema-repair retry costs real tokens."""
    service, _ = build(screen_config, [json.dumps({"scores": [{}]})] * 2)
    with pytest.raises(LLMSchemaError):
        service.complete(TaskKind.light_score, payload(), LightScoreOutput, prompt=PROMPT)

    report = service.cost_report()
    assert len(report.calls) == 2
    assert all(entry.task is TaskKind.light_score for entry in report.calls)
    assert report.total_cost == sum((e.cost for e in report.calls), report.calls[0].cost * 0)


def test_the_screen_row_is_subject_to_the_review_policy_validator() -> None:
    """Producer-chain overlap needs a declared policy rather than a model-name prohibition."""
    from mip_contracts.errors import ReviewPolicyUnqualified

    with pytest.raises(ReviewPolicyUnqualified):
        build_llm_config(
            {
                "routing": [
                    {"task": "light_score", "chain": [str(SCREEN)]},
                    {"task": "research_r2", "chain": [str(PRODUCER)]},
                    {"task": "research_review", "chain": [str(PRODUCER)]},
                ]
            }
        )


def test_research_output_is_still_validated_against_its_own_frozen_schema(
    screen_config: LLMConfig,
) -> None:
    """Adding a second frozen schema must not have re-pointed the first one."""
    service, _ = build(screen_config, [VALID_REPLY] * 2)
    with pytest.raises(LLMSchemaError):
        service.complete(
            TaskKind.research_r2,
            _r2_payload(),
            ResearchOutput,
            prompt=PROMPT,
        )


def _r2_payload():
    from mip_contracts.enums import CallSite
    from mip_contracts.research import ResearchTaskPayload
    from mip_contracts.testing.golden import GOLDEN_RESEARCH_SEED

    return ResearchTaskPayload(
        seed=GOLDEN_RESEARCH_SEED,
        call_site=CallSite.R2,
        prompt_version="12-v1",
        max_searches=1,
        max_tokens=1_000,
    )
