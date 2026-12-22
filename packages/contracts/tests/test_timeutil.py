from datetime import UTC, datetime

import pytest

from mip_contracts.timeutil import parse_client_datetime, require_aware, to_utc, utc_today


def test_require_aware_rejects_naive_datetimes() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        require_aware(datetime(2026, 8, 4, 12))


def test_to_utc_converts_instead_of_relabeling() -> None:
    assert to_utc(datetime.fromisoformat("2026-08-04T12:00:00+02:00")) == datetime(
        2026, 8, 4, 10, tzinfo=UTC
    )


def test_parse_client_datetime_requires_an_offset_and_returns_utc() -> None:
    assert parse_client_datetime("2026-08-04T12:00:00+02:00") == datetime(
        2026, 8, 4, 10, tzinfo=UTC
    )
    with pytest.raises(ValueError, match="timezone-aware"):
        parse_client_datetime("2026-08-04T12:00:00")


def test_utc_today_returns_a_date() -> None:
    assert utc_today().isoformat()
