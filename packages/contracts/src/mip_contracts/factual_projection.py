"""Pure fallback projection shared by assembler, gate and persistence guards."""

from __future__ import annotations

import hashlib
import json

from .render import RenderDoc, RenderLine, RenderSection
from .render_review import FactualFallbackPacket


def render_checksum(doc: RenderDoc) -> str:
    """Canonical JSON identity of the exact persisted row document."""
    return hashlib.sha256(
        json.dumps(
            doc.model_dump(mode="json"), ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


def project_fallback(doc: RenderDoc, packet: FactualFallbackPacket) -> RenderDoc:
    """Project facts into rows; no prose, assessment, coverage, header or source prose."""
    if packet.render_id != doc.render_id or packet.household != doc.household:
        raise ValueError("fallback packet belongs to another render")
    sections: dict[str, RenderSection] = {}
    for fact in packet.facts:
        section = sections.setdefault(fact.section, RenderSection(name=fact.section))
        original = next(
            (
                line
                for source_section in doc.sections
                if source_section.name == fact.section
                for line in source_section.rows
                if line.slot == fact.slot
                and (line.source_url or "") == fact.source_url
                and line.source_date == fact.source_date
                and line.source_event_id == fact.source_event_id
            ),
            None,
        )
        if original is None:
            raise ValueError("fallback fact is not a subset of the source render")
        section.rows.append(
            original.model_copy(update={"text": fact.text, "provenance": fact.provenance})
        )
    for exclusion in packet.excluded:
        if exclusion.reason_code != "unknown_gap":
            continue
        section_name, _, index = exclusion.line_ref.rpartition(":row:")
        source_section = next(section for section in doc.sections if section.name == section_name)
        line = source_section.rows[int(index)]
        section = sections.setdefault(section_name, RenderSection(name=section_name))
        section.rows.append(RenderLine(slot=line.slot, state_glyph="?", text="Unknown"))
    return RenderDoc(
        render_id=doc.render_id,
        evaluation_run_id=doc.evaluation_run_id,
        kind=doc.kind,
        household=doc.household,
        person_id=doc.person_id,
        event_id=doc.event_id,
        period=doc.period,
        generated_at=doc.generated_at,
        title="Source-backed facts",
        sections=list(sections.values()),
    )
