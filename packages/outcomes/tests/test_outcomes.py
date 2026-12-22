"""Phase 4.6 outcomes, correction, dial, and backlog acceptance tests."""

from __future__ import annotations

import os
import subprocess
from datetime import UTC, date, datetime

import pytest

from mip_assembler import assemble_dossier, render_markdown
from mip_contracts.config import AppConfig, OutcomesConfig
from mip_contracts.domain import NewFact
from mip_contracts.enums import (
    DialName,
    Disposition,
    RenderKind,
    RenderStatus,
    ResolvedBy,
    ReviewState,
    SlotState,
    SourceKind,
)
from mip_contracts.errors import NotInMVP
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.outcomes import Correction
from mip_contracts.render import RenderDoc, RenderLine, RenderSection
from mip_contracts.testing import InMemoryStore
from mip_contracts.testing.golden import GOLDEN_RESEARCH_RUNS
from mip_outcomes import (
    apply_correction,
    check_thresholds,
    rejection_report,
    subscribed_households,
    sync_outcomes,
)


def _delivered(store: InMemoryStore, doc: RenderDoc) -> RenderId:
    render_id = store.create_draft(doc)
    store.transition(render_id, RenderStatus.review_pending, "assembler")
    store.transition(render_id, RenderStatus.review_passed, "gates")
    store.transition(render_id, RenderStatus.delivered, "delivery")
    return render_id


def test_a_delivered_digest_appearance_subscribes_the_household() -> None:
    store = InMemoryStore()
    household = HouseholdId("hh-subscriber")
    store.create_household(household, "Subscriber")
    render_id = _delivered(store, RenderDoc(kind=RenderKind.digest))
    store.record_appearance(household, render_id, datetime.now(tz=UTC))
    assert subscribed_households(store) == [household]


def test_a_corrected_claim_supersedes_the_fact_resets_the_slot_and_the_next_dossier_omits_it() -> (
    None
):
    store = InMemoryStore()
    base = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record
    household = base.household_id
    claim = base.claims[1].model_copy(update={"mapped_slot": "capacity_band"})
    run = base.model_copy(update={"claims": [claim], "claims_returned": 1, "claims_mapped": 1})
    store.create_household(household, "Correctable Household")
    store.persist(run)
    fact_id = store.append(
        NewFact(
            household_id=household,
            category="capacity_band",
            body={"claim": "Incorrect capacity signal"},
            source_kind=SourceKind.llm_research,
            source_url=claim.source_url,
            source_date=date(2023, 1, 1),
            research_run_id=run.run_id,
            created_by="research",
        )
    )
    store.resolve(household, "capacity_band", SlotState.CONFIRMED, fact_id, ResolvedBy.research)
    before = render_markdown(assemble_dossier(household, store=store, runs=[run]))
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier, household=household))
    apply_correction(
        Correction(
            render_id=render_id,
            disposition=Disposition.corrected,
            claim_ref=claim.claim_id,
            note="source matched the wrong person",
        ),
        store=store,
    )
    after = render_markdown(assemble_dossier(household, store=store, runs=[run]))
    assert "Incorrect capacity signal" in before
    assert "Incorrect capacity signal" not in after
    assert store.snapshot(household).slot("capacity_band").state is SlotState.UNKNOWN
    assert store.facts[fact_id].valid_to is not None


def test_actioned_and_dismissed_transition_the_render_and_write_outreach_log() -> None:
    store = InMemoryStore()
    for disposition in (Disposition.actioned, Disposition.dismissed):
        render_id = _delivered(store, RenderDoc(kind=RenderKind.digest))
        correction = Correction(render_id=render_id, disposition=disposition, note="weekly review")
        apply_correction(correction, store=store)
        assert store.render_status(render_id).value == disposition.value
        assert store.outreach_for(render_id)[0].disposition is disposition


def _thin_digest(store: InMemoryStore, rows: int) -> None:
    doc = RenderDoc(
        kind=RenderKind.digest,
        sections=[
            RenderSection(
                name="net_new",
                rows=[
                    RenderLine(slot="candidate", state_glyph="+", text=f"row {index}")
                    for index in range(rows)
                ],
            )
        ],
    )
    _delivered(store, doc)


@pytest.mark.parametrize(
    ("row_counts", "starting_bar", "expected"),
    [
        ([1, 1], None, 0.15),
        ([1, 2], None, 0.20),
        ([1, 1], 0.15, 0.15),
    ],
    ids=["thin", "healthy", "already-at-floor"],
)
def test_the_threshold_check_lowers_the_bar_one_notch_and_never_below_the_floor(
    row_counts: list[int], starting_bar: float | None, expected: float
) -> None:
    store = InMemoryStore()
    for count in row_counts:
        _thin_digest(store, count)
    if starting_bar is not None:
        store.set(DialName.surfacing_bar.value, starting_bar, "fixture starting point")
    config = AppConfig(
        outcomes=OutcomesConfig(
            thin_weeks_window=2,
            thin_row_floor=2,
            surfacing_bar_notch=0.10,
            surfacing_bar_min=0.15,
        )
    )
    check_thresholds(store=store, config=config)
    row = store.get("surfacing_bar")
    effective = row.value if row is not None else config.dials.defaults[DialName.surfacing_bar]
    assert effective == pytest.approx(expected)
    check_thresholds(store=store, config=config)
    row = store.get("surfacing_bar")
    effective = row.value if row is not None else config.dials.defaults[DialName.surfacing_bar]
    assert effective == pytest.approx(expected)


def test_the_threshold_check_never_raises_the_bar() -> None:
    store = InMemoryStore()
    store.set(DialName.surfacing_bar.value, 0.10, "operator set")
    _thin_digest(store, 5)
    _thin_digest(store, 5)
    check_thresholds(
        store=store,
        config=AppConfig(outcomes=OutcomesConfig(thin_weeks_window=2, thin_row_floor=2)),
    )
    assert store.get("surfacing_bar").value == 0.10  # type: ignore[union-attr]


def test_rejection_report_groups_by_reason_with_refs() -> None:
    store = InMemoryStore()
    run = GOLDEN_RESEARCH_RUNS["confirmed_substantial"].record.model_copy(
        update={
            "run_id": "run-rejected-outcomes",
            "cache_key": "outcomes-rejected-key",
            "review_state": ReviewState.rejected,
            "review_reasons": ["sentence_ungrounded: line 1", "sentence_ungrounded: line 2"],
            "completed_at": datetime.now(tz=UTC),
        }
    )
    store.persist(run)
    render_id = store.create_draft(RenderDoc(kind=RenderKind.dossier))
    store.record_render_rejection(render_id, ["sentence_ungrounded: line 3"])
    group = rejection_report(store=store)[0]
    assert group.reason == "sentence_ungrounded"
    assert group.count == 3
    assert f"research:{run.run_id}" in group.refs
    assert f"render:{render_id}" in group.refs


def test_crm_sync_remains_an_explicit_stub() -> None:
    with pytest.raises(NotInMVP):
        sync_outcomes()


@pytest.mark.postgres
@pytest.mark.skipif(
    not os.environ.get("MIP_PG_DSN"),
    reason="needs the isolated Postgres integration database",
)
def test_dial_writes_carry_a_reason_and_survive_a_process_boundary() -> None:
    env = dict(os.environ)
    set_result = subprocess.run(
        ["uv", "run", "mip", "dial", "set", "surfacing_bar", "0.17", "--reason", "process test"],
        cwd=os.getcwd(),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert set_result.returncode == 0, set_result.stderr + set_result.stdout
    get_result = subprocess.run(
        ["uv", "run", "mip", "dial", "get", "surfacing_bar"],
        cwd=os.getcwd(),
        env=env,
        text=True,
        capture_output=True,
        check=False,
    )
    assert get_result.returncode == 0, get_result.stderr + get_result.stdout
    assert "0.17" in get_result.stdout
    assert "process test" in get_result.stdout
