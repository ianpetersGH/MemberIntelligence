"""``delivery`` — emission and attribution (Architecture B.14).

**MVP depth: STUB+.** "Delivery" means writing the md file to ``./out/`` and driving the
render row ``review_passed -> delivered``. The state machine is real (enforced by ``store``
and double-checked here); there are no channels.

The structural fact this component exists to preserve: **no send path to any subject exists
in code** (Tech §9, F9.7). :func:`check_recipient` ships before any transport does, the
recipient allowlist is config and holds the salesperson and the operator, and
:class:`FileDelivery` accepts exactly one channel — a file on the operator's own disk. There
is no method here that takes an address, and adding one would be a visible, deliberate
change rather than a configuration slip.

``push_alert`` uses the same SMTP email path and recipient allowlist as every other external
delivery. Priority Member Follower Signals change urgency and template, not transport.
"""

from __future__ import annotations

from mip_delivery.email_channel import (
    EMAIL_CHANNEL,
    EmailBody,
    EmailDelivery,
    build_alert_delivery,
    recover_smtp_delivery_receipts,
)
from mip_delivery.file_channel import (
    DEFAULT_OUTPUT_DIR,
    FILE_CHANNEL,
    DossierBody,
    FileDelivery,
    FileReconcileReport,
    check_recipient,
    reconcile_file_delivery,
)
from mip_delivery.transport import (
    SMTP_DRILL_HEADER,
    SMTP_DRILL_SUBJECT,
    TEST_SEND_HEADER,
    TEST_SEND_SUBJECT_PREFIX,
    LiveSmtpTransport,
    RecordingSmtpTransport,
    SmtpTransport,
    build_smtp_drill_message,
    build_smtp_transport,
    build_transport_check_message,
)

__all__ = [
    "DEFAULT_OUTPUT_DIR",
    "EMAIL_CHANNEL",
    "FILE_CHANNEL",
    "DossierBody",
    "FileReconcileReport",
    "EmailBody",
    "EmailDelivery",
    "build_alert_delivery",
    "FileDelivery",
    "LiveSmtpTransport",
    "RecordingSmtpTransport",
    "SmtpTransport",
    "SMTP_DRILL_HEADER",
    "SMTP_DRILL_SUBJECT",
    "TEST_SEND_HEADER",
    "TEST_SEND_SUBJECT_PREFIX",
    "build_smtp_transport",
    "build_smtp_drill_message",
    "build_transport_check_message",
    "check_recipient",
    "recover_smtp_delivery_receipts",
    "reconcile_file_delivery",
]
