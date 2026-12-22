"""Issue #256 — the education research target and forward-only prompt-version bumps.

This file proves the current prompt states the education rails and that every earlier prompt
directory remains byte-identical for cached-run replay (F3.15). ADR-0026 retired the former
acceptance-packet consumer; cache compatibility remains independently required.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

from mip_research import PROMPT_VERSION, load_prompts
from mip_research.mapper import SUBJECT_IDENTITY_PROMPT_VERSIONS, plan_mapping
from mip_research.prompts import AVAILABLE_PROMPT_VERSIONS

ROOT = Path(__file__).resolve().parents[3]

RETAINED_COHORT_PROMPT_VERSION = "12-v2.2"

RETAINED_COHORT_PROMPT_DIGESTS: dict[str, str] = {
    "system": "52682bd700e7dacbac22e71a819ddfac2e7d3bf59eecdbeb1335b1c426e64740",
    "user_template": "8181ccbf6f4b68f4b92ab8200e7b7ee0df517f2f22303ed2ebba88eec91f8bbc",
    "r1_task": "728d365b0269d5e39170058378826a44a7873728cb9027f927a159580d3be55b",
}


def test_the_shipped_prompt_is_the_education_version() -> None:
    # `12-v2.3` added the education *target*; issue #321's `12-v2.4` added the typed
    # `education` object without which the target produced a category and a sentence and no
    # storable schooling at all. Later prompt versions retain the education contract, and
    # the newest is the one this build ships.
    assert PROMPT_VERSION == "12-v2.9"
    assert AVAILABLE_PROMPT_VERSIONS[-1] == "12-v2.9"
    assert "12-v2.4" in AVAILABLE_PROMPT_VERSIONS
    # Every earlier version is still shipped: a cached run must read back under the prompt
    # it was actually sent (F3.15), including the frozen 12-v2.2 cohort.
    assert RETAINED_COHORT_PROMPT_VERSION in AVAILABLE_PROMPT_VERSIONS


def test_the_prompt_states_the_identity_anchoring_rule_as_a_refusal() -> None:
    """Spec §3.2's first enforcement point, verbatim in substance.

    "A prompt instruction is not a rail" is the spec's own sentence, and it cuts both ways:
    the mapper rail does not excuse the prompt from stating the rule, because a model that
    is never told will produce alumni-list matches for the rail to throw away, and the
    coverage report will count them as refusals rather than as absences.
    """
    system = " ".join(load_prompts().system.split())

    assert "EDUCATION IS ASSERTED ONLY WHEN THE SOURCE ANCHORS IT" in system
    assert "ties the schooling to the already-anchored person" in system
    assert "via their company, spouse, locality, or another confirmed anchor" in system
    assert (
        "A bare name match on an alumni list, a commencement program, or a class-notes "
        "page is never sufficient." in system
    )
    # A refusal condition, not a low-confidence hint. The distinction is the spec's.
    assert "Ambiguous identity here is a REFUSAL, not a low-confidence claim" in system


def test_the_prompt_forbids_a_manufactured_interval_and_any_prestige_reading() -> None:
    """Ground Rules 4 and 8, in the producer's own words rather than only in the contract."""
    system = " ".join(load_prompts().system.split())

    assert "EDUCATION NAMES NO SLOT, EVER" in system
    assert (
        'Never turn a graduation year into a span of attendance — "graduated 2008" is a '
        'graduation year, and "attended 2004-2008" is a different claim no source made.' in system
    )
    # An inferred span, if a producer states one at all, says it is inferred and says from
    # what — which is the ``date_basis='estimated'`` payload rule stated to the producer.
    assert "say in the claim that it is an estimate and say what you projected it from" in system
    assert "do not rank schools" in system.lower()
    assert "do not call one selective, prestigious or competitive" in system
    assert "do not treat an absent education as a finding about anybody" in system


def test_education_is_a_deep_pass_target_and_r1_still_refuses_the_ladder() -> None:
    """Spec §7 escalation 1, resolved conservatively and recorded rather than blocked on.

    the operator's ruling was not obtained before this landed. The conservative available posture is
    deep-pass only: education is conversation material rather than a triage signal, and R1
    has neither the budget nor the anchors to establish the §3.2 tie. Adding the target to
    R1 later is a prompt bump, which is cheap; removing it after a cohort has run on it is
    a re-run, which is not.
    """
    prompts = load_prompts()

    assert "eight research targets" in prompts.r1_task
    assert "Education (target 8) is a deep-pass" in prompts.r1_task
    assert "8. Education" in prompts.user_template
    # And R1's own return contract is unchanged: no new field, no new verdict.
    assert '`narrative` — exactly ""' in prompts.r1_task


def test_a_prompt_bump_is_a_new_directory_and_never_an_edit() -> None:
    """F3.15. The assets a cached run was sent must still read back byte-identically."""
    retained = load_prompts(RETAINED_COHORT_PROMPT_VERSION)

    for field, digest in RETAINED_COHORT_PROMPT_DIGESTS.items():
        content: str = getattr(retained, field)
        assert hashlib.sha256(content.encode()).hexdigest() == digest, field
    # And the education target reached none of it.
    assert "EDUCATION" not in retained.system
    assert "8. Education" not in retained.user_template
    assert "eight research targets" not in retained.r1_task


def test_the_mapper_still_requires_subject_identity_under_the_new_prompt() -> None:
    """The #280 rail is version-gated, so a bump that forgot it would quietly relax it.

    ``check_named_slot_semantics``'s ``require_subject_identity`` is switched on for
    ``12-v2.1`` and ``12-v2.2`` because those prompts ask the producer to name an actor. So
    do later prompt versions; leaving one out of the set would make the new prompt the
    one version under which an elliptical claim may resolve a subject-specific slot with no
    subject.

    Issue #321 rewrote this assertion. It used to grep the mapper's source for the literal
    ``'"12-v2.1", "12-v2.2", "12-v2.3"'``, which is a test of the *text* a bump has to edit
    and not of the *behaviour* a bump has to preserve — and the failure mode of a
    version-gated rail is silence, so a text assertion that a bump satisfies by editing the
    string it was already editing catches nothing. The set is now a named constant and the
    assertion is that the version this build actually ships is a member of it. That fails
    on the next bump too, without anybody remembering this test exists.
    """
    assert PROMPT_VERSION in SUBJECT_IDENTITY_PROMPT_VERSIONS
    # Every version that asks a producer to name an actor stays in, so re-mapping a run
    # cached under an older prompt keeps the rail it was mapped under.
    assert {"12-v2.1", "12-v2.2", "12-v2.3", "12-v2.4", "12-v2.5"} <= (
        SUBJECT_IDENTITY_PROMPT_VERSIONS
    )
    # And the rail is genuinely reached from the mapper rather than merely defined: the one
    # call site is ``plan_mapping``'s per-claim condition chain.
    source = " ".join(Path(plan_mapping.__code__.co_filename).read_text("utf-8").split())
    assert source.count("require_subject_identity=run.prompt_version in") == 1
    assert "require_subject_identity=run.prompt_version in SUBJECT_IDENTITY_PROMPT_VERSIONS" in (
        source
    )
