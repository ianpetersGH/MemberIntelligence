from __future__ import annotations

import dataclasses
import hashlib
from datetime import date

import pytest
from pydantic import ValidationError

from mip_contracts.birth_date import BirthDatePrecision
from mip_contracts.contact import ContactAnchor, ContactKind
from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evaluation import canonical_research_seed_json
from mip_contracts.ids import ClaimId, RunId
from mip_contracts.relationships import RelationshipType
from mip_contracts.research import (
    AttributedContextItem,
    AttributedContextKind,
    ResearchClaim,
    ResearchContact,
    ResearchOutputClaim,
    ResearchRelationship,
)
from mip_contracts.testing.golden import GOLDEN_RESEARCH_SEED


def _digest(seed) -> str:
    return hashlib.sha256(canonical_research_seed_json(seed).encode()).hexdigest()


def test_empty_extensions_preserve_legacy_seed_bytes() -> None:
    assert canonical_research_seed_json(GOLDEN_RESEARCH_SEED) == (
        '{"age_band":"40s","disambiguators":["has_children","frequent_visitor"],'
        '"municipality":"Brooklyn, NY","name":"Jane Doe",'
        '"occupation_hint":"fintech founder","spouse_name":"John Doe"}'
    )


def test_each_extension_changes_seed_identity() -> None:
    baseline = _digest(GOLDEN_RESEARCH_SEED)
    variants = (
        dataclasses.replace(GOLDEN_RESEARCH_SEED, birth_date=date(1980, 5, 3)),
        dataclasses.replace(
            GOLDEN_RESEARCH_SEED,
            contact_anchors=(ContactAnchor(ContactKind.email, "jane@example.org"),),
        ),
        dataclasses.replace(GOLDEN_RESEARCH_SEED, aliases=("Janie",)),
        dataclasses.replace(
            GOLDEN_RESEARCH_SEED,
            attributed_context=(
                AttributedContextItem(
                    kind=AttributedContextKind.operator_statement,
                    statement="Moved to Alderbrook in 2024.",
                    attribution="staff:operator",
                    source_ref="note-1",
                    as_of=date(2024, 6, 1),
                ),
            ),
        ),
    )
    assert all(_digest(seed) != baseline for seed in variants)


def test_birth_date_precision_is_explicit_and_absent_dates_stay_byte_compatible() -> None:
    exact = dataclasses.replace(GOLDEN_RESEARCH_SEED, birth_date=date(1980, 5, 3))
    assert exact.birth_date_precision is BirthDatePrecision.exact
    assert exact.canonical_dict()["birth_date_precision"] == "exact"
    year_only = dataclasses.replace(
        GOLDEN_RESEARCH_SEED,
        birth_date=date(1980, 1, 1),
        birth_date_precision=BirthDatePrecision.year,
    )
    assert year_only.canonical_dict()["birth_date_precision"] == "year"
    with pytest.raises(ValueError, match="requires a birth_date"):
        dataclasses.replace(GOLDEN_RESEARCH_SEED, birth_date_precision=BirthDatePrecision.month)


def test_aliases_are_unique_and_context_cannot_name_a_model_as_author() -> None:
    with pytest.raises(ValueError, match="aliases must be unique"):
        dataclasses.replace(GOLDEN_RESEARCH_SEED, aliases=("Janie", "janie"))
    with pytest.raises(ValidationError, match="never a model"):
        AttributedContextItem(
            kind="prior_research",
            statement="Moved to Alderbrook.",
            attribution="anthropic/claude-sonnet",
            source_ref="run-1",
        )


def test_contact_and_family_claim_payloads_are_typed_at_both_boundaries() -> None:
    common = {
        "category": ClaimCategory.contact,
        "state": ResearchClaimState.CONFIRMED,
        "claim": "The firm lists Jane's office line.",
        "source_url": "https://example.org/team/jane",
        "source_date": "2026-08-01",
        "confidence": ClaimConfidence.high,
        "contact": ResearchContact(kind=ContactKind.phone, value="202-555-0142"),
    }
    assert ResearchOutputClaim(**common).contact is not None
    assert (
        ResearchClaim(
            claim_id=ClaimId("claim-contact"),
            run_id=RunId("run-contact"),
            **{
                **common,
                "source_date": date(2026, 8, 1),
                "date_status": DateStatus.dated,
            },
        ).contact.kind
        is ContactKind.phone
    )
    relationship = ResearchRelationship(
        related_person_name="River Vale",
        relationship_type=RelationshipType.SPOUSE,
        direction="related_is",
        related_birth_date=date(1982, 4, 1),
        co_actor=True,
    )
    family = ResearchOutputClaim(
        **{**common, "category": "family", "contact": None, "family": relationship}
    )
    assert family.family == relationship


def test_contact_and_family_payloads_cannot_change_claim_ownership() -> None:
    common = {
        "state": ResearchClaimState.CONFIRMED,
        "claim": "A sourced statement.",
        "source_url": "https://example.org/source",
        "source_date": "2026-08-01",
        "confidence": ClaimConfidence.high,
    }
    with pytest.raises(ValidationError, match="requires a typed contact"):
        ResearchOutputClaim(category="contact", **common)
    with pytest.raises(ValidationError, match="belongs only to a 'contact'"):
        ResearchOutputClaim(
            category="career",
            contact=ResearchContact(kind="email", value="jane@example.org"),
            **common,
        )
    with pytest.raises(ValidationError, match="belongs only to a 'family'"):
        ResearchOutputClaim(
            category="career",
            family=ResearchRelationship(
                related_person_name="River Vale",
                relationship_type="SPOUSE",
                direction="related_is",
            ),
            **common,
        )
