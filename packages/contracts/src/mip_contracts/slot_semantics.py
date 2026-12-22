"""Closed semantic slot rules and append-only remap records (issue #616 E27)."""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from .ids import ClaimId, RunId
from .research import ResearchClaim

SEMANTIC_RULE_VERSION = "e27-v1"

_NON_ASSERTED_PROPOSITION = re.compile(
    r"\b(?:"
    r"no|not|never|without|neither|"
    r"does\s+not|did\s+not|has\s+not|have\s+not|is\s+not|was\s+not|were\s+not|"
    r"doesn't|didn't|hasn't|haven't|isn't|wasn't|weren't|cannot|can't|"
    r"considering|contemplating|exploring|prospective|potential|possibly|perhaps|"
    r"plans?\s+to|intends?\s+to|looking\s+(?:at|for|to)"
    r")\b",
    re.I,
)

_EXPLICITLY_HISTORICAL_PROPOSITION = re.compile(
    r"\b(?:sold|formerly|previously|no\s+longer)\b",
    re.I,
)


class SemanticSlotRule(BaseModel):
    model_config = ConfigDict(arbitrary_types_allowed=True, frozen=True)

    slot: str
    pattern: re.Pattern[str]
    rule_id: str


SEMANTIC_SLOT_RULES: tuple[SemanticSlotRule, ...] = (
    SemanticSlotRule(
        slot="household_has_children",
        pattern=re.compile(
            r"\b(?:has|have|raising|parents?|mother|father)\b.{0,50}"
            r"\b(?:child|children|son|daughter)\b|\byoung family\b",
            re.I,
        ),
        rule_id="e27-household-children",
    ),
    SemanticSlotRule(
        slot="recent_life_milestone",
        pattern=re.compile(
            r"\b(?:promot(?:ed|ion)|award(?:ed)?|launched|new venture|"
            r"replaced\s+as\s+(?:chief\s+[a-z]+\s+officer|[A-Z]{2,5}))\b",
            re.I,
        ),
        rule_id="e27-life-milestone",
    ),
    SemanticSlotRule(
        slot="second_home_owner",
        pattern=re.compile(
            r"\b(?:owns?|owned|acquired|purchased)\b.{0,50}"
            r"\b(?:second|vacation|seasonal)\s+home\b|"
            r"\b(?:his|her|their)\s+(?:second|vacation|seasonal)\s+home\b",
            re.I,
        ),
        rule_id="e27-second-home",
    ),
    SemanticSlotRule(
        slot="relocation_signal",
        pattern=re.compile(r"\b(?:relocat(?:e|ed|es|ion)|moved|moving)\b", re.I),
        rule_id="e27-relocation",
    ),
    SemanticSlotRule(
        slot="regional_property_tie",
        pattern=re.compile(
            r"^(?!.*\b(?:second|vacation|seasonal)\s+home\b).*"
            r"(?:\b(?:owns?|owned|acquired|purchased)\b.{0,50}"
            r"\b(?:property|parcel)\b|"
            r"\b(?:his|her|their)\s+(?:property|parcel)\b)",
            re.I,
        ),
        rule_id="e27-regional-property",
    ),
)


def semantic_slot_for(
    claim_text: str, candidates: tuple[str, ...] | list[str]
) -> tuple[str | None, str]:
    """Return a decision only for one unique matching candidate rule."""
    if _NON_ASSERTED_PROPOSITION.search(claim_text) or _EXPLICITLY_HISTORICAL_PROPOSITION.search(
        claim_text
    ):
        return None, ""
    candidate_set = set(candidates)
    matches = [
        rule
        for rule in SEMANTIC_SLOT_RULES
        if rule.slot in candidate_set and rule.pattern.search(claim_text)
    ]
    if len(matches) != 1:
        return None, ""
    return matches[0].slot, matches[0].rule_id


class RemapBasis(StrEnum):
    producer_named_slot = "producer_named_slot"
    unique_candidate = "unique_candidate"
    semantic_rule = "semantic_rule"
    operator_remap = "operator_remap"
    reprocess = "reprocess"


def _remap_id(run_id: object, claim_id: object, rule_version: object, to_slot: object) -> str:
    payload = json.dumps(
        [str(run_id), str(claim_id), str(rule_version), to_slot],
        separators=(",", ":"),
    )
    return f"remap-{hashlib.sha256(payload.encode()).hexdigest()[:24]}"


class ClaimRemapRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    remap_id: str = Field(default="", pattern=r"^remap-[0-9a-f]{24}$")
    run_id: RunId
    claim_id: ClaimId
    from_disposition: str = Field(min_length=1)
    to_slot: str | None = None
    basis: RemapBasis
    rule_id: str | None = None
    rule_version: str = SEMANTIC_RULE_VERSION
    recorded_by: str = Field(min_length=1)
    decision_ref: str | None = None
    recorded_at: AwareDatetime

    @model_validator(mode="before")
    @classmethod
    def _derive_id(cls, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        derived = _remap_id(
            data.get("run_id"),
            data.get("claim_id"),
            data.get("rule_version", SEMANTIC_RULE_VERSION),
            data.get("to_slot"),
        )
        if data.get("remap_id") not in {None, "", derived}:
            raise ValueError("remap_id does not match its deterministic decision identity")
        return {**data, "remap_id": derived}

    @model_validator(mode="after")
    def _semantic_rule_is_named(self) -> ClaimRemapRecord:
        if self.basis is RemapBasis.semantic_rule and not self.rule_id:
            raise ValueError("semantic_rule remaps must name rule_id")
        return self

    def validate_claim_owner(self, claim: ResearchClaim) -> None:
        """Refuse an audit record attached to a claim from a different run."""
        if claim.claim_id != self.claim_id or claim.run_id != self.run_id:
            raise ValueError("claim remap record must reference a claim from the same run")


__all__ = [
    "SEMANTIC_RULE_VERSION",
    "SEMANTIC_SLOT_RULES",
    "ClaimRemapRecord",
    "RemapBasis",
    "SemanticSlotRule",
    "semantic_slot_for",
]
