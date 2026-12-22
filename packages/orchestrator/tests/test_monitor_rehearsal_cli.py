"""M7 CLI reachability: recorded rehearsal is offline and live absence is benign."""

from __future__ import annotations

import argparse
import io
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

from mip_contracts.enums import CapabilityState, RenderKind, RenderStatus
from mip_contracts.ids import HouseholdId, RenderId
from mip_contracts.render import RenderDoc, RenderPeriod
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import MonitorSubjectSchedule
from mip_orchestrator.cli import main

CONFIG = Path(__file__).parents[3] / "config.yaml"


def test_rehearse_without_live_flag_reaches_no_provider_and_no_live_transport(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(tmp_path)
    output = io.StringIO()

    assert main(["--config", str(CONFIG), "monitor", "rehearse", "--memory"], out=output) == 0

    receipt = tmp_path / "out" / "monitor-rehearsal-2026-08-01.md"
    text = receipt.read_text()
    assert "no network, no credential, no live event" in text
    assert "namesake_other_household | refused_subject_binding" in text
    assert "duplicate_r4_retrieval | raw_hits_duplicate" in text
    assert "recipient:" in text and "transport_message_id:" in text
    assert list((tmp_path / "out").glob("digest-*.md"))


def test_rehearse_live_without_credentials_exits_zero_and_constructs_nothing(
    monkeypatch, tmp_path: Path
) -> None:
    import mip_orchestrator.cli.monitor as monitor

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("MIP_LLM_GATEWAY_API_KEY", raising=False)
    # Exercise the registered production CLI path, rather than calling the command helper
    # directly.  The runtime clock controls the live receipt even when activation refuses it.
    monkeypatch.setattr(monitor, "_runtime_now", lambda: datetime(2026, 9, 10, tzinfo=UTC))
    output = io.StringIO()

    assert (
        main(["--config", str(CONFIG), "monitor", "rehearse", "--live", "--memory"], out=output)
        == 0
    )

    text = (tmp_path / "out" / "monitor-rehearsal-2026-09-10.md").read_text()
    assert "live step not run: OPENROUTER_API_KEY unset" in text
    assert not (tmp_path / "out" / "monitor-rehearsal-2026-08-01.md").exists()


def test_monitor_status_opens_no_transport_and_no_probe(monkeypatch) -> None:
    import mip_orchestrator.cli.monitor as monitor

    source = Path(monitor.__file__).read_text()
    status_start = source.index("def cmd_monitor_status")
    status_end = source.index("def _last_digest_render_status")
    status_source = source[status_start:status_end]

    assert "build_foundation" in status_source
    assert "build(" not in status_source
    assert "RecordingSmtpTransport" not in status_source
    assert "run_monitor_cycle" not in status_source


def test_monitor_status_projects_latest_render_status(monkeypatch) -> None:
    import mip_orchestrator.cli.monitor as monitor

    store = InMemoryStore()
    render_id = RenderId("render-monitor-status")
    store.renders[render_id] = (
        RenderDoc(render_id=render_id, kind=RenderKind.digest, title="Monitor status fixture"),
        RenderStatus.review_held,
    )

    foundation = monitor.build_foundation(config_path=CONFIG, store=store)
    monkeypatch.setattr(monitor, "build_foundation", lambda **_kwargs: foundation)
    output = io.StringIO()

    assert main(["--config", str(CONFIG), "monitor", "status"], out=output) == 0

    text = output.getvalue()
    assert "digest render review_held" in text


def test_monitor_status_counts_all_due_subjects_not_only_the_dispatch_batch(monkeypatch) -> None:
    import mip_orchestrator.cli.monitor as monitor

    store = InMemoryStore()
    foundation = monitor.build_foundation(config_path=CONFIG, store=store)
    feed_id = "current-provider-monitor"
    past = datetime(2000, 1, 1, tzinfo=UTC)
    for ordinal in range(21):
        household = HouseholdId(f"hh-monitor-status-{ordinal}")
        store.create_household(household, f"Monitor status {ordinal}")
        store.upsert_monitor_schedule(
            MonitorSubjectSchedule(
                feed_id=feed_id,
                household_id=household,
                next_due_at=past,
                consecutive_failures=0,
                eligibility="eligible",
                updated_at=past,
            )
        )
    monkeypatch.setattr(monitor, "build_foundation", lambda **_kwargs: foundation)
    output = io.StringIO()

    assert main(["--config", str(CONFIG), "monitor", "status"], out=output) == 0

    assert "schedule      due=21" in output.getvalue()


def test_live_rehearsal_receipt_reports_durable_message_id_and_eligible_counts(
    monkeypatch, tmp_path: Path
) -> None:
    import mip_orchestrator.cli.monitor as monitor

    base = monitor.build_foundation(config_path=CONFIG, store=InMemoryStore())
    render_id = RenderId("render-monitor-live")
    period = RenderPeriod.model_validate("2026-W31")
    document = RenderDoc(
        render_id=render_id, kind=RenderKind.digest, title="Live rehearsal", period=period
    )
    receipt = SimpleNamespace(transport_message_id="<live-monitor@example.test>")

    class Store:
        def close(self) -> None:
            return

        def render_doc(self, requested: RenderId) -> RenderDoc:
            assert requested == render_id
            return document

        def delivery_receipt(self, key: str) -> SimpleNamespace:
            assert key == f"digest:{period}:email"
            return receipt

    store = Store()
    capability = SimpleNamespace(ready=True, state=CapabilityState.active)
    composition = SimpleNamespace(
        config=base.config,
        store=store,
        llm=None,
        paths=SimpleNamespace(out_dir=tmp_path / "runtime-out"),
        runtime=SimpleNamespace(stage_settings={}),
        capability_context=lambda _key: monitor._RecordedContext(),
    )
    cycle = SimpleNamespace(cycle_id="cycle", run_ids=(), cost=0, subjects_probed=2)
    monkeypatch.setattr(
        monitor,
        "build_foundation",
        lambda **_kwargs: SimpleNamespace(config=base.config, store=store),
    )
    live_now = datetime(2026, 9, 10, 15, 30, tzinfo=UTC)
    seen: dict[str, datetime] = {}
    # Deliberately poison the recorded fixture clock: a live CLI invocation must use only the
    # injected execution clock for activation, cadence and its receipt name.
    monkeypatch.setattr(monitor, "_REHEARSAL_CLOCK", datetime(1999, 1, 1, tzinfo=UTC))
    monkeypatch.setattr(monitor, "_runtime_now", lambda: live_now)
    monkeypatch.setattr(
        monitor,
        "_capability_status",
        lambda _owner, now: (seen.setdefault("activation", now) and capability, (), {}),
    )
    monkeypatch.setattr(monitor, "build", lambda **_kwargs: composition)
    monkeypatch.setattr(
        monitor,
        "eligible_subjects",
        lambda _store, _config, now: seen.setdefault("eligible", now) and (1, 2, 3, 4, 5),
    )
    monkeypatch.setattr(
        monitor,
        "run_monitor_cycle",
        lambda _composition, _feed, _context, now: seen.setdefault("cycle", now) and cycle,
    )
    monkeypatch.setattr(
        monitor,
        "render_digest",
        lambda *_args, **_kwargs: SimpleNamespace(passed=True, render_id=render_id),
    )
    monkeypatch.chdir(tmp_path)
    output = io.StringIO()

    assert (
        monitor.cmd_monitor_rehearse(
            argparse.Namespace(config=CONFIG, live=True, send=True, memory=True), output
        )
        == 0
    )
    text = (tmp_path / "out" / "monitor-rehearsal-2026-09-10.md").read_text()
    assert "transport_message_id: <live-monitor@example.test>" in text
    assert "eligible: 2 of 5" in text
    assert seen == {"activation": live_now, "eligible": live_now, "cycle": live_now}
    assert not (tmp_path / "out" / "monitor-rehearsal-1999-01-01.md").exists()
