"""Shared route-comparison records remain closed and serializable."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from mip_contracts.route_comparison import (
    AdjudicationRecord,
    AdjudicationTier,
    RouteArm,
    RoutePolicyPayload,
)


def test_adjudication_record_has_one_closed_tier_and_verdict() -> None:
    record = AdjudicationRecord(
        claim_key="claim-hash",
        tier=AdjudicationTier.excerpt_containment,
        verdict="supported",
        evidence_ref="admitted-artifact:excerpt",
    )
    assert record.model_dump(mode="json")["tier"] == "excerpt_containment"


def test_adjudication_record_refuses_unknown_verdict_and_bad_prompt_hash() -> None:
    with pytest.raises(ValidationError):
        AdjudicationRecord(
            claim_key="claim-hash",
            tier=AdjudicationTier.reference,
            verdict="maybe",
            evidence_ref="reference:row",
            prompt_hash="short",
        )


def test_route_policy_payload_is_content_addressed_and_tier_bound() -> None:
    payload = RoutePolicyPayload.freeze(
        policy_version="research-route-policy-1.0.0",
        incumbent_arm=RouteArm.D_cascade_direct_then_base,
        selected_arm=RouteArm.E_cascade_direct_then_pro,
        retrieval_tier="pro",
        repeats=2,
        standard_version="v1",
        cohort_ref="a" * 64,
        decision_ref="b" * 64,
    )
    assert RoutePolicyPayload.model_validate_json(payload.model_dump_json()) == payload
    with pytest.raises(ValidationError, match="retrieval_tier"):
        RoutePolicyPayload.model_validate(
            {**payload.model_dump(mode="json"), "retrieval_tier": "base"}
        )
