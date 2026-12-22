"""Render reachability and privacy rails for named member connections (#450 S6)."""

from __future__ import annotations

import ast
import re
from datetime import UTC, date, datetime
from io import BytesIO
from pathlib import Path

import pytest
from pypdf import PdfReader
from test_issue_400_hybrid_layouts import _quiet_second_profile_doc, _rich_single_profile_doc

from mip_assembler import check_grounding, render_pdf
from mip_assembler.digest import _candidate_rows
from mip_assembler.dossier import DossierInputs, build_dossier
from mip_assembler.html import prepare_hybrid_dossier_view, render_html
from mip_assembler.markdown import render_markdown
from mip_contracts.connection_projection import (
    FORBIDDEN_RELATIONSHIP_WORDS,
    BookingDetail,
    ConnectionAvailability,
    ConnectionEvidenceRef,
    ConnectionKind,
    ConnectionKindSummary,
    ConnectionSkip,
    ConnectionSkipReason,
    ConnectionStatus,
    HouseholdConnections,
    NamedConnection,
    NeighborDetail,
    RelationshipDetail,
    ReportedRelationshipDetail,
)
from mip_contracts.digest import ScoredRecordView
from mip_contracts.domain import HouseholdSnapshot, ScoreRow
from mip_contracts.enums import Quadrant, RenderKind, SentenceKind, Tier
from mip_contracts.graph_core import NeighborBand
from mip_contracts.ids import HouseholdId, PersonId
from mip_contracts.relationships import (
    RelationshipConfidence,
    RelationshipOrigin,
    RelationshipType,
)
from mip_contracts.render import GroundedSentence, RenderDoc, RenderSection

NOW = datetime(2026, 9, 9, tzinfo=UTC)
HOUSEHOLD = HouseholdId("candidate-450")
MEMBER_HOUSEHOLD = HouseholdId("member-450")
ROOT = Path(__file__).parents[3]


def _connections() -> HouseholdConnections:
    connection = NamedConnection(
        household_id=HOUSEHOLD,
        counterpart_person_id=PersonId("member-person-450"),
        counterpart_household_id=MEMBER_HOUSEHOLD,
        counterpart_display_name="Morgan Member",
        kind=ConnectionKind.neighbor_proximity,
        status=ConnectionStatus.possible,
        detail=NeighborDetail(band=NeighborBand.same_street, distance_meters=100),
        evidence=(
            ConnectionEvidenceRef(
                evidence_id="edge-450-neighbor",
                evidence_kind="graph_edge",
                source_label="Club property record",
                source_ref="https://records.example.test/450/property",
                source_date=date(2026, 9, 1),
            ),
        ),
        strength=0.5,
        strength_band="strong",
        as_of=NOW,
    )
    by_kind = tuple(
        ConnectionKindSummary(
            kind=kind,
            availability=(
                ConnectionAvailability.populated
                if kind is ConnectionKind.neighbor_proximity
                else ConnectionAvailability.source_inactive
                if kind is ConnectionKind.rfid_copresence
                else ConnectionAvailability.not_derived
                if kind is ConnectionKind.institutional_path
                else ConnectionAvailability.no_evidence
            ),
            count=1 if kind is ConnectionKind.neighbor_proximity else 0,
            connections=(connection,) if kind is ConnectionKind.neighbor_proximity else (),
        )
        for kind in ConnectionKind
    )
    return HouseholdConnections(household_id=HOUSEHOLD, as_of=NOW, by_kind=by_kind)


def test_connection_block_reaches_markdown_and_client_html_without_audit_ids() -> None:
    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
            connections=_connections(),
            generated_at=NOW,
        )
    )
    markdown = render_markdown(doc)
    html = render_html(doc)

    assert "Member connections" in markdown
    assert "Morgan Member" in markdown
    assert "Lives nearby" in markdown
    assert "evidence_ids=edge-450-neighbor" in markdown
    assert "No other connection kinds on record" in markdown
    assert "https://records.example.test/450/property" in markdown
    assert "Morgan Member" in html
    assert "- No other connection kinds on record" not in html
    assert "Lives nearby" in html
    assert 'class="connection-status">Possible connection</span>' in html
    assert "Club property record" in html
    assert "2026-09-01" in html
    assert "edge-450-neighbor" not in html
    assert "strength=0.5" not in html
    assert "-100.2500" not in html
    assert (
        check_grounding(doc, HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450")) == []
    )
    view = prepare_hybrid_dossier_view(doc)
    assert view.connections is not None
    rendered_connection = " ".join(
        f"{line.status} {line.text}" for line in view.connections.lines
    ).lower()
    assert set(re.findall(r"\b[a-z-]+\b", rendered_connection)).isdisjoint(
        FORBIDDEN_RELATIONSHIP_WORDS
    )


def test_connection_audit_keeps_all_ids_and_unverified_type_out_of_client_html() -> None:
    possible_report = NamedConnection(
        household_id=HOUSEHOLD,
        counterpart_person_id=PersonId("member-person-450"),
        counterpart_household_id=MEMBER_HOUSEHOLD,
        counterpart_display_name="Morgan Member",
        kind=ConnectionKind.sourced_relationship,
        status=ConnectionStatus.possible,
        detail=ReportedRelationshipDetail(
            reported_relationship_type=RelationshipType.SIBLING,
            confidence=RelationshipConfidence.probable,
        ),
        evidence=(
            ConnectionEvidenceRef(
                evidence_id="relationship-fact-private-450",
                evidence_kind="relationship_fact",
                source_label="Public source",
                source_ref="https://records.example.test/450/report",
                source_date=date(2026, 9, 1),
            ),
        ),
        as_of=NOW,
    )
    table = _table(possible_report)
    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
            connections=table,
            generated_at=NOW,
        )
    )

    markdown = render_markdown(doc)
    html = render_html(doc)

    assert "relationship-fact-private-450" in markdown
    assert "reported as SIBLING (unverified)" in markdown
    assert "relationship-fact-private-450" not in html
    assert "SIBLING" not in html
    assert "sibling" not in re.sub(r"<[^>]+>", " ", html).lower()
    assert "https://records.example.test/450/report" in markdown
    assert "https://records.example.test/450/report" in html


def test_relationship_projection_skips_are_markdown_audit_only() -> None:
    table = _table().model_copy(
        update={
            "skips": (
                ConnectionSkip(
                    evidence_id="relationship-skip-450",
                    reason=ConnectionSkipReason.endpoint_unresolvable,
                    endpoint_ids=("subject-node-private-450",),
                ),
            )
        }
    )
    doc = build_dossier(
        DossierInputs(
            snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
            connections=table,
            generated_at=NOW,
        )
    )

    markdown = render_markdown(doc)
    html = render_html(doc)
    assert "relationship-skip-450" in markdown
    assert "endpoint_unresolvable" in markdown
    assert "subject-node-private-450" in markdown
    assert "relationship-skip-450" not in html
    assert "subject-node-private-450" not in html


def test_possible_relationship_word_is_refused_before_it_can_reach_rendered_text() -> None:
    with pytest.raises(ValueError, match="possible connection carries no relationship label"):
        connection = NamedConnection(
            household_id=HOUSEHOLD,
            counterpart_person_id=PersonId("member-person-450"),
            counterpart_household_id=MEMBER_HOUSEHOLD,
            counterpart_display_name="Morgan Member",
            kind=ConnectionKind.neighbor_proximity,
            status=ConnectionStatus.possible,
            relation_label="Sibling",
            detail=NeighborDetail(band=NeighborBand.same_street, distance_meters=100),
            evidence=(
                ConnectionEvidenceRef(
                    evidence_id="edge-invalid-450",
                    evidence_kind="graph_edge",
                    source_label="Club property record",
                    source_date=date(2026, 9, 1),
                ),
            ),
            strength=0.5,
            strength_band="strong",
            as_of=NOW,
        )
        render_html(
            build_dossier(
                DossierInputs(
                    snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
                    connections=_table(connection),
                    generated_at=NOW,
                )
            )
        )


def test_declared_relationship_and_booking_use_status_qualified_evidence_sentences() -> None:
    declared = NamedConnection(
        household_id=HOUSEHOLD,
        counterpart_person_id=PersonId("member-person-450"),
        counterpart_household_id=MEMBER_HOUSEHOLD,
        counterpart_display_name="Morgan Member",
        kind=ConnectionKind.declared_relationship,
        status=ConnectionStatus.declared,
        relation_label="Parent",
        detail=RelationshipDetail(
            kind=ConnectionKind.declared_relationship,
            relationship_type=RelationshipType.PARENT,
            confidence=RelationshipConfidence.confirmed,
            origin=RelationshipOrigin.first_party,
        ),
        evidence=(
            ConnectionEvidenceRef(
                evidence_id="declared-450",
                evidence_kind="relationship_fact",
                source_label="Club record",
                source_date=date(2026, 9, 1),
            ),
        ),
        as_of=NOW,
    )
    booking = NamedConnection(
        household_id=HOUSEHOLD,
        counterpart_person_id=PersonId("member-person-450"),
        counterpart_household_id=MEMBER_HOUSEHOLD,
        counterpart_display_name="Morgan Member",
        kind=ConnectionKind.shared_booking,
        status=ConnectionStatus.possible,
        detail=BookingDetail(
            distinct_bookings=1,
            first_seen=date(2026, 1, 3),
            last_seen=date(2026, 2, 4),
        ),
        evidence=(
            ConnectionEvidenceRef(
                evidence_id="booking-edge-450",
                evidence_kind="graph_edge",
                source_label="Shared booking",
                source_date=date(2026, 9, 1),
                underlying_event_keys=("booking-450",),
            ),
        ),
        strength=0.3,
        strength_band="moderate",
        as_of=NOW,
    )
    markdown = render_markdown(
        build_dossier(
            DossierInputs(
                snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
                connections=_table(declared, booking),
                generated_at=NOW,
            )
        )
    )

    assert "Club record: Morgan Member — Relationship on record (parent)." in markdown
    assert (
        "Possible connection: Morgan Member — Shared booking. 1 shared booking "
        "from 2026-01-03 to 2026-02-04" in markdown
    )


def _table(*connections: NamedConnection) -> HouseholdConnections:
    return HouseholdConnections(
        household_id=HOUSEHOLD,
        as_of=NOW,
        by_kind=tuple(
            ConnectionKindSummary(
                kind=kind,
                availability=(
                    ConnectionAvailability.populated
                    if any(connection.kind is kind for connection in connections)
                    else ConnectionAvailability.source_inactive
                    if kind is ConnectionKind.rfid_copresence
                    else ConnectionAvailability.not_derived
                    if kind is ConnectionKind.institutional_path
                    else ConnectionAvailability.no_evidence
                ),
                count=sum(connection.kind is kind for connection in connections),
                connections=tuple(
                    connection for connection in connections if connection.kind is kind
                ),
            )
            for kind in ConnectionKind
        ),
    )


def test_profiled_client_places_connections_once_after_both_profile_canvases() -> None:
    connection_section = next(
        section
        for section in build_dossier(
            DossierInputs(
                snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
                connections=_connections(),
                generated_at=NOW,
            )
        ).sections
        if section.name == "connections"
    )
    doc = RenderDoc(
        kind=RenderKind.dossier,
        household=HOUSEHOLD,
        title="Candidate 450 Household",
        generated_at=NOW,
        sections=[
            RenderSection(
                name="profile:adult-a:identity",
                sentences=[
                    GroundedSentence(text="Profile: Adult A", kind=SentenceKind.boilerplate)
                ],
            ),
            RenderSection(
                name="profile:adult-b:identity",
                sentences=[
                    GroundedSentence(text="Profile: Adult B", kind=SentenceKind.boilerplate)
                ],
            ),
            connection_section,
        ],
    )

    html = render_html(doc)
    assert html.count('class="connections"') == 1
    assert html.count("Morgan Member") == 1
    assert html.index("Adult B") < html.index('class="connections"')


def test_connection_block_and_seven_empty_kinds_stay_within_client_page_budgets() -> None:
    connection_section = next(
        section
        for section in build_dossier(
            DossierInputs(
                snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
                connections=_connections(),
                generated_at=NOW,
            )
        ).sections
        if section.name == "connections"
    )
    thin = _rich_single_profile_doc().model_copy(deep=True)
    profiled = _quiet_second_profile_doc().model_copy(deep=True)
    thin.sections.append(connection_section)
    profiled.sections.append(
        next(
            section
            for section in build_dossier(
                DossierInputs(
                    snapshot=HouseholdSnapshot(household_id=HOUSEHOLD, label="Candidate 450"),
                    connections=_table(),
                    generated_at=NOW,
                )
            ).sections
            if section.name == "connections"
        )
    )

    assert len(PdfReader(BytesIO(render_pdf(thin))).pages) == 1
    assert len(PdfReader(BytesIO(render_pdf(profiled))).pages) <= 2


def test_production_dossier_and_digest_paths_call_household_connections() -> None:
    targets = {
        ROOT / "packages/assembler/src/mip_assembler/__init__.py": "assemble_dossier",
        ROOT / "packages/orchestrator/src/mip_orchestrator/bridges.py": "build_digest_inputs",
    }
    for path, function_name in targets.items():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        function = next(
            node
            for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == function_name
        )
        called = {
            node.func.id
            for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        if function_name == "build_digest_inputs":
            assert "bridge_entrypoint" in called
            assert any(
                isinstance(node, ast.Constant) and node.value == "household_connections"
                for node in ast.walk(function)
            )
        else:
            assert "household_connections" in called


def test_digest_candidate_row_reaches_the_frozen_pick() -> None:
    score = ScoreRow(
        household_id=HOUSEHOLD,
        fit=0.4,
        evidence_strength=40,
        completeness=0.4,
        quadrant=Quadrant.promising_thin,
        tier=Tier.B,
        model_version="test",
        computed_at=NOW,
    )
    rows = _candidate_rows(
        ScoredRecordView(
            household=HOUSEHOLD,
            label="Candidate 450",
            score=score,
            connection=_connections().digest_pick(),
        )
    )

    assert rows[-1].text == "Possible connection: Morgan Member — Lives nearby"
    assert rows[-1].connection_evidence is True


def test_digest_omits_connection_row_when_no_pick_exists() -> None:
    score = ScoreRow(
        household_id=HOUSEHOLD,
        fit=0.4,
        evidence_strength=40,
        completeness=0.4,
        quadrant=Quadrant.promising_thin,
        tier=Tier.B,
        model_version="test",
        computed_at=NOW,
    )
    rows = _candidate_rows(
        ScoredRecordView(household=HOUSEHOLD, label="Candidate 450", score=score)
    )

    assert not any(row.connection_evidence for row in rows)
