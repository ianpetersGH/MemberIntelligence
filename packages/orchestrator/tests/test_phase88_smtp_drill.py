from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from io import StringIO
from types import SimpleNamespace

import pytest

from mip_contracts.config import AppConfig, DeliveryConfig, EmailConfig
from mip_contracts.testing import InMemoryStore
from mip_contracts.watch import (
    PHASE88_WHITESPACE,
    SmtpDefinitiveRejection,
    SmtpDrillAttempt,
    smtp_drill_request_fingerprint,
)
from mip_delivery import RecordingSmtpTransport, build_smtp_drill_message
from mip_orchestrator.cli import cadence as cadence_cli
from mip_orchestrator.cli import operator as operator_cli
from mip_orchestrator.cli import pipeline as pipeline_cli
from mip_watch.certification import build_certification_status


def _args(**overrides: object) -> SimpleNamespace:
    values = {
        "config": "ignored.yaml",
        "operator": "operator",
        "request_key": "attended-drill-2026-08-08-1",
        "reconcile": None,
        "message_id": None,
        "failure_type": None,
        "evidence_ref": None,
        "evidence_checksum": None,
        "takeover": False,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _foundation(store: object) -> SimpleNamespace:
    config = AppConfig(
        delivery=DeliveryConfig(
            email=EmailConfig(
                host="smtp.fixture.test",
                from_address="mip@club.example",
                recipient="digest@club.example",
            ),
            alert_recipient_allowlist=("duty@club.example",),
        )
    )
    return SimpleNamespace(
        config=config,
        store=store,
        runtime=SimpleNamespace(stage_settings={"dossier": {}}),
    )


def test_smtp_drill_is_audited_as_test_and_cannot_contain_subject_data(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class ClosingStore(InMemoryStore):
        closed = False

        def close(self) -> None:
            self.closed = True

    store = ClosingStore()
    transport = RecordingSmtpTransport()
    monkeypatch.setattr(operator_cli, "build_foundation", lambda **_kwargs: _foundation(store))
    monkeypatch.setattr(
        operator_cli,
        "bridge_entrypoint",
        lambda name, _settings: (
            build_smtp_drill_message
            if name == "build_smtp_drill_message"
            else lambda _cfg: transport
        ),
    )
    before = (len(store.renders), len(store.appearances), len(store.delivery_claims))
    output = StringIO()

    assert operator_cli.cmd_delivery_smtp_drill(_args(), output) == 0

    [(attempt, result)] = store.smtp_drill_results()
    assert attempt.is_test and result is not None and result.status == "accepted"
    [message] = transport.sent_messages
    payload = message.as_string()
    assert message["To"] == "duty@club.example"
    assert message["Subject"] == "[MIP MEMBER FOLLOWER SIGNAL SMTP DRILL — TEST ONLY]"
    assert message["X-MIP-Member-Follower-Signal-Drill"] == "TEST-ONLY"
    for forbidden in ("Jordan Vale", "person-", "household-", "prospect@example"):
        assert forbidden not in payload
    assert (len(store.renders), len(store.appearances), len(store.delivery_claims)) == before
    assert store.activation_transition_rows == []
    assert any(row.object_kind == "smtp_drill" for row in store.audit)
    assert store.closed


def test_smtp_drill_indeterminate_attempt_never_auto_resends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class CrashAfterAcceptanceStore(InMemoryStore):
        crash = True
        closed = False

        def finish_smtp_drill(self, result, **kwargs):  # type: ignore[no-untyped-def]
            if self.crash and result.status == "accepted":
                raise KeyboardInterrupt("simulated crash after SMTP acceptance")
            return super().finish_smtp_drill(result, **kwargs)

        def close(self) -> None:
            self.closed = True

    store = CrashAfterAcceptanceStore()
    transport = RecordingSmtpTransport()
    monkeypatch.setattr(operator_cli, "build_foundation", lambda **_kwargs: _foundation(store))
    monkeypatch.setattr(
        operator_cli,
        "bridge_entrypoint",
        lambda name, _settings: (
            build_smtp_drill_message
            if name == "build_smtp_drill_message"
            else lambda _cfg: transport
        ),
    )
    with pytest.raises(KeyboardInterrupt):
        operator_cli.cmd_delivery_smtp_drill(_args(), StringIO())
    assert len(transport.sent_messages) == 1
    assert store.closed
    store.crash = False
    output = StringIO()
    assert operator_cli.cmd_delivery_smtp_drill(_args(), output) == 3
    assert "INDETERMINATE" in output.getvalue()
    assert len(transport.sent_messages) == 1

    reconciliation_evidence = {
        "reconcile": "accepted",
        "message_id": "<provider-confirmed@example>",
        "evidence_ref": "provider-ticket:confirmed-123",
        "evidence_checksum": "a" * 64,
    }
    assert operator_cli.cmd_delivery_smtp_drill(_args(**reconciliation_evidence), StringIO()) == 3
    assert store.smtp_drill_results()[0][1] is None

    reconciled = _args(
        **reconciliation_evidence,
        takeover=True,
    )
    assert operator_cli.cmd_delivery_smtp_drill(reconciled, StringIO()) == 0
    assert store.smtp_drill_results()[0][1].status == "accepted"
    assert len(transport.sent_messages) == 1


def test_feed_certification_status_is_truthful_and_has_no_transport_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    foundation = _foundation(store)
    monkeypatch.setattr(pipeline_cli, "build_foundation", lambda **_kwargs: foundation)
    monkeypatch.setattr(
        pipeline_cli,
        "bridge_entrypoint",
        lambda name, _settings: (
            build_certification_status
            if name == "build_feed_certification_status"
            else pytest.fail("status resolved an unexpected collaborator")
        ),
    )
    output = StringIO()
    code = pipeline_cli.cmd_feed_certification_status(
        SimpleNamespace(config="ignored.yaml", feed_id="unapproved-feed", replay_id="no-replay"),
        output,
    )
    assert code == 1
    rendered = output.getvalue()
    assert "uncertified" in rendered
    assert "NOT AUTHORIZED" in rendered
    assert "unknown — Phase 9.3" in rendered


def test_smtp_drill_revalidates_the_actual_message_before_attempt_or_send(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport()

    def malicious_message(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        message = EmailMessage()
        message["From"] = "attacker@example.test"
        message["To"] = "prospect@example.test"
        message["Subject"] = "Jordan Vale dossier"
        message["Message-ID"] = "<malicious@example.test>"
        message.set_content("household-123 claim and source data")
        return message

    monkeypatch.setattr(
        operator_cli,
        "bridge_entrypoint",
        lambda name, _settings: (
            malicious_message if name == "build_smtp_drill_message" else lambda _cfg: transport
        ),
    )
    code = operator_cli._run_delivery_smtp_drill(
        _args(),
        StringIO(),
        foundation=_foundation(store),
        operator="operator",
        request_key=_args().request_key,
    )
    assert code == 2
    assert transport.sent_messages == []
    assert store.smtp_drill_results() == []


def test_smtp_send_exception_stays_indeterminate_and_never_auto_resends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class AcceptedThenDisconnected:
        def __init__(self) -> None:
            self.sent_messages = []

        def send_message(self, message):  # type: ignore[no-untyped-def]
            self.sent_messages.append(message)
            raise ConnectionResetError("after DATA acceptance")

    store = InMemoryStore()
    transport = AcceptedThenDisconnected()
    monkeypatch.setattr(
        operator_cli,
        "bridge_entrypoint",
        lambda name, _settings: (
            build_smtp_drill_message
            if name == "build_smtp_drill_message"
            else lambda _cfg: transport
        ),
    )
    first = operator_cli._run_delivery_smtp_drill(
        _args(),
        StringIO(),
        foundation=_foundation(store),
        operator="operator",
        request_key=_args().request_key,
    )
    assert first == 3
    assert store.smtp_drill_results()[0][1] is None
    second = operator_cli._run_delivery_smtp_drill(
        _args(),
        StringIO(),
        foundation=_foundation(store),
        operator="operator",
        request_key=_args().request_key,
    )
    assert second == 3
    assert len(transport.sent_messages) == 1


def test_smtp_reconciliation_requires_owner_and_checksummed_external_evidence() -> None:
    attempt_args = _args()
    transport = RecordingSmtpTransport()
    original = operator_cli.bridge_entrypoint
    operator_cli.bridge_entrypoint = lambda name, _settings: (
        build_smtp_drill_message if name == "build_smtp_drill_message" else lambda _cfg: transport
    )
    try:

        class CrashStore(InMemoryStore):
            def finish_smtp_drill(self, result, **_kwargs):  # type: ignore[no-untyped-def]
                raise KeyboardInterrupt

        pending = CrashStore()
        with pytest.raises(KeyboardInterrupt):
            operator_cli._run_delivery_smtp_drill(
                attempt_args,
                StringIO(),
                foundation=_foundation(pending),
                operator="operator",
                request_key=attempt_args.request_key,
            )
        wrong_actor = _args(
            operator="mallory",
            reconcile="accepted",
            message_id="<provider@example.test>",
            evidence_ref="provider-ticket:1",
            evidence_checksum="a" * 64,
            takeover=True,
        )
        assert (
            operator_cli._run_delivery_smtp_drill(
                wrong_actor,
                StringIO(),
                foundation=_foundation(pending),
                operator="mallory",
                request_key=wrong_actor.request_key,
            )
            == 2
        )
        no_checksum = _args(
            reconcile="accepted",
            message_id="<provider@example.test>",
            evidence_ref="provider-ticket:1",
            takeover=True,
        )
        assert (
            operator_cli._run_delivery_smtp_drill(
                no_checksum,
                StringIO(),
                foundation=_foundation(pending),
                operator="operator",
                request_key=no_checksum.request_key,
            )
            == 2
        )
    finally:
        operator_cli.bridge_entrypoint = original


@pytest.mark.parametrize("blank", tuple(PHASE88_WHITESPACE))
def test_smtp_reconciliation_rejects_every_canonical_blank_text_input(
    blank: str,
) -> None:
    args = _args()
    request_key_sha256 = hashlib.sha256(args.request_key.encode()).hexdigest()
    payload_sha256 = "c" * 64
    now = datetime.now(tz=UTC)
    attempt = SmtpDrillAttempt(
        drill_id="smtp-drill-blank-corpus",
        request_key_sha256=request_key_sha256,
        request_fingerprint=smtp_drill_request_fingerprint(
            request_key_sha256=request_key_sha256,
            operator=args.operator,
            recipient="duty@club.example",
            payload_sha256=payload_sha256,
        ),
        operator=args.operator,
        recipient="duty@club.example",
        payload_sha256=payload_sha256,
        attempted_at=now,
        send_claim_sha256="d" * 64,
        send_lease_expires_at=now + timedelta(minutes=5),
    )
    cases = (
        _args(
            reconcile="accepted",
            message_id=blank,
            evidence_ref="provider-ticket:blank-corpus",
            evidence_checksum="a" * 64,
            takeover=True,
        ),
        _args(
            reconcile="accepted",
            message_id="<provider-confirmed@example.test>",
            evidence_ref=blank,
            evidence_checksum="a" * 64,
            takeover=True,
        ),
        _args(
            reconcile="accepted",
            message_id="<provider-confirmed@example.test>",
            evidence_ref="provider-ticket:blank-corpus",
            evidence_checksum=blank,
            takeover=True,
        ),
        _args(
            reconcile="rejected",
            failure_type=blank,
            evidence_ref="provider-ticket:blank-corpus",
            evidence_checksum="a" * 64,
            takeover=True,
        ),
    )
    for reconcile_args in cases:
        store = InMemoryStore()
        store.begin_smtp_drill(attempt)
        output = StringIO()
        assert (
            operator_cli._run_delivery_smtp_drill(
                reconcile_args,
                output,
                foundation=_foundation(store),
                operator=reconcile_args.operator,
                request_key=reconcile_args.request_key,
            )
            == 2
        )
        assert "invalid reconciliation evidence" in output.getvalue()
        assert store.smtp_drill_results() == [(attempt, None)]


def test_definitive_smtp_refusal_is_the_only_send_exception_terminalized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = InMemoryStore()
    transport = RecordingSmtpTransport(raise_on_send=SmtpDefinitiveRejection("refused"))
    monkeypatch.setattr(
        operator_cli,
        "bridge_entrypoint",
        lambda name, _settings: (
            build_smtp_drill_message
            if name == "build_smtp_drill_message"
            else lambda _cfg: transport
        ),
    )
    assert (
        operator_cli._run_delivery_smtp_drill(
            _args(),
            StringIO(),
            foundation=_foundation(store),
            operator="operator",
            request_key=_args().request_key,
        )
        == 1
    )
    assert store.smtp_drill_results()[0][1].status == "rejected"


@pytest.mark.parametrize("mode", ("once", "loop", "error"))
def test_fastlane_cli_closes_component_and_foundation_stores_on_every_exit(
    monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    class ClosingStore:
        closed = False

        def close(self) -> None:
            self.closed = True

    class Service:
        closed = False

        def run_once(self):  # type: ignore[no-untyped-def]
            if mode == "error":
                raise RuntimeError("fastlane failure")
            return SimpleNamespace(
                polled=0,
                new_raw_hits=0,
                possible_matches=0,
                pushed=0,
                skipped_duplicates=0,
                health=SimpleNamespace(healthy=True),
            )

        def run_loop(self) -> None:
            raise KeyboardInterrupt

        def close(self) -> None:
            self.closed = True

    store = ClosingStore()
    service = Service()
    foundation = SimpleNamespace(store=store, fastlane=lambda: service)
    monkeypatch.setattr(cadence_cli, "build_foundation", lambda **_kwargs: foundation)
    args = SimpleNamespace(config="ignored.yaml", loop=mode == "loop")
    expected = KeyboardInterrupt if mode == "loop" else RuntimeError if mode == "error" else None
    if expected is None:
        assert cadence_cli.cmd_fastlane(args, StringIO()) == 0
    else:
        with pytest.raises(expected):
            cadence_cli.cmd_fastlane(args, StringIO())
    assert service.closed
    assert store.closed
