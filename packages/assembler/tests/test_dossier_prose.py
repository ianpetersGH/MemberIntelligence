"""Tests for dossier_prose and short_version section (Phase 3 step 3.1)."""

from __future__ import annotations

from typing import Any

from mip_assembler import assemble_dossier, render_markdown, review_dossier
from mip_assembler.grounding import check_grounding
from mip_assembler.prose_prompt import render_prose_prompt
from mip_contracts.config import AppConfig
from mip_contracts.dossier_prose import (
    DossierProseOutput,
    DossierProseRequest,
    ProseSentence,
    ResolvedSlotRow,
)
from mip_contracts.enums import RenderKind, SentenceKind, SlotState, TaskKind
from mip_contracts.render import GroundedSentence, RenderDoc, RenderSection, SlotRef
from mip_contracts.testing.fakes import FakeGates, FakeLLMService
from mip_contracts.testing.golden import CONFIRMED_RUN, HH_JORDAN

#: Prose on implies the render gate on (MVP §6); contracts refuses any other pairing.
PROSE_ON = AppConfig(dossier_prose_enabled=True, adversarial_render_review_enabled=True)


def resolved_slot_name(store: Any) -> str:
    """A slot this fixture household has actually resolved — the only kind prose may
    assert on."""
    snapshot = store.snapshot(HH_JORDAN)
    return next(
        s.slot_name for s in snapshot.slots if s.applicable and s.state is not SlotState.UNKNOWN
    )


def test_dossier_prose_enabled_renders_short_version_first(confirmed_store: Any) -> None:
    """When AppConfig.dossier_prose_enabled is True, short_version renders first in markdown
    after header."""
    store = confirmed_store
    llm = FakeLLMService()
    llm.register(
        TaskKind.dossier_prose,
        lambda req: DossierProseOutput(
            sentences=[
                ProseSentence(
                    text="A capacity indicator is confirmed on file.",
                    slot_names=[resolved_slot_name(store)],
                )
            ]
        ),
    )
    doc = assemble_dossier(HH_JORDAN, store=store, llm=llm, config=PROSE_ON)

    assert any(s.name == "short_version" for s in doc.sections)
    assert doc.sections[2].name == "short_version"
    md = render_markdown(doc)
    assert "## The short version" in md
    header_idx = md.index("# ")
    coverage_idx = md.index("## Picture completeness")
    short_version_idx = md.index("## The short version")
    evidence_idx = md.index("## Evidence")
    assert header_idx < coverage_idx < short_version_idx < evidence_idx


def test_dossier_prose_disabled_by_default_omits_short_version(confirmed_store: Any) -> None:
    """When AppConfig.dossier_prose_enabled is False (MVP default), short_version is absent."""
    store = confirmed_store
    llm = FakeLLMService()
    config = AppConfig()  # default is False
    doc = assemble_dossier(HH_JORDAN, store=store, llm=llm, config=config)

    assert not any(s.name == "short_version" for s in doc.sections)
    md = render_markdown(doc)
    assert "## The short version" not in md
    assert llm.calls == []


def test_prose_failure_falls_back_to_slot_dump_and_still_requires_render_review(
    confirmed_store: Any,
) -> None:
    """Prose failure (error/exception) retries once, then renders without the short_version
    section and does not block dossier delivery of the slot-dump form."""
    store = confirmed_store
    llm = FakeLLMService()
    calls = 0

    def failing_handler(req: Any) -> Any:
        nonlocal calls
        calls += 1
        raise RuntimeError("LLM temporarily unavailable")

    llm.register(TaskKind.dossier_prose, failing_handler)
    config = AppConfig(
        dossier_prose_enabled=True,
        adversarial_render_review_enabled=True,
    )
    doc = assemble_dossier(HH_JORDAN, store=store, llm=llm, config=config)

    assert calls == 2  # one attempt + one retry
    assert not any(s.name == "short_version" for s in doc.sections)
    md = render_markdown(doc)
    assert "## Evidence" in md
    assert "## The short version" not in md
    gates = FakeGates()
    verdict = review_dossier(doc, store=store, gates=gates)
    assert verdict.passed
    assert gates.render_reviews == [doc]


def test_empty_research_narrative_emits_no_quoted_narrative_section(
    confirmed_store: Any,
) -> None:
    run = CONFIRMED_RUN.record.model_copy(update={"narrative": ""})

    doc = assemble_dossier(HH_JORDAN, store=confirmed_store, runs=[run])

    assert not any(section.name == "research_narrative" for section in doc.sections)
    assert "## Quoted research narrative" not in render_markdown(doc)


def test_seeded_hallucination_fixture_fails_code_grounding_check(confirmed_store: Any) -> None:
    """Golden test: a seeded ``RenderDoc`` whose prose contains one ungrounded claim ("He is
    a keen sailor" with no slot or quote behind it) fails ``check_grounding`` with reason
    ``sentence_ungrounded``."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)

    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=HH_JORDAN,
        title="Dossier for HH_JORDAN",
        sections=[
            RenderSection(
                name="short_version",
                sentences=[
                    GroundedSentence(
                        text="He is a keen sailor.",
                        kind=SentenceKind.claim,
                        slot_refs=[SlotRef(household=HH_JORDAN, slot="keen_sailor")],
                    )
                ],
            )
        ],
    )

    reasons = check_grounding(doc, snapshot)
    assert [r.code for r in reasons] == ["sentence_ungrounded"]
    assert "missing or unresolved" in reasons[0].detail


# --------------------------------------------------------------------------------------
# The same hallucination, on the path a model actually takes (F7.6)
# --------------------------------------------------------------------------------------


def prose_saying(*sentences: ProseSentence) -> FakeLLMService:
    llm = FakeLLMService()
    llm.register(TaskKind.dossier_prose, lambda _req: DossierProseOutput(sentences=list(sentences)))
    return llm


def test_a_sentence_the_model_grounds_on_nothing_never_reaches_a_document(
    confirmed_store: Any,
) -> None:
    """The gate above only fires if the ungrounded sentence is *built* as a claim sentence.

    A producer that quietly reclassified it — declarative text filed as metadata, say —
    would not remove the hallucination, it would remove the check, and every layer
    downstream would report a clean render. So the rule is asserted where the model's output
    is turned into document elements: a sentence naming no slot is a prose failure, and the
    dossier degrades to its Phase-2 slot-dump form rather than carrying it.
    """
    llm = prose_saying(ProseSentence(text="He is a keen sailor.", slot_names=[]))
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store, llm=llm, config=PROSE_ON)

    assert not any(s.name == "short_version" for s in doc.sections)
    assert "keen sailor" not in render_markdown(doc)
    every_sentence = [s for section in doc.sections for s in section.sentences]
    assert all("sailor" not in sentence.text for sentence in every_sentence), (
        "the hallucination must not survive under any sentence kind"
    )


def test_a_sentence_citing_a_slot_the_household_does_not_hold_is_a_prose_failure(
    confirmed_store: Any,
) -> None:
    """The subtler form: the model names a slot, and the slot is not one this household has
    resolved. Grounding means backed, not merely annotated."""
    llm = prose_saying(
        ProseSentence(text="He is a keen sailor.", slot_names=["sailing_club_membership"])
    )
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store, llm=llm, config=PROSE_ON)

    assert not any(s.name == "short_version" for s in doc.sections)
    assert "keen sailor" not in render_markdown(doc)


def test_an_open_slot_may_be_mentioned_by_the_gap_block_never_asserted_by_the_prose(
    confirmed_store: Any,
) -> None:
    """F7.6's second clause. An UNKNOWN slot is exactly what the prose must not fill."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    unknown = next(s for s in snapshot.slots if s.applicable and s.state is SlotState.UNKNOWN)

    llm = prose_saying(
        ProseSentence(text="The household gives generously.", slot_names=[unknown.slot_name])
    )
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store, llm=llm, config=PROSE_ON)

    assert not any(s.name == "short_version" for s in doc.sections)


def test_grounded_short_version_uses_only_resolved_slots_after_degradation(
    confirmed_store: Any,
) -> None:
    """The other side of the rail: prose that grounds is prose that ships, and its refs
    survive onto the section because the review payload needs them."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    resolved = next(s for s in snapshot.slots if s.applicable and s.state is not SlotState.UNKNOWN)

    llm = prose_saying(
        ProseSentence(text="A capacity indicator is on file.", slot_names=[resolved.slot_name])
    )
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store, llm=llm, config=PROSE_ON)

    section = next(s for s in doc.sections if s.name == "short_version")
    assert [s.kind for s in section.sentences] == [SentenceKind.claim]
    assert [r.slot for r in section.sentences[0].slot_refs] == [resolved.slot_name]
    assert not check_grounding(doc, snapshot)


# --------------------------------------------------------------------------------------
# The prompt (Architecture B.3: llm owns no prompt content)
# --------------------------------------------------------------------------------------


def test_the_prose_call_carries_a_prompt(confirmed_store: Any) -> None:
    """Without one the real service raises ``NotInMVP`` — which the caller catches as a
    prose failure, so a producer that forgets its prompt degrades to the Phase-2 dossier
    silently and every fake-backed test still passes. That is how this shipped."""
    store = confirmed_store
    llm = prose_saying(
        ProseSentence(
            text="A capacity indicator is on file.", slot_names=[resolved_slot_name(store)]
        )
    )
    assemble_dossier(HH_JORDAN, store=store, llm=llm, config=PROSE_ON)

    assert llm.prompts, "the prose call recorded no prompt at all"
    prompt = llm.prompts[0]
    assert prompt is not None, "llm.complete(dossier_prose) was called without a prompt"
    assert prompt.system and prompt.user
    assert prompt.version


def test_the_prose_prompt_states_the_grounding_rule_and_the_two_content_rails() -> None:
    """The model is told the same rules the gate will enforce. It does not make the rules
    true — the grounding walk does that — it stops a call being spent on output that will
    be thrown away."""
    request = DossierProseRequest(
        household=HH_JORDAN,
        resolved_slots=[ResolvedSlotRow(name="capacity_band", state=SlotState.CONFIRMED)],
    )
    prompt = render_prose_prompt(request)

    lowered = prompt.system.lower()
    assert "slot_names" in prompt.system
    assert "no slot behind it is not permitted" in lowered
    assert "never filled" in lowered
    assert "state a contact point only as it appears" in lowered
    assert "never add one" in lowered
    assert "recommend a sales action" in lowered
    assert "capacity_band" in prompt.user


def test_the_prose_prompt_shows_the_model_only_resolved_slots(confirmed_store: Any) -> None:
    """F7.6's other half: an open slot is not material the prose may write from, so it is
    not in the prompt at all."""
    snapshot = confirmed_store.snapshot(HH_JORDAN)
    unknown = next(s for s in snapshot.slots if s.applicable and s.state is SlotState.UNKNOWN)

    llm = prose_saying()
    assemble_dossier(HH_JORDAN, store=confirmed_store, llm=llm, config=PROSE_ON)

    assert unknown.slot_name not in llm.prompts[0].user
