"""The config schema, the placeholder slot inventory, and the operator surface."""

from __future__ import annotations

import pytest

from mip_contracts.assessment import ASSESSMENT_REASON_CODES, AssessmentDimension
from mip_contracts.config import (
    DEFAULT_ARCHETYPE,
    DEFAULT_REASON_CODES,
    EMITTABLE_REASON_CODES,
    MVP_LADDER,
    NEUTRAL_ASSESSMENT_REASON_CODES,
    POSITIVE_ASSESSMENT_REASON_CODES,
    AppConfig,
    Archetype,
    DigestConfig,
    ManualSeedFact,
    ReasonCodeSpec,
    mvp_config,
)
from mip_contracts.enums import (
    NON_SLOT_CLAIM_CATEGORIES,
    ClaimCategory,
    SignalFamily,
    SlotState,
    StageSemantics,
)
from mip_contracts.slots import (
    DEFAULT_CATEGORY_TO_SLOTS,
    DEFAULT_SLOT_INVENTORY,
    DIMENSION_OF_SLOT,
    PredicateKind,
)


def test_mvp_config_builds() -> None:
    config = mvp_config()
    assert isinstance(config, AppConfig)
    assert [stage.name for stage in config.ladder] == [
        "assemble",
        "research_deep",
        "features",
        "score",
        "dossier",
    ]


def test_the_ladder_is_data_not_code() -> None:
    """Reordering the ladder in config must change execution order with zero code edits."""
    reordered = list(reversed(MVP_LADDER))
    config = mvp_config(ladder=reordered)
    assert [stage.name for stage in config.ladder] == [
        "dossier",
        "score",
        "features",
        "research_deep",
        "assemble",
    ]
    assert all(stage.semantics is StageSemantics.route for stage in MVP_LADDER), (
        "the MVP ladder routes rather than cuts — nothing is discarded on the way through"
    )


def test_slot_inventory_covers_all_five_families() -> None:
    families = {spec.family for spec in DEFAULT_SLOT_INVENTORY}
    assert families == set(SignalFamily)
    assert 14 <= len(DEFAULT_SLOT_INVENTORY) <= 16, "~15 placeholder slots (MVP step 0)"
    assert len({spec.slot_name for spec in DEFAULT_SLOT_INVENTORY}) == len(DEFAULT_SLOT_INVENTORY)


def test_slot_inventory_has_a_total_canonical_dimension_projection() -> None:
    assert len(DEFAULT_SLOT_INVENTORY) == len(DIMENSION_OF_SLOT) == 15
    assert {spec.slot_name: spec.dimension for spec in DEFAULT_SLOT_INVENTORY} == DIMENSION_OF_SLOT
    assert set(DIMENSION_OF_SLOT.values()) <= set(AssessmentDimension)


def test_slot_inventory_is_derived_from_the_six_claim_categories() -> None:
    """Every `12` §3 category must have somewhere to map, or the mapper quarantines by
    construction rather than by rule (F3.17).

    Except a category that maps nowhere **on purpose**. Issue #256's ``education`` is the
    only one: education is repeatable, sourced, non-scoring evidence, and a slot for it
    would be a score that only #259 may grant (ADR-0022 §7). Its absence from the inventory
    is the design, so the mapper exempts it from condition 3 and retains such a claim as an
    evidence record rather than quarantining it — which is the outcome this test is really
    about, reached the other way.
    """
    for category in ClaimCategory:
        if category in NON_SLOT_CLAIM_CATEGORIES:
            assert DEFAULT_CATEGORY_TO_SLOTS[category] == (), (
                f"{category} is declared slotless; the inventory must actually offer it none"
            )
            continue
        assert DEFAULT_CATEGORY_TO_SLOTS[category], f"no slot accepts {category} claims"
    assert set(NON_SLOT_CLAIM_CATEGORIES) == {
        ClaimCategory.education,
        ClaimCategory.contact,
        ClaimCategory.sourced_staff_note,
    }


def test_engagement_slots_take_no_research_category() -> None:
    """Engagement comes from first-party behaviour the MVP does not ingest. Those slots
    staying UNKNOWN is the system working, not a bug (MVP §6)."""
    engagement = [s for s in DEFAULT_SLOT_INVENTORY if s.family is SignalFamily.engagement]
    assert engagement
    assert all(not spec.research_categories for spec in engagement)


def test_every_slot_declares_a_weight_and_a_predicate() -> None:
    for spec in DEFAULT_SLOT_INVENTORY:
        assert 0.0 < spec.value_weight <= 1.0
        assert spec.applicability.kind in set(PredicateKind)
        assert spec.description


def test_reason_code_registry_is_populated_and_unique() -> None:
    codes = [entry.code for entry in DEFAULT_REASON_CODES]
    assert len(codes) == len(set(codes))
    assert "research_absent_run" in codes
    assert "research_blocked_ambiguous" in codes


def test_assessment_reason_codes_are_all_configured() -> None:
    """Issue #596 S6: every code #601's engine may emit has a registered, emittable
    phrase — the assessment vocabulary is not partially wired."""
    configured = {entry.code for entry in DEFAULT_REASON_CODES}
    missing = set(ASSESSMENT_REASON_CODES) - configured
    assert not missing, f"assessment reason code(s) not configured: {sorted(missing)}"
    assert set(ASSESSMENT_REASON_CODES) <= EMITTABLE_REASON_CODES


def test_assessment_reason_codes_partition_positive_and_neutral() -> None:
    """Issue #596 S6: the positive/neutral split is total and disjoint over the assessment
    vocabulary, and never claims a code the engine cannot actually emit (#601 contract)."""
    all_codes = frozenset(ASSESSMENT_REASON_CODES)
    assert all_codes >= POSITIVE_ASSESSMENT_REASON_CODES
    assert all_codes >= NEUTRAL_ASSESSMENT_REASON_CODES
    assert POSITIVE_ASSESSMENT_REASON_CODES.isdisjoint(NEUTRAL_ASSESSMENT_REASON_CODES)
    assert all_codes == POSITIVE_ASSESSMENT_REASON_CODES | NEUTRAL_ASSESSMENT_REASON_CODES


def test_reason_code_registry_missing_emittable_code_is_rejected() -> None:
    with pytest.raises(ValueError, match="reason code registry is missing emittable code"):
        AppConfig(
            reason_codes=[
                ReasonCodeSpec(code="capacity_confirmed", phrase="Capacity signal confirmed")
            ]
        )


def test_reason_code_registry_duplicate_code_is_rejected() -> None:
    codes = list(DEFAULT_REASON_CODES) + [DEFAULT_REASON_CODES[0]]
    with pytest.raises(ValueError, match="unique codes"):
        AppConfig(reason_codes=codes)


def test_reason_code_phrases_are_f75_clean() -> None:
    """F7.5: reason codes explain why a row is here; they never prescribe sales actions."""
    action_terms = (
        "recommend",
        "should",
        "reach out",
        "suggest",
        "next step",
        "follow up",
        "call",
        "invite",
        "pitch",
        "close them",
        "approach",
    )
    for spec in DEFAULT_REASON_CODES:
        phrase_lower = spec.phrase.lower()
        for term in action_terms:
            assert term not in phrase_lower, (
                f"reason code {spec.code!r} phrase {spec.phrase!r} contains action term {term!r} (F7.5)"
            )


def test_no_scrape_blocklist_is_empty_and_locked() -> None:
    """#465 (2026-08-29): Domain rejection is retired; no_scrape_blocklist must remain empty."""
    from mip_contracts.config import ComplianceConfig

    assert ComplianceConfig().no_scrape_blocklist == ()
    assert AppConfig().compliance.no_scrape_blocklist == ()
    with pytest.raises(ValueError, match="no_scrape_blocklist"):
        ComplianceConfig(no_scrape_blocklist=("linkedin.com",))


def test_no_scrape_blocklist_excludes_all_domains() -> None:
    """#465 (2026-08-29): No domain is blocklisted; all sources flow when non-domain rails pass."""
    blocklist = AppConfig().compliance.no_scrape_blocklist
    for domain in (
        "linkedin.com",
        "zillow.com",
        "facebook.com",
        "instagram.com",
        "realtor.com",
        "redfin.com",
        "ancestry.com",
        "spokeo.com",
        "whitepages.com",
        "beenverified.com",
        "radaris.com",
        "fastpeoplesearch.com",
        "truepeoplesearch.com",
        "intelius.com",
        "peoplefinders.com",
        "instantcheckmate.com",
        "mylife.com",
    ):
        assert domain not in blocklist


def test_recipient_allowlist_is_empty_until_configured() -> None:
    """Nothing can be delivered anywhere until someone deliberately names a recipient."""
    assert AppConfig().compliance.recipient_allowlist == ()


def test_digest_sections_reject_pre_issue_358_configuration() -> None:
    retired_section = "_".join(("duty", "of", "care", "status"))
    with pytest.raises(ValueError, match="migrate pre-#358 configuration"):
        DigestConfig(sections=[retired_section])


def test_digest_sections_reject_retired_issue_384_configuration() -> None:
    for retired in ("priority_member_follower_signal_status", "folio_moments"):
        with pytest.raises(ValueError, match="migrate retired.*'member_follower_signals'"):
            DigestConfig(sections=[retired])


def test_digest_sections_default_is_target_seven_sections() -> None:
    config = DigestConfig()
    assert config.sections == [
        "tours_needing_dossiers",
        "in_motion",
        "net_new",
        "territorial",
        "rated_inbound",
        "promising_thin",
        "member_follower_signals",
    ]


def test_archetype_dimensions_must_agree() -> None:
    assert DEFAULT_ARCHETYPE.name == "long-time-alderbrook-family"
    with pytest.raises(ValueError, match="same dimensions"):
        Archetype(name="broken", weights={"a": 0.5}, centroid={"b": 1.0})


def test_render_review_is_coupled_to_dossier_prose() -> None:
    """The moment free LLM prose turns on, the render gate turns on with it (MVP §6)."""
    with pytest.raises(ValueError, match="render review"):
        mvp_config(dossier_prose_enabled=True)
    assert mvp_config().adversarial_render_review_enabled is False


def test_manual_seed_fact_rejects_a_no_op_unknown() -> None:
    with pytest.raises(ValueError, match="no-op"):
        ManualSeedFact(slot="second_home_owner", state=SlotState.UNKNOWN)
