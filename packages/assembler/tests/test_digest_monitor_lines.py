"""Digest delivery for current-provider monitor events."""

from datetime import UTC, date, datetime

from mip_assembler import assemble_digest, render_markdown
from mip_contracts.digest import DigestInputs, EventSummary
from mip_contracts.enums import (
    AgeLabel,
    DevelopmentClass,
    MemberFollowerSignalCategory,
    TimeBasis,
)
from mip_contracts.ingest import DateRange

PERIOD = DateRange(start=date(2026, 9, 1), end=date(2026, 9, 6))
SEEN = datetime(2026, 9, 6, 10, 30, tzinfo=UTC)


def _render(event: EventSummary) -> str:
    return render_markdown(
        assemble_digest(PERIOD, inputs=DigestInputs(period=PERIOD, member_follower_signals=[event]))
    )


def test_monitor_lines_render_delivery_class_source_and_each_time_label() -> None:
    """M5 labels the held digest line without converting any event into an alert."""

    urgent = _render(
        EventSummary(
            event_id="urgent-late",
            person_label="Avery Member",
            kind="awareness",
            summary="A sourced bereavement notice was observed.",
            occurred_at=datetime(2026, 8, 30, tzinfo=UTC),
            first_seen_at=SEEN,
            source_url="https://news.test/bereavement",
            category=MemberFollowerSignalCategory.sensitive,
            age_label=AgeLabel.late,
            time_basis=TimeBasis.published_stated,
            development_class=DevelopmentClass.urgent,
        )
    )
    source_dated = _render(
        EventSummary(
            event_id="celebratory-within-week",
            person_label="Avery Member",
            kind="milestone",
            summary="Appointed board chair.",
            occurred_at=datetime(2026, 9, 3, tzinfo=UTC),
            first_seen_at=SEEN,
            source_url="https://news.test/appointment",
            category=MemberFollowerSignalCategory.celebratory,
            age_label=AgeLabel.within_week,
            time_basis=TimeBasis.source_dated_day,
            development_class=DevelopmentClass.ordinary,
        )
    )
    unknown = _render(
        EventSummary(
            event_id="unknown-time",
            person_label="Avery Member",
            kind="milestone",
            summary="Received a public honour.",
            occurred_at=SEEN,
            first_seen_at=SEEN,
            source_url="https://news.test/honour",
            category=MemberFollowerSignalCategory.celebratory,
            age_label=AgeLabel.time_unknown,
            time_basis=TimeBasis.first_seen_only,
            development_class=DevelopmentClass.ordinary,
        )
    )

    assert "Urgent (late) Member Follower Signal" in urgent
    assert "https://news.test/bereavement" in urgent
    assert "published 2026-08-30, seen 2026-09-06, late" in urgent
    assert "Priority Member Follower Signal" not in urgent
    assert "Member Follower Signal · Celebratory" in source_dated
    assert "(source dated 2026-09-03, seen 2026-09-06, within week)" in source_dated
    assert "published 2026-09-03" not in source_dated
    assert "https://news.test/appointment" in source_dated
    assert "(time unknown; seen 2026-09-06)" in unknown
    assert "published" not in unknown
    assert "https://news.test/honour" in unknown


def test_first_seen_only_never_renders_a_bare_date_as_publication() -> None:
    """Adversarially pin the missing-source-time guard on the production renderer."""

    rendered = _render(
        EventSummary(
            event_id="only-seen",
            person_label="Avery Member",
            kind="milestone",
            summary="Undated source item.",
            occurred_at=SEEN,
            first_seen_at=SEEN,
            source_url="https://news.test/undated",
            age_label=AgeLabel.time_unknown,
            time_basis=TimeBasis.first_seen_only,
        )
    )

    assert "time unknown; seen 2026-09-06" in rendered
    assert "(2026-09-06)" not in rendered
