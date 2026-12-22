"""Production bridge coverage for #619's truthful fallback and hold delivery paths."""

from __future__ import annotations

from datetime import UTC, date, datetime
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import Literal

import pytest

from mip_contracts.config import (
    AppConfig,
    ReviewPolicy,
    ReviewPolicyConfig,
    RoutingEntry,
    RoutingTable,
)
from mip_contracts.enums import IdentityStatus, RenderKind, RenderStatus, SentenceKind, TaskKind
from mip_contracts.ids import HouseholdId
from mip_contracts.ingest import DateRange
from mip_contracts.notes import (
    NoteLifecycle,
    NoteQualificationState,
    NoteSubject,
    NoteSubjectKind,
)
from mip_contracts.render import FACTUAL_FALLBACK_NOTICE, RenderDoc, RenderLine, RenderSection
from mip_contracts.render_review import ReviewDepth, ReviewVerdictRecord
from mip_contracts.stages import StageConfig, StageContext
from mip_contracts.testing import (
    GOLDEN_RESEARCH_RUNS,
    GOLDEN_SNAPSHOTS,
    FakeLLMService,
    InMemoryStore,
)
from mip_gates import RenderContext, ReviewGates, review_status_for
from mip_orchestrator.bridges import (
    SETTING_CONFIG,
    SETTING_LLM,
    SETTING_OUT_DIR,
    SETTING_STORE,
    RenderOutcome,
    _ContextualGate,
    dossier_stage,
    render_digest,
    render_dossier,
)
from mip_orchestrator.cli import pipeline

HOUSEHOLD = GOLDEN_SNAPSHOTS["researched_thin"].household_id
GROUNDED_PROSE = {
    "sentences": [
        {
            "text": "The household holds a confirmed second home in the region.",
            "slot_names": ["second_home_owner"],
        }
    ]
}


def _config(*, fallback: Literal["factual", "hold"] = "factual") -> AppConfig:
    return AppConfig(
        dossier_prose_enabled=True,
        adversarial_render_review_enabled=True,
        routing=RoutingTable(
            entries=(
                RoutingEntry(task=TaskKind.dossier_prose, chain=["anthropic/producer"]),
                RoutingEntry(task=TaskKind.render_review, chain=["openai/reviewer"]),
            )
        ),
        review=ReviewPolicyConfig(
            policies=(
                ReviewPolicy(task=TaskKind.research_review, independence="separate_model"),
                ReviewPolicy(
                    task=TaskKind.render_review,
                    independence="separate_model",
                    fallback=fallback,
                ),
            )
        ),
    )


def _store() -> InMemoryStore:
    store = InMemoryStore()
    store.seed_from_snapshot(GOLDEN_SNAPSHOTS["researched_thin"])
    store.persist(GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record)
    return store


def _outage_llm() -> FakeLLMService:
    return FakeLLMService(
        responses={TaskKind.dossier_prose: GROUNDED_PROSE},
        unavailable_tasks={TaskKind.render_review},
    )


def test_dossier_outage_delivers_only_the_reader_labelled_factual_projection(
    tmp_path: Path,
) -> None:
    store = _store()
    snapshot = store.snapshot(HOUSEHOLD)

    outcome = render_dossier(
        HOUSEHOLD,
        snapshot,
        store=store,
        config=_config(),
        llm=_outage_llm(),
        out_dir=tmp_path,
    )

    assert outcome.passed
    assert outcome.depth is ReviewDepth.factual_fallback
    assert outcome.fallback_render_id == outcome.render_id
    assert outcome.held_reason is None
    assert outcome.states == (
        "draft",
        "review_pending",
        "review_held",
        "draft",
        "review_pending",
        "review_passed_fallback",
        "delivered",
    )
    rows = list(store.renders.items())
    assert len(rows) == 2
    original_id = next(
        render_id for render_id, (_doc, status) in rows if status is RenderStatus.review_held
    )
    assert store.review_verdict(original_id).held_reason == "projected_to_factual_fallback"
    projected = store.render_doc(outcome.render_id)
    assert store.review_verdict(outcome.render_id).depth is ReviewDepth.factual_fallback
    assert projected.review_status == review_status_for(store.review_verdict(outcome.render_id))
    assert projected.review_status.state == "factual_fallback"
    assert projected.review_status.notice == FACTUAL_FALLBACK_NOTICE
    assert all(section.name != "short_version" for section in projected.sections)
    assert all(
        sentence.kind is not SentenceKind.claim
        for section in projected.sections
        for sentence in section.sentences
    )
    rendered = Path(outcome.path).read_text()
    assert rendered.count(FACTUAL_FALLBACK_NOTICE) == 1


def test_dossier_stage_advances_a_factual_fallback_and_reports_its_depth(
    tmp_path: Path,
) -> None:
    store = _store()
    snapshot = store.snapshot(HOUSEHOLD)
    result = dossier_stage(
        StageContext(
            record=snapshot,
            stage="dossier",
            budget=None,
            config=StageConfig(
                name="dossier",
                settings={
                    SETTING_STORE: store,
                    SETTING_OUT_DIR: tmp_path,
                    SETTING_CONFIG: _config(),
                    SETTING_LLM: _outage_llm(),
                },
            ),
        )
    )

    assert result.status.value == "advanced"
    assert result.detail["review_depth"] == "factual_fallback"
    assert result.detail["fallback_render_id"] == result.detail["render_id"]


def test_digest_outage_is_held_even_when_the_dossier_policy_requests_factual_fallback(
    tmp_path: Path,
) -> None:
    store = InMemoryStore()
    outcome = render_digest(
        DateRange(start=date(2026, 9, 1), end=date(2026, 9, 8)),
        store=store,
        config=_config(),
        llm=_outage_llm(),
        out_dir=tmp_path,
    )

    assert not outcome.passed
    assert outcome.depth is ReviewDepth.held
    assert outcome.held_reason == "outage"
    assert outcome.states == ("draft", "review_pending", "review_held")
    assert store.render_status(outcome.render_id) is RenderStatus.review_held
    assert store.review_verdict(outcome.render_id).depth is ReviewDepth.held
    assert list(tmp_path.iterdir()) == []


def test_dossier_cli_reports_the_factual_fallback_depth(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = _store()
    composition = SimpleNamespace(store=store)
    monkeypatch.setattr(pipeline, "build", lambda **_kwargs: composition)
    monkeypatch.setattr(
        pipeline,
        "_render",
        lambda *_args, **_kwargs: RenderOutcome(
            household=HOUSEHOLD,
            render_id="render-fallback",
            passed=True,
            reasons=(),
            path=str(tmp_path / "fallback.md"),
            states=("draft", "review_pending", "review_passed_fallback", "delivered"),
            depth=ReviewDepth.factual_fallback,
            fallback_render_id="render-fallback",
        ),
    )
    out = StringIO()

    code = pipeline.cmd_dossier(
        SimpleNamespace(config="config.yaml", household=str(HOUSEHOLD), rescore=False, send=False),
        out,
    )

    assert code == 0
    assert "review: factual_fallback" in out.getvalue()


def test_digest_cli_reports_a_hold_and_that_nothing_was_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    composition = SimpleNamespace(
        store=InMemoryStore(),
        config=_config(),
        llm=_outage_llm(),
        paths=SimpleNamespace(out_dir=Path("unused")),
        runtime=SimpleNamespace(stage_settings={}),
    )
    monkeypatch.setattr(pipeline, "build", lambda **_kwargs: composition)
    monkeypatch.setattr(
        pipeline,
        "render_digest",
        lambda *_args, **_kwargs: RenderOutcome(
            household=HouseholdId("digest"),
            render_id="render-held",
            passed=False,
            reasons=(),
            path=None,
            states=("draft", "review_pending", "review_held"),
            depth=ReviewDepth.held,
            held_reason="outage",
        ),
    )
    out = StringIO()

    code = pipeline.cmd_digest(SimpleNamespace(config="config.yaml", send=False), out)

    assert code == 1
    assert "review: held — outage" in out.getvalue()
    assert "nothing was written" in out.getvalue()


def test_review_status_for_never_labels_a_held_verdict_as_reader_reviewed() -> None:
    held = ReviewVerdictRecord(
        depth=ReviewDepth.held,
        policy_key="render_review:separate_model",
        policy_version="619-s1",
        reviewer_class="deterministic",
        held_reason="outage",
        recorded_at=datetime(2026, 9, 10, tzinfo=UTC),
    )

    with pytest.raises(ValueError, match="no reader-visible review status"):
        review_status_for(held)


@pytest.mark.parametrize(
    ("depth", "reviewer_class", "notice"),
    [
        (ReviewDepth.full, "remote_model", None),
        (ReviewDepth.alternate, "local_model", None),
        (ReviewDepth.factual_fallback, "deterministic", FACTUAL_FALLBACK_NOTICE),
    ],
)
def test_review_status_for_preserves_the_persisted_reader_truth(
    depth: ReviewDepth, reviewer_class: str, notice: str | None
) -> None:
    record = ReviewVerdictRecord(
        depth=depth,
        policy_key="render_review:separate_model",
        policy_version="619-s1",
        reviewer_class=reviewer_class,
        fallback_packet_checksum="a" * 64 if depth is ReviewDepth.factual_fallback else None,
        projection_checksum="b" * 64 if depth is ReviewDepth.factual_fallback else None,
        recorded_at=datetime(2026, 9, 10, tzinfo=UTC),
    )

    status = review_status_for(record)

    assert status.state == depth.value
    assert status.reviewer_class == reviewer_class
    assert status.notice == notice


def test_note_briefing_survives_fallback_only_with_the_fresh_projector_receipt() -> None:
    household = HouseholdId("hh-note-fallback")
    store = InMemoryStore()
    store.create_household(household, "Note fallback")
    note_checksum = "a" * 64
    subject = NoteSubject(
        kind=NoteSubjectKind.household,
        household_id=household,
        effective_owner_version=1,
    )
    receipt = SimpleNamespace(
        content_checksum="b" * 64,
        candidate=SimpleNamespace(subject=subject, underlying_event_key="note-event"),
        note_source_checksum=note_checksum,
        receipt_id=f"note-measurement-{'c' * 64}",
    )
    qualified_item = SimpleNamespace(
        note=SimpleNamespace(
            subject=subject,
            source=SimpleNamespace(raw_statement_checksum=note_checksum),
        ),
        effective_lifecycle=NoteLifecycle.active,
        qualification=SimpleNamespace(
            state=NoteQualificationState.qualified,
            measurement_ref=receipt.content_checksum,
        ),
    )

    class ReceiptReader:
        def note_measurement_receipt_by_ref(self, checksum: str):
            return receipt if checksum == receipt.content_checksum else None

    class Projector:
        receipt_reader = ReceiptReader()

        def qualify_note_context(self, _context):
            return SimpleNamespace(notes=(qualified_item,))

    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=household,
        sections=[
            RenderSection(
                name="supporting_evidence:staff_note",
                rows=[
                    RenderLine(
                        slot="staff_note",
                        state_glyph="»",
                        text="verified: Quiet table near the window.",
                        source_url=f"vault://note-source/{note_checksum}",
                        source_date="2026-09-10",
                        source_event_id="note-event",
                        provenance="staff_note",
                        non_scoring_evidence=True,
                    )
                ],
            )
        ],
    )
    render_id = store.create_draft(doc)
    persisted = store.render_doc(render_id)

    def review(projector):
        gates = ReviewGates(
            _outage_llm(),
            config=_config(),
            reviewer_routes={TaskKind.render_review: ("openai/reviewer",)},
        )
        contextual = _ContextualGate(
            gates,
            RenderContext(identity_status=IdentityStatus.CONFIRMED, slots={}, facts={}),
            store,
            note_qualification_projector=projector,
        )
        verdict = contextual.review_render(persisted)
        return verdict, gates.last_render_review.packet

    qualified, packet = review(Projector())
    unqualified, excluded_packet = review(None)

    assert qualified.depth is ReviewDepth.factual_fallback
    assert [fact.text for fact in packet.facts] == ["Quiet table near the window."]
    assert packet.facts[0].note_qualification_ref == receipt.receipt_id
    assert unqualified.depth is ReviewDepth.held
    assert excluded_packet is not None
    assert excluded_packet.facts == ()
    assert excluded_packet.excluded[0].reason_code == "note_unqualified"
