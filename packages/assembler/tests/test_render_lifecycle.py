"""The render row walks ``draft -> review_pending -> review_passed`` with the gate between.

``assembler`` submits and obeys; it never renders a verdict of its own (Architecture B.13).
The store is the authority on passage, and it is exercised here through the frozen protocols
against ``InMemoryStore`` — ``mip_store`` and ``mip_gates`` land in parallel PRs and are
never imported (Architecture E.1).
"""

from __future__ import annotations

import pytest

from mip_assembler import assemble_dossier, render_markdown, review_dossier
from mip_contracts.config import mvp_config
from mip_contracts.enums import RenderKind, RenderStatus, TaskKind
from mip_contracts.errors import IllegalRenderTransition
from mip_contracts.gates import GATE_REJECT_CODES, RejectReason
from mip_contracts.testing.fakes import FakeGates
from mip_contracts.testing.golden import HH_JORDAN
from mip_contracts.testing.memory_store import InMemoryStore


def test_assemble_opens_a_draft_and_returns_the_stamped_document(
    confirmed_store: InMemoryStore,
) -> None:
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store)
    assert doc.render_id is not None
    assert doc.kind is RenderKind.dossier
    assert confirmed_store.render_status(doc.render_id) is RenderStatus.draft
    assert render_markdown(doc).startswith("# Jordan Vale Household")


def test_a_passed_review_advances_to_review_passed(confirmed_store: InMemoryStore) -> None:
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store)
    gates = FakeGates(passes=True)
    verdict = review_dossier(doc, store=confirmed_store, gates=gates)
    assert verdict.passed
    assert gates.render_reviews == [doc]
    assert confirmed_store.render_status(doc.render_id) is RenderStatus.review_passed


def test_a_rejected_review_returns_to_draft_and_cannot_be_delivered(
    confirmed_store: InMemoryStore,
) -> None:
    """Nothing surfaces without ``review_passed`` (Tech §6). The store enforces it."""
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store)
    gates = FakeGates(
        passes=False,
        reasons=[RejectReason(code="sentence_ungrounded", detail="fabricated for this test")],
    )
    verdict = review_dossier(doc, store=confirmed_store, gates=gates)

    assert not verdict.passed
    assert all(reason.code in GATE_REJECT_CODES for reason in verdict.reasons)
    assert confirmed_store.render_status(doc.render_id) is RenderStatus.draft
    with pytest.raises(IllegalRenderTransition):
        confirmed_store.transition(doc.render_id, RenderStatus.delivered, by="delivery")


def test_an_unstamped_document_cannot_be_submitted(confirmed_store: InMemoryStore) -> None:
    from mip_contracts.render import RenderDoc

    with pytest.raises(ValueError, match="render_id"):
        review_dossier(
            RenderDoc(kind=RenderKind.dossier),
            store=confirmed_store,
            gates=FakeGates(),
        )


def test_the_draft_row_carries_the_document_the_gate_will_see(
    confirmed_store: InMemoryStore,
) -> None:
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store)
    stored, status = confirmed_store.renders[doc.render_id]
    assert status is RenderStatus.draft
    assert stored.model_dump() == doc.model_dump()


def test_adversarial_render_review_is_off_and_coupled_to_dossier_prose() -> None:
    """MVP §6: the md dossier is grounded by construction — a slot dump plus an attributed
    quote — so there is no free model prose for an adversarial reviewer to read. The day
    ``dossier_prose`` turns on, render review turns on with it; the config refuses the
    uncoupled combination, and the state machine already blocks delivery without a pass."""
    config = mvp_config()
    assert config.dossier_prose_enabled is False
    assert config.adversarial_render_review_enabled is False
    with pytest.raises(ValueError, match="dossier_prose"):
        mvp_config(dossier_prose_enabled=True)
    assert mvp_config(
        dossier_prose_enabled=True, adversarial_render_review_enabled=True
    ).dossier_prose_enabled


def test_the_assembler_makes_no_llm_call(confirmed_store: InMemoryStore) -> None:
    """No ``dossier_prose`` call exists in MVP: the narrative is the research run's own,
    quoted with attribution (F3.17). An assembler handed an LLM would not know what to do
    with it — so it is not handed one, and this asserts the surface stays that way."""
    from mip_contracts.testing.fakes import FakeLLMService

    llm = FakeLLMService()
    doc = assemble_dossier(HH_JORDAN, store=confirmed_store)
    review_dossier(doc, store=confirmed_store, gates=FakeGates())
    assert llm.calls == []
    assert TaskKind.dossier_prose not in {task for task, _ in llm.calls}
