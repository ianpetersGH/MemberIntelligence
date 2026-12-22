"""Render-side assessment contract tests for #519 S1."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from mip_contracts.birth_date import BirthDatePrecision, VerifiedBirthDate
from mip_contracts.contact import ContactSourceKind
from mip_contracts.enums import RenderKind
from mip_contracts.evidence import EvidenceSubjectAttribution
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.render import (
    RENDER_SCHEMA_VERSION,
    RenderAssessment,
    RenderContact,
    RenderDimension,
    RenderDoc,
)


def _dimensions() -> tuple[RenderDimension, ...]:
    return (
        RenderDimension(
            dimension="capacity",
            title="Capacity",
            state="observed",
            value=0.8,
            confidence=0.9,
            unavailable_reason=None,
            statement="Capacity is supported by a dated public record.",
            contributing_event_keys=("capacity-1",),
        ),
        RenderDimension(
            dimension="engagement",
            title="Engagement",
            state="unknown",
            value=None,
            confidence=0.1,
            unavailable_reason=None,
            statement="No current engagement evidence is recorded.",
        ),
        RenderDimension(
            dimension="use_case_fit",
            title="Use-case fit",
            state="sparse_positive",
            value=0.4,
            confidence=0.5,
            unavailable_reason=None,
            statement="A dated record indicates a possible fit.",
            contributing_event_keys=("fit-1",),
        ),
        RenderDimension(
            dimension="regional_attachment",
            title="Regional attachment",
            state="unavailable",
            value=None,
            confidence=0.0,
            unavailable_reason="No admissible regional source is available.",
            statement="Regional attachment cannot be assessed from the available sources.",
        ),
        RenderDimension(
            dimension="member_relationships",
            title="Member relationships",
            state="confirmed_low",
            value=0.2,
            confidence=0.8,
            unavailable_reason=None,
            statement="A dated record confirms limited member relationships.",
            contributing_event_keys=("relationship-1",),
        ),
        RenderDimension(
            dimension="buying_readiness",
            title="Buying readiness",
            state="conflicting",
            value=0.5,
            confidence=0.4,
            unavailable_reason=None,
            statement="Dated records provide conflicting readiness signals.",
            contributing_event_keys=("readiness-1",),
        ),
    )


def _assessment(**changes: object) -> RenderAssessment:
    payload: dict[str, object] = {
        "weights_version": "sixdim-provisional-1",
        "kind": "provisional_heuristic",
        "opportunity_point": 72.0,
        "ranking_opportunity_point": 68.0,
        "readiness_state": "signal",
        "readiness_point": 42.0,
        "confidence": 0.7,
        "completeness": 0.6,
        "unavailable_share": 1 / 6,
        "assessment_state": "partial",
        "lane": "ranked",
        "dimensions": _dimensions(),
        "caps_applied": ("family_proxy_max",),
        "as_of": "2026-09-10T12:00:00Z",
    }
    payload.update(changes)
    return RenderAssessment.model_validate(payload)


def test_render_assessment_round_trips_through_render_doc_json() -> None:
    original = RenderDoc(kind=RenderKind.dossier, assessment=_assessment())

    restored = RenderDoc.model_validate_json(original.model_dump_json())

    assert restored == original
    assert restored.render_schema_version == RENDER_SCHEMA_VERSION


def test_contact_and_audit_birth_date_round_trip_on_render_v2() -> None:
    household = HouseholdId("household-render-v2")
    person = PersonId("person-render-v2")
    original = RenderDoc(
        kind=RenderKind.dossier,
        contacts=(
            RenderContact(
                kind="phone",
                value="202-555-0142",
                label="office",
                attribution=EvidenceSubjectAttribution.primary_person,
                source_title="Firm directory",
                source_date=date(2026, 9, 1),
                person_display="Dana Vale",
            ),
        ),
        verified_birth_dates=(
            VerifiedBirthDate(
                person_id=person,
                household_id=household,
                birth_date=date(1980, 4, 3),
                precision=BirthDatePrecision.exact,
                verified_by="roster-import",
                source_kind=ContactSourceKind.roster,
                source_ref="roster:2026",
                source_url=None,
                source_date=date(2026, 8, 31),
                recorded_at=datetime(2026, 9, 1, tzinfo=UTC),
            ),
        ),
    )

    restored = RenderDoc.model_validate_json(original.model_dump_json())

    assert restored == original
    assert restored.render_schema_version == "render-v2"


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        (RenderDimension, {"unexpected": "field"}),
        (RenderAssessment, {"unexpected": "field"}),
        (RenderDoc, {"unexpected": "field"}),
    ],
)
def test_render_assessment_models_forbid_extra_fields(
    model: type[RenderDimension] | type[RenderAssessment] | type[RenderDoc],
    payload: dict[str, str],
) -> None:
    with pytest.raises(ValueError, match="Extra inputs are not permitted"):
        model.model_validate(payload)


def test_render_assessment_requires_all_six_dimensions_in_declaration_order() -> None:
    with pytest.raises(ValueError, match="declaration order"):
        _assessment(dimensions=_dimensions()[::-1])

    with pytest.raises(ValueError, match="declaration order"):
        _assessment(dimensions=_dimensions()[:-1])


@pytest.mark.parametrize(
    ("state", "value"),
    [
        ("observed", None),
        ("unknown", 0.2),
        ("unavailable", 0.2),
    ],
)
def test_render_dimension_value_is_present_exactly_when_assessed(
    state: str, value: float | None
) -> None:
    payload = _dimensions()[0].model_dump()
    payload.update(state=state, value=value)

    with pytest.raises(ValueError, match="present exactly"):
        RenderDimension.model_validate(payload)


def test_render_assessment_rejects_ranking_above_opportunity() -> None:
    with pytest.raises(ValueError, match="cannot exceed"):
        _assessment(ranking_opportunity_point=72.1)


@pytest.mark.parametrize(
    ("assessment_state", "opportunity_point"),
    [
        ("unassessed", 1.0),
        ("partial", None),
    ],
)
def test_render_assessment_opportunity_is_missing_exactly_when_unassessed(
    assessment_state: str, opportunity_point: float | None
) -> None:
    with pytest.raises(ValueError, match="None exactly when assessment is unassessed"):
        _assessment(
            assessment_state=assessment_state,
            opportunity_point=opportunity_point,
            ranking_opportunity_point=None,
            lane="unassessed" if assessment_state == "unassessed" else "thin_evidence",
        )


def test_pre_assessment_render_doc_json_remains_valid() -> None:
    legacy = {
        "kind": "dossier",
        "title": "A render written before the assessment projection",
        "sections": [],
        "provenance_glyphs": True,
    }

    restored = RenderDoc.model_validate(legacy)

    assert restored.assessment is None
    assert restored.render_schema_version == RENDER_SCHEMA_VERSION


def test_render_contract_does_not_import_scoring_or_assembler() -> None:
    source = Path(__file__).parents[1] / "src/mip_contracts/render.py"
    module = ast.parse(source.read_text())
    imported_modules = {
        node.module
        for node in ast.walk(module)
        if isinstance(node, ast.ImportFrom) and node.module is not None
    }
    imported_modules.update(
        alias.name
        for node in ast.walk(module)
        if isinstance(node, ast.Import)
        for alias in node.names
    )

    assert not {
        module
        for module in imported_modules
        if "mip_scoring" in module or "mip_assembler" in module
    }
