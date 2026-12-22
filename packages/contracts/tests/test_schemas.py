"""The frozen `12` §4 schema, and the fixtures that must satisfy it."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from mip_contracts.enums import FootprintVerdict
from mip_contracts.research import FootprintTriageOutput, ResearchOutput
from mip_contracts.schemas import (
    RESEARCH_OUTPUT_SCHEMA_SOURCE,
    RESEARCH_REVIEWER_HARD_REJECTS,
    footprint_triage_schema,
    footprint_triage_v2_schema,
    model_json_schemas,
    research_output_schema,
    research_output_v2_schema,
    research_output_v3_schema,
    research_output_v4_schema,
    research_prompt_output_v4_schema,
)
from mip_contracts.testing import (
    ADVERSARIAL_RESEARCH_RUNS,
    GOLDEN_R1_RUNS,
    GOLDEN_RESEARCH_RUNS,
)


@pytest.fixture(scope="module")
def validator() -> Draft202012Validator:
    schema = research_output_schema()
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def test_the_formal_schema_still_describes_the_verbatim_source() -> None:
    """`12` §4 states the contract as an annotated example object.

    The literal text is frozen alongside the formal schema so that an edit to `12` shows up
    as a failure here rather than as quiet drift between the doc and the validator.
    """
    source = json.loads(RESEARCH_OUTPUT_SCHEMA_SOURCE)
    schema = research_output_schema()
    assert set(source) == set(schema["properties"]), (
        "the formal schema's top-level keys must match `12` §4 exactly"
    )
    claim_keys = set(source["claims"][0])
    assert claim_keys == set(schema["properties"]["claims"]["items"]["properties"])
    assert source["claims"][0]["state"] == "CONFIRMED | CONTRADICTED", (
        "ABSENT must not appear among a claim's states (FR8)"
    )


def test_current_reviewer_hard_rejects_do_not_reject_typed_contact_content() -> None:
    assert RESEARCH_REVIEWER_HARD_REJECTS == (
        "any claim without URL + date",
        "any claim recorded while identity_status != CONFIRMED",
        "any narrative assertion not backed by a claim in the array",
    )


def test_retrieval_v2_adds_only_the_required_typed_anchor_collection() -> None:
    v1 = research_output_schema()
    v2 = research_output_v2_schema()

    Draft202012Validator.check_schema(v2)
    assert v2["$id"].endswith("/research_output/v2.json")
    assert set(v2["properties"]) - set(v1["properties"]) == {"resolved_anchors"}
    assert "resolved_anchors" in v2["required"]
    anchor = v2["properties"]["resolved_anchors"]["items"]
    assert anchor["additionalProperties"] is False
    assert anchor["required"] == ["kind", "value", "source_url", "source_date"]
    assert anchor["properties"]["kind"]["enum"] == [
        "municipality",
        "employer",
        "spouse",
        "age_band",
        "other",
    ]
    assert (
        "family"
        in research_output_schema()["properties"]["claims"]["items"]["properties"]["category"][
            "enum"
        ]
    )


@pytest.mark.parametrize("name", sorted(GOLDEN_RESEARCH_RUNS))
def test_every_golden_payload_is_schema_valid(name: str, validator: Draft202012Validator) -> None:
    errors = sorted(validator.iter_errors(GOLDEN_RESEARCH_RUNS[name].payload), key=str)
    assert not errors, f"{name}: {[error.message for error in errors]}"


@pytest.mark.parametrize("name", sorted(GOLDEN_RESEARCH_RUNS))
def test_every_golden_payload_parses_into_the_pydantic_mirror(name: str) -> None:
    parsed = ResearchOutput.model_validate(GOLDEN_RESEARCH_RUNS[name].payload)
    assert parsed.identity_status


@pytest.mark.parametrize("name", sorted(ADVERSARIAL_RESEARCH_RUNS))
def test_adversarial_payloads_fail_either_the_schema_or_the_gate(
    name: str, validator: Draft202012Validator
) -> None:
    fixture = ADVERSARIAL_RESEARCH_RUNS[name]
    schema_valid = not list(validator.iter_errors(fixture.payload))
    assert schema_valid is fixture.payload_is_schema_valid
    assert fixture.expected_gate_pass is False
    assert fixture.expected_reject_codes, "an adversarial fixture names the codes it triggers"


def test_the_five_required_golden_outcomes_are_present() -> None:
    """MVP step 0 names exactly these five."""
    assert set(GOLDEN_RESEARCH_RUNS) == {
        "confirmed_substantial",
        "ambiguous_common_name",
        "not_found_private",
        "truncated_partial",
        "refused_policy",
    }


def test_model_json_schemas_export() -> None:
    """Gate assertions and the promptfoo bench consume the same definitions as Python."""
    exported = model_json_schemas()
    for name in ("ScoreRow", "ResearchClaim", "RenderDoc", "GateVerdict", "ManualSeedFile"):
        assert name in exported
        assert exported[name]["type"] == "object"
    assert "recommended_action" not in exported["ScoreRow"]["properties"]


# --------------------------------------------------------------------------------------
# R1 footprint triage (Phase 2 step 2.8, F3.9)
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def triage_validator() -> Draft202012Validator:
    schema = footprint_triage_schema()
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def test_the_triage_schema_is_a_separate_artefact_from_the_frozen_12_section_4() -> None:
    """`12` §4 is frozen verbatim against the source document and says nothing about a
    footprint verdict. R1's extra fields therefore get their own schema rather than two
    optional keys smuggled into a frozen one."""
    deep, triage = research_output_schema(), footprint_triage_schema()

    assert "footprint_verdict" not in deep["properties"]
    assert set(deep["properties"]) < set(triage["properties"])
    assert set(triage["properties"]) - set(deep["properties"]) == {
        "footprint_verdict",
        "source_leads",
    }
    assert triage["additionalProperties"] is False


def test_the_verdict_vocabulary_has_not_drifted_from_the_enum() -> None:
    """Four verdicts, one vocabulary. A value added in Python and not here is a run the
    validator rejects for no reason a reader could see."""
    schema = footprint_triage_schema()["properties"]["footprint_verdict"]
    assert schema["enum"] == [member.value for member in FootprintVerdict]


def test_a_source_lead_has_no_state_and_no_confidence() -> None:
    """The structural rail: a lead says WHERE to look, never what is true. Without a state
    or a confidence it cannot be mistaken for evidence, and triage cannot resolve a slot."""
    lead = footprint_triage_schema()["properties"]["source_leads"]["items"]
    assert set(lead["properties"]) == {"url", "label", "category", "as_of"}
    assert lead["additionalProperties"] is False


def test_the_four_golden_triage_payloads_are_one_per_verdict() -> None:
    assert {run.payload["footprint_verdict"] for run in GOLDEN_R1_RUNS.values()} == {
        member.value for member in FootprintVerdict
    }


@pytest.mark.parametrize("name", sorted(GOLDEN_R1_RUNS))
def test_every_golden_triage_payload_is_schema_valid(
    name: str, triage_validator: Draft202012Validator
) -> None:
    errors = sorted(triage_validator.iter_errors(GOLDEN_R1_RUNS[name].payload), key=str)
    assert not errors, f"{name}: {[error.message for error in errors]}"


@pytest.mark.parametrize("name", sorted(GOLDEN_R1_RUNS))
def test_every_golden_triage_payload_parses_into_the_pydantic_mirror(name: str) -> None:
    parsed = FootprintTriageOutput.model_validate(GOLDEN_R1_RUNS[name].payload)
    assert parsed.footprint_verdict


def test_a_none_found_verdict_cannot_carry_leads() -> None:
    """A contradiction the type refuses to hold: the verdict says there was nowhere to
    point, so leads mean one of the two is wrong (FR2)."""
    payload = dict(GOLDEN_R1_RUNS["r1_none_found"].payload)
    payload["source_leads"] = [
        {"url": "https://sec.gov/x", "label": "filing index", "category": "capacity"}
    ]
    with pytest.raises(ValueError, match="nowhere to point"):
        FootprintTriageOutput.model_validate(payload)


def test_an_ambiguous_triage_records_nothing_at_all() -> None:
    """Not a claim, and not a lead either: a lead attached to an unidentified person is a
    blended profile arriving by a side door (FR9, F3.12)."""
    payload = dict(GOLDEN_R1_RUNS["r1_ambiguous"].payload)
    payload["source_leads"] = [
        {"url": "https://example.gov/x", "label": "directory entry", "category": "career"}
    ]
    with pytest.raises(ValueError, match="records nothing"):
        FootprintTriageOutput.model_validate(payload)


def test_a_verdict_and_an_identity_status_cannot_disagree() -> None:
    payload = dict(GOLDEN_R1_RUNS["r1_none_found"].payload)
    payload["footprint_verdict"] = FootprintVerdict.thin.value
    with pytest.raises(ValueError, match="NOT_FOUND"):
        FootprintTriageOutput.model_validate(payload)


def test_current_provider_schemas_admit_street_addresses() -> None:
    import json

    current = research_output_v3_schema()
    Draft202012Validator.check_schema(current)
    assert current["$id"].endswith("/research_output/v3.json")
    anchor = current["properties"]["resolved_anchors"]["items"]
    Draft202012Validator(anchor).validate(
        {
            "kind": "street_address",
            "value": "77 Sample Street",
            "source_url": "https://example.com/deed",
            "source_date": "2026-09-07",
        }
    )
    for schema in (research_output_schema(), current):
        assert "Never a street address" not in json.dumps(schema)
        assert "Never a phone number or email address." in json.dumps(schema)


def _v4_output(claim: dict[str, object]) -> dict[str, object]:
    return {
        "identity_status": "CONFIRMED",
        "identity_anchors_used": [
            "name+employer (Ada North / Northstar Systems)",
            "name+geography (Ada North / Alderbrook NY)",
        ],
        "resolved_anchors": [],
        "claims": [claim],
        "unknowns": [],
        "contradictions": [],
        "sources_checked_but_empty": [],
        "narrative": "",
    }


def _v4_claim(category: str) -> dict[str, object]:
    return {
        "category": category,
        "state": "CONFIRMED",
        "claim": "A public directory lists the fact.",
        "source_url": "https://example.org/directory",
        "source_date": "2026-09-08",
        "confidence": "high",
    }


def test_research_output_v4_requires_a_typed_payload_for_contact_claims() -> None:
    validator = Draft202012Validator(research_output_v4_schema())
    contact = _v4_claim("contact")
    contact["contact"] = {
        "kind": "email",
        "value": "ada@example.org",
        "label": "firm directory",
    }
    validator.validate(_v4_output(contact))

    missing = _v4_claim("contact")
    errors = list(validator.iter_errors(_v4_output(missing)))
    assert any(error.validator == "required" and "contact" in error.message for error in errors)


def test_research_output_v4_keeps_family_attribution_source_stated() -> None:
    validator = Draft202012Validator(research_output_v4_schema())
    family = _v4_claim("family")
    family["family"] = {
        "related_person_name": "River North",
        "relationship_type": "SPOUSE",
        "direction": "related_is",
        "co_actor": True,
    }
    validator.validate(_v4_output(family))

    unknown_relationship = _v4_claim("family")
    validator.validate(_v4_output(unknown_relationship))

    career = _v4_claim("career")
    career["family"] = family["family"]
    errors = list(validator.iter_errors(_v4_output(career)))
    assert any(error.validator == "const" for error in errors)


def test_direct_prompt_v4_refuses_claims_before_identity_is_confirmed() -> None:
    validator = Draft202012Validator(research_prompt_output_v4_schema())
    output = _v4_output(_v4_claim("career"))
    del output["resolved_anchors"]
    output["identity_status"] = "AMBIGUOUS"
    errors = list(validator.iter_errors(output))
    assert any(error.validator == "const" and "CONFIRMED" in error.message for error in errors)

    output = _v4_output(_v4_claim("career"))
    del output["resolved_anchors"]
    output["identity_anchors_used"] = ["name only"]
    errors = list(validator.iter_errors(output))
    assert any(error.validator == "minItems" for error in errors)


def test_prompt_and_triage_v4_variants_keep_retrieval_fields_out_of_direct_output() -> None:
    direct = research_prompt_output_v4_schema()
    triage = footprint_triage_v2_schema()

    assert direct["$id"].endswith("/research_prompt_output/v4.json")
    assert "resolved_anchors" not in direct["properties"]
    assert "resolved_anchors" in research_output_v4_schema()["properties"]
    assert triage["$id"].endswith("/footprint_triage/v2.json")
    assert {"footprint_verdict", "source_leads"} <= set(triage["required"])
    assert (
        "contact" in triage["properties"]["source_leads"]["items"]["properties"]["category"]["enum"]
    )

    Draft202012Validator.check_schema(direct)
    Draft202012Validator.check_schema(triage)


def test_research_output_v3_remains_byte_identical() -> None:
    path = Path(__file__).parents[1] / "src/mip_contracts/schemas/research_output_v3.schema.json"
    assert hashlib.sha256(path.read_bytes()).hexdigest() == (
        "5c154c14bf3a37d42e704b38f919c0bc7de92199d10e796eafc25ea6b401fdba"
    )
