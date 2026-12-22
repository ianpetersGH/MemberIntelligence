"""Durable recorded seams used only by the Phase 5.1 process audit."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import Any

from mip_delivery import EmailDelivery, RecordingSmtpTransport

INCIDENT_URL = "https://fixture.example.test/incident-feed.xml"
PROCESS_FEED_ID = "fastlane-process-fixture"


class DurableRecordedIncidentTransport:
    """A config-loaded cassette transport; it cannot make a network request."""

    def __init__(self, *, responses: dict[str, bytes | str]) -> None:
        self.responses = responses
        self.requests: list[str] = []

    def get(self, url: str) -> bytes:
        self.requests.append(url)
        if url != INCIDENT_URL:
            raise RuntimeError(f"unrecorded incident-feed request: {url}")
        # The subprocess exercises the live daemon clock. Keep this recorded event inside
        # the fifteen-minute pre-transport SLA instead of making a fixture timestamp an
        # accidental permanent SLA breach.
        published = os.environ.get("MIP_FIXTURE_PUBLISHED_AT", datetime.now(tz=UTC).isoformat())
        return (
            "<rss xmlns:geo='http://www.w3.org/2003/01/geo/wgs84_pos#'><channel><item><title>Jordan Vale at Synthetic Labs incident</title>"
            "<link>https://news.example.test/incidents/1</link>"
            f"<pubDate>{published}</pubDate>"
            "<geo:lat>40.0</geo:lat><geo:long>-100.0</geo:long>"
            "</item></channel></rss>"
        ).encode()


def build_recording_delivery(
    *, store: Any, config: Any, recover_on_init: bool = True
) -> EmailDelivery:
    """The production email channel with its ordinary recording transport seam."""
    return EmailDelivery(
        store,
        transport=RecordingSmtpTransport(),
        config=config.delivery.email,
        alert_recipient_allowlist=config.delivery.alert_recipient_allowlist,
        recover_on_init=recover_on_init,
    )
