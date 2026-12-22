"""A recording SMTP transport, named as a config entry point.

``runtime.stage_settings.dossier.build_smtp_transport_entrypoint`` points here. This is the
seam the live path deliberately does not have: the factory in ``mip_delivery.transport``
builds a live transport and nothing else, so the only way to a recorded send is to name a
different factory — the same swap ``gates_entrypoint`` and ``render_html_entrypoint``
already demonstrate.
"""

from __future__ import annotations

from typing import Any

from mip_delivery.transport import RecordingSmtpTransport

SENT = RecordingSmtpTransport()


def recording_transport(config: Any = None, **_: Any) -> RecordingSmtpTransport:
    """Matches ``build_smtp_transport(config)``'s call shape."""
    return SENT


def reset() -> None:
    SENT.sent_messages.clear()
    SENT.raise_on_send = None
