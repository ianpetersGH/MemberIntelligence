"""Derive safe resume anchors from confirmed person-retrieval results.

This module is deliberately pure.  It does not read or write either store and it does
not dispatch retrieval or research work.  It only applies the conflict, citation, and
privacy rules from issue #525 section 8 to an already interpreted union. The permitted
classes are the values of :class:`~mip_contracts.research_anchor.AnchorClass` — municipality,
occupation hint, spouse name and, since ADR-0029 (issue #589), street address.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from enum import StrEnum
from urllib.parse import urlsplit

from mip_contracts.contact import ContactKind, normalize_contact
from mip_contracts.privacy import validate_municipality
from mip_contracts.research_anchor import AnchorClass

from .retrieval_interpretation import PersonResearchUnion, ResolvedAnchor


class AnchorDisposition(StrEnum):
    """Outcome of deriving resume anchors for one profile."""

    anchored = "anchored"
    conflicting = "conflicting"
    no_anchor = "no_anchor"
    unconfirmed = "unconfirmed"
    already_confirmed = "already_confirmed"


@dataclass(frozen=True)
class DerivedAnchor:
    """One permitted resume anchor retaining its first cited source value."""

    anchor_class: AnchorClass
    value: str
    source_url: str
    source_date: date | None


#: Provider-side anchor kinds and the resume anchor class each one becomes. A street
#: address is the fourth class (ADR-0029, issue #589); providers label it either way.
_CLASS_FOR_KIND = {
    "municipality": AnchorClass.municipality,
    "employer": AnchorClass.occupation_hint,
    "spouse": AnchorClass.spouse_name,
    "street_address": AnchorClass.street_address,
    "address": AnchorClass.street_address,
    "phone": AnchorClass.phone,
    "email": AnchorClass.email,
    "birth_date": AnchorClass.birth_date,
    "alias": AnchorClass.alias,
}
_HONORIFICS = {
    "dame",
    "dr",
    "hon",
    "miss",
    "mr",
    "mrs",
    "ms",
    "mx",
    "prof",
    "rev",
    "sir",
}
_ALPHABETIC_TOKEN = re.compile(r"[^\W\d_]+", re.UNICODE)


def _strip_trailing_punctuation(value: str) -> str:
    value = value.rstrip()
    while value and unicodedata.category(value[-1]).startswith("P"):
        value = value[:-1].rstrip()
    return value


def _normalise(value: str, *, spouse: bool = False) -> str:
    normalised = unicodedata.normalize("NFKC", value).lower()
    normalised = _strip_trailing_punctuation(" ".join(normalised.split()))
    if not spouse:
        return normalised

    tokens = normalised.split()
    while tokens:
        honorific = "".join(character for character in tokens[0] if character.isalpha())
        if honorific not in _HONORIFICS:
            break
        tokens.pop(0)
    if len(tokens) >= 2:
        return f"{tokens[0]} {tokens[-1]}"
    return " ".join(tokens)


def _claim_source_urls(union: PersonResearchUnion) -> set[str]:
    urls: set[str] = set()
    for run in union.confirmations:
        output = run.result.structured_output
        if not isinstance(output, dict):
            continue
        claims = output.get("claims")
        if not isinstance(claims, (list, tuple)):
            continue
        for claim in claims:
            if isinstance(claim, dict) and isinstance(claim.get("source_url"), str):
                urls.add(claim["source_url"])
    return urls


_MULTI_LABEL_PUBLIC_SUFFIXES = frozenset({"co.uk", "org.uk", "com.au", "co.jp"})


def _registrable_source_origin(url: str) -> str:
    """Return an equality-only registrable origin for a cited public URL.

    This is not a source filter: no domain is allowed or denied here.  It is solely a
    normalized equality key so the identity evidence rule can tell whether two cited
    public pages come from distinct registrable source origins.
    """
    host = (urlsplit(url).hostname or "").casefold().removeprefix("www.")
    if not host:
        return ""
    labels = host.split(".")
    suffix = ".".join(labels[-2:])
    if len(labels) > 2 and suffix in _MULTI_LABEL_PUBLIC_SUFFIXES:
        return ".".join(labels[-3:])
    return suffix if len(labels) > 2 else host


def _validation_reason(anchor_class: AnchorClass, value: str) -> str | None:
    prefix = anchor_class.value
    if not _normalise(value):
        return f"{prefix}: blank after normalisation"
    if anchor_class in {AnchorClass.phone, AnchorClass.email}:
        try:
            normalize_contact(ContactKind(anchor_class.value), value)
        except ValueError:
            return f"{prefix}: invalid {prefix}"
    elif anchor_class is AnchorClass.birth_date:
        try:
            date.fromisoformat(value)
        except ValueError:
            return f"{prefix}: invalid birth date"
    elif anchor_class is AnchorClass.alias:
        tokens = re.findall(r"[^\W\d_]+(?:[-'’][^\W\d_]+)*", value)
        if not tokens or " ".join(tokens).casefold() != " ".join(value.split()).casefold():
            return f"{prefix}: invalid alias"
    elif anchor_class is AnchorClass.municipality:
        try:
            validate_municipality(value, required=True)
        except ValueError:
            return f"{prefix}: invalid municipality"
    elif anchor_class is AnchorClass.spouse_name:
        spouse = _normalise(value, spouse=True)
        if any(character.isdigit() for character in value):
            return f"{prefix}: invalid spouse name"
        if len(_ALPHABETIC_TOKEN.findall(spouse)) < 2:
            return f"{prefix}: invalid spouse name"
    # Street-address and occupation values remain source-shaped prose. Contact text inside
    # either no longer discards the whole anchor; typed phone/email kinds validate above.
    return None


def _comparison_value(anchor_class: AnchorClass, value: str) -> str:
    if anchor_class in {AnchorClass.phone, AnchorClass.email}:
        return normalize_contact(ContactKind(anchor_class.value), value)
    if anchor_class is AnchorClass.birth_date:
        return date.fromisoformat(value).isoformat()
    return _normalise(value, spouse=anchor_class is AnchorClass.spouse_name)


def derive_anchors(
    union: PersonResearchUnion,
) -> tuple[tuple[DerivedAnchor, ...], AnchorDisposition, tuple[str, ...]]:
    """Apply the complete retrieval-to-resume anchor judgement.

    Confirmations are never voted on.  Every confirming run that states a permitted
    class must agree after the class-specific comparison normalisation.  A surviving
    anchor retains the first encountered original spelling and source.
    """
    if not isinstance(union, PersonResearchUnion):
        raise TypeError("union must be a PersonResearchUnion")
    if not union.is_confirmed:
        return (), AnchorDisposition.unconfirmed, ()

    values_by_class: dict[AnchorClass, list[ResolvedAnchor]] = {}
    encounter_order: list[tuple[str, AnchorClass | str]] = []
    seen_classes: set[AnchorClass] = set()
    seen_unsupported: set[str] = set()

    for run in union.confirmations:
        for resolved in run.resolved_anchors:
            anchor_class = _CLASS_FOR_KIND.get(resolved.kind)
            if anchor_class is None:
                if resolved.kind not in seen_unsupported:
                    seen_unsupported.add(resolved.kind)
                    encounter_order.append(("unsupported", resolved.kind))
                continue
            if anchor_class not in seen_classes:
                seen_classes.add(anchor_class)
                encounter_order.append(("class", anchor_class))
            values_by_class.setdefault(anchor_class, []).append(resolved)

    cited_urls = {source.url for source in union.sources}
    cited_urls.update(_claim_source_urls(union))

    anchors: list[DerivedAnchor] = []
    reasons: list[str] = []
    for entry_type, entry in encounter_order:
        if entry_type == "unsupported":
            assert isinstance(entry, str)
            reasons.append(f"{entry}: not a permitted resume anchor")
            continue

        assert isinstance(entry, AnchorClass)
        statements = values_by_class[entry]
        first = statements[0]
        invalid_reason = next(
            (
                reason
                for statement in statements
                if (reason := _validation_reason(entry, statement.value)) is not None
            ),
            None,
        )
        if invalid_reason is not None:
            reasons.append(invalid_reason)
            continue
        normalised_values = {_comparison_value(entry, statement.value) for statement in statements}
        if len(normalised_values) != 1:
            reasons.append(f"{entry.value}: disagreement across runs")
            continue

        if first.source_url not in cited_urls:
            reasons.append(f"{entry.value}: uncited")
            continue

        anchors.append(
            DerivedAnchor(
                anchor_class=entry,
                value=first.value,
                source_url=first.source_url,
                source_date=first.source_date,
            )
        )

    if anchors:
        disposition = AnchorDisposition.anchored
    elif values_by_class:
        disposition = AnchorDisposition.conflicting
    else:
        disposition = AnchorDisposition.no_anchor
    return tuple(anchors), disposition, tuple(reasons)


def independent_source_origin_pairs(union: PersonResearchUnion) -> frozenset[tuple[str, str]]:
    """Return qualifying equality-only registrable-origin pairs for identity evidence.

    A qualifying pair must be two surviving, value-agreeing anchor classes from
    different confirming provider runs and distinct registrable citation origins.  The
    comparison is equality-only: this function neither allows nor denies any domain.
    Dates have already passed the pinned interpretation boundary, where each resolved
    anchor must carry either a date or the explicit ``undated`` label.
    """
    anchors, _disposition, _reasons = derive_anchors(union)
    candidates: list[tuple[AnchorClass, int, str]] = []
    cited_urls = {source.url for source in union.sources}
    cited_urls.update(_claim_source_urls(union))
    for anchor in anchors:
        expected_value = _comparison_value(anchor.anchor_class, anchor.value)
        for run_index, run in enumerate(union.confirmations):
            for resolved in run.resolved_anchors:
                if (
                    _CLASS_FOR_KIND.get(resolved.kind) != anchor.anchor_class
                    or resolved.source_url not in cited_urls
                    or _comparison_value(anchor.anchor_class, resolved.value) != expected_value
                ):
                    continue
                origin = _registrable_source_origin(resolved.source_url)
                if origin:
                    candidates.append((anchor.anchor_class, run_index, origin))

    independent: set[tuple[str, str]] = set()
    for left_index, (left_class, left_run, left_origin) in enumerate(candidates):
        for right_class, right_run, right_origin in candidates[left_index + 1 :]:
            if left_class != right_class and left_run != right_run and left_origin != right_origin:
                independent.add(tuple(sorted((left_origin, right_origin))))
    return frozenset(independent)


def independent_source_origins(union: PersonResearchUnion) -> frozenset[str]:
    """Return origins participating in equivalent independent identity evidence."""
    return frozenset(origin for pair in independent_source_origin_pairs(union) for origin in pair)


__all__ = [
    "AnchorDisposition",
    "DerivedAnchor",
    "derive_anchors",
    "independent_source_origin_pairs",
    "independent_source_origins",
]
