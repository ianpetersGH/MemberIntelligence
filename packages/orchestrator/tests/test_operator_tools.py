"""``mip rereview`` and ``mip dossier`` — the tools live use earned (Phase 2 §3 step 2.10).

Both are recovery tools, and both are tested through the operator's own surface rather than
through their helpers, because what step 2.10 promises is a *command* an operator can run
against a store that already holds the answer:

* ``mip rereview <run-id>`` recovers a run whose rejection no longer reproduces, for $0 and
  with no model call — the Phil Thornbury case (see :mod:`fixture_runs`);
* ``mip dossier <household-id>`` re-renders from current slots without re-researching, and
  its render row walks ``draft → review_pending → review_passed → delivered`` exactly as the
  ladder's rung does, because it *is* the ladder's rung.
"""

from __future__ import annotations

import io
import textwrap
from pathlib import Path
from types import SimpleNamespace

import fixture_gates
import fixture_llm
import fixture_runs
import fixture_store
import fixture_transport
import pytest

from mip_contracts.config import (
    AppConfig,
    ReviewPolicy,
    ReviewPolicyConfig,
    RoutingEntry,
    RoutingTable,
)
from mip_contracts.domain import NewFact, ScoreRow
from mip_contracts.enums import (
    ClaimCategory,
    Quadrant,
    RenderStatus,
    ResolvedBy,
    ReviewState,
    SlotState,
    SourceKind,
    TaskKind,
    Tier,
)
from mip_contracts.gates import RejectReason
from mip_contracts.ids import HouseholdId, ModelRef
from mip_gates.assertions import check_research_run
from mip_orchestrator.bridges import reviewer_conflict
from mip_orchestrator.cli import main

SEED_YAML = textwrap.dedent(
    """
    person:
      name: "Phil Thornbury"
      municipality: "Alderbrook, NY"
      age_band: "50s"
      occupation_hint: "private equity"
    kind: candidate
    facts:
      - slot: second_home_owner
        state: CONFIRMED
        note: "Mina mentioned the Alderbrook house"
        confidence: 0.7
    """
).strip()

CONFIG = """
runtime:
  store: "fixture_store:shared_store"
"""

#: A build that *has* a reviewer, so ``--full`` has something to re-run. The routing table
#: is the AppConfig half; the ``llm:`` block is what makes ``composition.llm`` real.
FULL_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  llm: "fixture_llm:service"
  llm_config_builder: "fixture_llm:build_config"
routing:
  entries:
    - task: research_r2
      chain: ["google/gemini-2.5-pro"]
    - task: research_review
      chain: ["{reviewer}"]
# Keep this fixture's panel roster synthetic: this test isolates the persisted-run
# self-grading guard, while the Phase 4.4 config-load tests cover panel-role overlap.
panel:
  members: ["fixture/panel-a", "fixture/panel-b"]
  synthesis_model: "fixture/panel-synthesis"
llm:
  routing: []
"""

#: Prose on, and therefore the render gate on with it (MVP §6). Both task kinds are routed,
#: which the config loader now requires before it will let prose be enabled at all.
PROSE_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  llm: "fixture_llm:service"
  llm_config_builder: "fixture_llm:build_config"
dossier_prose_enabled: true
adversarial_render_review_enabled: true
routing:
  entries:
    - task: research_r2
      chain: ["google/gemini-2.5-pro"]
    - task: research_review
      chain: ["x-ai/grok-4.3"]
    - task: dossier_prose
      chain: ["anthropic/claude-sonnet-5"]
    - task: render_review
      chain: ["x-ai/grok-4.3"]
llm:
  routing:
    - task: dossier_prose
      chain: ["anthropic/claude-sonnet-5"]
    - task: render_review
      chain: ["x-ai/grok-4.3"]
  pricing:
    google/gemini-2.5-pro: {input_per_mtok: "1", output_per_mtok: "1"}
    anthropic/claude-sonnet-5: {input_per_mtok: "1", output_per_mtok: "1"}
    x-ai/grok-4.3: {input_per_mtok: "1", output_per_mtok: "1"}
"""

#: Prose on, and a gate that objects to the prose and nothing else (Phase 3 §3.1 pitfall).
PROSE_REJECTED_CONFIG = PROSE_CONFIG.replace(
    'store: "fixture_store:shared_store"',
    'store: "fixture_store:shared_store"\n  stage_settings:\n'
    '    dossier:\n      gates_entrypoint: "fixture_gates:RejectsProseOnlyGates"',
)

#: The render gate, swapped from config — the seam the bridge already documents.
SCRIPTED_GATE_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  stage_settings:
    dossier:
      gates_entrypoint: "fixture_gates:ScriptedGates"
"""

#: The SMTP transport, swapped for a recording one (step 3.4). CI never opens a socket.
RECORDING_SMTP_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  stage_settings:
    dossier:
      build_smtp_transport_entrypoint: "fixture_transport:recording_transport"
"""

#: The transport drill's own config: a recording transport plus the two address surfaces it
#: is allowed to aim at — the digest recipient and the alert allowlist.
TEST_SEND_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  stage_settings:
    dossier:
      build_smtp_transport_entrypoint: "fixture_transport:recording_transport"
delivery:
  alert_recipient_allowlist:
    - "alerts@example.com"
  email:
    host: "smtp.example.test"
    port: 587
    from_address: "mip@example.test"
    recipient: "operator@example.com"
"""

#: The HTML serializer, swapped for one that leaks prohibited language (F7.5, step 3.2).
LEAKY_HTML_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  stage_settings:
    dossier:
      render_html_entrypoint: "fixture_gates:leaky_html"
"""


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    fixture_store.reset()
    fixture_llm.reset()
    fixture_gates.set_verdict(passed=True)
    fixture_transport.reset()
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "person.yaml").write_text(SEED_YAML)
    return tmp_path


def run_cli(*argv: str, config: str = "config.yaml") -> tuple[int, str]:
    out = io.StringIO()
    code = main(["--config", config, *argv], out=out)
    return code, out.getvalue()


def seeded_household() -> HouseholdId:
    run_cli("seed", "person.yaml")
    return HouseholdId(next(iter(fixture_store.shared_store().households)))


def persist(run) -> None:
    fixture_store.shared_store().persist(run)


# --------------------------------------------------------------------------------------
# mip rereview — the Phil case
# --------------------------------------------------------------------------------------


def test_the_thornbury_fixture_is_the_case_the_tool_exists_for() -> None:
    """The fixture is only worth anything if it is genuinely stale.

    Persisted: ``rejected`` for ``narrative_assertion_unbacked``. Asserted today, by the
    same assertion library the gate runs: no reasons at all. That gap — a rejection on the
    record that the code no longer produces — is precisely what ``rereview`` closes.
    """
    run = fixture_runs.thornbury_run(HouseholdId("hh-thornbury"))
    assert run.review_state is ReviewState.rejected
    assert [reason.code for reason in run.review_reasons] == [fixture_runs.ORIGINAL_REJECTION]
    assert check_research_run(run, run.claims) == []


def test_mip_rereview_recovers_the_run_without_a_model_call() -> None:
    """Phase 2 §6 exit criterion 5, at the CLI: claims mapped, slots resolved, $0 spent."""
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))

    code, output = run_cli("rereview", "run-thornbury-r2")

    assert code == 0, output
    assert "was          rejected" in output
    assert fixture_runs.ORIGINAL_REJECTION in output
    assert "now          passed" in output
    assert "code assertions only — no model call" in output

    store = fixture_store.shared_store()
    run = store.research_runs["run-thornbury-r2"]
    assert run.review_state is ReviewState.passed
    assert run.claims_mapped == 4, "every claim in the fixture maps to an open slot"

    snapshot = store.snapshot(household)
    resolved = {
        slot.slot_name
        for slot in snapshot.slots
        if slot.state is not SlotState.UNKNOWN and slot.research_contributed
    }
    assert resolved, "the recovered run's claims resolved slots"
    assert "exec_or_founder_role" in resolved


def test_the_prentiss_replay_is_the_retired_category_gate_case() -> None:
    """The committed claim once rejected on ``daughter`` and has no current gate reason."""
    run = fixture_runs.prentiss_replay_run(HouseholdId("hh-prentiss-replay"))

    assert run.review_state is ReviewState.rejected
    assert [reason.code for reason in run.review_reasons] == [
        fixture_runs.PRENTISS_ORIGINAL_REJECTION
    ]
    assert "daughter" in run.claims[0].claim
    assert check_research_run(run, run.claims) == []


def test_mip_rereview_recovers_prentiss_without_category_gate_or_model_call() -> None:
    """ADR-0026 Wave 3 live-path proof: the retired rejection cannot survive rereview."""
    household = seeded_household()
    persist(fixture_runs.prentiss_replay_run(household))

    code, output = run_cli("rereview", str(fixture_runs.PRENTISS_RUN_ID))

    assert code == 0, output
    assert "was          rejected" in output
    assert fixture_runs.PRENTISS_ORIGINAL_REJECTION in output
    assert "now          passed" in output
    assert "code assertions only — no model call" in output
    assert "0/1 mapped (1 quarantined)" in output

    replayed = fixture_store.shared_store().research_runs[fixture_runs.PRENTISS_RUN_ID]
    assert replayed.review_state is ReviewState.passed
    assert replayed.claims_mapped == 0
    assert replayed.claims[0].quarantine_reason == "named_slot_semantic_mismatch"


def test_rereview_makes_no_llm_call_even_in_a_build_that_has_one(workspace: Path) -> None:
    """The zero-spend promise is structural, not a branch.

    The default gate is constructed *without* an LLM, so there is no reachable path from
    ``mip rereview`` to a billable call — this asserts it in the one build where a call
    would otherwise have been possible.
    """
    (workspace / "full.yaml").write_text(FULL_CONFIG.format(reviewer="x-ai/grok-4.3"))
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))

    code, _ = run_cli("rereview", "run-thornbury-r2", config="full.yaml")

    assert code == 0
    assert fixture_llm.last() is not None, "the build really did have a reviewer available"
    assert fixture_llm.last().calls == [], "no model was called"


def test_remap_recovers_a_misfiled_run_with_zero_model_calls() -> None:
    household = seeded_household()
    base = fixture_runs.thornbury_run(
        household,
        review_state=ReviewState.passed,
        reasons=(),
    )
    claim = base.claims[0].model_copy(
        update={
            "category": ClaimCategory.life_stage,
            "claim": "A successor became CIO.",
            "slot": None,
            "mapped_slot": "household_has_children",
        }
    )
    run = base.model_copy(update={"claims": [claim], "claims_returned": 1, "claims_mapped": 1})
    store = fixture_store.shared_store()
    store.persist(run)
    fact_id = store.append(
        NewFact(
            household_id=household,
            category="household_has_children",
            body={"claim": claim.claim},
            source_kind=SourceKind.llm_research,
            source_url=claim.source_url,
            source_date=claim.source_date,
            research_run_id=run.run_id,
            created_by="research",
        )
    )
    store.resolve(
        household,
        "household_has_children",
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.research,
    )

    code, output = run_cli("remap", str(run.run_id))

    assert code == 0, output
    assert "zero model calls" in output
    assert "quarantine:category_ambiguous_without_slot" in output
    assert "remap audit" in output
    assert "operator_remap: household_has_children → unmapped" in output
    # Issue #280: a slot changing hands — here, being vacated with nothing earning it back
    # — is stated on its own line, never left to be inferred from the change table.
    assert (
        "slot replaced  household_has_children: run-thornbury-r2-c1 → "
        "nothing (slot returned to UNKNOWN)"
    ) in output
    assert "slot replacements 1" in output
    assert store.snapshot(household).slot("household_has_children").state is SlotState.UNKNOWN
    assert fixture_llm.last() is None or fixture_llm.last().calls == []


def test_remap_of_a_correct_run_reports_zero_corrections() -> None:
    household = seeded_household()
    base = fixture_runs.thornbury_run(
        household,
        review_state=ReviewState.passed,
        reasons=(),
    )
    claim = base.claims[0].model_copy(update={"mapped_slot": "exec_or_founder_role"})
    run = base.model_copy(update={"claims": [claim], "claims_returned": 1, "claims_mapped": 1})
    store = fixture_store.shared_store()
    store.persist(run)
    fact_id = store.append(
        NewFact(
            household_id=household,
            category="exec_or_founder_role",
            body={"claim": claim.claim},
            source_kind=SourceKind.llm_research,
            source_url=claim.source_url,
            source_date=claim.source_date,
            research_run_id=run.run_id,
            created_by="research",
        )
    )
    store.resolve(
        household,
        "exec_or_founder_role",
        SlotState.CONFIRMED,
        fact_id,
        ResolvedBy.research,
    )

    code, output = run_cli("remap", str(run.run_id))

    assert code == 0, output
    assert "unchanged — zero corrections; zero model calls" in output


def test_the_original_verdict_is_retained_and_the_new_one_appended() -> None:
    """Append-only audit: the rejection survives the recovery that supersedes it."""
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))
    run_cli("rereview", "run-thornbury-r2")

    reasons = fixture_store.shared_store().research_runs["run-thornbury-r2"].review_reasons
    assert [reason.code for reason in reasons] == [
        f"superseded_verdict[rejected] {fixture_runs.ORIGINAL_REJECTION}"
    ]


def test_a_rejection_that_still_reproduces_maps_nothing() -> None:
    """``rereview`` is not an override. A run the gate still rejects writes nothing."""
    household = seeded_household()
    persist(fixture_runs.unrecoverable_run(household))

    code, output = run_cli("rereview", "run-unsourced-r2")

    assert code == 1
    assert "now          rejected — claim_missing_source_url" in output
    assert "still reproduces" in output

    store = fixture_store.shared_store()
    run = store.research_runs["run-unsourced-r2"]
    assert run.review_state is ReviewState.rejected
    assert run.claims_mapped == 0
    assert not [slot for slot in store.snapshot(household).slots if slot.research_contributed]


def test_rereviewing_twice_does_not_re_map(workspace: Path) -> None:
    """The second call refuses: the claims already resolved slots the first time."""
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))
    assert run_cli("rereview", "run-thornbury-r2")[0] == 0

    code, output = run_cli("rereview", "run-thornbury-r2")
    assert code == 2
    assert "already mapped" in output


# --------------------------------------------------------------------------------------
# mip rereview — graceful refusals
# --------------------------------------------------------------------------------------


def test_rereview_refuses_gracefully_on_an_unknown_run() -> None:
    code, output = run_cli("rereview", "run-that-never-was")
    assert code == 2
    assert "no such research run" in output
    assert "nothing is re-run" in output


def test_rereview_refuses_gracefully_on_a_never_reviewed_run() -> None:
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household, review_state=ReviewState.pending, reasons=()))

    code, output = run_cli("rereview", "run-thornbury-r2")
    assert code == 2
    assert "never been reviewed" in output


def test_full_refuses_gracefully_when_the_build_has_no_reviewer() -> None:
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))

    code, output = run_cli("rereview", "run-thornbury-r2", "--full")
    assert code == 2
    assert "no `llm:` config block" in output
    assert fixture_store.shared_store().research_runs["run-thornbury-r2"].review_state is (
        ReviewState.rejected
    ), "a refusal changes nothing"


def test_full_refuses_when_the_reviewer_chain_names_this_run_s_producer(
    workspace: Path,
) -> None:
    """F8.2b, checked against the run in hand rather than only against the config.

    The config here is *valid* — no model appears in both the producer and reviewer chains.
    It is this particular run that was produced by the model now sitting in the reviewer
    chain, and re-grading it would be a model grading its own output.
    """
    (workspace / "full.yaml").write_text(FULL_CONFIG.format(reviewer="anthropic/claude-opus-5"))
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))

    code, output = run_cli("rereview", "run-thornbury-r2", "--full", config="full.yaml")
    assert code == 2
    assert "separate_model reviewer chain" in output
    assert fixture_llm.last() is None or fixture_llm.last().calls == []


@pytest.mark.parametrize(
    ("policy", "expect_conflict"),
    (
        (ReviewPolicy(task=TaskKind.research_review, independence="separate_model"), True),
        (
            ReviewPolicy(
                task=TaskKind.research_review,
                independence="same_model_separate_context",
                acceptance_evidence="acceptance:fixture",
                adoption_decision="decision:fixture-promote",
            ),
            False,
        ),
    ),
)
def test_reviewer_conflict_respects_the_active_review_policy(
    policy: ReviewPolicy, expect_conflict: bool
) -> None:
    reviewer = ModelRef("fixture/reviewer")
    producer = reviewer if not expect_conflict else ModelRef("fixture/current-producer")
    config = AppConfig(
        routing=RoutingTable(
            entries=[
                RoutingEntry(task=TaskKind.research_r2, chain=[producer]),
                RoutingEntry(task=TaskKind.research_review, chain=[reviewer]),
            ]
        ),
        review=ReviewPolicyConfig(policies=(policy,)),
    )
    conflict = reviewer_conflict(SimpleNamespace(model=reviewer), config)
    assert (conflict is not None) is expect_conflict


def test_full_runs_the_adversarial_reviewer_when_the_models_differ(
    workspace: Path,
) -> None:
    (workspace / "full.yaml").write_text(FULL_CONFIG.format(reviewer="x-ai/grok-4.3"))
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))

    code, output = run_cli("rereview", "run-thornbury-r2", "--full", config="full.yaml")

    assert code == 0, output
    assert "adversarial (--full, billable)" in output
    tasks = [task.value for task, _payload in fixture_llm.last().calls]
    assert tasks == ["research_review"], "the reviewer ran; nothing was re-researched"


def test_full_without_config_discovers_the_cwd_config_file(workspace: Path) -> None:
    """Omitting ``--config`` must not silently replace the configured reviewer with a stub."""
    (workspace / "config.yaml").write_text(FULL_CONFIG.format(reviewer="x-ai/grok-4.3"))
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))

    code, output = run_cli("rereview", "run-thornbury-r2", "--full")

    assert code == 0, output
    assert "adversarial (--full, billable)" in output
    tasks = [task.value for task, _payload in fixture_llm.last().calls]
    assert tasks == ["research_review"]


# --------------------------------------------------------------------------------------
# mip dossier
# --------------------------------------------------------------------------------------


def test_mip_dossier_re_renders_from_current_slots(workspace: Path) -> None:
    household = seeded_household()

    code, output = run_cli("dossier", household)

    assert code == 0, output
    assert "review       passed" in output
    files = sorted((workspace / "out").glob("*.md"))
    assert len(files) == 1
    assert files[0].read_text().startswith("# Phil Thornbury Household")


def test_the_re_rendered_row_walks_the_same_render_state_machine() -> None:
    """The named AC: no gate bypass.

    Not "the row ended up delivered" — the *walk*. A command that wrote the file and then
    stamped the row would also end up delivered, and would have gone around the gate.
    """
    household = seeded_household()
    code, output = run_cli("dossier", household)

    assert code == 0
    assert "draft -> review_pending -> review_passed -> delivered" in output
    statuses = [status for _doc, status in fixture_store.shared_store().renders.values()]
    assert statuses == [RenderStatus.delivered]


def test_re_rendering_does_not_re_research() -> None:
    """MVP §5.2's actual promise: current slots, no new run, no new spend."""
    household = seeded_household()
    persist(fixture_runs.thornbury_run(household))
    run_cli("rereview", "run-thornbury-r2")
    store = fixture_store.shared_store()
    before = dict(store.research_runs)

    code, output = run_cli("dossier", household)
    assert code == 0, output

    assert store.research_runs.keys() == before.keys()
    assert store.research_runs["run-thornbury-r2"] == before["run-thornbury-r2"]


def test_mip_dossier_rescore_recovers_stale_score_household() -> None:
    """Issue #398: --rescore recomputes score from snapshot and delivers."""
    household = seeded_household()
    store = fixture_store.shared_store()
    # Plant a deliberately stale score row whose completeness disagrees with current slots
    stale_score = ScoreRow(
        household_id=household,
        tier=Tier.B,
        quadrant=Quadrant.promising_thin,
        evidence_strength=80.0,
        completeness=0.01,
        fit=50.0,
        model_version="fixture",
    )
    store.record_score(stale_score)
    scores_before = len(list(store.scores_for(household)))

    # Without --rescore, render is rejected on sentence_value_mismatch
    code, output = run_cli("dossier", household)
    assert code == 1, output
    assert "REJECTED — sentence_value_mismatch" in output

    # With --rescore, fresh row is appended and dossier delivers
    code, output = run_cli("dossier", household, "--rescore")
    assert code == 0, output
    assert "review       passed" in output
    assert "draft -> review_pending -> review_passed -> delivered" in output

    scores_after = len(list(store.scores_for(household)))
    assert scores_after == scores_before + 1
    latest = list(store.scores_for(household))[-1]
    assert latest.completeness > 0.01


def test_mip_dossier_refuses_gracefully_on_a_household_that_was_never_seeded(
    workspace: Path,
) -> None:
    code, output = run_cli("dossier", "hh-nobody")
    assert code == 2
    assert "nothing to render" in output
    assert "mip seed" in output
    assert not (workspace / "out").exists(), "a refusal leaves no artefact"


def test_a_rejected_re_render_writes_no_file(workspace: Path) -> None:
    """A dossier the gate refuses is not written — and the row is back in draft.

    The gate is swapped from config (the same seam the bridge's own tests use), because
    what is under test is the *command's* behaviour on a rejection, not which assertion
    produced it: no file, a non-zero exit, and a render row that walked back to ``draft``
    rather than one that stopped mid-machine.
    """
    (workspace / "scripted.yaml").write_text(SCRIPTED_GATE_CONFIG)
    fixture_gates.set_verdict(
        passed=False,
        reasons=[RejectReason(code="sentence_ungrounded", detail="scripted")],
    )
    household = seeded_household()

    code, output = run_cli("dossier", household, config="scripted.yaml")

    assert code == 1
    assert "REJECTED — sentence_ungrounded" in output
    assert "draft -> review_pending -> draft" in output
    assert sorted((workspace / "out").glob("*.md")) == []


def test_prohibited_action_reaching_the_html_surface_stops_the_delivery(workspace: Path) -> None:
    """Prohibited action phrases on HTML stop delivery (Phase 3 §3.2).

    The document passed the gate, so the leak here is the serializer's — which is precisely
    the case an assertion library that only ever saw the ``RenderDoc`` would miss. Nothing
    is written, in any of the three formats: a page that cannot ship does not ship in one
    format because the other two were fine.
    """
    (workspace / "leaky.yaml").write_text(LEAKY_HTML_CONFIG)
    household = seeded_household()

    code, output = run_cli("dossier", household, config="leaky.yaml")

    assert code == 1
    assert "render_contains_recommended_action" in output
    assert sorted((workspace / "out").glob("*")) == []


def test_mip_digest_renders_across_households(workspace: Path) -> None:
    """`mip digest` renders an intelligence digest across seeded households."""
    household = seeded_household()
    store = fixture_store.shared_store()
    from mip_contracts.domain import ScoreRow
    from mip_contracts.enums import Quadrant, Tier

    store.record_score(
        ScoreRow(
            household_id=household,
            tier=Tier.A,
            quadrant=Quadrant.strong,
            evidence_strength=85.0,
            completeness=0.8,
            fit=50.0,
            model_version="2.0",
        )
    )
    code, output = run_cli("digest")
    assert code == 0
    assert "review       passed" in output
    assert "digest-" in output
    assert len(list((workspace / "out").glob("digest-*.md"))) == 1


def test_mip_dossier_send_delivers_via_email(workspace: Path) -> None:
    """`mip dossier --send` delivers via email transport instead of writing a markdown file."""
    (workspace / "smtp.yaml").write_text(RECORDING_SMTP_CONFIG)
    household = seeded_household()

    code, output = run_cli("dossier", household, "--send", config="smtp.yaml")

    assert code == 0, output
    assert "delivered via email" in output
    assert len(list((workspace / "out").glob("*.md"))) == 0
    assert len(fixture_transport.SENT.sent_messages) == 1


def test_mip_digest_send_delivers_via_email(workspace: Path) -> None:
    """`mip digest --send` delivers via email transport instead of writing a markdown file."""
    (workspace / "smtp.yaml").write_text(RECORDING_SMTP_CONFIG)
    household = seeded_household()
    store = fixture_store.shared_store()
    from mip_contracts.domain import ScoreRow
    from mip_contracts.enums import Quadrant, Tier

    store.record_score(
        ScoreRow(
            household_id=household,
            tier=Tier.A,
            quadrant=Quadrant.strong,
            evidence_strength=85.0,
            completeness=0.8,
            fit=50.0,
            model_version="2.0",
        )
    )
    code, output = run_cli("digest", "--send", config="smtp.yaml")
    assert code == 0, output
    assert "delivered via email" in output
    assert len(list((workspace / "out").glob("digest-*.md"))) == 0


# --------------------------------------------------------------------------------------
# Prose on the production render path (Phase 3 §3.1 exit criterion 2)
# --------------------------------------------------------------------------------------


def test_prose_on_puts_the_short_version_in_the_delivered_dossier(workspace: Path) -> None:
    """The whole feature, through the command an operator actually runs.

    `assemble_dossier` short-circuits on `config is None or llm is None`, so a render path
    that never passed either could turn prose on in config and produce the Phase-2 dossier
    forever — with every unit test still green, because they call the assembler directly.
    This asserts the wiring: the short version reaches a delivered page.
    """
    (workspace / "prose.yaml").write_text(PROSE_CONFIG)
    household = seeded_household()

    code, output = run_cli("dossier", household, config="prose.yaml")

    assert code == 0, output
    written = sorted((workspace / "out").glob("*.md"))
    assert len(written) == 1
    body = written[0].read_text()
    assert "## The short version" in body
    assert fixture_llm.PROSE_SENTENCE in body


def test_the_render_reviewer_actually_runs_when_prose_is_on(workspace: Path) -> None:
    """F8.2b's point: the reviewer is a model call, on a model that is not the producer.

    A gate handed no llm would report a pass having reviewed nothing, which is why it now
    refuses to construct — this is the other half, that the wired-up gate reaches its model.
    """
    (workspace / "prose.yaml").write_text(PROSE_CONFIG)
    household = seeded_household()

    assert run_cli("dossier", household, config="prose.yaml")[0] == 0

    service = fixture_llm.last()
    assert service is not None
    called = [task for task, _payload in service.calls]
    assert TaskKind.dossier_prose in called
    assert TaskKind.render_review in called


def test_prose_off_still_delivers_the_phase_2_dossier(workspace: Path) -> None:
    """Exit criterion 4: the degrade path is proven, not assumed. With prose off nothing
    reaches an llm at all — the absence of the feature, not a caught exception."""
    household = seeded_household()

    code, _output = run_cli("dossier", household)

    assert code == 0
    body = sorted((workspace / "out").glob("*.md"))[0].read_text()
    assert "## The short version" not in body
    assert "## Evidence" in body


def test_a_delivered_digest_records_an_appearance_for_every_household_it_surfaced(
    workspace: Path,
) -> None:
    """FR5/F7.1: the attribution record accrues at delivery, on whichever channel carried it.

    A digest written to ``./out/`` reached ``delivered`` and surfaced these households; the
    Lane-B attribution trail is of what surfaced, not of which transport carried it. Wiring
    the recorder only into the email path would mean the record silently does not start
    until the first `--send`, which is exactly the row nobody notices is missing.
    """
    household = seeded_household()
    store = fixture_store.shared_store()
    store.record_score(
        ScoreRow(
            household_id=household,
            tier=Tier.A,
            quadrant=Quadrant.strong,
            evidence_strength=85.0,
            completeness=0.8,
            fit=50.0,
            model_version="2.0",
        )
    )

    assert run_cli("digest")[0] == 0

    appearances = [a for a in store.appearances if a[0] == household]
    assert len(appearances) == 1, store.appearances
    assert appearances[0][2] is not None, "an appearance without a timestamp is not a record"


def test_a_delivered_digest_records_an_appearance_for_an_unscored_territorial_household(
    workspace: Path,
) -> None:
    """FR5/F7.1 for the #384 sections: a deed household with no score row appears only in
    the territorial section, and its appearance must still enter the attribution record —
    rated_leads cannot cover it because the bucketing loop skips scoreless households."""
    from datetime import UTC, datetime

    from mip_contracts.domain import Person
    from mip_contracts.enums import PersonKind
    from mip_contracts.ids import DeedId, FactId, PersonId
    from mip_contracts.ingest import TerritorialDeedRecord

    seeded_household()
    store = fixture_store.shared_store()
    deed_household = HouseholdId("hh-deed-unscored")
    deed_person = PersonId("p-deed-unscored")
    store.create_household(deed_household, "Deed Household")
    store.add_person(
        Person(
            person_id=deed_person,
            household_id=deed_household,
            full_name="Dana Deed",
            kind=PersonKind.candidate,
        )
    )
    now = datetime.now(UTC)
    store.write_territorial_deed(
        TerritorialDeedRecord(
            deed_id=DeedId("deed-fr5"),
            source_id="src-deeds",
            instrument_ref="inst-fr5",
            grantee_name="Dana Deed",
            grantee_kind="person",
            household_id=deed_household,
            person_id=deed_person,
            fact_ref=FactId("fact-fr5"),
            consideration_band="high",
            municipality="Alderbrook",
            recorded_on=now.date(),
            vault_path="/vault/deed-fr5.json",
            ingested_at=now,
        )
    )

    assert run_cli("digest")[0] == 0

    appearances = [a for a in store.appearances if a[0] == deed_household]
    assert len(appearances) == 1, store.appearances
    assert appearances[0][2] is not None, "an appearance without a timestamp is not a record"


def test_a_rejected_prose_dossier_degrades_to_the_slot_dump_rather_than_delivering_nothing(
    workspace: Path,
) -> None:
    """Phase 3 §3.1's pitfall, stated exactly: a rejected review of a prose-bearing doc
    blocks *that doc*, and the degrade is "regenerate without prose".

    Not "deliver the rejected doc", and — the part that was missing — not "deliver nothing".
    Prose is an enhancement, so a household must not lose its dossier because the optional
    paragraph on top of it overstated a slot. Without this the operator turns prose on and
    silently stops getting dossiers for exactly the households whose evidence is richest.
    """
    (workspace / "prose-rejected.yaml").write_text(PROSE_REJECTED_CONFIG)
    household = seeded_household()

    code, output = run_cli("dossier", household, config="prose-rejected.yaml")

    assert code == 0, output
    body = sorted((workspace / "out").glob("*.md"))[0].read_text()
    assert "## The short version" not in body
    assert "## Evidence" in body
    # The rejection is still on the record as tuning backlog (F8.6), not swallowed.
    assert "sentence_value_mismatch" in output or "review       passed" in output


# --------------------------------------------------------------------------------------
# mip delivery test-send — the operator-attended transport drill (issue #82)
# --------------------------------------------------------------------------------------


def test_delivery_test_send_sends_one_fixture_message_to_the_configured_recipient(
    workspace: Path,
) -> None:
    (workspace / "smtp.yaml").write_text(TEST_SEND_CONFIG)

    code, output = run_cli("delivery", "test-send", config="smtp.yaml")

    assert code == 0, output
    assert "smtp.example.test:587" in output
    assert "accepted" in output
    (message,) = fixture_transport.SENT.sent_messages
    assert message["To"] == "operator@example.com"
    assert message["From"] == "mip@example.test"
    assert message["Subject"].startswith("[MIP transport check]")


def test_delivery_test_send_may_aim_at_an_alert_allowlist_address(workspace: Path) -> None:
    """The alert path has its own address, and the drill has to be able to prove that one."""
    (workspace / "smtp.yaml").write_text(TEST_SEND_CONFIG)

    code, output = run_cli(
        "delivery", "test-send", "--to", "alerts@example.com", config="smtp.yaml"
    )

    assert code == 0, output
    (message,) = fixture_transport.SENT.sent_messages
    assert message["To"] == "alerts@example.com"


def test_delivery_test_send_refuses_an_address_config_does_not_name(workspace: Path) -> None:
    """A diagnostic that can be pointed anywhere is a send path to anyone (F9.7)."""
    (workspace / "smtp.yaml").write_text(TEST_SEND_CONFIG)

    code, output = run_cli("delivery", "test-send", "--to", "phil@example.net", config="smtp.yaml")

    assert code == 2
    assert "not a configured address" in output
    assert fixture_transport.SENT.sent_messages == []


def test_delivery_test_send_reports_missing_credentials_rather_than_a_stack_trace(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The live factory is reached with no override, so this exercises the real refusal."""
    monkeypatch.delenv("MIP_SMTP_USER", raising=False)
    monkeypatch.delenv("MIP_SMTP_PASSWORD", raising=False)

    code, output = run_cli("delivery", "test-send")

    assert code == 1
    assert "MIP_SMTP_USER" in output
