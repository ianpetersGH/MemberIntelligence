"""The assertion library, rule by rule.

Every hard reject in F8.2a / `12` §4 gets a named test that fails before the behaviour it
guards exists. The golden-fixture verdicts live next door in ``test_golden_verdicts.py``;
this file is the unit level — one rule, one function, both directions.
"""

from __future__ import annotations

from datetime import date

import pytest

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    FootprintVerdict,
    IdentityStatus,
    RenderKind,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.gates import GATE_REJECT_CODES
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.render import ALERT_BANNER, RenderDoc, RenderLine, RenderSection
from mip_contracts.research import ResearchClaim, ResearchRunRecord, SourceLead
from mip_gates import ASSERTIONS_BY_CODE, REQUIRED_ASSERTIONS, check_research_run
from mip_gates.assertions import (
    NARRATIVE_BACKING_FIELDS,
    assert_ambiguous_run_records_candidates,
    assert_claim_has_date_field,
    assert_claim_has_source_url,
    assert_narrative_backed_by_claims,
    assert_no_claim_while_identity_unconfirmed,
    assert_source_url_not_blocklisted,
    check_alert_render,
)

HH = HouseholdId("hh-test")
RUN = RunId("run-test")


def claim(
    text: str = "Co-founder of a New York payments company.",
    url: str = "https://example.org/source-63df77b5",
    source_date: date | None = date(2023, 4, 11),
    *,
    date_status: DateStatus = DateStatus.dated,
    category: ClaimCategory = ClaimCategory.career,
) -> ResearchClaim:
    return ResearchClaim(
        claim_id=ClaimId("claim-1"),
        run_id=RUN,
        category=category,
        state=ResearchClaimState.CONFIRMED,
        claim=text,
        source_url=url,
        source_date=source_date,
        date_status=date_status,
        confidence=ClaimConfidence.high,
        anchors=["name+geography", "name+employer"],
    )


def run(**kwargs: object) -> ResearchRunRecord:
    defaults: dict[str, object] = {
        "run_id": RUN,
        "household_id": HH,
        "call_site": "R2",
        "prompt_version": "12-v1",
        "identity_status": IdentityStatus.CONFIRMED,
        "outcome": RunOutcome.completed,
        "cache_key": "test|R2|12-v1",
    }
    defaults.update(kwargs)
    return ResearchRunRecord(**defaults)  # type: ignore[arg-type]


# --------------------------------------------------------------------------------------
# The registry contract
# --------------------------------------------------------------------------------------


def test_one_named_assertion_function_exists_per_required_code() -> None:
    """MVP step 4 AC. A registry code with no implementation is a rule nobody enforces."""
    assert set(REQUIRED_ASSERTIONS) == set(GATE_REJECT_CODES) - {"gate_not_implemented"}
    assert set(ASSERTIONS_BY_CODE) == set(REQUIRED_ASSERTIONS)
    for code, function in ASSERTIONS_BY_CODE.items():
        assert callable(function), code
        assert function.__name__.startswith("assert_"), (
            f"{code} maps to {function.__name__}; the C.7 convention is assert_x(model)"
        )


def test_every_reason_a_gate_emits_carries_a_registered_code() -> None:
    reasons = check_research_run(
        run(claims=[claim(url="")], claims_returned=1, narrative="Reachable on 555-0142.")
    )
    assert reasons
    for reason in reasons:
        assert reason.code in GATE_REJECT_CODES


def test_retrieval_run_uses_the_generic_research_gate_without_a_call_site_lookup() -> None:
    retrieval = run(
        call_site=CallSite.RETRIEVAL,
        prompt_version="retrieval-request-v2",
        model=None,
        gateway="parallel",
        cache_key="test|RETRIEVAL|retrieval-request-v2|parallel",
        claims=[claim()],
        claims_returned=1,
    )

    assert check_research_run(retrieval) == []


# --------------------------------------------------------------------------------------
# Research review — `12` §4 hard rejects
# --------------------------------------------------------------------------------------


def test_a_claim_without_a_source_url_is_rejected() -> None:
    assert assert_claim_has_source_url(claim()) is None
    reason = assert_claim_has_source_url(claim(url="  "))
    assert reason is not None
    assert reason.code == "claim_missing_source_url"
    assert reason.claim_id == ClaimId("claim-1")


def test_an_explicitly_undated_claim_passes_but_a_missing_date_field_does_not() -> None:
    """F3.18's whole distinction, in one test.

    "We checked and the page carries no date" is information. A missing field is a broken
    run — the pass rate of one and the reject of the other is the rule.
    """
    undated = claim(source_date=None, date_status=DateStatus.undated)
    assert assert_claim_has_date_field(undated) is None

    # The claim model itself forbids dated-with-no-date, so the broken shape has to be
    # constructed past the validator — which is exactly what a broken run does to us.
    broken = ResearchClaim.model_construct(
        **{**claim().model_dump(), "source_date": None, "date_status": DateStatus.dated}
    )
    reason = assert_claim_has_date_field(broken)
    assert reason is not None
    assert reason.code == "claim_missing_date_field"


def test_a_returned_claim_that_never_became_a_record_is_a_missing_date_field() -> None:
    reason = assert_claim_has_date_field(run(claims=[], claims_returned=1))
    assert reason is not None
    assert reason.code == "claim_missing_date_field"
    assert assert_claim_has_date_field(run(claims=[claim()], claims_returned=1)) is None


def test_a_claim_recorded_while_identity_is_not_confirmed_is_rejected() -> None:
    """FR9 — ambiguity writes nothing. A blended profile is the worst possible output."""
    ambiguous = run(
        identity_status=IdentityStatus.AMBIGUOUS,
        ambiguous_candidates=["Person A, NY", "Person B, NJ"],
        claims=[claim()],
        claims_returned=1,
    )
    reason = assert_no_claim_while_identity_unconfirmed(ambiguous)
    assert reason is not None
    assert reason.code == "claim_while_identity_not_confirmed"


def test_not_found_with_no_claims_passes_the_identity_assertion() -> None:
    """NOT_FOUND is not ambiguity: zero facts, completeness lowered, no flag, no parking
    (F3.12). The gate must not treat being private as a fault."""
    assert (
        assert_no_claim_while_identity_unconfirmed(
            run(identity_status=IdentityStatus.NOT_FOUND, claims=[], claims_returned=0)
        )
        is None
    )


def test_an_ambiguous_run_without_candidates_is_rejected() -> None:
    parked = ResearchRunRecord.model_construct(
        **{
            **run(
                identity_status=IdentityStatus.AMBIGUOUS, ambiguous_candidates=["a", "b"]
            ).model_dump(),
            "ambiguous_candidates": [],
        }
    )
    reason = assert_ambiguous_run_records_candidates(parked)
    assert reason is not None
    assert reason.code == "ambiguous_candidates_missing"


@pytest.mark.parametrize(
    "url",
    [
        "https://www.linkedin.com/in/example-person",
        "https://linkedin.com/in/example",
        "https://www.zillow.com/homedetails/123",
        "https://sub.instagram.com/whoever",
        "linkedin.com/in/bare-domain-no-scheme",
        "https://www.spokeo.com/Jane-Doe",
        "https://sub.spokeo.com/whoever",
        "https://www.whitepages.com/name/Jane-Doe",
        "https://www.fastpeoplesearch.com/address/1-main-st_alderbrook-ny-00041",
        "https://radaris.com/p/Jane/Doe/",
        "https://www.sec.gov/Archives/edgar/data/1/2.htm",
        "https://projects.propublica.org/nonprofits/organizations/113456789",
        "https://larkspurcounty.example/clerk/records/2024-000123",
        "https://example.org/source-eb10f77f",
    ],
)
def test_all_source_urls_pass_domain_assertion(url: str) -> None:
    """#465 (2026-08-29): Domain rejection is removed; all syntactically valid source domains flow."""
    assert assert_source_url_not_blocklisted(claim(url=url)) is None


def test_sources_checked_but_empty_with_any_domain_passes() -> None:
    """#465 (2026-08-29): Checked sources pass without domain-based rejection."""
    assert (
        assert_source_url_not_blocklisted(
            run(sources_checked_but_empty=["sec.gov", "linkedin.com", "zillow.com"])
        )
        is None
    )


def test_the_blocklist_contents_come_from_contracts_config_and_is_empty() -> None:
    """Architecture B.12 / #465 — contracts owns the empty/locked list."""
    from mip_contracts.config import ComplianceConfig
    from mip_gates import DEFAULT_BLOCKLIST

    assert DEFAULT_BLOCKLIST == ComplianceConfig().no_scrape_blocklist
    assert DEFAULT_BLOCKLIST == ()


def test_a_narrative_asserting_what_no_claim_supports_is_rejected() -> None:
    unbacked = run(
        claims=[claim("Co-founder of Vale Payments, a New York payments company.")],
        claims_returned=1,
        narrative="The subject also sits on the board of Acme Industries.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert reason.sentence_idx == 0


def test_a_narrative_that_only_summarises_its_claims_passes() -> None:
    backed = run(
        claims=[
            claim("Co-founder of Vale Payments, a New York payments company."),
            claim(
                "Purchased a property in Alderbrook, Larkspur County NY.",
                url="https://larkspurcounty.example/clerk/records/2024-000123",
                source_date=date(2024, 6, 3),
                category=ClaimCategory.regional,
            ),
        ],
        claims_returned=2,
        narrative=(
            "Public sources place the subject as a New York payments founder with a "
            "Larkspur County property purchase recorded in 2024. Nothing was located on "
            "business registrations; that is a gap rather than a finding."
        ),
    )
    assert assert_narrative_backed_by_claims(backed) is None


def test_a_run_with_no_narrative_has_nothing_to_be_unbacked() -> None:
    assert assert_narrative_backed_by_claims(run(claims=[claim()], claims_returned=1)) is None


def test_a_narrative_spelling_a_claim_date_in_prose_does_not_trip_the_backing_check() -> None:
    backed = run(
        claims=[
            claim(
                "Acme announced the launch.",
                source_date=date(2026, 7, 6),
            )
        ],
        claims_returned=1,
        narrative="Acme's July 6, 2026 launch announcement.",
    )
    assert assert_narrative_backed_by_claims(backed) is None


def test_every_named_backing_field_actually_backs_a_narrative() -> None:
    """Issue #167 — ``NARRATIVE_BACKING_FIELDS`` is the name the producer half of the
    contract is checked against, so it has to mean something at the gate as well.

    Each field is exercised on its own: a run carrying that field and nothing else, with a
    narrative made of a token only that field supplies. A field that stopped reaching the
    corpus would still be listed, and the containment test in ``research`` would keep
    passing over a promise the gate no longer honours.
    """
    lead = SourceLead(
        url="https://leadco.example.com/notice",
        label="Leadco notice",
        category=ClaimCategory.career,
        as_of="2019-03-03",
    )
    cases: dict[str, tuple[dict[str, object], str]] = {
        "claim": ({"claims": [claim("Zephyr Holdings employs the subject.")]}, "Zephyr"),
        "source_url": (
            {"claims": [claim(url="https://quarrylight.example.com/a")]},
            "Quarrylight",
        ),
        "source_date": ({"claims": [claim(source_date=date(2021, 9, 14))]}, "2021-09-14"),
        "anchors": (
            {"claims": [claim().model_copy(update={"anchors": ["name+employer (Ardsley Vance)"]})]},
            "Ardsley",
        ),
        "unknowns": ({"unknowns": ["No Marbury Trust role was located."]}, "Marbury"),
        "contradictions": (
            {"contradictions": ["Two Halloway Group tenures conflict."]},
            "Halloway",
        ),
        "sources_checked_but_empty": (
            {"sources_checked_but_empty": ["Bexley County Clerk index"]},
            "Bexley",
        ),
        "ambiguous_candidates": (
            {
                "identity_status": IdentityStatus.AMBIGUOUS,
                "ambiguous_candidates": ["A Tarrant Mills executive"],
            },
            "Tarrant",
        ),
        "identity_anchors_used": (
            {"identity_anchors_used": ["name+employer (Pell Barlow)"]},
            "Barlow",
        ),
        "source_leads": ({"call_site": "R1", "source_leads": [lead]}, "Leadco"),
    }

    assert set(cases) == NARRATIVE_BACKING_FIELDS

    for field, (carried, token) in cases.items():
        narrative = f"The record shows {token}."
        fields = dict(carried)
        claims = fields.get("claims")
        if claims is not None:
            fields["claims_returned"] = len(claims)  # type: ignore[arg-type]
        assert assert_narrative_backed_by_claims(run(**fields, narrative=narrative)) is None, field

        # …and nothing else in an otherwise empty run backs the same token, so the pass
        # above is this field's doing.
        assert assert_narrative_backed_by_claims(run(narrative=narrative)) is not None, field


def test_a_narrative_spelling_a_source_lead_date_in_prose_does_not_trip_the_backing_check() -> None:
    backed = run(
        call_site="R1",
        footprint_verdict=FootprintVerdict.thin,
        source_leads=[
            SourceLead(
                url="https://acme.example.com/launch",
                label="Acme launch announcement",
                category=ClaimCategory.career,
                as_of="2026-07-06",
            )
        ],
        narrative="Acme's July 6, 2026 launch announcement.",
    )
    assert assert_narrative_backed_by_claims(backed) is None


def test_a_narrative_date_not_present_on_a_claim_still_trips_the_backing_check() -> None:
    unbacked = run(
        claims=[claim("Acme made an announcement.", source_date=date(2023, 4, 11))],
        claims_returned=1,
        narrative="Acme issued a March 3, 2019 announcement.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "march" in reason.detail.lower()


def test_the_possessive_strip_reads_both_apostrophes_and_leaves_names_alone() -> None:
    from mip_gates.text import significant_tokens, strip_possessive

    assert strip_possessive("Quillwork's") == "Quillwork"
    assert strip_possessive("Quillwork’s") == "Quillwork"
    assert strip_possessive("Meridonics'") == "Meridonics"
    assert strip_possessive("Meridonics’") == "Meridonics"
    assert strip_possessive("Quillwork") == "Quillwork"
    # Not a possessive: an internal apostrophe is part of the name.
    assert strip_possessive("O'Malley") == "O'Malley"
    assert "o'malley" in significant_tokens("A filing names O'Malley's firm.")


def test_a_hyphenated_compound_is_judged_one_part_at_a_time() -> None:
    """Issue #156 — five of the fifteen live rejections were compounds, not inventions.

    "Alderbrook-based" is the claim's own "Alderbrook" joined to a common adjective by the
    narrative's grammar. Splitting is not a loosening: each part still faces the
    capitalisation test it would have faced standing alone, which is why the complement
    below — an invented head carrying the same lowercase tail — still rejects.
    """
    from mip_gates.text import hyphen_parts

    assert hyphen_parts("Alderbrook-based") == ["Alderbrook", "based"]
    assert hyphen_parts("Alderbrook") == ["Alderbrook"]

    backed = run(
        claims=[claim("Appointed to the board of the Example Choir Foundation in Alderbrook NY.")],
        claims_returned=1,
        narrative="He joined the Alderbrook-based Example Choir Foundation.",
    )
    assert assert_narrative_backed_by_claims(backed) is None

    unbacked = run(
        claims=[claim("Appointed to the board of the Example Choir Foundation in Alderbrook NY.")],
        claims_returned=1,
        narrative="He joined the Millbrae-based Example Choir Foundation.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "millbrae" in reason.detail.lower()


def test_a_hyphenated_claim_word_backs_the_parts_it_contains() -> None:
    """The mirror of the split, on the corpus side: a claim writing "New York-based" has
    said "York", and a narrative writing "New York" is paraphrasing it, not inventing."""
    backed = run(
        claims=[claim("Founder of a New York-based venture firm.")],
        claims_returned=1,
        narrative="She runs a venture firm in New York.",
    )
    assert assert_narrative_backed_by_claims(backed) is None


def test_a_narrative_may_write_the_singular_of_a_plural_the_claims_carry() -> None:
    """Number is an inflection, the same class as the possessive (PR #28): "Harold Crane
    Fellows" in a claim and "a Harold Crane Fellow" in the narrative are one membership.

    The rule is nouns only. A year is not a noun and gets no agreement, which is what
    keeps an invented figure from being backed by a coincidentally similar one."""
    from mip_gates.text import unsupported_tokens

    backed = run(
        claims=[claim("Is a member of the 2009 class of Harold Crane Fellows.")],
        claims_returned=1,
        narrative="She is a Harold Crane Fellow.",
    )
    assert assert_narrative_backed_by_claims(backed) is None

    # Digits get no agreement, so a year cannot be backed by a look-alike.
    assert list(unsupported_tokens("It records 1987 as the year.", {"1987s"})) == ["1987"]

    # And the widening is still bounded: a name the claims never carried, in any number,
    # is an assertion.
    unbacked = run(
        claims=[claim("Is a member of the 2009 class of Harold Crane Fellows.")],
        claims_returned=1,
        narrative="She is a Crane Fellow of the Millbrae Institute.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert "millbrae" in reason.detail.lower()


def test_citation_markup_is_neither_an_assertion_nor_a_hiding_place() -> None:
    """Issue #156 — an example run was rejected for asserting ``212`` and ``517``,
    which were source indices inside ``<cite index="2-2,2-3">``. Addressing metadata is
    not a figure about a person. Only the tag is dropped, never what it wraps, so a name
    cannot be smuggled past the scanner by wrapping it."""
    from mip_gates.text import strip_markup

    assert strip_markup('<cite index="2-2">Bluegate</cite>').split() == ["Bluegate"]

    backed = run(
        claims=[claim("Founder and general manager of Bluegate Deliveries.")],
        claims_returned=1,
        narrative='He is <cite index="2-2,2-3">the founder of Bluegate Deliveries</cite>.',
    )
    assert assert_narrative_backed_by_claims(backed) is None

    unbacked = run(
        claims=[claim("Founder and general manager of Bluegate Deliveries.")],
        claims_returned=1,
        narrative='He is <cite index="7-2">a Silverman Locke alumnus</cite>.',
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "silverman" in reason.detail.lower()
    assert "'7'" not in reason.detail


def test_a_decade_expression_is_not_an_assertion_about_a_year() -> None:
    """Issue #166 — an example run (``run-5f970aca13c6``, ``anthropic/
    claude-opus-5``, ``12-v1.3``) was rejected whole on one token: ``2010``, scanned out of
    "mid-2010s". No claim in that run said 2010 and none should have, because "mid-2010s"
    does not assert that anything happened in 2010 — the same sentence goes on to record
    that the sources disagree about the year. That is rule 9 behaving exactly as asked, and
    the scanner reading a decade word as a figure about a person.

    The complements are the boundary of the rule: the decade *form* is exempt, digits are
    not (issue #156). A bare year the claims never carried still rejects, a decade
    expression standing next to an invented name still rejects on that name, and the shapes
    that only look like decades — ``1990's``, a bare ``20s`` — keep the strict reading.
    """
    from mip_gates.text import significant_tokens, strip_decades, unsupported_tokens

    assert strip_decades("mid-2010s").strip() == "mid-"
    for era in (
        "She took up the harp in the mid-2010s.",
        "The firm grew through the 1990s.",
        "An early 2000s filing lists him.",
        "He started there in the late '90s.",
    ):
        assert not any(token.isdigit() for token in significant_tokens(era)), era

    # Not decades: a bare year, an apostrophe-plural that is also a possessive, an age
    # range. Each keeps its digits and therefore still needs backing.
    assert "2010" in significant_tokens("He founded the firm in 2010.")
    assert "1990" in significant_tokens("The 1990's revenue was reported at $4 million.")
    assert "20" in significant_tokens("He was in his 20s when the firm was formed.")
    assert list(unsupported_tokens("Public records give a 1987 birth year.", set())) == ["1987"]

    backed = run(
        claims=[
            claim("A leaflet says she took up the harp in 2014."),
            claim("A programme gives May 2017 as her first recital."),
            claim("Has tuned the hall's instruments since March 2019."),
            claim("Plays at Larkmoor Lighthouse."),
        ],
        claims_returned=4,
        narrative=(
            "She took up the harp in the mid-2010s (leaflets disagree on 2014 versus a "
            "May 2017 first recital), has tuned the hall's instruments since March 2019, "
            "and plays at Larkmoor Lighthouse."
        ),
    )
    assert assert_narrative_backed_by_claims(backed) is None

    unbacked_year = run(
        claims=[claim("Firm materials date his arrival at Larkmoor Paper to 2014.")],
        claims_returned=1,
        narrative="He joined Larkmoor Paper in 2010.",
    )
    reason = assert_narrative_backed_by_claims(unbacked_year)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "2010" in reason.detail

    unbacked_neighbour = run(
        claims=[claim("Firm materials date his arrival at Larkmoor Paper to 2014.")],
        claims_returned=1,
        narrative="He joined Millbrae Capital in the mid-2010s.",
    )
    reason = assert_narrative_backed_by_claims(unbacked_neighbour)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "millbrae" in reason.detail.lower()
    assert "2010" not in reason.detail


def test_a_narrative_may_write_the_ship_form_of_a_noun_the_claims_carry() -> None:
    """Issue #175 — an example run (``run-8f03d2a5115e``, ``anthropic/
    claude-opus-5``, ``12-v1.3``, 18 claims, identity CONFIRMED) was rejected whole on one
    token: ``fellowship``, over a claim saying "the 2009 class of Harold Crane **Fellows**".

    ``Fellows`` → ``Fellow`` was already backed by the number rule (PR #164); ``Fellows`` →
    ``Fellowship`` is derivation, which the #156 contract left rejecting. Rule 9 tells the
    model to "paraphrase freely — reword, condense", and the sentence position it chose
    wants the programme's name, not its members'. Same named thing, different grammatical
    shape.

    Reaching it needs derivation *and* inflection composed — ``fellowship`` → ``fellow`` →
    ``fellows`` — so the plural sentence is the regression, not the singular pair.
    """
    from mip_gates.text import unsupported_tokens

    backed = run(
        claims=[
            claim("Attended Harvard College and Harvard Business School."),
            claim("Is a member of the 2009 class of Harold Crane Fellows."),
            claim("Named to the Regional Envoys for Example Enterprise."),
            claim("Listed on Uplift Example Project board and benefit pages."),
        ],
        claims_returned=4,
        narrative=(
            "Affiliations recorded are Harvard College and Harvard Business School "
            "attendance, the 2009 Harold Crane Fellowship, the Regional Envoys "
            "for Example Enterprise, and Uplift Example Project board and benefit listings."
        ),
    )
    assert assert_narrative_backed_by_claims(backed) is None

    # Both directions: the corpus may hold the -ship form and the narrative the base noun.
    reverse = run(
        claims=[claim("Named to the Harold Crane Fellowship in 2009.")],
        claims_returned=1,
        narrative="She was named a 2009 Harold Crane Fellow.",
    )
    assert assert_narrative_backed_by_claims(reverse) is None

    # A derived form whose stem the corpus never carried is still an assertion.
    unbacked = run(
        claims=[claim("Serves as a director of Kest Capital.")],
        claims_returned=1,
        narrative="She also holds a Fellowship.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "fellowship" in reason.detail.lower()

    # …and a genuinely invented proper noun beside a backed -ship form still rejects on it.
    neighbour = run(
        claims=[claim("Is a member of the 2009 class of Harold Crane Fellows.")],
        claims_returned=1,
        narrative="She holds the Fellowship and a Millbrae board seat.",
    )
    reason = assert_narrative_backed_by_claims(neighbour)
    assert reason is not None
    assert "millbrae" in reason.detail.lower()
    assert "fellowship" not in reason.detail.lower()

    # The stem floor: below five letters the remainder is a different word that merely ends
    # the same way, so these keep the strict reading.
    assert list(unsupported_tokens("The Township filing lists him.", {"town"})) == ["township"]
    assert list(unsupported_tokens("An Airship photograph is filed.", {"air"})) == ["airship"]

    # Digits never derive, so PR #164's exclusion of years from agreement is not reached
    # around by adding a suffix to one.
    assert list(unsupported_tokens("It records 2009 as the year.", {"2009ship"})) == ["2009"]


@pytest.mark.parametrize(
    ("sentence", "corpus", "token"),
    [
        # -ation/-ion: deverbal. A Foundation is not "found".
        ("Public records show an Acme Foundation filing.", {"acme", "found"}, "foundation"),
        # -ment: deverbal again, and it names the product, not the actor.
        ("The filing lists an Acme Endowment.", {"acme", "endow"}, "endowment"),
        # -man: would back Silverman against a claim saying "silver".
        ("He began his career at Silverman Locke.", {"silver", "locke"}, "silverman"),
        # -al: the derived word is routinely a brand built on a common noun.
        ("He sat on the board of Continental.", {"continent"}, "continental"),
        # -er: an agent noun names a person, not the place.
        ("She is a New Yorker.", {"new", "york"}, "yorker"),
        # -hood: a neighbourhood is a place and a neighbour is a person.
        ("The Neighborhood association is named.", {"neighbor", "association"}, "neighborhood"),
        # -ate: a Directorate is a body and a director is a person.
        ("He joined the Directorate.", {"director"}, "directorate"),
        # -cy: an Agency is a firm and an agent is a person.
        ("The Agency reviewed the filing.", {"agent"}, "agency"),
    ],
)
def test_the_derivations_left_out_of_the_suffix_set_still_reject(
    sentence: str, corpus: set[str], token: str
) -> None:
    """The closed set is one suffix. Every neighbour of it names a *different* thing rather
    than the same thing differently, and each is left rejecting deliberately — the ``-man``
    row most of all, since an uncited Silverman Locke is the canonical genuine reject in this
    corpus (issue #156)."""
    from mip_gates.text import unsupported_tokens

    assert list(unsupported_tokens(sentence, corpus)) == [token]


def test_an_unbacked_multiword_name_in_the_narrative_still_rejects() -> None:
    """The single-letter-initial fix must not weaken the rule for genuine invention: a
    multi-character proper noun appearing in no claim, source or admitted gap is still a
    hard reject (`12` §4)."""
    unbacked = run(
        claims=[claim("Phil Thornbury has been a member since 2015.")],
        claims_returned=1,
        narrative="Phil Thornbury also chairs Acme Holdings, a private investment firm.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "holdings" in reason.detail.lower()


def test_an_acronym_with_no_expansion_anywhere_in_the_corpus_still_rejects() -> None:
    """The widening is backing-only: an acronym-shaped token the claims never spell out is
    still an unbacked assertion. "FDIC" is not in these claims in either form."""
    unbacked = run(
        claims=[claim("Serves as a director of Kest Capital, an investment firm.")],
        claims_returned=1,
        narrative="The firm reports to the FDIC.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "fdic" in reason.detail.lower()


def test_scattered_initials_do_not_back_an_acronym() -> None:
    """The mandatory constraint, and why it is the one we chose.

    Contiguity is what keeps the rule from degenerating: initials harvested from words
    strewn across a claim — or pooled across two claims — would bless nearly any short
    token. Only acronym-formation stopwords ("of", "and", "for", "the", "in") may be
    stepped over inside a run, and they contribute no letter.

    The second rail is that every letter-contributing word must be a content word (three
    characters or more). Without it a sentence full of "is/at/by/a" manufactures matches
    for free.

    What those two rails deliberately do *not* exclude is genuine coincidence between an
    acronym and three adjacent content words. That residual is the accepted tradeoff: the
    corpus is the run's own reviewer-approved claim text rather than attacker-controlled
    input, the adversarial reviewer (F8.2) is the layer that catches an assertion built
    from innocuous words, and the failure this rule exists to fix — rejecting a real,
    fully claim-backed run over a paraphrase — is the one that actually costs us.
    """
    from mip_gates.text import expansion_acronyms

    # Contiguous, content words: this is what backs the acronym.
    assert "bdc" in expansion_acronyms(["a business development company in New York"])
    # Stopwords are stepped over, never spelled.
    assert "sec" in expansion_acronyms(["the Securities and Exchange Commission"])
    assert "bls" in expansion_acronyms(["the Bureau of Labor Statistics"])
    # Scattered across the sentence: no run, no backing.
    assert "bdc" not in expansion_acronyms(
        ["the board decided nothing; a company filing was developed later"]
    )
    # Pooled across two separate claims: no backing either.
    assert "bdc" not in expansion_acronyms(["business filings", "development company"])
    # Function words contribute no letters, so they cannot manufacture a match.
    assert "bdc" not in expansion_acronyms(["he by a deal at company"])

    unbacked = run(
        claims=[claim("The board decided nothing; a company filing was developed later.")],
        claims_returned=1,
        narrative="The subject calls it a BDC.",
    )
    reason = assert_narrative_backed_by_claims(unbacked)
    assert reason is not None
    assert reason.code == "narrative_assertion_unbacked"
    assert "bdc" in reason.detail.lower()


def test_the_acronym_index_widens_backing_only() -> None:
    """Rule 3 of the design: an acronym match must not leak into any other assertion. The
    index is built inside the narrative assertion and handed to nothing else — in
    particular ``corpus_tokens`` (which the render value-match assertion shares) is
    unchanged, so no acronym is ever admitted as a slot value."""
    from mip_gates.text import corpus_tokens, expansion_acronyms

    parts = ["a business development company"]
    assert "bdc" in expansion_acronyms(parts)
    assert "bdc" not in corpus_tokens(parts)


# --------------------------------------------------------------------------------------
# Phase 5.0 alert code gate
# --------------------------------------------------------------------------------------


def _alert(*, banner: str = ALERT_BANNER, line: RenderLine | None = None) -> RenderDoc:
    return RenderDoc(
        kind=RenderKind.alert,
        title=banner,
        sections=[
            RenderSection(
                name="incident",
                rows=[
                    line
                    or RenderLine(
                        slot="incident",
                        state_glyph="!",
                        text="Public incident matches the known anchors.",
                        source_url="https://news.example.test/incident",
                        source_date="2026-07-31",
                    )
                ],
            )
        ],
    )


@pytest.mark.parametrize(
    ("doc", "code"),
    [
        (_alert(banner="Incident alert"), "alert_missing_banner"),
        (
            _alert(
                line=RenderLine(
                    slot="incident",
                    state_glyph="!",
                    text="Public incident matches the known anchors.",
                    source_date="2026-07-31",
                )
            ),
            "render_missing_source_or_date",
        ),
        (
            _alert(
                line=RenderLine(
                    slot="incident",
                    state_glyph="!",
                    text="Public incident matches the known anchors.",
                    source_url="https://news.example.test/incident",
                )
            ),
            "render_missing_source_or_date",
        ),
        (
            _alert(
                line=RenderLine(
                    slot="incident",
                    state_glyph="!",
                    text="Please contact the household immediately.",
                    source_url="https://news.example.test/incident",
                    source_date="2026-07-31",
                )
            ),
            "alert_outreach_language",
        ),
    ],
)
def test_an_alert_render_missing_the_banner_or_a_sourced_line_is_rejected(
    doc: RenderDoc, code: str
) -> None:
    assert code in {reason.code for reason in check_alert_render(doc)}


def test_an_alert_with_a_banner_but_no_evidence_is_rejected() -> None:
    doc = RenderDoc(kind=RenderKind.alert, title=ALERT_BANNER)
    assert "alert_missing_evidence" in {reason.code for reason in check_alert_render(doc)}


def test_banner_text_in_body_does_not_trip_outreach_scan() -> None:
    doc = _alert(
        line=RenderLine(
            slot="incident",
            state_glyph="!",
            text=f"{ALERT_BANNER}. Public incident matches the known anchors.",
            source_url="https://news.example.test/incident",
            source_date="2026-07-31",
        )
    )

    assert "alert_outreach_language" not in {reason.code for reason in check_alert_render(doc)}


def test_real_outreach_language_in_body_still_rejects() -> None:
    doc = _alert(
        line=RenderLine(
            slot="incident",
            state_glyph="!",
            text=f"{ALERT_BANNER}. Please call the household immediately.",
            source_url="https://news.example.test/incident",
            source_date="2026-07-31",
        )
    )

    assert "alert_outreach_language" in {reason.code for reason in check_alert_render(doc)}
