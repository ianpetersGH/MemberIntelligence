"""Issue #254 — typed regional embeddedness.

The eleven test names below are frozen by
`specs/Issue-254-Regional-Embeddedness-Spec.md` §7.1 and are the issue's acceptance criteria
in executable form. They run against an example corpus shaped like Issue #239's — the ten §6.1 regional
rows, the two §6.2 parent rows and the §6.3 `requires_human_resolution` row of
`specs/evidence/issue-251/claim-matrix.csv`, joined to the domain overlay in
`specs/evidence/issue-254/regional-records.csv` — rather than against one-off fixtures,
because the claims that broke the singleton `regional_property_tie` slot are the only claims
that can prove it is fixed.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import pytest

from mip_contracts.enums import ClaimCategory, ClaimConfidence, DateStatus, ResearchClaimState
from mip_contracts.evidence import (
    EvidenceRecord,
    EvidenceScoringEligibility,
    EvidenceSubjectAttribution,
    EvidenceTemporalStatus,
    new_evidence_record,
)
from mip_contracts.ids import ClaimId, HouseholdId, PersonId, RunId
from mip_contracts.regional import (
    RegionalTieBasis,
    RegionalTieDetail,
    RegionalTieSubtype,
    normalize_region_key,
    regional_tie_detail,
)
from mip_contracts.regional_projection import (
    REGIONAL_EMBEDDEDNESS_FEATURE,
    SLOT_CANDIDACY,
    candidate_slot_for_tie,
)
from mip_contracts.slots import DEFAULT_SLOT_INVENTORY

ROOT = Path(__file__).resolve().parents[3]

#: Spec §6's three buckets: ten regional rows, two parent rows, one human-resolution row.
#: Asserted rather than assumed — a fixture file that silently lost four rows would still
#: pass every per-row check below.
EXPECTED_ROWS = 13

#: The ten §6.1 rows, by name, so the acceptance criterion "all ten §6.1 claims are
#: representable" is checked against the spec's list and not against whatever is in the CSV.
SECTION_6_1 = (
    "run-275914543e34-c16",
    "run-275914543e34-c17",
    "run-ad788c21c58c-c19",
    "run-59c163556380-c8",
    "run-59c163556380-c9",
    "run-d5e43c4b38b9-c1",
    "run-d5e43c4b38b9-c2",
    "run-d5e43c4b38b9-c3",
    "run-d5e43c4b38b9-c4",
    "run-d5e43c4b38b9-c6",
)

#: The two parent-attributed rows spec §5.2 gates on #259's proxy review.
SECTION_6_2 = ("run-59c163556380-c22", "run-59c163556380-c23")

#: The one `requires_human_resolution` row (spec §6.3).
SECTION_6_3 = "run-ee50a597a09c-c30"

ATTRIBUTIONS: dict[str, EvidenceSubjectAttribution] = {
    "primary person": EvidenceSubjectAttribution.primary_person,
    "spouse": EvidenceSubjectAttribution.spouse,
    "parent": EvidenceSubjectAttribution.parent,
    "adult child": EvidenceSubjectAttribution.adult_child,
    "household": EvidenceSubjectAttribution.household,
    "firm": EvidenceSubjectAttribution.firm,
    "fund": EvidenceSubjectAttribution.fund,
    "foundation": EvidenceSubjectAttribution.foundation,
    "other": EvidenceSubjectAttribution.other,
}

TEMPORAL: dict[str, EvidenceTemporalStatus] = {
    status.value: status for status in EvidenceTemporalStatus
}

#: The Osgood household's two adults, as ADR-0023 profiles. The roll writes their names
#: surname-first; a profile does not, which is the whole reason
#: :func:`~mip_contracts.regional.names_holder` compares token sets.
FREDERICK = PersonId("person-osgood-frederick")
NELL = PersonId("person-osgood-nell")
OSGOOD_PROFILES = {FREDERICK: "Frederick Osgood", NELL: "Nell Osgood"}


@dataclass(frozen=True)
class Fixture:
    """One corpus claim, its matrix row and its domain overlay."""

    claim_id: str
    matrix: dict[str, str]
    overlay: dict[str, str]

    @property
    def household(self) -> HouseholdId:
        return HouseholdId(f"hh-{self.claim_id.split('-')[1]}")

    @property
    def run_id(self) -> RunId:
        return RunId(self.claim_id.rsplit("-", 1)[0])

    @property
    def source_date(self) -> date | None:
        raw = self.matrix["source_date"]
        return None if raw == "undated" else date.fromisoformat(raw)

    @property
    def date_status(self) -> DateStatus:
        return DateStatus.undated if self.source_date is None else DateStatus.dated

    @property
    def state(self) -> ResearchClaimState:
        return ResearchClaimState[self.matrix["state"]]

    @property
    def expected_temporal(self) -> EvidenceTemporalStatus:
        return TEMPORAL[self.matrix["temporal_status"]]

    @property
    def attribution(self) -> EvidenceSubjectAttribution:
        return ATTRIBUTIONS[self.matrix["subject_attribution"]]

    @property
    def scoring_eligibility(self) -> EvidenceScoringEligibility:
        # The matrix marks `run-d5e43c4b38b9-c1` "scoring". The contract cannot construct
        # `scoring_candidate` and the baseline CHECK refuses it: #259 is the only gate, and it
        # has not run (ADR-0021 §1, ADR-0022 §7).
        raw = self.matrix["scoring_eligibility"]
        return (
            EvidenceScoringEligibility.requires_human_resolution
            if raw == "requires_human_resolution"
            else EvidenceScoringEligibility.non_scoring
        )

    @property
    def detail(self) -> RegionalTieDetail | None:
        """``None`` for the two assessed-value rows: an assessed value is not a tie.

        Spec Ground Rule 7 — assessed value is financial evidence with #253's semantics —
        so this vocabulary has no member for it and does not invent one. What the fixture
        keeps is the thing that matters: the valuation shares its parcel's underlying
        event, so it can never become a second tie.
        """
        overlay = self.overlay
        if not overlay["subtype"]:
            return None

        def _date(key: str) -> date | None:
            raw = overlay[key]
            return date.fromisoformat(raw) if raw else None

        holders = overlay["ownership_named_holders"]
        return regional_tie_detail(
            subtype=RegionalTieSubtype(overlay["subtype"]),
            region_label=overlay["region_label"],
            in_target_region=overlay["in_target_region"] == "yes",
            tie_basis=RegionalTieBasis(overlay["tie_basis"]),
            parcel_identifier=overlay["parcel_identifier"] or None,
            as_of_date=_date("as_of_date"),
            start_date=_date("start_date"),
            end_date=_date("end_date"),
            ownership_named_holders=tuple(holders.split("|")) if holders else (),
        )

    def record(self, *, person_id: PersonId | None = None) -> EvidenceRecord:
        """The record this claim normalizes into, with nothing dropped on the way."""
        detail = self.detail
        attribution = EvidenceSubjectAttribution.primary_person if person_id else self.attribution
        record = new_evidence_record(
            household_id=self.household,
            run_id=self.run_id,
            claim_id=ClaimId(self.claim_id),
            category=ClaimCategory(self.matrix["original_category"] or "regional"),
            claim=self.matrix["claim_text"],
            source_url=self.matrix["source_url"],
            source_date=self.source_date,
            date_status=self.date_status,
            state=self.state,
            confidence=ClaimConfidence[self.matrix["confidence"]],
            candidate_slot=self.matrix["named_slot"] or None,
            attachment_reason=self.matrix["quarantine_reason"],
            subject_attribution=attribution,
            temporal_status=self.expected_temporal,
            person_id=person_id,
            detail=detail,
            effective_from=detail.start_date if detail else None,
            effective_to=detail.end_date if detail else None,
        )
        return record.model_copy(
            update={
                "scoring_eligibility": self.scoring_eligibility,
                "underlying_event_key": self.matrix["underlying_event_id"] or None,
            }
        )


# ---------------------------------------------------------------------------------------
# §7.1's eleven frozen acceptance tests
# ---------------------------------------------------------------------------------------


def test_regional_and_education_reach_the_shared_name_tokenizer() -> None:
    """S5 keeps the legacy provenance tokenizer as the only unrelated exception."""
    expected_imports = {
        "packages/contracts/src/mip_contracts/regional.py": "_name_tokens",
        "packages/contracts/src/mip_contracts/education_projection.py": "_tokens",
    }
    for relative_path, alias in expected_imports.items():
        tree = ast.parse((ROOT / relative_path).read_text(encoding="utf-8"))
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "name_forms"
            and node.level == 1
            and any(item.name == "name_tokens" and item.asname == alias for item in node.names)
            for node in tree.body
        ), relative_path

    definitions: list[str] = []
    for path in (ROOT / "packages").rglob("*.py"):
        if "tests" in path.parts:
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        if any(
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name == "_name_tokens"
            for node in ast.walk(tree)
        ):
            definitions.append(path.relative_to(ROOT).as_posix())
    assert definitions == ["packages/enrichment/src/mip_enrichment/provenance.py"]


# ---------------------------------------------------------------------------------------
# The deterministic slot relation, the scoring boundary, and the normalizations
# ---------------------------------------------------------------------------------------


def test_the_three_slots_and_the_derived_feature_are_related_deterministically() -> None:
    """Spec §5.3 and #254's own acceptance criterion.

    The relation is deterministic because the three candidate sets are **pairwise
    disjoint**: one tie is a candidate for at most one slot, and no tie implies another
    slot's. `second_home_owner` is intent-family and `regional_property_tie` is
    affinity-family; a parcel record is evidence about the second and never about the
    first, and they are not interchangeable.
    """
    sets = list(SLOT_CANDIDACY.values())
    for index, left in enumerate(sets):
        for right in sets[index + 1 :]:
            assert not left & right, "two slots claim one tie subtype; the relation is ambiguous"

    canonical = {spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}
    assert set(SLOT_CANDIDACY) <= canonical, "candidacy names a slot that does not exist"
    # `regional_embeddedness` is deliberately *not* a slot: it is the derived breadth
    # feature this spec leaves unbuilt, and #259 alone may admit one (spec §8 item 1).
    assert REGIONAL_EMBEDDEDNESS_FEATURE not in canonical

    alderbrook = {
        "region_label": "Alderbrook, NY",
        "in_target_region": True,
    }
    parcel = regional_tie_detail(
        subtype=RegionalTieSubtype.owned_residential_property,
        tie_basis=RegionalTieBasis.public_instrument,
        ownership_named_holders=("Osgood Frederick",),
        **alderbrook,
    )
    second_home = regional_tie_detail(
        subtype=RegionalTieSubtype.second_home_indicator,
        tie_basis=RegionalTieBasis.published_profile,
        **alderbrook,
    )
    undated_residence = regional_tie_detail(
        subtype=RegionalTieSubtype.current_or_reported_residence,
        tie_basis=RegionalTieBasis.published_profile,
        **alderbrook,
    )
    move = undated_residence.model_copy(update={"start_date": date(2024, 6, 1)})

    assert candidate_slot_for_tie(parcel) == "regional_property_tie"
    assert candidate_slot_for_tie(second_home) == "second_home_owner"
    # A residence the source never dated is a residence, not a move.
    assert candidate_slot_for_tie(undated_residence) is None
    assert candidate_slot_for_tie(move) == "relocation_signal"

    # Out of region is a candidate for nothing, whatever the subtype.
    assert (
        candidate_slot_for_tie(second_home.model_copy(update={"in_target_region": False})) is None
    )
    # And the seven remaining subtypes are candidates for nothing at all — they are the
    # breadth a derived `regional_embeddedness` would read, and #259 owns whether it exists.
    uncommitted = set(RegionalTieSubtype) - {
        subtype for members in SLOT_CANDIDACY.values() for subtype in members
    }
    assert len(uncommitted) == 7
    for subtype in sorted(uncommitted):
        assert (
            candidate_slot_for_tie(
                regional_tie_detail(
                    subtype=subtype, tie_basis=RegionalTieBasis.published_profile, **alderbrook
                )
            )
            is None
        )


def test_nothing_in_the_regional_layer_is_importable_by_scoring() -> None:
    """Spec Ground Rule 8: `scoring_eligibility` keeps its baseline CHECK and #259 is the gate."""
    for module in (ROOT / "packages/scoring/src/mip_scoring").rglob("*.py"):
        text = module.read_text(encoding="utf-8")
        assert "mip_contracts.evidence" not in text, module
        assert "mip_contracts.regional" not in text, module
        assert "mip_contracts.regional_projection" not in text, module

    # There is no weight, rank, band or count on the payload — which is stronger than a
    # rule saying there must not be.
    assert not {"weight", "score", "rank", "band", "strength"} & set(RegionalTieDetail.model_fields)


def test_the_region_key_splits_rather_than_merges_when_it_is_unsure() -> None:
    """A key that performed geography would silently merge a town tie with a county one."""
    assert (
        normalize_region_key("Alderbrook, NY")
        == normalize_region_key("alderbrook ny")
        == normalize_region_key("  ALDERBROOK,   NY  ")
        == "alderbrook-ny"
    )
    # It folds case and punctuation and nothing else, so "N.Y." is not "NY". A key that
    # normalized abbreviations would be doing geography, and geography is the thing that
    # silently merges a town tie with a county one.
    assert normalize_region_key("Alderbrook, N.Y.") == "alderbrook-n-y"
    assert normalize_region_key("Alderbrook, NY") != normalize_region_key("Larkspur County, NY")
    assert normalize_region_key("Alderbrook, VT") != normalize_region_key("Alderbrook, NY")
    with pytest.raises(ValueError, match="region label"):
        normalize_region_key("   ")
    with pytest.raises(ValueError, match="normalization"):
        RegionalTieDetail(
            subtype=RegionalTieSubtype.other_sourced_regional_presence,
            region_key="larkspur-county-ny",
            region_label="Alderbrook, NY",
            in_target_region=True,
            tie_basis=RegionalTieBasis.published_profile,
        )
