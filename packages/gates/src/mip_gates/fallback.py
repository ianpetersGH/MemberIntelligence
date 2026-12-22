"""Fail-closed source selection for review outages (X27)."""

from __future__ import annotations

import re
from typing import Literal, cast

from pydantic import ValidationError

from mip_contracts.enums import IdentityStatus, ResolvedBy, SlotState
from mip_contracts.errors import (
    ConfigError,
    LLMPreDispatchFailure,
    LLMRefused,
    LLMSchemaError,
    LLMTimeout,
)
from mip_contracts.ids import PersonId
from mip_contracts.render import RenderDoc, RenderSection
from mip_contracts.render_review import (
    ExcludedLine,
    FactualFallbackPacket,
    FallbackFact,
    ReviewFailureClass,
)

from .assertions import (
    RenderContext,
    assert_render_free_of_recommended_action,
    assert_render_lines_sourced_and_dated,
)

FALLBACK_SUITE_VERSION = "factual-fallback-v1"
_NOTE_PREFIX = "vault://note-source/"
_MARKERS = re.compile(r"\b(?:verified|confirmed)\b\s*:?\s*|\[checked\]\s*:?\s*", re.I)


def classify_failure(exc: Exception) -> ReviewFailureClass:
    if isinstance(exc, (LLMPreDispatchFailure, ConfigError)):
        return ReviewFailureClass.route_forbidden
    if _has_timeout_cause(exc):
        return ReviewFailureClass.timeout
    if isinstance(exc, (ValidationError, LLMSchemaError)):
        return ReviewFailureClass.malformed_response
    if isinstance(exc, LLMRefused):
        return ReviewFailureClass.refusal
    return ReviewFailureClass.outage


def _has_timeout_cause(exc: BaseException) -> bool:
    """Classify adapter timeouts from their preserved causal chain, never error text."""
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if (
            isinstance(current, (LLMTimeout, TimeoutError))
            or type(current).__name__.endswith("TimeoutError")
            or type(current).__name__ == "TimeoutExpired"
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def build_factual_fallback(doc: RenderDoc, context: RenderContext | None) -> FactualFallbackPacket:
    if doc.render_id is None or doc.household is None:
        raise ValueError("factual fallback requires a persisted household render")
    facts: list[FallbackFact] = []
    excluded: list[ExcludedLine] = []
    seen: set[tuple[str, str, str]] = set()
    for section in doc.sections:
        narrative = any(
            word in section.name.lower()
            for word in (
                "short_version",
                "narrative",
                "thesis",
                "connection",
                "outreach",
                "reason_chip",
            )
        )
        for index, _sentence in enumerate(section.sentences):
            excluded.append(
                ExcludedLine(
                    line_ref=f"{section.name}:sentence:{index}", reason_code="sentence_ungrounded"
                )
            )
        for index, line in enumerate(section.rows):
            ref = f"{section.name}:row:{index}"
            reason: str | None = None
            slot = context.slot_for(line.slot, section_name=section.name) if context else None
            single = doc.model_copy(
                update={
                    "title": "",
                    "sections": [RenderSection(name=section.name, rows=[line])],
                    "assessment": None,
                }
            )
            source_error = assert_render_lines_sourced_and_dated(single, context=context)
            action_error = assert_render_free_of_recommended_action(single)
            note_ref = None
            text = line.text
            url = line.source_url or ""
            person = context.profile_person_for_section(section.name) if context else None
            expected_person = person or doc.person_id or (slot.person_id if slot else None)
            backing = (
                context.facts.get(slot.fact_ref) if context and slot and slot.fact_ref else None
            )
            if context is None or context.identity_status is not IdentityStatus.CONFIRMED:
                reason = "render_below_confirmed_identity"
            elif narrative or line.connection_evidence:
                reason = "sentence_ungrounded"
            elif (
                backing is not None
                and (
                    backing.household_id not in {None, doc.household}
                    or (
                        expected_person is not None
                        and backing.person_id not in {None, expected_person}
                    )
                    or (
                        not line.non_scoring_evidence
                        and backing.body.get("amount_kind") in {"firm", "fund", "foundation"}
                    )
                )
                or "family_context" in section.name
                and not re.search(
                    r"\b(?:mother|father|parent|spouse|partner|child|children|sibling|relative|family)\b",
                    line.text,
                    re.I,
                )
            ):
                reason = "sentence_value_mismatch"
            elif slot is not None and slot.state is SlotState.UNKNOWN:
                reason = "unknown_gap"
            elif (
                slot is not None
                and (slot.research_contributed or slot.resolved_by is ResolvedBy.research)
                and not url
            ):
                reason = "render_missing_source_or_date"
            elif source_error:
                reason = source_error.code
            elif action_error:
                reason = action_error.code
            elif not line.source_date or not (url or line.provenance):
                reason = "render_missing_source_or_date"
            elif not line.non_scoring_evidence and (
                slot is None or slot.state is SlotState.UNKNOWN
            ):
                reason = "sentence_ungrounded"
            elif line.non_scoring_evidence and not url:
                reason = "render_missing_source_or_date"
            if url.startswith(_NOTE_PREFIX):
                digest = url.removeprefix(_NOTE_PREFIX)
                receipt = (context.note_qualifications or {}).get(digest) if context else None
                if (
                    receipt is None
                    or receipt.note_source_checksum != digest
                    or receipt.candidate.subject.household_id != doc.household
                    or str(receipt.candidate.subject.person_id or "")
                    != str(person or doc.person_id or "")
                    or (
                        line.source_event_id is not None
                        and receipt.candidate.underlying_event_key != line.source_event_id
                    )
                ):
                    reason = "note_unqualified"
                else:
                    note_ref = receipt.receipt_id
                    text = _MARKERS.sub("", text).strip()
            elif (line.provenance or "").lower().replace("-", "_").startswith("staff_note"):
                reason = "note_unqualified"
            if reason:
                excluded.append(ExcludedLine(line_ref=ref, reason_code=reason))
                continue
            if line.source_event_id:
                key = (section.name, line.slot, line.source_event_id)
                if key in seen:
                    excluded.append(ExcludedLine(line_ref=ref, reason_code="duplicate_event"))
                    continue
                seen.add(key)
            uncertainty = "confirmed" if slot is None else slot.state.value.lower()
            facts.append(
                FallbackFact(
                    section=section.name,
                    slot=line.slot,
                    text=text,
                    source_url=url,
                    source_title=line.source_title or "",
                    source_date=line.source_date or "",
                    provenance="staff_note" if note_ref else (line.provenance or "source"),
                    person_id=PersonId(person) if person else doc.person_id,
                    source_event_id=line.source_event_id,
                    note_qualification_ref=note_ref,
                    uncertainty=cast(Literal["confirmed", "contradicted", "absent"], uncertainty),
                )
            )
    # A disputed slot never becomes a one-sided factual assertion when its other
    # side failed source checks. Keep it only if two distinct cited sides survived.
    disputed = {(fact.section, fact.slot) for fact in facts if fact.uncertainty == "contradicted"}
    for disputed_key in disputed:
        sides = [fact for fact in facts if (fact.section, fact.slot) == disputed_key]
        if len({(fact.text, fact.source_url) for fact in sides}) < 2:
            facts = [fact for fact in facts if (fact.section, fact.slot) != disputed_key]
            excluded.append(
                ExcludedLine(
                    line_ref=f"{disputed_key[0]}:slot:{disputed_key[1]}",
                    reason_code="contradiction_incomplete",
                )
            )
    return FactualFallbackPacket(
        render_id=doc.render_id,
        household=doc.household,
        facts=tuple(facts),
        excluded=tuple(excluded),
        built_from_assertions=(
            "render_below_confirmed_identity",
            "render_missing_source_or_date",
            "render_contains_recommended_action",
            "note_unqualified",
        ),
        suite_version=FALLBACK_SUITE_VERSION,
    )
