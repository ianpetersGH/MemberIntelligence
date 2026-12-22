"""Mandatory, domain-independent content admission for provider retrieval results
(issue #465, slice G2).

Every :class:`~mip_contracts.retrieval.ProviderRetrievalResult` passes through
:meth:`ContentAdmissionFilter.admit` before any caller sees it. The rule is
content-based only — a phone number or an email address in caller-visible text
— with no domain/hostname dimension: a LinkedIn, Zillow, broker, people-search,
social, login-walled, or arbitrary valid URL passes when its text is clean,
because issue #465 retired domain source filtering entirely. A street address is
ordinary admissible content (ADR-0029, issue #589): it is neither quarantined
nor redacted here.

The deterministic transformation (each behavior tested in ``test_admission.py``):

* direct phone/email tokens are retained or replaced according to the injected
  per-rule policy while their source, finding, structured section, or warning
  keeps its grounded surrounding content;
* URL identity is never rewritten: encoded contact material follows the policy's
  retain disposition or drops the smallest schema-valid owning container;
* keys whose matching rules all say ``retain`` stay byte-identical; keys that would need a
  rewrite, incomplete scans, and values with no useful content after redaction drop their
  schema-valid container; if no useful content remains the whole result is rejected;
* ``usage`` and ``duration_ms`` are preserved verbatim and admitted items keep
  their original relative order.

Contact plaintext appears in the admitted result only when its rule says ``retain``. It
never appears in quarantine/audit metadata, exceptions, repr, or logs. Evidence is the closed rule, a structural
path, a safe-or-omitted URL, a hit count, and a SHA-256 digest that identifies
repeated material without storing it. A source URL rides in evidence only when
it is itself safe — valid http(s), no user credentials, and no contact detail in
the percent-decoded userinfo/path/query/fragment; otherwise it is omitted.

The scan reuses the shared :func:`mip_contracts.privacy.find_contact_details`
scanner — no independent contact regexes live here. The schema's actual
``RetrievedSource.url`` fields and every embedded URL token receive bounded
URL-aware content inspection. Their decoded components are scanned while their
hostnames are not; surrounding normal-size prose reaches the ordinary shared
scanner. Size, decode, or nesting exhaustion fails closed with digest-only
evidence before unbounded regex or normalization work can begin.

No I/O of any kind: no persistence, no network calls.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from typing import Any
from urllib.parse import unquote, unquote_plus, urlsplit

from mip_contracts.privacy import ContactDetail, find_contact_details
from mip_contracts.retrieval import (
    AdmissionDecision,
    AdmissionDisposition,
    AdmissionOutcome,
    AdmissionPolicy,
    AdmittedRetrievalResult,
    ProviderRetrievalResult,
    QuarantineRule,
    RetrievalFinding,
    RetrievalQuarantineRecord,
    RetrievalRedactionRecord,
    RetrievedSource,
)

from .redaction import RedactedSpan, redact_contact_tokens

__all__ = ["ContentAdmissionFilter"]


# Content inspection is deliberately finite. Work beyond any bound is a closed
# disposition, never permission to admit the value.
_MAX_PERCENT_DECODE_PASSES = 3
_MAX_URL_NESTING = 3
_MAX_SCAN_CHARS = 4_096
_MAX_SCAN_CHUNKS = 64
_SEAM_SCAN_CHARS = 512
_OPAQUE_DIGEST_EDGE_CHARS = 128
_URL_PREFIXES = ("http://", "https://", "www.")
_URL_TERMINATORS = frozenset(" \t\r\n<>\"'")
_URL_TRAILING_PUNCTUATION = ".,;:!?)]}"


@dataclass(frozen=True)
class _Hit:
    """One scanner hit bound to its closed rule, at one structural location.

    ``safe_url`` is already redacted: ``None`` unless the URL proved safe to
    store. ``count`` and ``digest`` describe the hits aggregated for one text
    value and one kind — the digest identifies repeated material without
    storing it.
    """

    rule: QuarantineRule
    location: str
    count: int
    digest: str
    safe_url: str | None
    budget_exhausted: bool = False


@dataclass(frozen=True)
class _TextAdmission:
    """One bounded text rewrite and its plaintext-free audit."""

    value: str
    redactions: tuple[RetrievalRedactionRecord, ...] = ()
    drops: tuple[_Hit, ...] = ()
    useful: bool = True


@dataclass(frozen=True)
class _ScanResult:
    """Contact details plus whether bounded normalization remained unfinished."""

    details: tuple[ContactDetail, ...] = ()
    budget_exhausted: bool = False


#: The rules this filter can emit. ``QuarantineRule.street_address`` is retired (ADR-0029,
#: issue #589): a street address is admissible content, so no scan reports it and no
#: budget-exhaustion record cites it.
_ACTIVE_RULES: tuple[QuarantineRule, ...] = (QuarantineRule.email, QuarantineRule.phone)


def _rule_for(kind: str) -> QuarantineRule | None:
    """The closed quarantine rule for a shared-scanner kind, else ``None``.

    Kinds are the exact strings the shared scanner reports
    (:data:`mip_contracts.privacy.EMAIL` / ``PHONE``).
    """
    if kind == "email address":
        return QuarantineRule.email
    if kind == "phone number":
        return QuarantineRule.phone
    return None


def _scan_text(text: str) -> tuple[ContactDetail, ...]:
    """Shared-scanner hits in ``text`` — the single content rule in this package."""
    return tuple(find_contact_details(text))


def _digest_for(details: tuple[ContactDetail, ...]) -> str:
    """Short digest identifying the prohibited material without storing it."""
    material = "\n".join(f"{detail.kind}\x1f{detail.text}" for detail in details)
    return sha256(material.encode("utf-8")).hexdigest()[:16]


def _opaque_digest(value: str) -> str:
    """Bounded digest input for an unscanned value; never retain its plaintext."""
    edge = _OPAQUE_DIGEST_EDGE_CHARS
    material = f"{len(value)}\x1f{value[:edge]}\x1f{value[-edge:]}"
    return sha256(material.encode("utf-8")).hexdigest()[:16]


def _decoded_layers(value: str, *, query_component: bool = False) -> tuple[tuple[str, ...], bool]:
    """Return bounded decode layers and whether another pass still changed text."""
    if len(value) > _MAX_SCAN_CHARS:
        return (), True
    layers = [value]
    current = value
    decoder = unquote_plus if query_component else unquote
    for _ in range(_MAX_PERCENT_DECODE_PASSES):
        decoded = decoder(current)
        if len(decoded) > len(current) or len(decoded) > _MAX_SCAN_CHARS:
            return tuple(layers), True
        if decoded == current:
            return tuple(layers), False
        layers.append(decoded)
        current = decoded
    probe = decoder(current)
    exhausted = probe != current or len(probe) > len(current) or len(probe) > _MAX_SCAN_CHARS
    return tuple(layers), exhausted


def _maximum_details(
    groups: tuple[tuple[ContactDetail, ...], ...],
) -> tuple[ContactDetail, ...]:
    """Union scans while preserving the greatest real repetition count."""
    order: list[ContactDetail] = []
    maximum_counts: Counter[ContactDetail] = Counter()
    for group in groups:
        layer_counts = Counter(group)
        for detail, count in layer_counts.items():
            if detail not in maximum_counts:
                order.append(detail)
            maximum_counts[detail] = max(maximum_counts[detail], count)
    return tuple(detail for detail in order for _ in range(maximum_counts[detail]))


def _as_web_url(value: str) -> str | None:
    """A whole HTTP(S)/www URL candidate, with no host allow/deny semantics."""
    candidate = value.strip()
    if not candidate or len(candidate) > _MAX_SCAN_CHARS:
        return None
    if candidate.lower().startswith("www."):
        candidate = "https://" + candidate
    try:
        parts = urlsplit(candidate)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        return None
    return candidate


def _embedded_web_urls(text: str) -> tuple[str, ...]:
    """Extract bounded HTTP(S)/www tokens without applying any host policy."""
    lowered = text.lower()
    cursor = 0
    urls: list[str] = []
    while cursor < len(text):
        starts = [lowered.find(prefix, cursor) for prefix in _URL_PREFIXES]
        starts = [start for start in starts if start >= 0]
        if not starts:
            break
        start = min(starts)
        end = start
        while end < len(text) and text[end] not in _URL_TERMINATORS:
            end += 1
        token = text[start:end].rstrip(_URL_TRAILING_PUNCTUATION)
        if token:
            urls.append(token)
        cursor = max(end, start + 1)
    return tuple(urls)


def _prose_scan(text: str, *, token_nesting: int) -> _ScanResult:
    """Scan surrounding prose plus every embedded URL, under one size bound."""
    if len(text) > _MAX_SCAN_CHARS:
        return _ScanResult(budget_exhausted=True)
    tokens = _embedded_web_urls(text)
    surrounding = text
    for token in tokens:
        surrounding = surrounding.replace(token, " " * len(token))
    details = list(_scan_text(surrounding))
    for token in tokens:
        candidate = _as_web_url(token)
        if candidate is None:
            continue
        if token_nesting > _MAX_URL_NESTING:
            return _ScanResult(budget_exhausted=True)
        result = _url_component_scan(candidate, nesting=token_nesting)
        if result is None or result.budget_exhausted:
            return _ScanResult(budget_exhausted=True)
        details.extend(result.details)
    return _ScanResult(details=tuple(details))


def _component_scan(value: str, *, query_component: bool, nesting: int) -> _ScanResult:
    """Scan one component; unfinished decoding or nesting fails closed."""
    if not value:
        return _ScanResult()
    layers, exhausted = _decoded_layers(value, query_component=query_component)
    if exhausted:
        return _ScanResult(budget_exhausted=True)
    groups: list[tuple[ContactDetail, ...]] = []
    for layer in layers:
        result = _prose_scan(layer, token_nesting=nesting + 1)
        if result.budget_exhausted:
            return result
        groups.append(result.details)
    return _ScanResult(details=_maximum_details(tuple(groups)))


def _url_component_scan(url: str, *, nesting: int = 0) -> _ScanResult | None:
    """Shared-scanner hits in bounded decoded non-host web-URL components.

    ``None`` means the value is not a structurally valid HTTP(S) URL. Query names
    and values are decoded separately, then whole nested URLs are treated the
    same way. Hostnames and ports are excluded: admission is domain-neutral.
    """
    candidate = _as_web_url(url)
    if candidate is None:
        return None
    parts = urlsplit(candidate)

    groups: list[tuple[ContactDetail, ...]] = []
    for value in (parts.username or "", parts.password or "", parts.path, parts.fragment):
        result = _component_scan(value, query_component=False, nesting=nesting)
        if result.budget_exhausted:
            return result
        groups.append(result.details)
    for field in parts.query.split("&"):
        name, separator, value = field.partition("=")
        result = _component_scan(name, query_component=True, nesting=nesting)
        if result.budget_exhausted:
            return result
        groups.append(result.details)
        if separator:
            result = _component_scan(value, query_component=True, nesting=nesting)
            if result.budget_exhausted:
                return result
            groups.append(result.details)
    return _ScanResult(details=tuple(detail for group in groups for detail in group))


def _safe_quarantine_url(url: str) -> str | None:
    """``url`` when valid and free of decoded contact material, else ``None``."""
    if len(url) > _MAX_SCAN_CHARS:
        return None
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.username or parts.password:
        return None
    result = _url_component_scan(url)
    if result is None or result.budget_exhausted or result.details:
        return None
    return url


def _budget_hits(value: str, path: str, safe_url: str | None) -> list[_Hit]:
    """Closed, digest-only evidence when bounded content inspection cannot finish."""
    digest = _opaque_digest(value)
    return [
        _Hit(
            rule=rule,
            location=path,
            count=0,
            digest=digest,
            safe_url=safe_url,
            budget_exhausted=True,
        )
        for rule in _ACTIVE_RULES
    ]


def _hits_for_details(
    details: tuple[ContactDetail, ...], path: str, safe_url: str | None
) -> list[_Hit]:
    """Evidence for already-scanned details: one hit per kind at ``path``."""
    by_kind: dict[str, list[ContactDetail]] = {}
    for detail in details:
        by_kind.setdefault(detail.kind, []).append(detail)
    hits: list[_Hit] = []
    for kind, matches in by_kind.items():
        rule = _rule_for(kind)
        if rule is None:  # pragma: no cover - the shared scanner's kinds are closed
            continue
        hits.append(
            _Hit(
                rule=rule,
                location=path,
                count=len(matches),
                digest=_digest_for(tuple(matches)),
                safe_url=safe_url,
            )
        )
    return hits


def _hits_for_url(url: str, path: str) -> list[_Hit]:
    """Evidence for decoded contact material in an actual schema URL field."""
    if len(url) > _MAX_SCAN_CHARS:
        return _budget_hits(url, path, None)
    result = _url_component_scan(url)
    if result is None or result.budget_exhausted:
        return _budget_hits(url, path, None)
    if not result.details:
        return []
    return _hits_for_details(result.details, path, None)


def _chunk_ranges(text: str) -> tuple[tuple[int, int], ...] | None:
    """Bound one value into at most 64 scanner calls, preferring nearby whitespace."""
    if len(text) > _MAX_SCAN_CHARS * _MAX_SCAN_CHUNKS:
        return None
    ranges: list[tuple[int, int]] = []
    start = 0
    while start < len(text):
        hard_end = min(start + _MAX_SCAN_CHARS, len(text))
        end = hard_end
        if hard_end < len(text):
            preferred = max(
                (text.rfind(char, start, hard_end) for char in " \t\r\n"),
                default=-1,
            )
            slots_after_this = _MAX_SCAN_CHUNKS - len(ranges) - 1
            if (
                preferred >= hard_end - _SEAM_SCAN_CHARS
                and len(text) - (preferred + 1) <= slots_after_this * _MAX_SCAN_CHARS
            ):
                end = preferred + 1
        ranges.append((start, end))
        start = end
    return tuple(ranges) if len(ranges) <= _MAX_SCAN_CHUNKS else None


def _spans_for_ranges(
    text: str, ranges: tuple[tuple[int, int], ...]
) -> tuple[tuple[RedactedSpan, ...], bool]:
    """Collect normalized spans and report tokens truncated by every bounded view."""
    found: dict[tuple[QuarantineRule, int, int, str], RedactedSpan] = {}
    partials: list[tuple[int, int]] = []
    scan_ranges = list(ranges)
    for (_, left_end), (right_start, _) in zip(ranges, ranges[1:], strict=False):
        seam_start = max(0, left_end - _SEAM_SCAN_CHARS)
        seam_end = min(len(text), right_start + _SEAM_SCAN_CHARS)
        scan_ranges.append((seam_start, seam_end))
    for start, end in scan_ranges:
        for span in redact_contact_tokens(text[start:end]).spans:
            absolute = RedactedSpan(
                rule=span.rule,
                start=start + span.start,
                end=start + span.end,
                digest=span.digest,
            )
            clipped_left = start > 0 and span.start == 0 and text[start - 1] not in " \t\r\n"
            clipped_right = (
                end < len(text) and span.end == end - start and text[end] not in " \t\r\n"
            )
            if clipped_left or clipped_right:
                partials.append((absolute.start, absolute.end))
                continue
            found[(absolute.rule, absolute.start, absolute.end, absolute.digest)] = absolute
    ordered = sorted(found.values(), key=lambda span: (span.start, -(span.end - span.start)))
    normalized: list[RedactedSpan] = []
    for span in ordered:
        if normalized and span.start < normalized[-1].end:
            prior = normalized[-1]
            if span.rule is not prior.rule:
                return (), True
            longer = max((prior, span), key=lambda row: row.end - row.start)
            normalized[-1] = RedactedSpan(
                rule=prior.rule,
                start=min(prior.start, span.start),
                end=max(prior.end, span.end),
                digest=longer.digest,
            )
        else:
            normalized.append(span)
    unresolved = any(
        not any(span.start <= start and end <= span.end for span in normalized)
        for start, end in partials
    )
    return tuple(normalized), unresolved


def _embedded_url_hits(
    text: str,
    ranges: tuple[tuple[int, int], ...],
    path: str,
    safe_url: str | None,
) -> tuple[list[_Hit], bool]:
    """Inspect embedded URLs without ever passing an over-budget value to a scanner."""
    windows = list(ranges)
    for (_, left_end), (right_start, _) in zip(ranges, ranges[1:], strict=False):
        windows.append(
            (
                max(0, left_end - _SEAM_SCAN_CHARS),
                min(len(text), right_start + _SEAM_SCAN_CHARS),
            )
        )
    hits: list[_Hit] = []
    complete_ranges: list[tuple[int, int]] = []
    partial_ranges: list[tuple[int, int]] = []
    for start, end in windows:
        window = text[start:end]
        search_from = 0
        for token in _embedded_web_urls(window):
            token_start = window.find(token, search_from)
            token_end = token_start + len(token)
            search_from = token_end
            absolute = (start + token_start, start + token_end)
            clipped_left = (
                start > 0 and token_start == 0 and text[start - 1] not in _URL_TERMINATORS
            )
            clipped_right = (
                end < len(text) and token_end == len(window) and text[end] not in _URL_TERMINATORS
            )
            if clipped_left or clipped_right:
                partial_ranges.append(absolute)
                continue
            candidate = _as_web_url(token)
            if candidate is None:
                continue
            complete_ranges.append(absolute)
            result = _url_component_scan(candidate)
            if result is None or result.budget_exhausted:
                return [], True
            hits.extend(_hits_for_details(result.details, path, safe_url))
    unresolved = any(
        not any(full_start <= start and end <= full_end for full_start, full_end in complete_ranges)
        for start, end in partial_ranges
    )
    if unresolved:
        return [], True
    unique = {(hit.rule, hit.location, hit.count, hit.digest, hit.safe_url): hit for hit in hits}
    return list(unique.values()), False


def _span_digest(spans: list[RedactedSpan]) -> str:
    """Aggregate span digests without reconstructing prohibited plaintext."""
    if len(spans) == 1:
        return spans[0].digest
    material = "\n".join(span.digest for span in spans)
    return sha256(material.encode("ascii")).hexdigest()[:16]


def _drop_hits_for_spans(
    spans: tuple[RedactedSpan, ...], path: str, safe_url: str | None
) -> tuple[_Hit, ...]:
    by_rule: dict[QuarantineRule, list[RedactedSpan]] = {}
    for span in spans:
        by_rule.setdefault(span.rule, []).append(span)
    return tuple(
        _Hit(
            rule=rule,
            location=path,
            count=len(rule_spans),
            digest=_span_digest(rule_spans),
            safe_url=safe_url,
        )
        for rule, rule_spans in by_rule.items()
    )


def _admit_text(
    text: str,
    path: str,
    safe_url: str | None,
    policy: AdmissionPolicy,
) -> _TextAdmission:
    """Apply per-rule policy using bounded chunks and seam scans."""
    if not text:
        return _TextAdmission(value=text, useful=False)
    ranges = _chunk_ranges(text)
    if ranges is None:
        return _TextAdmission(value=text, drops=tuple(_budget_hits(text, path, safe_url)))
    spans, incomplete_spans = _spans_for_ranges(text, ranges)
    if incomplete_spans:
        return _TextAdmission(value=text, drops=tuple(_budget_hits(text, path, safe_url)))
    url_hits, incomplete = _embedded_url_hits(text, ranges, path, safe_url)
    if incomplete:
        return _TextAdmission(value=text, drops=tuple(_budget_hits(text, path, safe_url)))
    retained_url_records: tuple[RetrievalRedactionRecord, ...] = ()
    if url_hits:
        if all(policy.disposition_for(hit.rule) is AdmissionDisposition.retain for hit in url_hits):
            retained_url_records = tuple(
                RetrievalRedactionRecord(
                    rule=hit.rule,
                    location=hit.location,
                    count=hit.count,
                    digest=hit.digest,
                    disposition=AdmissionDisposition.retain,
                )
                for hit in url_hits
            )
        else:
            # Encoded contact material inside a URL has no truthful token offset. Never
            # invent a rewritten URL: its owning container follows the closed drop path.
            return _TextAdmission(value=text, drops=tuple(url_hits))
    if not spans:
        return _TextAdmission(
            value=text,
            redactions=retained_url_records,
            useful=bool(text.strip()),
        )

    dispositions = {policy.disposition_for(span.rule) for span in spans}
    non_contact: list[str] = []
    cursor = 0
    for span in spans:
        non_contact.append(text[cursor : span.start])
        cursor = span.end
    non_contact.append(text[cursor:])
    remainder = "".join(non_contact).strip()
    semantic_words = {word.strip(".,;:!?()[]{}-'\"").lower() for word in remainder.split()} - {
        "call",
        "email",
        "phone",
        "contact",
        "at",
        "via",
    }
    useful = (
        bool(semantic_words)
        or bool(retained_url_records)
        or any(policy.disposition_for(span.rule) is AdmissionDisposition.retain for span in spans)
    )
    if AdmissionDisposition.drop_container in dispositions:
        return _TextAdmission(
            value=text,
            drops=_drop_hits_for_spans(spans, path, safe_url),
            useful=False,
        )

    by_rule: dict[QuarantineRule, list[RedactedSpan]] = {}
    for span in spans:
        by_rule.setdefault(span.rule, []).append(span)
    records = tuple(
        RetrievalRedactionRecord(
            rule=rule,
            location=path,
            count=len(rule_spans),
            digest=_span_digest(rule_spans),
            disposition=policy.disposition_for(rule),
        )
        for rule, rule_spans in by_rule.items()
    )
    rewritten: list[str] = []
    cursor = 0
    for span in spans:
        rewritten.append(text[cursor : span.start])
        if policy.disposition_for(span.rule) is AdmissionDisposition.redact_token:
            rewritten.append("[contact detail removed]")
        else:
            rewritten.append(text[span.start : span.end])
        cursor = span.end
    rewritten.append(text[cursor:])
    return _TextAdmission(
        value="".join(rewritten),
        redactions=(*retained_url_records, *records),
        useful=useful,
    )


class ContentAdmissionFilter:
    """The mandatory content-admission boundary (slice G2).

    Satisfies the :class:`~mip_contracts.retrieval.ContentAdmission` protocol:
    ``admit(pre_admission) -> AdmissionDecision``. The detection timestamp is
    injected once at construction — this class never reads a clock — and must
    be timezone-aware.
    """

    def __init__(self, *, now: datetime, policy: AdmissionPolicy | None = None) -> None:
        if now.tzinfo is None:
            raise ValueError("now must be a timezone-aware datetime")
        self._now = now
        self._policy = policy or AdmissionPolicy()

    def admit(self, pre_admission: ProviderRetrievalResult) -> AdmissionDecision:
        """Scan every caller-visible location and return the closed decision."""
        sources, source_redactions, source_evidence = self._admit_sources(pre_admission)
        findings, finding_redactions, finding_evidence = self._admit_findings(pre_admission)
        warnings, warning_redactions, warning_evidence = self._admit_warnings(
            pre_admission.warnings
        )
        structured, structured_redactions, structured_evidence = self._admit_structured_output(
            pre_admission.structured_output
        )
        evidence = source_evidence + finding_evidence + warning_evidence + structured_evidence
        redactions = self._redactions(
            source_redactions + finding_redactions + warning_redactions + structured_redactions
        )

        if not evidence:
            return AdmissionDecision(
                outcome=AdmissionOutcome.admitted,
                admitted=self._admitted(pre_admission, sources, findings, structured, warnings),
                redactions=redactions,
            )

        quarantines = self._quarantines(evidence)
        content_was_present = bool(
            pre_admission.sources or pre_admission.findings or pre_admission.structured_output
        )
        content_remains = bool(sources or findings) or structured is not None
        if content_was_present and not content_remains:
            return AdmissionDecision(
                outcome=AdmissionOutcome.rejected,
                admitted=None,
                quarantines=quarantines,
                redactions=redactions,
            )
        return AdmissionDecision(
            outcome=AdmissionOutcome.quarantined,
            admitted=self._admitted(pre_admission, sources, findings, structured, warnings),
            quarantines=quarantines,
            redactions=redactions,
        )

    # -- per-structure scans -------------------------------------------------

    def _admit_sources(
        self, pre_admission: ProviderRetrievalResult
    ) -> tuple[tuple[RetrievedSource, ...], list[RetrievalRedactionRecord], list[_Hit]]:
        kept: list[RetrievedSource] = []
        redactions: list[RetrievalRedactionRecord] = []
        evidence: list[_Hit] = []
        for index, source in enumerate(pre_admission.sources):
            path = f"sources[{index}]"
            admitted, item_redactions, drops = self._admit_source(source, path)
            redactions.extend(item_redactions)
            evidence.extend(drops)
            if admitted is not None:
                kept.append(admitted)
        return tuple(kept), redactions, evidence

    def _admit_source(
        self, source: RetrievedSource, path: str
    ) -> tuple[RetrievedSource | None, list[RetrievalRedactionRecord], list[_Hit]]:
        safe_url = _safe_quarantine_url(source.url)
        url_hits = _hits_for_url(source.url, f"{path}.url")
        retained_url_records: list[RetrievalRedactionRecord] = []
        if url_hits and all(
            not hit.budget_exhausted
            and self._policy.disposition_for(hit.rule) is AdmissionDisposition.retain
            for hit in url_hits
        ):
            retained_url_records = [
                RetrievalRedactionRecord(
                    rule=hit.rule,
                    location=hit.location,
                    count=hit.count,
                    digest=hit.digest,
                    disposition=AdmissionDisposition.retain,
                )
                for hit in url_hits
            ]
        elif url_hits:
            return None, [], url_hits
        title = _admit_text(source.title, f"{path}.title", safe_url, self._policy)
        if title.drops:
            return None, [], list(title.drops)
        excerpts: list[str] = []
        redactions = list(retained_url_records)
        drops: list[_Hit] = []
        for excerpt_index, excerpt in enumerate(source.excerpts):
            result = _admit_text(
                excerpt,
                f"{path}.excerpts[{excerpt_index}]",
                safe_url,
                self._policy,
            )
            if result.drops:
                drops.extend(result.drops)
                continue
            if result.useful:
                excerpts.append(result.value)
                redactions.extend(result.redactions)
            else:
                drops.extend(self._quarantine_hits_for_redactions(result.redactions))
        if not title.useful and not excerpts and (title.redactions or drops):
            drops.extend(self._quarantine_hits_for_redactions(title.redactions))
            return None, [], drops
        redactions.extend(title.redactions)
        return (
            source.model_copy(update={"title": title.value, "excerpts": tuple(excerpts)}),
            redactions,
            drops,
        )

    def _admit_findings(
        self, pre_admission: ProviderRetrievalResult
    ) -> tuple[tuple[RetrievalFinding, ...], list[RetrievalRedactionRecord], list[_Hit]]:
        kept: list[RetrievalFinding] = []
        redactions: list[RetrievalRedactionRecord] = []
        evidence: list[_Hit] = []
        for index, finding in enumerate(pre_admission.findings):
            path = f"findings[{index}]"
            field_path = _admit_text(finding.field_path, f"{path}.field_path", None, self._policy)
            reasoning = _admit_text(finding.reasoning, f"{path}.reasoning", None, self._policy)
            if field_path.drops or not field_path.useful or reasoning.drops:
                evidence.extend(field_path.drops + reasoning.drops)
                evidence.extend(self._quarantine_hits_for_redactions(field_path.redactions))
                continue
            citations: list[RetrievedSource] = []
            finding_redactions = list(field_path.redactions + reasoning.redactions)
            finding_drops: list[_Hit] = []
            for citation_index, citation in enumerate(finding.citations):
                citation_path = f"{path}.citations[{citation_index}]"
                admitted, citation_redactions, citation_drops = self._admit_source(
                    citation, citation_path
                )
                finding_drops.extend(citation_drops)
                if admitted is not None:
                    citations.append(admitted)
                    finding_redactions.extend(citation_redactions)
            evidence.extend(finding_drops)
            if not reasoning.useful and not citations and reasoning.redactions:
                evidence.extend(self._quarantine_hits_for_redactions(reasoning.redactions))
                continue
            redactions.extend(finding_redactions)
            kept.append(
                finding.model_copy(
                    update={
                        "field_path": field_path.value,
                        "reasoning": reasoning.value,
                        "citations": tuple(citations),
                    }
                )
            )
        return tuple(kept), redactions, evidence

    def _admit_warnings(
        self, warnings: tuple[str, ...]
    ) -> tuple[tuple[str, ...], list[RetrievalRedactionRecord], list[_Hit]]:
        kept: list[str] = []
        redactions: list[RetrievalRedactionRecord] = []
        evidence: list[_Hit] = []
        for index, warning in enumerate(warnings):
            result = _admit_text(warning, f"warnings[{index}]", None, self._policy)
            evidence.extend(result.drops)
            redactions.extend(result.redactions)
            if not result.drops and result.useful:
                kept.append(result.value)
            elif not result.drops:
                evidence.extend(self._quarantine_hits_for_redactions(result.redactions))
                redactions = [row for row in redactions if row not in result.redactions]
        return tuple(kept), redactions, evidence

    def _admit_structured_output(
        self, structured_output: dict[str, Any] | None
    ) -> tuple[dict[str, Any] | None, list[RetrievalRedactionRecord], list[_Hit]]:
        """Redact values in place; drop only an incomplete/invalid top-level section."""
        if structured_output is None:
            return None, [], []
        kept: dict[str, Any] = {}
        redactions: list[RetrievalRedactionRecord] = []
        evidence: list[_Hit] = []
        for key, value in structured_output.items():
            key_text = key if isinstance(key, str) else str(key)
            key_location = self._structured_key_path("structured_output", key_text)
            key_result = _admit_text(key_text, key_location, None, self._policy)
            if key_result.drops:
                evidence.extend(key_result.drops)
                continue
            if key_result.redactions:
                if not self._all_retained(key_result.redactions):
                    evidence.extend(self._quarantine_hits_for_redactions(key_result.redactions))
                    continue
                redactions.extend(key_result.redactions)
            path = (
                key_location
                if key_result.redactions
                else self._structured_value_path("structured_output", key_text)
            )
            admitted, section_redactions, section_drops, valid = self._admit_tree(value, path)
            if not valid:
                evidence.extend(section_drops)
                continue
            kept[key] = admitted
            redactions.extend(section_redactions)
            evidence.extend(section_drops)
        return (kept or None), redactions, evidence

    def _admit_tree(
        self, value: Any, path: str
    ) -> tuple[Any, list[RetrievalRedactionRecord], list[_Hit], bool]:
        if isinstance(value, str):
            result = _admit_text(value, path, None, self._policy)
            text_drops = list(result.drops)
            if not result.useful and not text_drops:
                text_drops.extend(self._quarantine_hits_for_redactions(result.redactions))
            return result.value, list(result.redactions), text_drops, not text_drops
        if isinstance(value, dict):
            kept: dict[Any, Any] = {}
            redactions: list[RetrievalRedactionRecord] = []
            dict_drops: list[_Hit] = []
            for key, item in value.items():
                key_text = key if isinstance(key, str) else str(key)
                key_location = self._structured_key_path(path, key_text)
                key_result = _admit_text(key_text, key_location, None, self._policy)
                if key_result.drops:
                    dict_drops.extend(key_result.drops)
                    return value, [], dict_drops, False
                if key_result.redactions:
                    if not self._all_retained(key_result.redactions):
                        dict_drops.extend(
                            self._quarantine_hits_for_redactions(key_result.redactions)
                        )
                        return value, [], dict_drops, False
                    redactions.extend(key_result.redactions)
                child_path = (
                    key_location
                    if key_result.redactions
                    else self._structured_value_path(path, key_text)
                )
                admitted, child_redactions, child_drops, valid = self._admit_tree(item, child_path)
                dict_drops.extend(child_drops)
                if not valid:
                    return value, [], dict_drops, False
                kept[key] = admitted
                redactions.extend(child_redactions)
            return kept, redactions, dict_drops, True
        if isinstance(value, list):
            kept_list: list[Any] = []
            redactions = []
            list_drops: list[_Hit] = []
            for index, item in enumerate(value):
                admitted, child_redactions, child_drops, valid = self._admit_tree(
                    item, f"{path}[{index}]"
                )
                list_drops.extend(child_drops)
                if not valid:
                    return value, [], list_drops, False
                kept_list.append(admitted)
                redactions.extend(child_redactions)
            return kept_list, redactions, list_drops, True
        return value, [], [], True

    @staticmethod
    def _all_retained(redactions: tuple[RetrievalRedactionRecord, ...]) -> bool:
        """Whether a schema key can remain byte-identical under every matching rule."""
        return all(record.disposition is AdmissionDisposition.retain for record in redactions)

    @staticmethod
    def _structured_key_path(parent: str, key: str) -> str:
        """Identify one provider key in audit metadata without retaining its plaintext."""
        digest = sha256(key.encode("utf-8")).hexdigest()[:16]
        return f"{parent}.key[sha256:{digest}]"

    @staticmethod
    def _structured_value_path(parent: str, key: str) -> str:
        """Keep ordinary schema keys readable in descendant audit paths."""
        return f"{parent}.{key}"

    @staticmethod
    def _quarantine_hits_for_redactions(
        redactions: tuple[RetrievalRedactionRecord, ...],
    ) -> list[_Hit]:
        return [
            _Hit(
                rule=record.rule,
                location=record.location,
                count=record.count,
                digest=record.digest,
                safe_url=None,
            )
            for record in redactions
        ]

    # -- decision assembly ---------------------------------------------------

    def _admitted(
        self,
        pre_admission: ProviderRetrievalResult,
        sources: tuple[RetrievedSource, ...],
        findings: tuple[RetrievalFinding, ...],
        structured_output: dict[str, Any] | None,
        warnings: tuple[str, ...],
    ) -> AdmittedRetrievalResult:
        return AdmittedRetrievalResult(
            sources=sources,
            findings=findings,
            structured_output=structured_output,
            usage=pre_admission.usage,
            duration_ms=pre_admission.duration_ms,
            warnings=warnings,
        )

    def _quarantines(self, evidence: list[_Hit]) -> tuple[RetrievalQuarantineRecord, ...]:
        """Deterministic records: deduped on the full evidence tuple, then sorted."""
        unique: dict[tuple[str, str, str | None, int, str, bool], _Hit] = {}
        for hit in evidence:
            key = (
                hit.rule.value,
                hit.location,
                hit.safe_url,
                hit.count,
                hit.digest,
                hit.budget_exhausted,
            )
            unique.setdefault(key, hit)
        ordered = sorted(unique.values(), key=lambda h: (h.location, h.rule.value, h.digest))
        return tuple(
            RetrievalQuarantineRecord(
                rule=hit.rule,
                location=hit.location,
                source_url=hit.safe_url,
                detail=(
                    f"content scan budget exhausted (scan_incomplete); "
                    f"conservative {hit.rule.value} rule; "
                    f"digest sha256:{hit.digest}"
                    if hit.budget_exhausted
                    else f"prohibited {hit.rule.value} content: {hit.count} hit(s), "
                    f"digest sha256:{hit.digest}"
                ),
                retained=False,
                detected_at=self._now,
            )
            for hit in ordered
        )

    @staticmethod
    def _redactions(
        records: list[RetrievalRedactionRecord],
    ) -> tuple[RetrievalRedactionRecord, ...]:
        unique = {
            (record.location, record.rule.value, record.count, record.digest): record
            for record in records
        }
        return tuple(
            sorted(unique.values(), key=lambda row: (row.location, row.rule.value, row.digest))
        )
