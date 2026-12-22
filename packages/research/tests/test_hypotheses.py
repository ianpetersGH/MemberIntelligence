"""Structural rails for R3 entity-name hypotheses."""

from __future__ import annotations

from mip_contracts.research import EntityHypothesis


def test_r3_output_type_has_no_claim_field() -> None:
    assert set(EntityHypothesis.model_fields) == {
        "entity_name",
        "hypothesized_link",
        "rationale",
    }
    assert {"claim", "source_url", "state", "confidence"}.isdisjoint(EntityHypothesis.model_fields)
