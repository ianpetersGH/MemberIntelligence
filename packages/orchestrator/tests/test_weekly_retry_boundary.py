"""The ISO-week digest identity survives a failed delivery across midnight."""

from __future__ import annotations

from datetime import UTC, datetime
from email.message import EmailMessage
from pathlib import Path
from types import SimpleNamespace

import pytest
from runner_fixtures import HH, CountingStage, make_runner

from mip_contracts.config import AppConfig, WatchConfig
from mip_contracts.domain import Person
from mip_contracts.enums import PersonKind, RenderKind, RenderStatus
from mip_contracts.errors import DeliveryFailed
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.render import RenderDoc, RenderPeriod
from mip_contracts.testing import InMemoryStore
from mip_delivery import EmailBody, EmailDelivery
from mip_orchestrator import InMemoryRunStateStore, cadence

MONDAY = datetime(2026, 8, 3, 13, tzinfo=UTC)
TUESDAY = datetime(2026, 8, 4, 13, tzinfo=UTC)


class FailOnceTransport:
    def __init__(self) -> None:
        self.attempts = 0
        self.sent_messages: list[EmailMessage] = []

    def send_message(self, message: EmailMessage) -> None:
        self.attempts += 1
        if self.attempts == 1:
            raise DeliveryFailed("synthetic retryable transport failure", retryable=True)
        self.sent_messages.append(message)


def test_digest_failed_monday_retried_tuesday_delivers_once_and_skips_ladder_rerun(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = make_runner({"counted": CountingStage("counted")}).store
    counted = CountingStage("counted")
    runner = make_runner({"counted": counted}, store=store)
    transport = FailOnceTransport()
    current = [MONDAY]

    def render_digest(period, **_kwargs):
        doc = RenderDoc(
            kind=RenderKind.digest,
            title=cadence.digest_title(period),
            period=RenderPeriod.from_date(period.end),
        )
        render_id = store.create_draft(doc)
        store.transition(render_id, RenderStatus.review_pending, by="test-gate")
        store.transition(render_id, RenderStatus.review_passed, by="test-gate")
        delivery = EmailDelivery(
            store,
            transport=transport,
            config=AppConfig().delivery.email,
            clock=lambda: current[0],
        )
        delivery.stage(
            render_id,
            EmailBody(
                subject="Synthetic weekly digest",
                markdown="# Synthetic weekly digest",
                households=(HH,),
            ),
        )
        delivery.deliver(render_id)
        return SimpleNamespace(passed=True, render_id=render_id, reasons=())

    entrypoints = {
        "queue": lambda _store: [HH],
        "digest": render_digest,
        "thresholds": lambda **_kwargs: (),
        "sweep": lambda _households, **_kwargs: (),
    }
    monkeypatch.setattr(cadence, "load_entrypoint", entrypoints.__getitem__)
    composition = SimpleNamespace(
        store=store,
        runner=runner,
        run_state=runner.run_state,
        runtime=SimpleNamespace(
            queue_reader="queue",
            digest_render="digest",
            threshold_check="thresholds",
            watch_sweep="sweep",
            stage_settings={},
        ),
        config=AppConfig(),
        llm=None,
        gates=None,
        paths=SimpleNamespace(out_dir=tmp_path),
        queue_reader=lambda: entrypoints["queue"],
    )

    with pytest.raises(DeliveryFailed, match="synthetic retryable transport failure"):
        cadence.run_weekly(composition, send=True, clock=lambda: current[0])

    current[0] = TUESDAY
    report = cadence.run_weekly(composition, send=True, clock=lambda: current[0])

    period = RenderPeriod.from_date(TUESDAY.date())
    same_week = [
        (render_id, status)
        for render_id, (doc, status) in store.renders.items()
        if doc.kind is RenderKind.digest and doc.period == period
    ]
    assert (
        len([render_id for render_id, status in same_week if status is RenderStatus.delivered]) == 1
    )
    assert transport.attempts == 2
    assert len(transport.sent_messages) == 1
    assert counted.calls == 1, "Tuesday resumes the stable household run instead of rerunning it"
    assert report.completed is True
    assert [phase.name for phase in report.phases] == ["ladder", "digest", "thresholds", "r4"]


class AlwaysSendTransport:
    def __init__(self) -> None:
        self.sent_messages: list[EmailMessage] = []

    def send_message(self, message: EmailMessage) -> None:
        self.sent_messages.append(message)


def test_weekly_rerun_same_iso_week_does_not_redo_thresholds_or_r4_selection(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A weekly run that crashes mid-R4 on Monday and is rerun Tuesday (same ISO week)
    must not re-run the threshold check or re-pick/re-sweep already-swept households —
    only the household R4 was mid-sweeping on when it crashed should be retried."""

    HH_A = HouseholdId("hh-week-a")
    HH_B = HouseholdId("hh-week-b")
    store = InMemoryStore()
    for household, name, person in (
        (HH_A, "Alpha Household", PersonId("person-week-a")),
        (HH_B, "Beta Household", PersonId("person-week-b")),
    ):
        store.create_household(
            household,
            name,
            people=[
                Person(
                    person_id=person,
                    household_id=household,
                    full_name=name,
                    kind=PersonKind.candidate,
                )
            ],
        )

    transport = AlwaysSendTransport()
    current = [MONDAY]

    def render_digest(period, **_kwargs):
        doc = RenderDoc(
            kind=RenderKind.digest,
            title=cadence.digest_title(period),
            period=RenderPeriod.from_date(period.end),
        )
        render_id = store.create_draft(doc)
        store.transition(render_id, RenderStatus.review_pending, by="test-gate")
        store.transition(render_id, RenderStatus.review_passed, by="test-gate")
        delivery = EmailDelivery(
            store,
            transport=transport,
            config=AppConfig().delivery.email,
            clock=lambda: current[0],
        )
        delivery.stage(
            render_id,
            EmailBody(
                subject="Synthetic weekly digest",
                markdown="# Synthetic weekly digest",
                households=(HH_A, HH_B),
            ),
        )
        delivery.deliver(render_id)
        return SimpleNamespace(passed=True, render_id=render_id, reasons=())

    threshold_calls: list[int] = []

    def check_thresholds(**_kwargs):
        threshold_calls.append(1)
        return []

    sweep_calls: dict[str, int] = {}

    def run_sweep(households, **_kwargs):
        household = households[0]
        key = str(household)
        sweep_calls[key] = sweep_calls.get(key, 0) + 1
        if key == str(HH_B) and sweep_calls[key] == 1:
            raise RuntimeError("synthetic mid-sweep crash")
        return ()

    entrypoints = {
        "queue": lambda _store: [],
        "digest": render_digest,
        "thresholds": check_thresholds,
        "sweep": run_sweep,
    }

    monkeypatch.setattr(cadence, "load_entrypoint", entrypoints.__getitem__)
    composition = SimpleNamespace(
        store=store,
        runner=None,
        run_state=InMemoryRunStateStore(),
        runtime=SimpleNamespace(
            queue_reader="queue",
            digest_render="digest",
            threshold_check="thresholds",
            watch_sweep="sweep",
            stage_settings={},
        ),
        config=AppConfig(watch=WatchConfig(rotation_fraction=1.0)),
        llm=None,
        gates=None,
        paths=SimpleNamespace(out_dir=tmp_path),
        queue_reader=lambda: entrypoints["queue"],
    )

    with pytest.raises(RuntimeError, match="synthetic mid-sweep crash"):
        cadence.run_weekly(composition, send=True, clock=lambda: current[0])

    assert threshold_calls == [1]
    assert sweep_calls == {str(HH_A): 1, str(HH_B): 1}

    current[0] = TUESDAY
    report = cadence.run_weekly(composition, send=True, clock=lambda: current[0])

    assert report.completed is True
    assert threshold_calls == [1], "Tuesday must not re-run the threshold check"
    assert sweep_calls[str(HH_A)] == 1, "Tuesday must not re-sweep an already-completed household"
    assert sweep_calls[str(HH_B)] == 2, "Tuesday must retry only the household R4 was mid-sweeping"
    assert len(transport.sent_messages) == 1
