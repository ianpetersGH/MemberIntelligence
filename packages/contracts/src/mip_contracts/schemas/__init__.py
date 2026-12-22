"""Frozen JSON Schemas.

Two artefacts live here and they are deliberately both kept:

1. :data:`RESEARCH_OUTPUT_SCHEMA_SOURCE` — the `12` §4 block **verbatim**. The source
   document states the output contract as an annotated example object rather than as a
   formal JSON Schema, so the literal text is frozen here and a test asserts that the
   formal schema below still describes exactly it. If `12` §4 is ever edited, that test
   fails loudly instead of the two drifting quietly.
2. ``research_output.schema.json`` — the Draft 2020-12 transcription. This is what
   ``llm.complete`` validates against and what the ``promptfoo`` bench asserts, so gate and
   bench consume one source of truth (Functional §8).

Also here: JSON Schema exports of every pydantic model, so gate assertions and bench
configs consume the same definitions the Python side uses (Architecture B.1).
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any

_SCHEMA_DIR = Path(__file__).parent

#: Frozen verbatim from `12_Person_Research_Prompt.md` §4.
RESEARCH_OUTPUT_SCHEMA_SOURCE = """{
  "identity_status": "CONFIRMED | AMBIGUOUS | NOT_FOUND",
  "identity_anchors_used": ["name+employer (Duncan Rutledge / Halyard Robotics co-founder)"],
  "ambiguous_candidates": ["only populated when AMBIGUOUS"],
  "claims": [
    {
      "category": "career | capacity | regional | affiliation | life_stage | family | public_profile | education",
      "state": "CONFIRMED | CONTRADICTED",
      "claim": "",
      "source_url": "",
      "source_title": "the source's page or document title when available; omit rather than infer",
      "source_date": "YYYY-MM-DD | undated",
      "confidence": "high | medium | low",
      "anchors": [],
      "slot": "the signal slot this claim establishes; omit rather than guess",
      "education": {
        "subtype": "undergraduate_study | graduate_study | professional_school | doctoral_study | executive_or_continuing_education | attendance_without_stated_degree | honorary_degree",
        "institution_name": "as the source writes it",
        "identity_anchor": {
          "kind": "employer | spouse | locality | age_band | first_party_declaration | operator_confirmation | other_confirmed_anchor",
          "value": "the evidence that tied this schooling to this person, in the source's own terms"
        },
        "school_or_division": "omit when the source names none",
        "degree_or_program": "omit when the source states none",
        "degree_level": "associate | bachelor | master | doctorate | professional | certificate | honorary | none_stated",
        "attendance_start_year": 0,
        "attendance_end_year": 0,
        "graduation_year": 0,
        "date_basis": "stated | estimated",
        "source_kind": "firm_or_company_bio | news_profile | university_or_alumni_publication | conference_bio | other_public_page"
      }
    }
  ],
  "unknowns": ["category — what was checked and came up empty"],
  "contradictions": ["conflicting sourced claims, both sides recorded"],
  "sources_checked_but_empty": [],
  "narrative": "required string; prompts 12-v2.1 through 12-v2.4 set this to the exact empty string"
}"""

#: The reviewer gate's hard rejects, verbatim from `12` §4. ``gates`` implements one named
#: assertion function per clause; the bench imports the same functions (Architecture E.6).
RESEARCH_REVIEWER_HARD_REJECTS = (
    "any claim without URL + date",
    "any claim recorded while identity_status != CONFIRMED",
    "any narrative assertion not backed by a claim in the array",
)


@lru_cache(maxsize=1)
def research_output_schema() -> dict[str, Any]:
    """The frozen `12` §4 output schema as a Draft 2020-12 JSON Schema."""
    return json.loads((_SCHEMA_DIR / "research_output.schema.json").read_text())


@lru_cache(maxsize=1)
def research_output_v2_schema() -> dict[str, Any]:
    """Historical retrieval schema for sealed requests 2/2.1; current requests use v3.

    Its address prohibition is retained only to preserve historical checksums.
    """
    return json.loads((_SCHEMA_DIR / "research_output_v2.schema.json").read_text())


@lru_cache(maxsize=1)
def research_output_v3_schema() -> dict[str, Any]:
    """Historical retrieval schema: public-record street addresses are admissible."""
    return json.loads((_SCHEMA_DIR / "research_output_v3.schema.json").read_text())


@lru_cache(maxsize=1)
def research_output_v4_schema() -> dict[str, Any]:
    """Current retrieval schema: typed sourced contact and relationship claims."""
    return json.loads((_SCHEMA_DIR / "research_output_v4.schema.json").read_text())


@lru_cache(maxsize=1)
def research_prompt_output_v4_schema() -> dict[str, Any]:
    """Prompt 12-v2.9 direct output, without retrieval-only resolved anchors.

    Retrieval request 2.3 asks a remote worker to return ``resolved_anchors`` for its
    interpreter. Direct and panel calls instead validate into :class:`ResearchOutput`,
    whose identity boundary is ``identity_anchors_used``. Keeping this as a distinct,
    versioned schema prevents the retrieval-only field from becoming an unparseable extra
    on the direct provider seam while retaining the same v4 claim vocabulary.
    """
    schema = json.loads(json.dumps(research_output_v4_schema()))
    schema["$id"] = "https://membership-intelligence.local/schemas/research_prompt_output/v4.json"
    schema["title"] = "Person research prompt output v4"
    schema["description"] = (
        "Prompt 12-v2.9 direct research output with typed sourced contact and relationship "
        "claims; collection does not admit any value to scoring."
    )
    schema["required"].remove("resolved_anchors")
    del schema["properties"]["resolved_anchors"]
    schema["allOf"] = [
        {
            "if": {"properties": {"claims": {"minItems": 1}}, "required": ["claims"]},
            "then": {
                "properties": {
                    "identity_status": {"const": "CONFIRMED"},
                    "identity_anchors_used": {"minItems": 2},
                }
            },
        }
    ]
    return schema


@lru_cache(maxsize=1)
def light_score_output_schema() -> dict[str, Any]:
    """The frozen Stage-1 light-score reply schema (Tech §6 job 1, Phase 2 step 2.7).

    Frozen here for the same reason the research schema is: ``llm`` validates the model's
    reply against *this*, not against whatever pydantic model the caller passed in, so the
    fail-closed boundary is one artefact rather than one per call site.
    """
    return json.loads((_SCHEMA_DIR / "light_score_output.schema.json").read_text())


@lru_cache(maxsize=1)
def footprint_triage_schema() -> dict[str, Any]:
    """The R1 output schema: `12` §4 plus ``footprint_verdict`` and ``source_leads`` (F3.9).

    A separate artefact rather than two optional fields bolted onto the frozen `12` §4
    schema. `12` §4 is frozen *verbatim* against the source document, and R1's extra fields
    are not in that document — so they get their own file, and ``llm.complete`` picks the
    schema by task kind.
    """
    return json.loads((_SCHEMA_DIR / "footprint_triage.schema.json").read_text())


@lru_cache(maxsize=1)
def footprint_triage_v2_schema() -> dict[str, Any]:
    """Prompt 12-v2.9 R1 output with v4 typed claims and triage routing fields."""
    schema = json.loads(json.dumps(research_prompt_output_v4_schema()))
    schema["$id"] = "https://membership-intelligence.local/schemas/footprint_triage/v2.json"
    schema["title"] = "R1 footprint triage output v2"
    schema["description"] = (
        "Prompt 12-v2.9 research output plus the footprint verdict and source leads that "
        "R1 produces."
    )
    schema["required"][2:2] = ["footprint_verdict", "source_leads"]
    schema["properties"]["footprint_verdict"] = {
        "type": "string",
        "enum": ["substantial", "thin", "none_found", "ambiguous"],
        "description": (
            "A completeness verdict used to route deeper research; never a negative "
            "household signal."
        ),
    }
    schema["properties"]["source_leads"] = {
        "type": "array",
        "description": "Where a public footprint lives; a lead is not evidence.",
        "items": {
            "type": "object",
            "additionalProperties": False,
            "required": ["url", "label", "category"],
            "properties": {
                "url": {"type": "string", "minLength": 1},
                "label": {"type": "string", "minLength": 1},
                "category": {
                    "type": "string",
                    "enum": [
                        "career",
                        "capacity",
                        "regional",
                        "affiliation",
                        "life_stage",
                        "family",
                        "public_profile",
                        "education",
                        "contact",
                    ],
                },
                "as_of": {
                    "type": "string",
                    "pattern": "^([0-9]{4}-[0-9]{2}-[0-9]{2}|undated)$",
                },
            },
        },
    }
    return schema


@lru_cache(maxsize=1)
def entity_hypotheses_schema() -> dict[str, Any]:
    """The frozen R3 hypothesis schema (Core rail 3).

    Its deliberately tiny item shape has no claim, source, state, confidence or address
    field. R3 can suggest where a deterministic resolver should look and nothing more.
    """
    return json.loads((_SCHEMA_DIR / "entity_hypotheses.schema.json").read_text())


@lru_cache(maxsize=1)
def dossier_prose_schema() -> dict[str, Any]:
    """The frozen dossier prose schema (Tech §6 job 3)."""
    return json.loads((_SCHEMA_DIR / "dossier_prose.schema.json").read_text())


@lru_cache(maxsize=1)
def render_review_schema() -> dict[str, Any]:
    """The frozen render review schema (F8.2)."""
    return json.loads((_SCHEMA_DIR / "render_review.schema.json").read_text())


def model_json_schemas() -> dict[str, dict[str, Any]]:
    """JSON Schema exports of the pydantic models other components validate against.

    Exported lazily (rather than written to disk at build time) so there is exactly one
    definition of each model and no generated file to fall out of date.
    """
    from mip_contracts import config, digest, domain, entry, gates, render, research, watch

    exported: dict[str, dict[str, Any]] = {}
    for module in (domain, research, render, gates, entry, digest, watch, config):
        for name in module.__all__:
            obj = getattr(module, name)
            schema_fn = getattr(obj, "model_json_schema", None)
            if callable(schema_fn):
                exported[name] = schema_fn()
    return exported


__all__ = [
    "RESEARCH_OUTPUT_SCHEMA_SOURCE",
    "RESEARCH_REVIEWER_HARD_REJECTS",
    "dossier_prose_schema",
    "entity_hypotheses_schema",
    "footprint_triage_schema",
    "footprint_triage_v2_schema",
    "light_score_output_schema",
    "model_json_schemas",
    "render_review_schema",
    "research_output_schema",
    "research_prompt_output_v4_schema",
    "research_output_v2_schema",
    "research_output_v3_schema",
    "research_output_v4_schema",
]
