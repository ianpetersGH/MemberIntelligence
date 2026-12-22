from __future__ import annotations

import ast
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from mip_features.builder import BuilderInputs
from mip_features.education import EducationBuilder, TableInstitutionCharacteristics
from packages.features.tests.fixtures.households import AS_OF, h_edu_two_adults

from mip_contracts.education import DegreeLevel, EducationRecordSubtype
from mip_contracts.features import MeasurementAvailability, MeasurementUnit
from mip_contracts.ids import ProfileId
from mip_contracts.person_profile import (
    PersonProfile,
    ProfileInstantiationBasis,
    ProfileResearchPosture,
)


def _inputs(
    *, source=None, posture: ProfileResearchPosture = ProfileResearchPosture.confirmed
) -> BuilderInputs:
    fixture = h_edu_two_adults()
    profiles = tuple(
        PersonProfile(
            profile_id=ProfileId(f"profile-{person}"),
            household_id=fixture.household_id,
            person_id=person,
            display_name=str(person),
            instantiation_basis=ProfileInstantiationBasis.first_party_declaration,
            instantiation_source_ref="fixture:profile",
            instantiated_at=datetime(2026, 9, 9, tzinfo=UTC),
            research_posture=posture,
            is_origin_profile=True,
        )
        for person in fixture.profiles
    )
    return BuilderInputs(
        fixture.household_id,
        profiles,
        fixture.records,
        (),
        institution_characteristics=source,
        as_of=AS_OF,
    )


def test_attendance_is_per_profile_and_unanchored_claims_contribute_nothing() -> None:
    attendance = [
        row
        for row in EducationBuilder().build(_inputs())
        if row.feature_key == "education_attendance"
    ]
    assert [(row.person_id, row.value) for row in attendance] == [
        ("h-edu-two-adults-adult-a", 1.0),
        ("h-edu-two-adults-adult-b", 1.0),
    ]
    assert all("Unrelated Name" not in row.explanation for row in attendance)


def test_no_table_is_unavailable_not_zero_or_name_derived() -> None:
    rows = [
        row
        for row in EducationBuilder().build(_inputs())
        if row.feature_key == "institution_characteristics"
    ]
    assert all(row.availability is MeasurementAvailability.unavailable_no_source for row in rows)
    assert all(row.value is None and row.band_low is None and row.band_high is None for row in rows)


def test_sourced_table_returns_bands_and_rejects_missing_source_url(tmp_path: Path) -> None:
    source_file = tmp_path / "characteristics.json"
    source_file.write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "institution_key": "northbridge-university",
                        "source_url": "https://source.invalid/northbridge",
                        "as_of_year": 2025,
                        "characteristic": "completion_measure",
                        "unit": "ratio",
                        "band_low": 0.7,
                        "band_high": 0.8,
                    },
                    {
                        "institution_key": "another-institution",
                        "source_url": "https://source.invalid/another",
                        "as_of_year": 2025,
                        "characteristic": "completion_measure",
                        "unit": "ratio",
                        "band_low": 0.6,
                        "band_high": 0.7,
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    rows = [
        row
        for row in EducationBuilder().build(
            _inputs(source=TableInstitutionCharacteristics.from_json(source_file))
        )
        if row.feature_key == "institution_characteristics"
    ]
    assert all(
        (row.band_low, row.band_high, row.unit) == (0.7, 0.8, MeasurementUnit.ratio) for row in rows
    )
    assert all("https://source.invalid/northbridge" in row.explanation for row in rows)
    source_file.write_text(
        json.dumps(
            {
                "rows": [
                    {
                        "institution_key": "absent-institution",
                        "source_url": "https://source.invalid/absent",
                        "as_of_year": 2025,
                        "characteristic": "completion_measure",
                        "unit": "ratio",
                        "value": 0.8,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    assert all(
        row.availability is MeasurementAvailability.unavailable_no_source
        for row in EducationBuilder().build(
            _inputs(source=TableInstitutionCharacteristics.from_json(source_file))
        )
        if row.feature_key == "institution_characteristics"
    )
    bad = tmp_path / "bad.csv"
    bad.write_text(
        "institution_key,source_url,as_of_year,characteristic,unit,value\nnorthbridge-university,,2025,completion_measure,ratio,0.8\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="source_url"):
        TableInstitutionCharacteristics.from_csv(bad)


def test_equally_current_incomparable_table_rows_remain_unavailable(tmp_path: Path) -> None:
    source_file = tmp_path / "ambiguous-characteristics.json"
    source_file.write_text(
        json.dumps(
            [
                {
                    "institution_key": "northbridge-university",
                    "source_url": "https://source.invalid/one",
                    "as_of_year": 2025,
                    "characteristic": "completion_measure",
                    "unit": "ratio",
                    "value": 0.7,
                },
                {
                    "institution_key": "northbridge-university",
                    "source_url": "https://source.invalid/two",
                    "as_of_year": 2025,
                    "characteristic": "completion_measure",
                    "unit": "ratio",
                    "value": 0.8,
                },
            ]
        ),
        encoding="utf-8",
    )
    rows = [
        row
        for row in EducationBuilder().build(
            _inputs(source=TableInstitutionCharacteristics.from_json(source_file))
        )
        if row.feature_key == "institution_characteristics"
    ]
    assert all(row.availability is MeasurementAvailability.unavailable_no_source for row in rows)


def test_honorary_degree_is_excluded_from_the_production_attendance_path() -> None:
    fixture = h_edu_two_adults()
    first = fixture.records[0]
    detail = first.detail
    assert detail is not None
    honorary = first.model_copy(
        update={
            "detail": detail.model_copy(
                update={
                    "subtype": EducationRecordSubtype.honorary_degree,
                    "degree_level": DegreeLevel.honorary,
                }
            )
        }
    )
    inputs = _inputs()
    rows = EducationBuilder().build(
        inputs.__class__(
            inputs.household_id,
            inputs.profiles,
            (honorary, inputs.records[1], inputs.records[2]),
            inputs.relationship_edges,
            institution_characteristics=inputs.institution_characteristics,
            as_of=inputs.as_of,
        )
    )
    first_attendance = next(
        row
        for row in rows
        if row.person_id.endswith("adult-a") and row.feature_key == "education_attendance"
    )
    assert first_attendance.availability is MeasurementAvailability.unavailable_no_source


def test_ambiguous_identity_never_creates_a_positive_measurement() -> None:
    rows = EducationBuilder().build(_inputs(posture=ProfileResearchPosture.ambiguous))
    assert all(
        row.availability is MeasurementAvailability.unavailable_identity_unconfirmed for row in rows
    )
    assert all(row.value is None for row in rows)


def test_builder_has_no_institution_literals_or_rank_numbers() -> None:
    tree = ast.parse(
        Path(__file__).parents[1].joinpath("src/mip_features/education.py").read_text()
    )
    strings = {
        node.value.lower()
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }
    assert not {"harvard", "yale", "stanford", "northbridge university"} & strings
    assert not any("rank" in value or "selectivity" in value for value in strings)
