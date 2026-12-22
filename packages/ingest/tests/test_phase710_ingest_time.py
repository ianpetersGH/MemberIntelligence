from datetime import date

from mip_ingest.canonical import minimize_person


def test_future_dob_is_rejected_not_under_20() -> None:
    errors: list[str] = []
    minimized = minimize_person(
        {"name": "Future Person", "dob": "2027-01-01"},
        today=date(2026, 8, 4),
        errors=errors,
    )
    assert minimized == {"name": "Future Person"}
    assert errors == ["future DOB rejected during ingest; birth-date fact not written"]
