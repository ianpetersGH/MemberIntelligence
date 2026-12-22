"""The Stage-1 light score (Phase 2 step 2.7, Architecture B.7, Tech §6 job 1).

The three named acceptance criteria live here:

1. **the payload contains resolved slots only** — no UNKNOWN slot and no raw PII reaches
   the prompt (:func:`test_no_unknown_slot_reaches_the_prompt`,
   :func:`test_no_raw_pii_reaches_the_prompt`);
2. **output validated against a small frozen schema** — invalid model output fails closed
   rather than corrupting scoring (:func:`test_a_schema_failure_yields_no_feature_not_a_zero`);
3. **cost logged per call** (:func:`test_cost_is_reported_per_call`).

The screen is exercised against protocol-shaped doubles: ``enrichment`` may not import
``mip_llm`` (Architecture E.1) and these tests do not either.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from importlib import import_module
from typing import Any

import pytest

from mip_contracts.config import AppConfig, StageSpec
from mip_contracts.domain import Fact, HouseholdSnapshot, Person, Slot
from mip_contracts.enums import (
    LightScoreVerdict,
    PersonKind,
    ResolvedBy,
    SignalFamily,
    SlotState,
    SourceKind,
    StageStatus,
)
from mip_contracts.errors import LLMRefused, LLMSchemaError, LLMUnavailable
from mip_contracts.ids import FactId, HouseholdId, Money, PersonId
from mip_contracts.light_score import LightScoreOutput, LightScorePayload
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing.conformance import check_stage_fn_conformance
from mip_enrichment.light_score import (
    LightScoreScreen,
    factors_for,
    payload_for,
    record_for,
    render_prompt,
)
from mip_enrichment.stages import light_score

NOW = datetime(2026, 7, 30, 12, 0, tzinfo=UTC)

#: Every one of these is a thing the screen must never be told. They are seeded onto the
#: snapshot so the PII assertion is about *filtering*, not about an empty fixture.
NAME = "Philip Thornbury"
LABEL = "Thornbury Household"
STREET = "412 Maple Ridge Road"
EMAIL = "g.thornbury@example.com"
PHONE = "202-555-0142"
EMPLOYER = "Hollowbrook Capital Partners"
SOURCE_URL = "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK=0001234567"
MUNICIPALITY = "Brackett"


# --------------------------------------------------------------------------------------
# Doubles
# --------------------------------------------------------------------------------------


class CallLogRow:
    """The shape ``llm.cost_report().calls`` yields. Duck-typed, as the real seam is."""

    def __init__(self, model: str, cost: str) -> None:
        self.model = model
        self.cost = Money(cost)


class ScreenLLM:
    """A protocol-shaped ``LLMService`` that answers ``light_score`` and logs its calls.

    ``complete`` takes ``prompt=`` so the screen's optional-kwarg handover is exercised,
    and it *keeps* the rendered prompt — the PII assertions read it back off this double.
    """

    def __init__(
        self,
        *,
        verdict: str = "advance",
        signal: float = 0.66,
        raises: Exception | None = None,
        reply: dict[str, Any] | None = None,
        cost: str = "0.0003",
    ) -> None:
        self.verdict = verdict
        self.signal = signal
        self.raises = raises
        self.reply = reply
        self.cost = cost
        self.payloads: list[LightScorePayload] = []
        self.prompts: list[Any] = []
        self.calls: list[CallLogRow] = []

    def complete(self, task, payload, schema, *, model=None, prompt=None):
        self.payloads.append(payload)
        self.prompts.append(prompt)
        # A real provider call is priced whether or not it validates (Architecture B.3).
        self.calls.append(CallLogRow("google/gemini-2.5-flash-lite", self.cost))
        if self.raises is not None:
            raise self.raises
        if self.reply is not None:
            return schema.model_validate(self.reply)
        return schema.model_validate(
            {
                "scores": [
                    {
                        "household_id": str(record.household_id),
                        "verdict": self.verdict,
                        "signal_strength": self.signal,
                        "families_of_interest": ["capacity"],
                    }
                    for record in payload.records
                ]
            }
        )

    def cost_report(self):
        return _CostReport(list(self.calls))


class _CostReport:
    def __init__(self, calls: list[CallLogRow]) -> None:
        self.calls = calls


def snapshot(household: str = "hh-1", *, with_pii: bool = True) -> HouseholdSnapshot:
    """A household with resolved slots, UNKNOWN slots, an inapplicable slot — and, when
    ``with_pii``, every kind of person-identifying string the system holds anywhere."""
    hid = HouseholdId(household)
    fact = Fact(
        fact_id=FactId("fact-1"),
        household_id=hid,
        category="capacity",
        body={
            "value": f"{NAME} is a partner at {EMPLOYER}",
            "address": STREET,
            "email": EMAIL,
            "phone": PHONE,
        },
        source_kind=SourceKind.enrichment,
        source_url=SOURCE_URL,
        source_date=NOW.date(),
        confidence=0.9,
        created_by="edgar",
        valid_from=NOW,
        retrieved_at=NOW,
    )
    return HouseholdSnapshot(
        household_id=hid,
        label=LABEL if with_pii else household,
        people=(
            [
                Person(
                    person_id=PersonId("person-1"),
                    household_id=hid,
                    full_name=NAME,
                    name_variants=[EMAIL],
                    kind=PersonKind.candidate,
                )
            ]
            if with_pii
            else []
        ),
        facts=[fact],
        slots=[
            Slot(
                household_id=hid,
                slot_name="capacity_band",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
                fact_ref=FactId("fact-1"),
                value_weight=1.0,
                as_of=NOW,
                resolved_by=ResolvedBy.deterministic,
            ),
            Slot(
                household_id=hid,
                slot_name="regional_property_tie",
                family=SignalFamily.affinity,
                state=SlotState.ABSENT,
                value_weight=0.9,
                as_of=NOW,
                resolved_by=ResolvedBy.deterministic,
            ),
            Slot(
                household_id=hid,
                slot_name="visit_frequency",
                family=SignalFamily.engagement,
                state=SlotState.UNKNOWN,
                value_weight=0.9,
            ),
            Slot(
                household_id=hid,
                slot_name="liquidity_event",
                family=SignalFamily.capacity,
                state=SlotState.CONFIRMED,
                applicable=False,
                value_weight=0.8,
            ),
        ],
        attributes={"municipality": MUNICIPALITY},
    )


def context(record: HouseholdSnapshot, *, semantics: str = "route", **settings) -> StageContext:
    return StageContext(
        record=record,
        stage="light_score",
        budget=None,
        config=StageConfig(name="light_score", semantics=semantics, settings=settings),
    )


# --------------------------------------------------------------------------------------
# AC 1a — resolved slots only
# --------------------------------------------------------------------------------------


def test_only_resolved_applicable_slots_become_factors() -> None:
    factors = factors_for(snapshot())
    assert [f.slot_name for f in factors] == ["capacity_band", "regional_property_tie"]
    assert {f.state for f in factors} == {SlotState.CONFIRMED, SlotState.ABSENT}


def test_no_unknown_slot_reaches_the_prompt() -> None:
    """An UNKNOWN slot is the absence of a finding. A screen that could see it could punish
    it, and that is "the most likely bug in the whole system" (F2.6, FR8)."""
    payload = payload_for([snapshot()])
    wire = json.dumps(payload.model_dump(mode="json"))
    text = render_prompt(payload).user

    assert "UNKNOWN" not in wire
    assert "UNKNOWN" not in text
    assert "visit_frequency" not in wire, "an unresolved slot is not even named"
    assert "visit_frequency" not in text
    # …and the inapplicable slot is out too: it is not part of this household's picture.
    assert "liquidity_event" not in text


def test_an_absent_slot_is_carried_and_framed_as_coverage() -> None:
    """ABSENT is a fact about a complete source, not a negative about a person (H6). It
    travels — with the instruction that says so."""
    payload = payload_for([snapshot()])
    prompt = render_prompt(payload)
    assert "state=ABSENT" in prompt.user
    assert "never a negative" in prompt.system.lower() or "Never treat it as a negative" in (
        prompt.system
    )


def test_the_applicable_count_travels_so_thinness_is_legible() -> None:
    record = record_for(snapshot())
    assert record.applicable_slots == 3
    assert len(record.factors) == 2


# --------------------------------------------------------------------------------------
# AC 1b — no raw PII
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("label", "secret"),
    [
        ("name", NAME),
        ("household label", LABEL),
        ("street address", STREET),
        ("email", EMAIL),
        ("phone", PHONE),
        ("employer", EMPLOYER),
        ("source url", SOURCE_URL),
        ("municipality", MUNICIPALITY),
    ],
)
def test_no_raw_pii_reaches_the_prompt(label: str, secret: str) -> None:
    """This is the pass that runs over 100% of the pool, so it is the pass that must be
    *incapable* of leaking rather than merely careful (Tech tenet 2, F9.6, F9.10)."""
    record = snapshot()
    payload = payload_for([record])
    prompt = render_prompt(payload)
    haystack = "\n".join([prompt.system, prompt.user, json.dumps(payload.model_dump(mode="json"))])
    assert secret not in haystack, f"{label} reached the light-score prompt"


def test_the_llm_never_sees_anything_but_the_payload_and_its_prompt() -> None:
    """End to end through the stage: whatever the screen handed the service contains no
    person-identifying string either."""
    llm = ScreenLLM()
    light_score(context(snapshot(), llm=llm, app_config=AppConfig()))

    sent = "\n".join(
        [json.dumps(p.model_dump(mode="json")) for p in llm.payloads]
        + [f"{p.system}\n{p.user}" for p in llm.prompts if p is not None]
    )
    for secret in (NAME, LABEL, STREET, EMAIL, PHONE, EMPLOYER, SOURCE_URL, MUNICIPALITY):
        assert secret not in sent


def test_the_prompt_is_rendered_from_the_payload_not_the_snapshot() -> None:
    """One path to the wire, and it runs through a type with no free-text field on it."""
    llm = ScreenLLM()
    light_score(context(snapshot(), llm=llm, app_config=AppConfig()))
    assert llm.prompts[0] is not None
    assert all(isinstance(p, LightScorePayload) for p in llm.payloads)


# --------------------------------------------------------------------------------------
# AC 2 — the frozen schema, and failing closed
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        LLMSchemaError(3, "signal_strength: 7 is greater than the maximum of 1"),
        LLMRefused("google", "policy refusal"),
        LLMUnavailable("google", "connection reset"),
    ],
)
def test_a_schema_failure_yields_no_feature_not_a_zero(failure: Exception) -> None:
    """Fail closed. ``scoring`` reading "0.0 signal" because a model timed out is the same
    bug as an UNKNOWN slot silently becoming a zero, in a different coat (F2.6)."""
    llm = ScreenLLM(raises=failure)
    result = light_score(context(snapshot(), semantics="cut", llm=llm, app_config=AppConfig()))

    assert result.detail["signal_strength"] is None, "no feature — and emphatically not 0.0"
    assert result.detail["verdict"] is None
    assert result.detail["failures"], "the failure is recorded, not swallowed"
    assert result.status is StageStatus.advanced, (
        "an unavailable screen is not evidence about a household (FR8)"
    )


def test_the_failed_call_is_still_priced() -> None:
    """Money spent is money spent, whatever came back."""
    llm = ScreenLLM(raises=LLMUnavailable("google", "timeout"))
    result = light_score(context(snapshot(), llm=llm, app_config=AppConfig()))
    assert result.cost > Money(0)
    assert result.detail["calls"] == 1


def test_a_row_for_a_household_we_did_not_ask_about_is_rejected() -> None:
    """The schema cannot catch this one — only the caller knows what it asked."""
    llm = ScreenLLM(
        reply={
            "scores": [
                {"household_id": "hh-somebody-else", "verdict": "advance", "signal_strength": 0.9}
            ]
        }
    )
    screen = LightScoreScreen(llm=llm)
    report = screen.screen([snapshot("hh-1")])

    assert report.rows == {}
    reasons = {reason for reason, _ in report.failures}
    assert reasons == {"unasked_household", "missing_rows"}


def test_a_partial_reply_keeps_the_rows_it_answered_and_flags_the_rest() -> None:
    llm = ScreenLLM(
        reply={"scores": [{"household_id": "hh-1", "verdict": "hold", "signal_strength": 0.1}]}
    )
    report = LightScoreScreen(llm=llm).screen([snapshot("hh-1"), snapshot("hh-2")])

    assert set(report.rows) == {"hh-1"}
    assert report.feature_for("hh-2") is None
    assert [reason for reason, _ in report.failures] == ["missing_rows"]


def test_the_output_type_bounds_the_feature() -> None:
    """0–1, so a mis-scaled reply cannot dominate anything downstream."""
    with pytest.raises(ValueError):
        LightScoreOutput.model_validate(
            {"scores": [{"household_id": "hh-1", "verdict": "advance", "signal_strength": 7}]}
        )


# --------------------------------------------------------------------------------------
# AC 3 — cost per call, and the batching that makes it cheap
# --------------------------------------------------------------------------------------


def test_cost_is_reported_per_call() -> None:
    llm = ScreenLLM(cost="0.0004")
    report = LightScoreScreen(llm=llm, batch_size=25).screen([snapshot("hh-1")])
    assert report.calls == 1
    assert report.cost == Money("0.0004")
    assert report.model == "google/gemini-2.5-flash-lite"


def test_a_hundred_records_costs_pennies_across_a_handful_of_calls() -> None:
    """Batched because the economics are the point (Phase 2 §3): one call per record would
    spend the saving on overhead."""
    llm = ScreenLLM(cost="0.0004")
    records = [snapshot(f"hh-{n}") for n in range(100)]
    report = LightScoreScreen(llm=llm, batch_size=25).screen(records)

    assert report.batches == 4
    assert report.calls == 4
    assert report.cost < Money("0.05")
    assert len(report.rows) == 100


def test_the_batch_size_is_configuration() -> None:
    llm = ScreenLLM()
    report = LightScoreScreen(llm=llm, batch_size=3).screen([snapshot(f"hh-{n}") for n in range(7)])
    assert report.batches == 3
    assert [len(p.records) for p in llm.payloads] == [3, 3, 1]


# --------------------------------------------------------------------------------------
# The rung: registration, semantics, wiring
# --------------------------------------------------------------------------------------


def test_the_stage_is_reachable_by_its_config_named_entry_point() -> None:
    """Step 2.9 adds the rung with a config edit; this asserts the string it will name."""
    spec = StageSpec(name="light_score", stage_fn_entrypoint="mip_enrichment.stages:light_score")
    module_name, _, attribute = spec.stage_fn_entrypoint.partition(":")
    assert getattr(import_module(module_name), attribute) is light_score


def test_stage_fn_conformance() -> None:
    check_stage_fn_conformance(light_score, stage="light_score")


def test_an_unwired_rung_says_so_rather_than_scoring_nothing() -> None:
    result = light_score(context(snapshot()))
    assert result.status is StageStatus.error
    assert result.detail["reason"] == "light_score_not_configured"


def test_advance_advances_under_either_semantics() -> None:
    for semantics in ("route", "cut"):
        result = light_score(
            context(
                snapshot(),
                semantics=semantics,
                llm=ScreenLLM(verdict="advance"),
                app_config=AppConfig(),
            )
        )
        assert result.status is StageStatus.advanced
        assert result.detail["verdict"] == LightScoreVerdict.advance.value


def test_hold_defers_under_cut_semantics_and_never_cuts() -> None:
    """FR4 is explicit: a low-completeness screen failure defers, it never discards."""
    result = light_score(
        context(
            snapshot(),
            semantics="cut",
            llm=ScreenLLM(verdict="hold", signal=0.05),
            app_config=AppConfig(),
        )
    )
    assert result.status is StageStatus.deferred
    assert result.status is not StageStatus.cut


def test_hold_still_advances_under_route_semantics() -> None:
    """Route-or-cut is config (step 2.9), and this function reads it rather than deciding."""
    result = light_score(
        context(
            snapshot(), semantics="route", llm=ScreenLLM(verdict="hold"), app_config=AppConfig()
        )
    )
    assert result.status is StageStatus.advanced
    assert result.detail["verdict"] == LightScoreVerdict.hold.value


def test_the_feature_rides_in_the_audit_detail() -> None:
    result = light_score(context(snapshot(), llm=ScreenLLM(signal=0.81), app_config=AppConfig()))
    assert result.detail["signal_strength"] == pytest.approx(0.81)
    assert result.detail["families_of_interest"] == ["capacity"]
    assert result.detail["factors"] == 2
    assert result.detail["prompt_version"] == "light-score-v1"


def test_the_llm_may_arrive_on_the_stage_settings_instead() -> None:
    llm = ScreenLLM()
    result = light_score(context(snapshot(), llm=llm, app_config=AppConfig()))
    assert result.status is StageStatus.advanced
    assert llm.payloads


def test_nothing_here_names_a_model() -> None:
    """The Ollama lane is a one-line config swap (Tech §1 hardware note), which is only
    true while the model id lives in config and nowhere else."""
    import mip_enrichment.light_score as module

    source = open(module.__file__, encoding="utf-8").read()
    for vendor in ("anthropic/", "google/", "openai/", "x-ai/", "ollama/"):
        assert vendor not in source
