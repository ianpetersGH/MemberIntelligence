"""Shared, provenance-aware name-form normalization and comparison.

The closed list of permitted inexactness is deliberately small: middle initials may be
absent on one side, an attested alternate form may match exactly, and one non-initial token
may use the existing four-character bounded-prefix rule.  This module does not provide a
nickname catalogue, edit distance, phonetic matching, substring surnames, or surname-only
matching.
"""

from __future__ import annotations

import re
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, replace

from mip_contracts.privacy import find_contact_details

SUFFIXES: frozenset[str] = frozenset({"jr", "sr", "ii", "iii", "iv", "md", "phd", "esq"})

_TOKEN = re.compile(r"(?<![\w'’.-])[^\W\d_]+(?:[-'’][^\W\d_]+)*(?:\.)?(?![\w'’.-])", re.UNICODE)
# Generic education anchors can contain organization identifiers and street numbers.
# Consume their components rather than dropping a whole token at a name-only boundary.
_ANCHOR_TOKEN = re.compile(r"\w+(?:[-'’]\w+)*(?:\.)?", re.UNICODE)
_POSSESSIVE_ENDINGS = ("'s", "’s")


@dataclass(frozen=True)
class NameForm:
    """One normalized name plus the raw source string that supplied it."""

    comparable: tuple[str, ...]
    surname: str
    initials: tuple[str, ...]
    suffix: str | None
    source: str


@dataclass(frozen=True)
class _Token:
    value: str
    start: int
    end: int


def _normalize_token(token: str) -> str:
    normalized = token.casefold().removesuffix(".")
    for ending in _POSSESSIVE_ENDINGS:
        if normalized.endswith(ending):
            return normalized[: -len(ending)]
    return normalized


def _tokens(raw: str) -> tuple[_Token, ...]:
    return tuple(
        _Token(_normalize_token(match.group()), match.start(), match.end())
        for match in _TOKEN.finditer(raw)
    )


def _is_initial(token: str) -> bool:
    return len(token) == 1


def parse_name(raw: str) -> NameForm | None:
    """Parse a natural-order name, refusing forms without a given name and surname."""

    if re.search(r"[\d_]", raw):
        return None
    tokens = [token.value for token in _tokens(raw)]
    if not tokens:
        return None

    suffix = tokens.pop() if tokens[-1] in SUFFIXES else None
    non_initial = [token for token in tokens if not _is_initial(token)]
    if len(non_initial) < 2:
        return None

    surname = tokens[-1]
    if _is_initial(surname) or surname in SUFFIXES:
        return None

    given_and_middle = tokens[:-1]
    if any(token in SUFFIXES for token in given_and_middle):
        return None
    comparable = tuple(
        token for token in given_and_middle if not _is_initial(token) and token not in SUFFIXES
    )
    if not comparable:
        return None
    initials = tuple(token for token in given_and_middle if _is_initial(token))
    return NameForm(
        comparable=comparable,
        surname=surname,
        initials=initials,
        suffix=suffix,
        source=raw,
    )


def name_tokens(raw: str) -> frozenset[str]:
    """Return normalized name tokens used by the legacy subset matchers.

    This is tokenization only: callers retain their own matching semantics.  Initials and
    the closed suffix vocabulary remain tokens, so subset matching can ignore a modifier
    omitted on one side while still rejecting contradictory modifiers on both sides. Numeric
    and alphanumeric tokens are retained for generic anchors; ``parse_name`` still rejects
    them as person names.
    """

    return frozenset(_normalize_token(match.group()) for match in _ANCHOR_TOKEN.finditer(raw))


def attested_forms(full_name: str, variants: Sequence[str]) -> tuple[NameForm, ...]:
    """Return valid primary and source-attested alternate forms, in supplied order.

    A one-token variant is a bare given-name alias and inherits the primary surname.  Empty,
    initial-only, surname-only, and contact-bearing variants are ignored.  Multi-token
    variants are parsed as complete alternate names and therefore carry their own surname.
    """

    primary = parse_name(full_name)
    if primary is None:
        return ()

    forms = [primary]
    seen = {(primary.comparable, primary.surname, primary.initials, primary.suffix)}
    for raw_variant in variants:
        if (
            not raw_variant.strip()
            or re.search(r"[\d_]", raw_variant)
            or find_contact_details(raw_variant)
        ):
            continue
        variant_tokens = _tokens(raw_variant)
        parsed: NameForm | None
        if len(variant_tokens) == 1:
            given = variant_tokens[0].value
            if _is_initial(given) or given in SUFFIXES or given == primary.surname:
                continue
            parsed = NameForm(
                comparable=(given, *primary.comparable[1:]),
                surname=primary.surname,
                initials=primary.initials,
                suffix=primary.suffix,
                source=raw_variant,
            )
        else:
            parsed = parse_name(raw_variant)
        if parsed is None:
            continue
        key = (parsed.comparable, parsed.surname, parsed.initials, parsed.suffix)
        if key not in seen:
            seen.add(key)
            forms.append(parsed)
    return tuple(forms)


def _initials_agree(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    return not left or not right or all(a == b for a, b in zip(left, right, strict=False))


def _comparable_names_match(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    left_set = set(left)
    right_set = set(right)
    if left_set == right_set:
        return True
    left_only = left_set - right_set
    right_only = right_set - left_set
    if len(left_only) != 1 or len(right_only) != 1:
        return False
    left_token = next(iter(left_only))
    right_token = next(iter(right_only))
    return (
        len(left_token) >= 4
        and len(right_token) >= 4
        and (left_token.startswith(right_token) or right_token.startswith(left_token))
    )


def _namesake_shares_base(form: NameForm, namesake: NameForm) -> bool:
    return form.surname == namesake.surname and _comparable_names_match(
        form.comparable, namesake.comparable
    )


def forms_identify(
    candidate: NameForm,
    forms: Sequence[NameForm],
    *,
    namesakes: Sequence[NameForm] = (),
) -> bool:
    """Return whether ``candidate`` identifies one of the person's attested forms.

    Surnames are exact.  Comparable tokens are exact as a set or differ by exactly one
    bounded-prefix pair of at least four characters.  Initials and suffixes cannot
    contradict one another.  A suffix omitted on one side remains ambiguous when a
    namesake has the same comparable tokens and surname.
    """

    if not candidate.comparable or not candidate.surname:
        return False
    valid_forms = tuple(form for form in forms if form.comparable and form.surname)
    same_surname_forms = tuple(form for form in valid_forms if form.surname == candidate.surname)
    if candidate.suffix is not None and any(
        form.suffix is not None and form.suffix != candidate.suffix for form in same_surname_forms
    ):
        return False
    if candidate.initials and any(
        form.initials and not _initials_agree(candidate.initials, form.initials)
        for form in same_surname_forms
    ):
        return False
    for form in valid_forms:
        if candidate.surname != form.surname:
            continue
        if not _comparable_names_match(candidate.comparable, form.comparable):
            continue
        one_suffix_missing = (candidate.suffix is None) != (form.suffix is None)
        if one_suffix_missing and any(
            _namesake_shares_base(form, namesake) for namesake in namesakes
        ):
            continue
        return True
    return False


def _with_source(form: NameForm | None, source: str) -> NameForm | None:
    return None if form is None else replace(form, source=source)


def candidate_forms_in_text(text: str, surname: str) -> Iterator[NameForm]:
    """Yield natural- and surname-first 2–5-token windows anchored on ``surname``.

    Matching is case-insensitive and punctuation-insensitive while internal hyphens remain
    part of one token.  A possessive ending is removed.  An immediately adjacent suffix or
    initial is never discarded merely because a shorter window would otherwise match.
    """

    surname_tokens = _tokens(surname)
    if len(surname_tokens) != 1:
        return
    wanted_surname = surname_tokens[0].value
    tokens = _tokens(text)
    yielded: set[tuple[tuple[str, ...], str, tuple[str, ...], str | None, str]] = set()

    def emit(form: NameForm | None) -> Iterator[NameForm]:
        if form is None:
            return
        key = (form.comparable, form.surname, form.initials, form.suffix, form.source)
        if key not in yielded:
            yielded.add(key)
            yield form

    for surname_index, surname_token in enumerate(tokens):
        if surname_token.value != wanted_surname:
            continue

        suffix_token = (
            tokens[surname_index + 1]
            if surname_index + 1 < len(tokens) and tokens[surname_index + 1].value in SUFFIXES
            else None
        )
        for preceding_count in range(1, min(4, surname_index) + 1):
            selected = tokens[surname_index - preceding_count : surname_index + 1]
            values = [token.value for token in selected]
            end = suffix_token.end if suffix_token is not None else surname_token.end
            if suffix_token is not None:
                values.append(suffix_token.value)
            source = text[selected[0].start : end]
            yield from emit(_with_source(parse_name(" ".join(values)), source))

        following_limit = min(4, len(tokens) - surname_index - 1)
        for following_count in range(1, following_limit + 1):
            selected_after = tokens[surname_index + 1 : surname_index + 1 + following_count]
            if surname_index + 1 + following_count < len(tokens) and (
                tokens[surname_index + 1 + following_count].value in SUFFIXES
                or _is_initial(tokens[surname_index + 1 + following_count].value)
            ):
                continue
            suffixes = [token for token in selected_after if token.value in SUFFIXES]
            if suffixes and selected_after[-1] is not suffixes[-1]:
                break
            name_tokens = [token.value for token in selected_after if token.value not in SUFFIXES]
            if not name_tokens:
                continue
            values = [*name_tokens, surname_token.value]
            if suffixes:
                values.append(suffixes[-1].value)
            source = text[surname_token.start : selected_after[-1].end]
            yield from emit(_with_source(parse_name(" ".join(values)), source))


__all__ = [
    "SUFFIXES",
    "NameForm",
    "attested_forms",
    "candidate_forms_in_text",
    "forms_identify",
    "name_tokens",
    "parse_name",
]
