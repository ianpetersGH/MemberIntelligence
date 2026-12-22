"""Issue #314 S1: the closed name-form normalization and matching contract."""

from __future__ import annotations

import inspect
from dataclasses import FrozenInstanceError

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mip_contracts.name_forms import (
    SUFFIXES,
    NameForm,
    attested_forms,
    candidate_forms_in_text,
    forms_identify,
    parse_name,
)


def _name(raw: str) -> NameForm:
    parsed = parse_name(raw)
    assert parsed is not None
    return parsed


@pytest.mark.parametrize(
    ("candidate", "primary", "variants", "namesakes", "expected"),
    [
        ("Philip W. Thornbury", "Phil Thornbury", (), (), True),
        ("Philip T. Thornbury", "Phil W. Thornbury", (), (), False),
        ("Frederick Osgood", "Freddie Osgood", ("Frederick",), (), True),
        ("Freddie Osgood", "Frederick Osgood", (), (), False),
        ("Freddy Osgood", "Freddie Osgood", (), (), False),
        ("Mary Smith-Jones", "Mary Smith-Jones", (), (), True),
        ("Mary Smith", "Mary Smith-Jones", (), (), False),
        ("Mary Jones", "Mary Smith-Jones", (), (), False),
        ("Mary Smith Jones", "Mary Smith-Jones", (), (), False),
        ("Mary Smith Jones", "Mary Smith-Jones", ("Mary Smith Jones",), (), True),
        ("John Smith Jr.", "John Smith Jr.", (), (), True),
        ("John Smith Jr.", "John Smith Sr.", (), (), False),
        ("John Smith", "John Smith Jr.", (), (), True),
        ("John Smith", "John Smith Jr.", (), ("John Smith Sr.",), False),
        ("Audrey Whitlow", "Clement Whitlow", (), (), False),
        ("Phil Thornburyson", "Phil Thornbury", (), (), False),
    ],
)
def test_target_behavior_matrix(
    candidate: str,
    primary: str,
    variants: tuple[str, ...],
    namesakes: tuple[str, ...],
    expected: bool,
) -> None:
    """Every matching case in specification §2 is explicit and adversarial."""

    assert (
        forms_identify(
            _name(candidate),
            attested_forms(primary, variants),
            namesakes=tuple(_name(name) for name in namesakes),
        )
        is expected
    )


@given(
    given=st.sampled_from(("alexander", "clement", "frederica", "philip")),
    middle=st.sampled_from(((), ("river",), ("stone", "willow"))),
    initial=st.sampled_from(((), ("a",), ("r", "t"))),
    suffix=st.sampled_from((None, *sorted(SUFFIXES))),
)
def test_forms_identify_is_symmetric_for_exact_forms(
    given: str,
    middle: tuple[str, ...],
    initial: tuple[str, ...],
    suffix: str | None,
) -> None:
    form = NameForm(
        comparable=(given, *middle),
        surname="smith-jones",
        initials=initial,
        suffix=suffix,
        source="generated exact form",
    )
    same = NameForm(
        comparable=form.comparable,
        surname=form.surname,
        initials=form.initials,
        suffix=form.suffix,
        source="same normalized form from another source",
    )

    assert forms_identify(form, (same,))
    assert forms_identify(same, (form,))


def test_parse_name_normalizes_case_punctuation_initials_suffix_and_possessive() -> None:
    assert parse_name("  PHILIP L. O’Brien’s, III. ") == NameForm(
        comparable=("philip",),
        surname="o’brien",
        initials=("l",),
        suffix="iii",
        source="  PHILIP L. O’Brien’s, III. ",
    )


def test_parse_name_rejects_empty_and_malformed_suffix_or_initial_positions() -> None:
    assert parse_name("") is None
    assert parse_name("John Smith J.") is None
    assert parse_name("John Smith Jr. Jr.") is None
    assert parse_name("Jr. Sr. Smith") is None


def test_name_form_is_frozen() -> None:
    form = _name("Phil Thornbury")
    with pytest.raises(FrozenInstanceError):
        form.surname = "other"  # type: ignore[misc]


def test_no_form_matches_on_surname_alone() -> None:
    assert parse_name("Whitlow") is None
    candidates = candidate_forms_in_text("Whitlow announced the sale.", "Whitlow")
    assert not any(
        forms_identify(candidate, attested_forms("Clement Whitlow", ())) for candidate in candidates
    )


def test_initial_only_given_identifies_nobody() -> None:
    assert parse_name("J. Smith") is None
    assert parse_name("J. R. Smith") is None
    candidates = candidate_forms_in_text("J. Smith signed.", "Smith")
    assert not any(
        forms_identify(candidate, (_name("James Smith"), _name("John Smith")))
        for candidate in candidates
    )


def test_manually_constructed_surname_only_forms_identify_nobody() -> None:
    invalid_candidate = NameForm((), "smith", (), None, "Smith")
    invalid_form = NameForm((), "smith", (), None, "Smith")
    assert not forms_identify(invalid_candidate, (_name("John Smith"),))
    assert not forms_identify(_name("John Smith"), (invalid_form,))


def test_conflicting_initials_refuse() -> None:
    assert not forms_identify(_name("James R. Smith"), (_name("James T. Smith"),))


def test_initials_that_exist_on_only_one_side_carry_no_weight() -> None:
    assert forms_identify(_name("Philip W. Thornbury"), (_name("Phil Thornbury"),))
    assert forms_identify(_name("John R. T. Smith"), (_name("John R. Smith"),))


def test_conflicting_suffixes_refuse() -> None:
    assert not forms_identify(_name("John Smith II"), (_name("John Smith III"),))


def test_suffix_on_one_side_refuses_when_a_namesake_exists() -> None:
    namesakes = (_name("Alex Smith"), _name("John Smith Sr."))
    assert not forms_identify(
        _name("John Smith"),
        (_name("John Smith Jr."),),
        namesakes=namesakes,
    )


def test_suffix_on_one_side_is_safe_without_a_namesake() -> None:
    assert forms_identify(
        _name("John Smith"),
        (_name("John Smith Jr."),),
        namesakes=(_name("Alex Smith"),),
    )


def test_hyphenated_surname_is_one_token() -> None:
    parsed = _name("Mary Smith-Jones")
    assert parsed.surname == "smith-jones"
    assert not forms_identify(_name("Mary Smith"), (parsed,))
    assert not forms_identify(_name("Mary Jones"), (parsed,))


def test_variant_shapes_rejected() -> None:
    forms = attested_forms(
        "Buddy Kessler",
        (
            "",
            "   ",
            "Kessler",
            "W.",
            "Jr.",
            "J. R.",
            "Bernard 917-555-0142",
            "buddy kessler",
        ),
    )
    assert forms == (_name("Buddy Kessler"),)
    assert attested_forms("J. Smith", ("James Smith",)) == ()


def test_attested_forms_accept_bare_given_and_full_alternates_without_rewriting_source() -> None:
    forms = attested_forms(
        "Buddy Kessler",
        (" Bernard ", "Bernard Kessler", "Bernard Otis Kessler", "Bernard Hall"),
    )
    assert forms == (
        _name("Buddy Kessler"),
        NameForm(("bernard",), "kessler", (), None, " Bernard "),
        _name("Bernard Otis Kessler"),
        _name("Bernard Hall"),
    )


def test_bare_given_alias_preserves_middle_initial_and_suffix_anchors() -> None:
    forms = attested_forms("Freddie Rowan T. Osgood Jr.", ("Frederick",))
    assert forms[1] == NameForm(
        ("frederick", "rowan"),
        "osgood",
        ("t",),
        "jr",
        "Frederick",
    )
    assert not forms_identify(_name("Frederick Rowan T. Osgood Sr."), forms)


def test_an_explicit_suffix_or_initial_cannot_be_bypassed_through_another_form() -> None:
    suffixed = attested_forms("Freddie Osgood Jr.", ("Frederick Osgood",))
    initialed = attested_forms("Freddie R. Osgood", ("Frederick Osgood",))
    assert not forms_identify(_name("Frederick Osgood Sr."), suffixed)
    assert not forms_identify(_name("Frederick T. Osgood"), initialed)


def test_spouse_name_is_not_a_variant() -> None:
    assert tuple(inspect.signature(attested_forms).parameters) == ("full_name", "variants")
    assert attested_forms("Frederick Smith", ()) == (_name("Frederick Smith"),)


def test_multiple_attested_forms_continue_after_a_nonmatch() -> None:
    forms = attested_forms("Freddie Osgood", ("Frederica Osgood", "Frederick"))
    assert forms_identify(_name("Frederick Osgood"), forms)


def test_bounded_prefix_is_the_only_unattested_inexactness() -> None:
    assert forms_identify(_name("Phil Thornbury"), (_name("Philip Thornbury"),))
    assert forms_identify(_name("Philip Thornbury"), (_name("Phil Thornbury"),))
    assert not forms_identify(_name("Phi Thornbury"), (_name("Philip Thornbury"),))
    assert not forms_identify(_name("Philip Lee Thornbury"), (_name("Phil Thornbury"),))


def test_candidate_windows_find_natural_surname_first_and_possessive_forms() -> None:
    natural = list(
        candidate_forms_in_text(
            "The record lists Philip W. Thornbury's interest.",
            "THORNBURY",
        )
    )
    surname_first = list(
        candidate_forms_in_text(
            "Assessment owners: Osgood, Frederick and Osgood Nell.",
            "Osgood",
        )
    )

    assert any(
        form.comparable == ("philip",)
        and form.surname == "thornbury"
        and form.initials == ("w",)
        and form.source == "Philip W. Thornbury's"
        for form in natural
    )
    assert any(
        form.comparable == ("frederick",) and form.surname == "osgood" for form in surname_first
    )
    assert any(form.comparable == ("nell",) and form.surname == "osgood" for form in surname_first)


@pytest.mark.parametrize(
    ("text", "subject"),
    [
        ("Phil T. Thornbury signed.", "Phil W. Thornbury"),
        ("John Smith Jr. signed.", "John Smith Sr."),
        ("Smith, John Jr. signed.", "John Smith Sr."),
        ("Smith John R. signed.", "John T. Smith"),
    ],
)
def test_candidate_windows_never_discard_conflicting_initial_or_suffix(
    text: str,
    subject: str,
) -> None:
    candidates = tuple(candidate_forms_in_text(text, _name(subject).surname))
    assert candidates
    assert not any(forms_identify(candidate, (_name(subject),)) for candidate in candidates)


def test_candidate_windows_keep_hyphenated_surnames_whole() -> None:
    exact = tuple(candidate_forms_in_text("Mary Smith-Jones signed.", "Smith-Jones"))
    assert any(forms_identify(candidate, (_name("Mary Smith-Jones"),)) for candidate in exact)
    assert tuple(candidate_forms_in_text("Mary Smith-Jones signed.", "Smith Jones")) == ()


def test_candidate_windows_reject_empty_or_initial_only_inputs() -> None:
    assert tuple(candidate_forms_in_text("", "Smith")) == ()
    assert tuple(candidate_forms_in_text("J. Smith", "Smith")) == ()
    assert tuple(candidate_forms_in_text("James Smith", "")) == ()


def test_candidate_windows_deduplicate_the_same_normalized_span() -> None:
    assert tuple(candidate_forms_in_text("John John", "John")) == (_name("John John"),)


@pytest.mark.parametrize("raw", ["Phil2Thornbury", "Phil Thornbury123", "Phil_Thornbury"])
def test_alphanumeric_tokens_never_become_a_different_person_name(raw: str) -> None:
    assert parse_name(raw) is None
    subject = _name("Phil Thornbury")
    assert not any(
        forms_identify(candidate, (subject,))
        for candidate in candidate_forms_in_text(raw, subject.surname)
    )
    assert attested_forms("Phil Thornbury", (raw, "123 Frederick")) == (subject,)


def test_internal_suffix_is_not_silently_discarded() -> None:
    assert parse_name("John Sr Smith") is None
    subject = _name("John Smith Jr")
    assert not any(
        forms_identify(candidate, (subject,))
        for candidate in candidate_forms_in_text("John Sr Smith signed.", "Smith")
    )


def test_namesake_guard_uses_the_same_bounded_given_name_rule_as_identification() -> None:
    assert not forms_identify(
        _name("Philip Thornbury"),
        (_name("Phil Thornbury Jr"),),
        namesakes=(_name("Philip Thornbury Sr"),),
    )


def test_issue_815_professional_suffixes_parsed_and_identified() -> None:
    parsed = parse_name("John A. Smith MD")
    assert parsed is not None
    assert parsed.surname == "smith"
    assert parsed.suffix == "md"
    assert parsed.comparable == ("john",)
    assert parsed.initials == ("a",)
    assert forms_identify(_name("John A. Smith"), (parsed,))
    assert not forms_identify(_name("John Smithson MD"), (parsed,))
