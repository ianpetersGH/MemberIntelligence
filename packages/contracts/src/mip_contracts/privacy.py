"""Shared privacy shapes: what a contact detail *looks like* (F9.6, F9.10).

Two jobs live in one file deliberately, because both answer a question about the shape of
text and keeping the answers side by side is what stops a third one from being invented:

* :func:`validate_municipality` guards an **input** field — a municipality is a town or a
  region, and a street address typed into it is the wrong *kind* of value for the field.
  It is deliberately loose: the cost of a false positive is one rejected seed, and the field
  has a two-word right answer. It is a field-shape check, not a privacy rule: street
  addresses are admissible everywhere else in the program (ADR-0029, issue #589) and have
  their own field on the seed.
* :func:`find_contact_details` scans **prose** for phone numbers and email addresses. The
  scanner classifies shape; each caller supplies the policy. Retrieval may retain, redact,
  or drop per rule, dossier rendering applies its selected contact policy, contact typing
  validates exact values, name parsing rejects contact-shaped aliases, and durable audit
  stores use it to keep metadata free of provider plaintext.

The two therefore do *not* share a pattern, and the paragraph above is the reason.

**Why the scanner is here and not in a component package.** Retrieval, assembler, identity
normalization, and durable audit storage cannot import each other (Architecture E.1, asserted
by ``test_package_depends_on_no_component_but_contracts``). This module owns only the shared
shape; each caller owns its typed validation, admission, rendering, or metadata-safety
decision. Domain-based source rejection is separately retired per #465. Before issue #190
the contact shape was copied across components and drifted, so policy-aware callers continue
to share this one detector.

**History.** Until ADR-0029 (issue #589, 2026-09-07) this module also carried the
street-address shape — a house number plus a street type, a dwelling on an unnumbered
street, a PO box — and every rail scanned for it. That shape is gone: a street address is
ordinary public-record content now, stored on the deed row and rendered from it. The
remaining detector recognizes phone and email, and only those two; detection alone does not
make either category inadmissible.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass

# --------------------------------------------------------------------------------------
# Municipality input validation (F9.10)
# --------------------------------------------------------------------------------------

#: Deliberately *not* the output scanner below. This one guards a field whose right answer
#: is "Alderbrook, NY", so it can afford to reject anything address-shaped — no capitalisation
#: required, no dwelling noun needed. See the module docstring.
_STREET_SHAPE = re.compile(
    r"(?:^|\s)\d{1,6}[\s,.-]+(?:[A-Za-z0-9'’-]+[\s,.-]+){0,5}"
    r"(?:street|st|road|rd|avenue|ave|lane|ln|drive|dr|court|ct|boulevard|blvd|"
    r"route|rt|highway|hwy|way|place|pl)\b",
    re.IGNORECASE,
)


def validate_municipality(value: str, *, required: bool = False) -> str:
    """Accept a municipality/region while rejecting common street-address shapes.

    A municipality field holds a town or a region. A street address is a different value
    with its own field (``ResearchSeed.street_address``), so one typed here is a data-entry
    error, not a privacy event. Legacy research paths may lack this optional anchor; input
    commands pass ``required=True`` so newly authored seeds cannot omit it.
    """

    normalized = " ".join(value.split())
    if not normalized and required:
        raise ValueError("municipality is required — it is a research anchor, not decoration")
    if _STREET_SHAPE.search(normalized):
        raise ValueError(
            f"{value!r} looks like a street address; municipality is town/region only — "
            "a street address belongs in the street_address field, not here"
        )
    return normalized


# --------------------------------------------------------------------------------------
# URLs
# --------------------------------------------------------------------------------------

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def strip_urls(text: str) -> str:
    """Blank out URLs before scanning prose.

    Replaces each URL with equal-length whitespace so candidate spans in cleaned text
    align with the original text offsets.
    """
    return _URL_RE.sub(lambda m: " " * len(m.group(0)), text)


# --------------------------------------------------------------------------------------
# Contact detail shape — phone and email
# --------------------------------------------------------------------------------------

_EMAIL_RE = re.compile(r"[\w.+-]+@(?:[\w-]+\.)+[A-Za-z]{2,}")

#: Phone numbers across common formats:
#: 1. "tel:" URI schemes (RFC 3966)
#: 2. International numbers starting with "+" and country code
#: 3. Full 10-digit formatted US numbers
#: 4. Bare 7-digit local numbers
#: 5. Bare 10-digit US numbers with NANP area/exchange constraints and currency/date guard-rails,
#:    standing alone as a word so digit runs inside hex digests and ids are not phone numbers
_PHONE_RES = (
    re.compile(r"(?i)\btel:\+?[0-9().\s-]{7,25}(?<![\s().-])(?!\d)"),
    re.compile(r"(?<!\w)\+[1-9]\d{0,2}(?:[\s.-]|\s?\(\d+\)\s?)?(?:[0-9][\s.-]?){6,13}\d(?!\d)"),
    re.compile(r"(?<!\d)(?:\+?1[\s.\-])?(?:\(\d{3}\)\s?|\d{3}[\s.\-])\d{3}[\s.\-]\d{4}(?!\d)"),
    re.compile(r"(?<!\d)\d{3}[.\-]\d{4}(?!\d)"),
    re.compile(r"(?<![\w$,#£€])(?<!\$ )(?<!£ )(?<!€ )[2-9]\d{2}[2-9]\d{6}(?!\w)(?!\.\d)(?!,\d)"),
)

#: The kinds :class:`ContactDetail` reports, in the order the scan yields them. Callers
#: phrase their own reject text from these, so they are prose, not codes.
EMAIL = "email address"
PHONE = "phone number"


@dataclass(frozen=True)
class ContactDetail:
    """One contact detail found in prose: what kind it is, and the text that betrayed it."""

    kind: str
    text: str


@dataclass(frozen=True)
class ContactDetailSpan:
    """One scanner hit with offsets into the original URL-preserving text."""

    detail: ContactDetail
    start: int
    end: int


def _candidates(text: str) -> Iterator[tuple[re.Match[str], str]]:
    """Every candidate hit, in kind-priority order. Overlaps are resolved by the caller."""
    for match in _EMAIL_RE.finditer(text):
        yield match, EMAIL
    for pattern in _PHONE_RES:
        for match in pattern.finditer(text):
            yield match, PHONE


def find_contact_detail_spans(text: str) -> tuple[ContactDetailSpan, ...]:
    """Every contact detail with original-text offsets for policy-aware callers.

    Runs over URL-stripped text: a source URL is a citation, not a contact detail.
    ``strip_urls`` preserves length, so the match offsets address ``text`` directly.

    Two kinds are reported, email and phone. A street address is not a contact detail
    (ADR-0029): "purchased a property off Placeholder Road in Sampleton" and "owns 638 Juniper
    Meadow Road" are public-record facts the dossier may state, and the deed inlet stores
    the address it reads beside its join-key hash.

    Hits are returned in kind-priority order — email, then phone — and overlapping matches
    collapse to the highest-priority one, so a ten-digit phone number is reported once
    rather than also as the seven-digit number inside it.
    """
    if not text:
        return ()
    cleaned = strip_urls(text)
    found: list[ContactDetailSpan] = []
    claimed: list[tuple[int, int]] = []
    for match, kind in _candidates(cleaned):
        start, end = match.span()
        if any(start < taken_end and taken_start < end for taken_start, taken_end in claimed):
            continue
        claimed.append((start, end))
        found.append(
            ContactDetailSpan(
                detail=ContactDetail(kind=kind, text=match.group(0).strip()),
                start=start,
                end=end,
            )
        )
    return tuple(found)


def find_contact_details(text: str) -> list[ContactDetail]:
    """Every contact detail in ``text`` for caller-selected handling."""

    return [hit.detail for hit in find_contact_detail_spans(text)]


def first_contact_detail(text: str) -> ContactDetail | None:
    """The highest-priority contact detail in ``text``, or ``None``."""
    return next(iter(find_contact_details(text)), None)


def redact_contact_details(text: str, replacement: str = "[redacted]") -> str:
    """Rewrite phone numbers and email addresses with `replacement`.

    Policy helper for callers that select token redaction. It cannot reject a run or drop a
    claim. Street addresses pass through untouched (ADR-0029).
    """
    spans = find_contact_detail_spans(text)
    if not spans:
        return text
    spans = tuple(sorted(spans, key=lambda span: (span.start, span.end)))
    out: list[str] = []
    last = 0
    for span in spans:
        out.append(text[last : span.start])
        out.append(replacement)
        last = span.end
    out.append(text[last:])
    return "".join(out)


__all__ = [
    "EMAIL",
    "PHONE",
    "ContactDetail",
    "ContactDetailSpan",
    "find_contact_details",
    "find_contact_detail_spans",
    "first_contact_detail",
    "redact_contact_details",
    "strip_urls",
    "validate_municipality",
]
