"""Token-level redaction for contact details in retrieved text.

The shared privacy scanner exposes canonical offsets in URL-stripped text.  Because
``strip_urls`` preserves length, those offsets address the original value while keeping
contact-like material in URLs untouched.
"""

from __future__ import annotations

from dataclasses import dataclass
from hashlib import sha256

from mip_contracts.privacy import ContactDetail, find_contact_detail_spans
from mip_contracts.retrieval import QuarantineRule

_REDACTION_MARKER = "[contact detail removed]"


@dataclass(frozen=True, slots=True)
class RedactedSpan:
    """One redacted interval in the original input.

    ``digest`` identifies repeated contact material without retaining the material in
    the audit shape.  ``start`` and ``end`` use the original text's half-open offsets.
    """

    rule: QuarantineRule
    start: int
    end: int
    digest: str


@dataclass(frozen=True, slots=True)
class RedactionResult:
    """The redacted text and its deterministic, plaintext-free span audit."""

    text: str
    spans: tuple[RedactedSpan, ...]


def _digest_for(detail: ContactDetail) -> str:
    """Return the same short, content-identifying digest used by admission records."""

    material = f"{detail.kind}\x1f{detail.text}"
    return sha256(material.encode("utf-8")).hexdigest()[:16]


def redact_contact_tokens(text: str) -> RedactionResult:
    """Replace reported phone and email tokens while retaining the surrounding text.

    The shared offset-bearing scanner excludes URLs, preserves their length while
    scanning, assigns repeated values to distinct occurrences, and collapses overlaps.
    """

    if not text:
        return RedactionResult(text=text, spans=())

    hits = find_contact_detail_spans(text)
    if not hits:
        return RedactionResult(text=text, spans=())

    hits = tuple(sorted(hits, key=lambda hit: (hit.start, hit.end)))
    spans = tuple(
        RedactedSpan(
            rule=_rule_for(hit.detail),
            start=hit.start,
            end=hit.end,
            digest=_digest_for(hit.detail),
        )
        for hit in hits
    )

    redacted: list[str] = []
    last = 0
    for span in spans:
        redacted.append(text[last : span.start])
        redacted.append(_REDACTION_MARKER)
        last = span.end
    redacted.append(text[last:])
    return RedactionResult(text="".join(redacted), spans=spans)


def _rule_for(detail: ContactDetail) -> QuarantineRule:
    """Map the shared scanner's prose kind to the retrieval rule vocabulary."""

    if detail.kind == "email address":
        return QuarantineRule.email
    if detail.kind == "phone number":
        return QuarantineRule.phone
    raise ValueError(f"unsupported contact detail kind: {detail.kind!r}")


__all__ = ["RedactedSpan", "RedactionResult", "redact_contact_tokens"]
