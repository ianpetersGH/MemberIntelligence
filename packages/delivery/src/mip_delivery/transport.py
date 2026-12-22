"""The SMTP transport seam (Phase 3 step 3.4 / Architecture F).

One protocol, two implementations, and the rule that CI never opens a socket.

``SmtpTransport``
    A single method — ``send_message(message)`` — taking a stdlib
    ``email.message.EmailMessage``.

``RecordingSmtpTransport``
    Records sent messages to an in-memory list without touching the network. Can be
    configured to raise mid-send to prove that a transport failure leaves the render
    status at ``review_passed`` and retriable.

``LiveSmtpTransport``
    The live SMTP sender using stdlib ``smtplib``. Only constructed when ``--send``
    is passed and credentials exist in the environment (``MIP_SMTP_USER`` /
    ``MIP_SMTP_PASSWORD``).
"""

from __future__ import annotations

import os
import smtplib
from collections.abc import Mapping
from datetime import UTC, datetime
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr
from typing import Protocol, runtime_checkable

from mip_contracts.config import EmailConfig
from mip_contracts.errors import DeliveryFailed
from mip_contracts.watch import (
    SMTP_DRILL_HEADER,
    SMTP_DRILL_HEADER_VALUE,
    SMTP_DRILL_SUBJECT,
    SmtpDefinitiveRejection,
    smtp_drill_body,
)

#: Marks the transport drill's message as a drill, in the subject and in a header, so an
#: operator reading the inbox — or a later reader of the mailbox — cannot mistake it for a
#: dossier, a digest, or an alert.
TEST_SEND_SUBJECT_PREFIX = "[MIP transport check]"
TEST_SEND_HEADER = "X-MIP-Transport-Check"


def message_id_for(from_address: str) -> str:
    """A Message-ID whose domain is the sender's, so no host-name lookup happens."""
    _name, address = parseaddr(from_address)
    domain = address.rpartition("@")[2].strip() or None
    return make_msgid(domain=domain)


@runtime_checkable
class SmtpTransport(Protocol):
    """A single method to send an EmailMessage over SMTP."""

    def send_message(self, message: EmailMessage) -> None: ...


class RecordingSmtpTransport:
    """Records sent email messages without touching the network."""

    def __init__(self, *, raise_on_send: Exception | None = None) -> None:
        self.sent_messages: list[EmailMessage] = []
        self.raise_on_send = raise_on_send

    def send_message(self, message: EmailMessage) -> None:
        if self.raise_on_send is not None:
            raise self.raise_on_send
        self.sent_messages.append(message)


class LiveSmtpTransport:
    """Live SMTP sender using stdlib smtplib."""

    def __init__(
        self,
        host: str,
        port: int,
        *,
        username: str | None = None,
        password: str | None = None,
        use_tls: bool = True,
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.use_tls = use_tls

    def send_message(self, message: EmailMessage) -> None:
        try:
            if self.port == 465:
                with smtplib.SMTP_SSL(self.host, self.port, timeout=30.0) as smtp:
                    if self.username and self.password:
                        smtp.login(self.username, self.password)
                    smtp.send_message(message)
            else:
                with smtplib.SMTP(self.host, self.port, timeout=30.0) as smtp:
                    if self.use_tls and self.port != 25:
                        smtp.starttls()
                    if self.username and self.password:
                        smtp.login(self.username, self.password)
                    smtp.send_message(message)
        except (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused) as exc:
            raise SmtpDefinitiveRejection("SMTP peer definitively refused the drill") from exc
        except smtplib.SMTPDataError as exc:
            if 500 <= exc.smtp_code < 600:
                raise SmtpDefinitiveRejection(
                    "SMTP peer definitively rejected the drill DATA"
                ) from exc
            raise DeliveryFailed("SMTP drill outcome is indeterminate", retryable=False) from exc
        except Exception as exc:
            raise DeliveryFailed(
                "SMTP drill outcome is indeterminate after transport failure",
                retryable=False,
            ) from exc


def build_smtp_transport(
    config: EmailConfig,
    *,
    env: Mapping[str, str] | None = None,
) -> SmtpTransport:
    """Construct the live SMTP transport from config and environment credentials.

    This factory builds the *live* transport and nothing else. It deliberately has no
    "recording" or "dry-run" mode: a switch here would mean an environment variable could
    make every send silently succeed while no mail left the building — the render row would
    reach ``delivered``, the appearance rows would be written, and because
    ``delivered -> delivered`` is forbidden the digest could never be re-sent. Tests reach
    the recording transport the way they reach every other collaborator, by naming a
    different entry point in config (see ``build_smtp_transport_entrypoint``); the seam is
    already there and does not need a second one inside the live path.

    Raises :class:`~mip_contracts.errors.DeliveryFailed` if credentials are not present
    in ``env``.
    """
    user = os.getenv("MIP_SMTP_USER") if env is None else env.get("MIP_SMTP_USER")
    password = os.getenv("MIP_SMTP_PASSWORD") if env is None else env.get("MIP_SMTP_PASSWORD")
    if not user or not password:
        raise DeliveryFailed(
            "cannot send email: MIP_SMTP_USER and MIP_SMTP_PASSWORD must be present in environment (.env)",
            retryable=False,
        )
    return LiveSmtpTransport(
        host=config.host,
        port=config.port,
        username=user,
        password=password,
    )


def build_transport_check_message(
    config: EmailConfig,
    *,
    recipient: str,
    now: datetime | None = None,
) -> EmailMessage:
    """The fixture message for the operator-attended transport drill (Phase 5 §5.5).

    Deliberately carries no household, person, claim, or slot content. The drill answers one
    question — does this host, port, and credential pair accept a message from us and put it
    in the operator's inbox — and a message with subject data in it would answer that
    question by mailing member intelligence to prove a socket works.

    This is *not* the Phase 3 exit-criterion send: that one requires a real dossier or
    digest through ``EmailDelivery``, with a render row, a passed gate, and a durable
    delivery claim. Nothing here touches the store.
    """
    at = now or datetime.now(tz=UTC)
    stamp = at.isoformat(timespec="seconds")
    message = EmailMessage()
    message["From"] = config.from_address
    message["To"] = recipient
    message["Subject"] = f"{TEST_SEND_SUBJECT_PREFIX} {stamp}"
    message[TEST_SEND_HEADER] = stamp
    message.set_content(
        "\n".join(
            (
                "This is an operator-initiated SMTP transport check from the Membership",
                "Intelligence Program. It carries no member, household, or claim data.",
                "",
                f"host          {config.host}:{config.port}",
                f"from          {config.from_address}",
                f"to            {recipient}",
                f"sent          {stamp}",
                "",
                "If this arrived, the configured transport can deliver dossiers, digests,",
                "and incident alerts to this address.",
            )
        )
    )
    message["Message-ID"] = message_id_for(config.from_address)
    return message


def build_smtp_drill_message(
    config: EmailConfig,
    *,
    recipient: str,
    drill_id: str,
    attempted_at: datetime,
) -> EmailMessage:
    """Build the one fixed, subject-free Phase 8.8 operator drill payload."""
    message = EmailMessage()
    message["From"] = config.from_address
    message["To"] = recipient
    message["Subject"] = SMTP_DRILL_SUBJECT
    message[SMTP_DRILL_HEADER] = SMTP_DRILL_HEADER_VALUE
    message["X-MIP-Drill-ID"] = drill_id
    message.set_content(smtp_drill_body(drill_id=drill_id, attempted_at=attempted_at))
    message["Message-ID"] = message_id_for(config.from_address)
    return message


__all__ = [
    "SMTP_DRILL_HEADER",
    "SMTP_DRILL_SUBJECT",
    "TEST_SEND_HEADER",
    "TEST_SEND_SUBJECT_PREFIX",
    "LiveSmtpTransport",
    "RecordingSmtpTransport",
    "SmtpTransport",
    "build_smtp_transport",
    "build_smtp_drill_message",
    "build_transport_check_message",
    "message_id_for",
]
