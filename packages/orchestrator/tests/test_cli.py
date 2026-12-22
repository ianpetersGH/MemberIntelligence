"""``mip`` end to end — the composition root doing its one job.

These tests drive the real CLI against the real ``ingest`` and ``entry`` components, and
they reach them exactly the way production does: by config-named entry point. Nothing in
:mod:`mip_orchestrator` imports either package, and the ``pyproject`` says so.

This is therefore both the CLI's test and the seam test for step 3 → step 8: seed writes a
queue row, and ``--all-queued`` reads it back.
"""

from __future__ import annotations

import io
import re
import textwrap
from decimal import Decimal
from pathlib import Path

import fixture_stages
import fixture_store
import pytest

from mip_contracts.enums import EntryKind, RenderStatus, SlotState
from mip_orchestrator.cli import main

SEED_YAML = textwrap.dedent(
    """
    person:
      name: "Jane Doe"
      spouse_name: "John Doe"
      municipality: "Brooklyn, NY"
      age_band: "40s"
      occupation_hint: "fintech founder"
      disambiguators: [has_children, frequent_visitor]
    kind: candidate
    facts:
      - slot: second_home_owner
        state: CONFIRMED
        note: "Mina mentioned they close on Alderbrook property in June"
        confidence: 0.7
    notes: "free text — vaulted, never rendered, never leaves the box"
    """
).strip()

MEMBER_YAML = textwrap.dedent(
    """
    person:
      name: "Pat Exemplar"
      municipality: "Alderbrook, NY"
      age_band: "50s"
    kind: member
    """
).strip()

#: The config an operator would keep beside the CLI. ``runtime.store`` is the only line
#: that differs from production, and that is the whole point of it being config.
CONFIG = """
runtime:
  store: "fixture_store:shared_store"
"""

#: The research-free ladder: assemble → score → dossier, every rung a real component.
#: ``research_deep`` is left out on purpose. Without an ``llm:`` block it fails loudly
#: rather than producing an unresearched dossier (the test above pins that), and the
#: household this config describes is precisely the one MVP §4 step 10 is about: seeded by
#: the operator, researched by nobody, and read as a dossier all the same.
DOSSIER_LADDER_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
ladder:
  - name: assemble
    stage_fn_entrypoint: "mip_orchestrator.stages:assemble"
  - name: score
    stage_fn_entrypoint: "mip_scoring.stages:score"
  - name: dossier
    stage_fn_entrypoint: "mip_orchestrator.bridges:dossier_stage"
"""

#: Ladder reorder, proved from the command line rather than from the runner's unit tests.
#: Both rungs are loadable, so the order that comes out is the order config asked for and
#: not an artefact of one of them failing early.
LADDER_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
ladder:
  - name: {first}
    stage_fn_entrypoint: "fixture_stages:{first}"
  - name: {second}
    stage_fn_entrypoint: "fixture_stages:{second}"
"""


@pytest.fixture(autouse=True)
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.chdir(tmp_path)
    fixture_store.reset()
    (tmp_path / "config.yaml").write_text(CONFIG)
    (tmp_path / "person.yaml").write_text(SEED_YAML)
    (tmp_path / "member.yaml").write_text(MEMBER_YAML)
    return tmp_path


def run_cli(*argv: str) -> tuple[int, str]:
    out = io.StringIO()
    code = main(["--config", "config.yaml", *argv], out=out)
    return code, out.getvalue()


def household_id() -> str:
    store = fixture_store.shared_store()
    return next(iter(store.households))


def test_mip_bench_outer_cli_writes_the_isolated_tier_decision_report(workspace: Path) -> None:
    code, _ = run_cli("seed", "member.yaml")
    assert code == 0
    household = household_id()
    (workspace / "bench.yaml").write_text(
        textwrap.dedent(
            f"""
            runtime:
              store: "fixture_store:shared_store"
              bench_runner: "fixture_bench:run_case"
            bench:
              roster:
                - household_id: "{household}"
                  anchor_provenance: operator
                  truth_anchors:
                    - {{value: "Example Geography", kind: proper_noun}}
              tiers:
                - name: fixture
                  chain: [fixture/model]
              ceiling_usd_total: "1.00"
              reserve_usd_per_run: "0.01"
              citation_sample_size: 1
            routing:
              entries:
                - task: research_r2
                  chain: [fixture/model]
            """
        ).strip()
    )

    out = io.StringIO()
    code = main(["--config", "bench.yaml", "bench", "--tier", "fixture"], out=out)

    assert code == 0, out.getvalue()
    reports = list((workspace / "out").glob("bench-*.md"))
    assert len(reports) == 1
    rendered = reports[0].read_text()
    assert "### 1. Refusal rate" in rendered
    assert reports[0].name.endswith("-fixture.md")
    assert "### 5. Identity + gate outcome" in rendered
    assert "### 6. Reconciled cost + latency" in rendered


# --------------------------------------------------------------------------------------
# mip seed
# --------------------------------------------------------------------------------------


def test_mip_seed_walks_the_whole_inlet(workspace: Path) -> None:
    code, output = run_cli("seed", "person.yaml")
    assert code == 0

    store = fixture_store.shared_store()
    household = household_id()
    snapshot = store.snapshot(household)

    assert "seeded" in output
    assert "vault" in output
    assert (workspace / "vault" / "manual_seed").exists(), "raw landed in the vault"
    assert snapshot.slot("second_home_owner").state is SlotState.CONFIRMED
    assert any(slot.state is SlotState.UNKNOWN for slot in snapshot.slots)
    assert store.audit, "the seed left an audit trail"

    assert len(store.queue) == 1, "the queue row went through entry's writer"
    assert store.queue[0].entry is EntryKind.manual_seed
    assert store.queue[0].surfaced_by == "Manually seeded by operator"


def test_mip_seed_kind_member_seeds_an_exemplar_with_no_queue_event() -> None:
    code, output = run_cli("seed", "member.yaml")
    assert code == 0
    assert "an exemplar member is not a candidate" in output
    assert fixture_store.shared_store().queue == []


def test_mip_seed_kind_flag_overrides_the_file() -> None:
    code, _ = run_cli("seed", "person.yaml", "--kind", "member")
    assert code == 0
    assert fixture_store.shared_store().queue == []


def test_re_seeding_from_the_cli_supersedes(workspace: Path) -> None:
    run_cli("seed", "person.yaml")
    _, output = run_cli("seed", "person.yaml")

    assert "superseded, not overwritten" in output
    store = fixture_store.shared_store()
    assert len(store.households) == 1
    rows = [f for f in store.facts.values() if f.category == "second_home_owner"]
    assert len(rows) == 2
    assert sum(1 for f in rows if f.valid_to is None) == 1


# --------------------------------------------------------------------------------------
# mip run
# --------------------------------------------------------------------------------------


def test_mip_run_walks_the_configured_ladder_and_prints_a_cost_report() -> None:
    run_cli("seed", "person.yaml")
    code, output = run_cli("run", household_id())

    assert code == 0
    assert "assemble" in output
    assert "cost report" in output
    assert "TOTAL" in output


def test_mip_run_all_queued_reads_the_queue_entry_wrote() -> None:
    """The step-3 → step-8 seam: one component writes the row, another reads it."""
    run_cli("seed", "person.yaml")
    code, output = run_cli("run", "--all-queued")
    assert code == 0
    assert household_id() in output


def test_mip_run_all_queued_with_an_empty_queue_says_so() -> None:
    code, output = run_cli("run", "--all-queued")
    assert code == 0
    assert "nothing queued" in output


def test_mip_run_needs_a_target() -> None:
    code, output = run_cli("run")
    assert code == 2
    assert "needs a household id" in output


def test_a_stage_whose_component_is_not_built_yet_defers_and_says_so(
    workspace: Path,
) -> None:
    """A ladder rung whose component does not exist is a note, not a crash.

    Every MVP rung is built now, so this points one at a module that is not there — which
    is exactly the state the MVP ladder was in while the components were being written, and
    the state any future rung starts in.
    """
    (workspace / "unbuilt.yaml").write_text(
        'runtime:\n  store: "fixture_store:shared_store"\n'
        "ladder:\n"
        '  - name: someday\n    stage_fn_entrypoint: "mip_someday.stages:someday"\n'
    )
    run_cli("seed", "person.yaml")

    out = io.StringIO()
    main(["--config", "unbuilt.yaml", "run", household_id()], out=out)
    output = out.getvalue()

    assert "is not loadable in this build" in output
    assert "deferred" in output


def test_the_whole_mvp_ladder_runs_from_the_command_line() -> None:
    """Every rung is wired: assemble, research, score, dossier. The research rung fails
    loudly without an ``llm:`` config block rather than producing an unresearched dossier."""
    run_cli("seed", "person.yaml")
    _, output = run_cli("run", household_id())
    assert "assemble" in output and "advanced" in output
    assert "research_deep" in output


def test_the_operator_loop_turns_seed_into_a_delivered_dossier(workspace: Path) -> None:
    """MVP §4 step 10, end to end: seed a household, run the ladder, read the dossier.

    Every component in the loop is real — ``ingest`` wrote the operator facts, ``scoring``
    scored what little there is, ``assembler`` assembled, ``gates`` reviewed, ``delivery``
    wrote the file and drove ``review_passed -> delivered``. The household has never been
    researched, so it has no identity status and its one evidence line carries a date, the
    operator marking, and no URL. That combination used to be rejected twice over at the
    render gate, which made the MVP's only inlet a write-only path.
    """
    (workspace / "dossier.yaml").write_text(DOSSIER_LADDER_CONFIG)
    run_cli("seed", "person.yaml")

    out = io.StringIO()
    code = main(["--config", "dossier.yaml", "run", household_id()], out=out)
    output = out.getvalue()

    assert code == 0
    assert "dossier" in output and "advanced" in output
    assert "rejected" not in output

    files = sorted((workspace / "out").glob("*.md"))
    assert len(files) == 1, f"the dossier was not written: {output}"
    assert files[0].name.startswith(household_id())

    md = files[0].read_text()
    assert md.startswith("# Jane Doe Household")
    operator_line = next(line for line in md.splitlines() if "Alderbrook" in line)
    assert "operator-asserted, no public source" in operator_line
    assert "[operator]" in operator_line
    assert "http" not in operator_line, "no URL is demanded of the operator's own assertion"

    store = fixture_store.shared_store()
    statuses = [status for _doc, status in store.renders.values()]
    assert statuses == [RenderStatus.delivered]


def test_re_running_skips_the_stage_that_already_completed() -> None:
    """Resumability, from the command line: ``run_state`` outlives the invocation."""
    run_cli("seed", "person.yaml")
    run_cli("run", household_id())
    _, output = run_cli("run", household_id())
    assert "already complete in run_state" in output


def test_reordering_the_ladder_in_config_changes_what_the_cli_runs(workspace: Path) -> None:
    """The AC's third clause, proved through the operator's own surface.

    Same binary, same seed, two config files. The only difference between the two runs is
    the order of two lines in YAML.
    """
    run_cli("seed", "person.yaml")
    (workspace / "forward.yaml").write_text(LADDER_CONFIG.format(first="alpha", second="beta"))
    (workspace / "reversed.yaml").write_text(LADDER_CONFIG.format(first="beta", second="alpha"))

    fixture_stages.reset()
    main(["--config", "forward.yaml", "run", household_id()], out=io.StringIO())
    assert fixture_stages.ORDER == ["alpha", "beta"]

    fixture_stages.reset()
    main(["--config", "reversed.yaml", "run", household_id(), "--restart"], out=io.StringIO())
    assert fixture_stages.ORDER == ["beta", "alpha"]


def test_seed_then_run_in_one_invocation() -> None:
    code, output = run_cli("seed", "person.yaml", "--run")
    assert code == 0
    assert "seeded" in output
    assert "cost report" in output


# --------------------------------------------------------------------------------------
# Ladder v2 and the per-stage ceilings (Phase 2 §3 step 2.9)
# --------------------------------------------------------------------------------------

#: One metered rung, a monthly ceiling that two records cannot both fit under, and a second
#: rung after it so "the ladder stopped" is distinguishable from "the ladder ended".
CEILING_CONFIG = """
runtime:
  store: "fixture_store:shared_store"
  stage_estimates:
    alpha: "0.10"
budgets:
  per_stage_monthly_ceiling: "0.15"
ladder:
  - name: alpha
    stage_fn_entrypoint: "fixture_stages:alpha"
  - name: beta
    stage_fn_entrypoint: "fixture_stages:beta"
"""

SECOND_SEED_YAML = textwrap.dedent(
    """
    person:
      name: "Robin Marsh"
      municipality: "Ithaca, NY"
      age_band: "50s"
    kind: candidate
    """
).strip()


def _shipped_v2_config(workspace: Path) -> Path:
    """The repo's own ladder v2, pointed at a test store and priced fake research rungs.

    The ladder, its order, its semantics and its per-stage reservations all come from the
    shipped ``config.yaml`` — this test tracks that file rather than restating it, which is
    the only way a cost-report assertion can be evidence about the operator's ladder rather
    than about a fixture. Three things are swapped out, and none of them is the ladder:
    the store (so the CLI's two invocations see one store), the ``llm:`` block (so no test
    reaches a gateway), and ``runtime.connectors`` (so the free rung reaches no network —
    it still runs, and still prints its real $0.00).

    Dropping the ``llm:`` block means dropping the render reviewer's routing, so prose comes
    off with it: prose on with an unroutable reviewer is a ``ConfigError`` at load, by
    design (MVP §6). Also not the ladder, and the cost report is the same either way — the
    short version is a call on the dossier rung, not a rung of its own.
    """
    import yaml

    repo_root = Path(__file__).resolve().parents[3]
    document = yaml.safe_load((repo_root / "config.yaml").read_text())
    document.pop("llm", None)
    document.pop("llm_profiles", None)
    document["dossier_prose_enabled"] = False
    document["adversarial_render_review_enabled"] = False
    runtime = document["runtime"]
    runtime.pop("connectors", None)
    runtime["store"] = "fixture_store:shared_store"
    # The three model-calling rungs, priced: 0.10 + 0.10 + 0.20. Everything else on the
    # ladder is the real component.
    runtime["stage_overrides"] = {
        "light_score": "fixture_stages:alpha",
        "research_r1": "fixture_stages:alpha",
        "research_deep": "fixture_stages:beta",
        "dossier": "mip_orchestrator.bridges:dossier_stage",
    }
    path = workspace / "v2.yaml"
    path.write_text(yaml.safe_dump(document))
    return path


def test_the_cost_report_prints_a_per_stage_line_for_a_full_ladder_v2_run(
    workspace: Path,
) -> None:
    """Step 2.9's third AC clause, from the operator's surface.

        Ten rungs after #618 S11, ten cost lines, and a TOTAL that is their sum. The free rung's line is
    the one worth naming: it prints ``0.00`` rather than being omitted, because "this cost
    nothing" and "this did not run" are different facts and an operator reading a cost
    report to decide where the money went needs to be able to tell them apart.
    """
    config = _shipped_v2_config(workspace)
    run_cli("seed", "person.yaml")
    fixture_stages.reset()

    out = io.StringIO()
    code = main(["--config", str(config), "run", household_id()], out=out)
    output = out.getvalue()

    assert code == 0, output
    report = output.split("cost report", 1)[1]
    lines = {
        parts[0]: parts[1]
        for parts in (line.split() for line in report.splitlines()[1:])
        if len(parts) >= 2
    }
    assert list(lines)[:10] == [
        "assemble",
        "enrich_free",
        "light_score",
        "research_r1",
        "research_deep",
        "features",
        "score",
        "research_panel",
        "score_final",
        "dossier",
    ], report
    assert Decimal(lines["enrich_free"]) == 0, (
        "a free rung reports zero, it does not go missing from the report"
    )
    assert lines["light_score"] == "0.10"
    assert lines["research_r1"] == "0.10"
    assert lines["research_deep"] == "0.20"
    assert Decimal(lines["TOTAL"]) == Decimal("0.40")


def test_a_breached_stage_ceiling_holds_the_queue_ranked_and_flags_insufficient_data(
    workspace: Path,
) -> None:
    """F3.3, at the CLI, across two records in one run — step 2.9's second AC clause.

    The ceiling is per *stage* per month, so the record that breaches it is not a record
    that did anything wrong; it is the second one to arrive at a rung whose month is spent.
    What must happen then is precise: the ladder stops where it stands, the record is
    flagged ``insufficient_data`` and it stays in the queue, ranked, with the work still
    owed. It is never force-enriched, never quietly downgraded to a cheaper call, and —
    the failure this rail exists to prevent — never written into ``run_state`` as complete.

    The proof of "still owed" is the second invocation: a fresh process in the same UTC
    month still holds the record at the rung while the record that already finished skips.
    Phase 7.3's frozen-clock rollover test separately proves the next month starts fresh.
    """
    (workspace / "ceiling.yaml").write_text(CEILING_CONFIG)
    (workspace / "person2.yaml").write_text(SECOND_SEED_YAML)
    run_cli("seed", "person.yaml")
    run_cli("seed", "person2.yaml")

    fixture_stages.reset()
    out = io.StringIO()
    code = main(["--config", "ceiling.yaml", "run", "--all-queued"], out=out)
    output = out.getvalue()

    assert code == 0, output
    assert "held_budget — insufficient_data" in output, output
    blocks = re.split(r"^run run-", output, flags=re.M)[1:]
    assert len(blocks) == 2, output
    assert sum("held_budget" in block for block in blocks) == 1, (
        "the ceiling stops the second arrival at the rung, not both records"
    )
    # The held record never reached its rung, so it never reached the rung after it either.
    assert fixture_stages.ORDER == ["alpha", "beta"], "the held record ran nothing"

    # Still queued, still owed, still held: a fresh same-month process cannot reset spend.
    fixture_stages.reset()
    again = io.StringIO()
    main(["--config", "ceiling.yaml", "run", "--all-queued"], out=again)
    assert fixture_stages.ORDER == [], again.getvalue()
    assert "held_budget — insufficient_data" in again.getvalue()
    assert "already complete in run_state" in again.getvalue()


# --------------------------------------------------------------------------------------
# mip status
# --------------------------------------------------------------------------------------


def test_mip_status_entity_report_reads_landed_rows_without_constructing_a_model() -> None:
    code, output = run_cli("status", "--entity-report")

    assert code == 0
    assert "entity resolution report" in output
    assert "price_band attempted confirmed probable unresolved resolution_rate route_hits" in output


def test_mip_status_is_the_debug_view() -> None:
    run_cli("seed", "person.yaml")
    run_cli("run", household_id())
    code, output = run_cli("status", household_id())

    assert code == 0
    assert "Jane Doe Household" in output
    assert "second_home_owner" in output
    assert "CONFIRMED by deterministic" in output
    assert "UNKNOWN" in output, "the unknowns are the point of the view"
    assert "run_state" in output
    assert "research" in output
    assert "TOTAL" in output


def test_mip_status_on_an_unknown_household_answers_rather_than_crashing() -> None:
    code, output = run_cli("status", "hh-nobody")
    assert code == 0
    assert "no runs recorded" in output


def test_mip_status_shows_uncertain_sends_and_resolves_via_cli() -> None:
    from datetime import UTC, datetime

    from mip_contracts.enums import RenderKind
    from mip_contracts.render import RenderDoc

    store = fixture_store.shared_store()
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    delivery_key = f"render:{render_id}:email"

    # Status when clean
    code, output = run_cli("status")
    assert code == 0
    assert "uncertain sends  0 open" in output

    # Simulate uncertain send (failed, retryable=False)
    claim = store.claim_delivery(
        delivery_key,
        render_id=render_id,
        channel="email",
        event_id=None,
        now=datetime.now(tz=UTC),
        lease_seconds=300,
    )
    assert claim is not None
    store.fail_delivery(
        delivery_key,
        claim.claim_token or "",
        reason="SMTP connection timed out",
        retryable=False,
        now=datetime.now(tz=UTC),
    )

    # Status now shows the uncertain send
    code, output = run_cli("status")
    assert code == 0
    assert "uncertain sends  1 open" in output
    assert delivery_key in output
    assert "SMTP connection timed out" in output

    # Resolve with --sent
    code, output = run_cli("delivery", "resolve", "--delivery-key", delivery_key, "--sent")
    assert code == 0
    assert f"delivery resolve: {delivery_key} marked delivered (operator confirmed)" in output

    # Store state is now delivered
    resolved = store.delivery_claims.get(delivery_key)
    assert resolved is not None
    assert resolved.state == "delivered"
    assert resolved.retryable is False

    # Status is clean again
    code, output = run_cli("status")
    assert code == 0
    assert "uncertain sends  0 open" in output

    # Now test --not-sent with another failed delivery
    render_id_2 = store.create_draft(RenderDoc(kind=RenderKind.digest))
    delivery_key_2 = f"render:{render_id_2}:email"
    claim_2 = store.claim_delivery(
        delivery_key_2,
        render_id=render_id_2,
        channel="email",
        event_id=None,
        now=datetime.now(tz=UTC),
        lease_seconds=300,
    )
    assert claim_2 is not None
    store.fail_delivery(
        delivery_key_2,
        claim_2.claim_token or "",
        reason="Socket timeout",
        retryable=False,
        now=datetime.now(tz=UTC),
    )

    code, output = run_cli("delivery", "resolve", "--delivery-key", delivery_key_2, "--not-sent")
    assert code == 0
    assert f"delivery resolve: {delivery_key_2} marked retryable (not sent)" in output

    resolved_2 = store.delivery_claims.get(delivery_key_2)
    assert resolved_2 is not None
    assert resolved_2.state == "failed"
    assert resolved_2.retryable is True

    # Error handling on unknown delivery key
    code, output = run_cli("delivery", "resolve", "--delivery-key", "no-such-key", "--sent")
    assert code == 1
    assert "unknown delivery key 'no-such-key'" in output


def test_delivery_resolve_refuses_anything_that_is_not_an_uncertain_send() -> None:
    """`delivery resolve` may only settle a delivery that is failed and non-retryable.

    Pointed at a delivered receipt, a live claim, or an unknown key it refuses with a
    one-line message and exit code 1, and leaves the row untouched — that refusal is the
    fix for the #818 bug where a wrong or repeated resolve call could re-open a send that
    already went out.
    """
    from datetime import UTC, datetime

    from mip_contracts.enums import RenderKind
    from mip_contracts.render import RenderDoc

    store = fixture_store.shared_store()

    # --not-sent on an already-delivered receipt is refused, and the next run does not
    # send it again.
    render_id = store.create_draft(RenderDoc(kind=RenderKind.digest))
    delivery_key = f"render:{render_id}:email"
    claim = store.claim_delivery(
        delivery_key,
        render_id=render_id,
        channel="email",
        event_id=None,
        now=datetime.now(tz=UTC),
        lease_seconds=300,
    )
    assert claim is not None
    store.finish_delivery(
        delivery_key,
        claim.claim_token or "",
        delivered_at=datetime.now(tz=UTC),
        transport_message_id="msg-already-sent",
        latency_seconds=1.0,
    )

    code, output = run_cli("delivery", "resolve", "--delivery-key", delivery_key, "--not-sent")
    assert code == 1
    assert "not an uncertain send" in output
    assert "state=delivered" in output
    delivered = store.delivery_claims.get(delivery_key)
    assert delivered is not None
    assert delivered.state == "delivered", "the refused call must leave the receipt alone"

    reclaimed = store.claim_delivery(
        delivery_key,
        render_id=render_id,
        channel="email",
        event_id=None,
        now=datetime.now(tz=UTC),
        lease_seconds=300,
    )
    assert reclaimed is not None
    assert reclaimed.state == "delivered", "the next run must not treat this as sendable again"

    # Running the identical refusal a second time is safe: still refused, still unchanged.
    code, output = run_cli("delivery", "resolve", "--delivery-key", delivery_key, "--not-sent")
    assert code == 1
    still_delivered = store.delivery_claims.get(delivery_key)
    assert still_delivered is not None
    assert still_delivered.state == "delivered"

    # --sent on an in-progress claim is refused.
    render_id_2 = store.create_draft(RenderDoc(kind=RenderKind.digest))
    delivery_key_2 = f"render:{render_id_2}:email"
    claim_2 = store.claim_delivery(
        delivery_key_2,
        render_id=render_id_2,
        channel="email",
        event_id=None,
        now=datetime.now(tz=UTC),
        lease_seconds=300,
    )
    assert claim_2 is not None

    code, output = run_cli("delivery", "resolve", "--delivery-key", delivery_key_2, "--sent")
    assert code == 1
    assert "not an uncertain send" in output
    assert "state=claimed" in output
    live = store.delivery_claims.get(delivery_key_2)
    assert live is not None
    assert live.state == "claimed", "a live claim must not be marked delivered out from under it"

    # An unknown key is refused.
    code, output = run_cli("delivery", "resolve", "--delivery-key", "no-such-key", "--not-sent")
    assert code == 1
    assert "unknown delivery key 'no-such-key'" in output


# --------------------------------------------------------------------------------------
# Bench operator guard
# --------------------------------------------------------------------------------------


def test_bench_refuses_before_any_call_when_the_operator_roster_is_absent() -> None:
    code, output = run_cli("bench")
    assert code == 2
    assert "bench.roster and bench.tiers must be configured" in output
    assert not (Path("out")).exists()


def test_cli_refuses_when_no_database_is_configured(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("MIP_PG_DSN", raising=False)
    monkeypatch.delenv("MIP_STORE", raising=False)
    blank_config = tmp_path / "blank_config.yaml"
    blank_config.write_text("ladder: []\n")
    out = io.StringIO()
    code = main(["--config", str(blank_config), "status"], out=out)
    assert code == 1
    output = out.getvalue()
    assert (
        output
        == "mip: ConfigError: No database configured. Set MIP_PG_DSN, or set MIP_STORE=memory for a throwaway run.\n"
    )
    assert "Traceback" not in output


# --------------------------------------------------------------------------------------
# The boundary
# --------------------------------------------------------------------------------------


def test_the_cli_reaches_other_components_only_by_config_name() -> None:
    """``mip-orchestrator`` depends on ``mip-contracts`` and PyYAML — and drives six
    components. Every one of them arrives as a string (Architecture E.1 / E.4)."""
    import tomllib

    import mip_orchestrator.cli as cli_module

    source = Path(cli_module.__file__).read_text()
    body = source.split('"""', 2)[2]  # skip the module docstring, which names them in prose
    for component in ("mip_ingest", "mip_entry", "mip_research", "mip_scoring"):
        assert f"import {component}" not in body
        assert f"from {component}" not in body

    manifest = tomllib.loads((Path(cli_module.__file__).parents[2] / "pyproject.toml").read_text())
    assert manifest["project"]["dependencies"] == ["mip-contracts", "pyyaml>=6.0"]
    assert manifest["project"]["scripts"] == {"mip": "mip_orchestrator.cli:main"}
