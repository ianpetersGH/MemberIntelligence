from __future__ import annotations

from datetime import UTC, datetime

from mip_assembler.dossier import DossierInputs, build_dossier, section_named
from mip_contracts.domain import HouseholdSnapshot
from mip_contracts.enums import SourceKind
from mip_contracts.ids import HouseholdId
from mip_contracts.render import FamilyContextLine
from mip_gates.assertions import check_render


def test_family_section_passes_existing_render_gates_with_sourced_lines_only() -> None:
    inputs = DossierInputs(
        snapshot=HouseholdSnapshot(
            household_id=HouseholdId("household-family"),
            label="Family household",
        ),
        family_context=[
            FamilyContextLine(
                slot="children_age_bands",
                text="Children age bands: 6–12 and 13–17.",
                source_kind=SourceKind.club_export,
                source_ref="club-export://crm/family-42",
                source_date="2026-08-01",
                contains_minor_detail=True,
            ),
            FamilyContextLine(
                slot="multi_generation_tie",
                text="Adult child household surfaced through member parent.",
                source_kind=SourceKind.club_export,
                source_ref="club-export://crm/family-42",
                source_date="2026-08-01",
            ),
        ],
        generated_at=datetime(2026, 8, 9, tzinfo=UTC),
    )

    document = build_dossier(inputs)

    family = section_named(document, "family_context")
    assert family is not None
    assert len(family.rows) == 2
    assert check_render(document) == []
