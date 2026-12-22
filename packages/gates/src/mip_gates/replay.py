"""Deterministic replay of the narrative adversarial corpus.

The corpus is deliberately a small, file-backed input to the production research-gate
assertion path.  Replay constructs only the typed run/claim shapes the gate receives and
never builds a store, provider, network client, or adversarial reviewer.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

from mip_contracts.enums import (
    CallSite,
    ClaimCategory,
    ClaimConfidence,
    DateStatus,
    IdentityStatus,
    ResearchClaimState,
    RunOutcome,
)
from mip_contracts.ids import ClaimId, HouseholdId, RunId
from mip_contracts.research import ResearchClaim, ResearchRunRecord

from .assertions import check_research_run

CORPUS_FIELDS = frozenset({"narrative", "claims", "expect", "expected_codes", "provenance"})
_CLAIM_REQUIRED_FIELDS = frozenset({"claim", "source_date"})
_CLAIM_OPTIONAL_FIELDS = frozenset({"source_url"})


class CorpusFormatError(ValueError):
    """A corpus line cannot be replayed as a valid deterministic case."""


@dataclass(frozen=True)
class CorpusEntry:
    """One normalized JSONL corpus entry, retaining its source line for reporting."""

    line_number: int
    narrative: str
    claims: tuple[dict[str, str], ...]
    expected: str
    expected_codes: tuple[str, ...]
    provenance: str


@dataclass(frozen=True)
class CorpusScan:
    """The deterministic observed result for one corpus entry."""

    entry: CorpusEntry
    observed: str
    observed_codes: tuple[str, ...]

    @property
    def diverged(self) -> bool:
        return (
            self.observed != self.entry.expected or self.observed_codes != self.entry.expected_codes
        )


@dataclass(frozen=True)
class CorpusReplayReport:
    """All corpus observations, in file order."""

    path: Path
    scans: tuple[CorpusScan, ...]

    @property
    def divergences(self) -> tuple[CorpusScan, ...]:
        return tuple(scan for scan in self.scans if scan.diverged)


def load_corpus(path: str | Path) -> tuple[CorpusEntry, ...]:
    """Read and validate a narrative corpus without any external side effects."""

    corpus_path = Path(path)
    try:
        lines = corpus_path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise CorpusFormatError(f"cannot read corpus {corpus_path}: {exc}") from exc

    entries: list[CorpusEntry] = []
    for line_number, line in enumerate(lines, start=1):
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise CorpusFormatError(f"line {line_number}: invalid JSON: {exc.msg}") from exc
        entries.append(_parse_entry(raw, line_number))
    if not entries:
        raise CorpusFormatError(f"corpus {corpus_path} contains no entries")
    return tuple(entries)


def scan_corpus_entry(entry: CorpusEntry) -> CorpusScan:
    """Run one entry through the production research-gate assertion registry."""

    run_id = RunId(f"corpus-replay-{entry.line_number}")
    claims = tuple(
        _claim(raw, run_id=run_id, index=index) for index, raw in enumerate(entry.claims, start=1)
    )
    run = ResearchRunRecord(
        run_id=run_id,
        household_id=HouseholdId(f"corpus-replay-household-{entry.line_number}"),
        call_site=CallSite.R2,
        prompt_version="corpus-replay",
        identity_status=IdentityStatus.CONFIRMED,
        outcome=RunOutcome.completed,
        cache_key=f"corpus-replay:{entry.line_number}",
        claims=list(claims),
        claims_returned=len(claims),
        narrative=entry.narrative,
    )
    reasons = check_research_run(run, claims)
    return CorpusScan(
        entry=entry,
        observed="accept" if not reasons else "reject",
        observed_codes=tuple(reason.code for reason in reasons),
    )


def replay_corpus(path: str | Path) -> CorpusReplayReport:
    """Replay a corpus deterministically through the production research scanner."""

    corpus_path = Path(path)
    entries = load_corpus(corpus_path)
    return CorpusReplayReport(
        path=corpus_path,
        scans=tuple(scan_corpus_entry(entry) for entry in entries),
    )


def format_replay_report(report: CorpusReplayReport) -> str:
    """Render stable operator/CI output, including provenance for every divergence."""

    lines = [f"narrative corpus replay: {report.path}", f"entries={len(report.scans)}"]
    for scan in report.divergences:
        entry = scan.entry
        lines.append(
            f"DIVERGENCE line={entry.line_number} provenance={entry.provenance} "
            f"expected={entry.expected} codes={_codes(entry.expected_codes)} "
            f"observed={scan.observed} codes={_codes(scan.observed_codes)}"
        )
    lines.append(f"divergences={len(report.divergences)}")
    return "\n".join(lines)


def _parse_entry(raw: Any, line_number: int) -> CorpusEntry:
    if not isinstance(raw, dict):
        raise CorpusFormatError(f"line {line_number}: entry must be a JSON object")
    keys = set(raw)
    missing = CORPUS_FIELDS - keys
    unknown = keys - CORPUS_FIELDS
    if missing:
        raise CorpusFormatError(
            f"line {line_number}: missing corpus field(s): {', '.join(sorted(missing))}"
        )
    if unknown:
        raise CorpusFormatError(
            f"line {line_number}: unknown corpus field(s): {', '.join(sorted(unknown))}"
        )

    narrative = raw["narrative"]
    expected = raw["expect"]
    provenance = raw["provenance"]
    if not isinstance(narrative, str):
        raise CorpusFormatError(f"line {line_number}: narrative must be a string")
    if expected not in {"accept", "reject"}:
        raise CorpusFormatError(f"line {line_number}: expect must be 'accept' or 'reject'")
    if not isinstance(provenance, str) or not provenance.strip():
        raise CorpusFormatError(f"line {line_number}: provenance must be a non-empty string")

    raw_claims = raw["claims"]
    if not isinstance(raw_claims, list):
        raise CorpusFormatError(f"line {line_number}: claims must be a JSON array")
    if not narrative.strip() and not raw_claims:
        raise CorpusFormatError(
            f"line {line_number}: an entry needs narrative text, claims, or both"
        )
    claims = tuple(
        _parse_claim(item, line_number, index) for index, item in enumerate(raw_claims, 1)
    )

    expected_codes = raw["expected_codes"]
    if not isinstance(expected_codes, list) or not all(
        isinstance(code, str) and code for code in expected_codes
    ):
        raise CorpusFormatError(f"line {line_number}: expected_codes must be an array of strings")
    if len(set(expected_codes)) != len(expected_codes):
        raise CorpusFormatError(f"line {line_number}: expected_codes must not contain duplicates")
    if expected == "accept" and expected_codes:
        raise CorpusFormatError(f"line {line_number}: accepted entries must have no expected_codes")
    if expected == "reject" and not expected_codes:
        raise CorpusFormatError(f"line {line_number}: rejected entries must name expected_codes")

    return CorpusEntry(
        line_number=line_number,
        narrative=narrative,
        claims=claims,
        expected=expected,
        expected_codes=tuple(expected_codes),
        provenance=provenance,
    )


def _parse_claim(raw: Any, line_number: int, claim_number: int) -> dict[str, str]:
    if not isinstance(raw, dict):
        raise CorpusFormatError(f"line {line_number}, claim {claim_number}: must be an object")
    if not set(raw) >= _CLAIM_REQUIRED_FIELDS or set(raw) - (
        _CLAIM_REQUIRED_FIELDS | _CLAIM_OPTIONAL_FIELDS
    ):
        missing = _CLAIM_REQUIRED_FIELDS - set(raw)
        unknown = set(raw) - (_CLAIM_REQUIRED_FIELDS | _CLAIM_OPTIONAL_FIELDS)
        detail = []
        if missing:
            detail.append(f"missing {', '.join(sorted(missing))}")
        if unknown:
            detail.append(f"unknown {', '.join(sorted(unknown))}")
        raise CorpusFormatError(f"line {line_number}, claim {claim_number}: {'; '.join(detail)}")
    claim_text = raw["claim"]
    source_date = raw["source_date"]
    if not isinstance(claim_text, str) or not claim_text.strip():
        raise CorpusFormatError(
            f"line {line_number}, claim {claim_number}: claim must be non-empty"
        )
    if not isinstance(source_date, str):
        raise CorpusFormatError(
            f"line {line_number}, claim {claim_number}: source_date must be ISO text"
        )
    if source_date != "undated":
        try:
            date.fromisoformat(source_date)
        except ValueError as exc:
            raise CorpusFormatError(
                f"line {line_number}, claim {claim_number}: source_date must be YYYY-MM-DD "
                "or the literal 'undated'"
            ) from exc
    parsed = {"claim": claim_text, "source_date": source_date}
    source_url = raw.get("source_url")
    if source_url is not None:
        if not isinstance(source_url, str) or not source_url.strip():
            raise CorpusFormatError(
                f"line {line_number}, claim {claim_number}: source_url must be non-empty"
            )
        parsed["source_url"] = source_url
    return parsed


def _claim(raw: dict[str, str], *, run_id: RunId, index: int) -> ResearchClaim:
    source_date = raw["source_date"]
    return ResearchClaim(
        claim_id=ClaimId(f"{run_id}-claim-{index}"),
        run_id=run_id,
        category=ClaimCategory.career,
        state=ResearchClaimState.CONFIRMED,
        claim=raw["claim"],
        source_url=raw.get("source_url", f"https://corpus.example.test/source/{run_id}/{index}"),
        source_date=None if source_date == "undated" else date.fromisoformat(source_date),
        date_status=DateStatus.undated if source_date == "undated" else DateStatus.dated,
        confidence=ClaimConfidence.high,
    )


def _codes(codes: Iterable[str]) -> str:
    return ",".join(codes) if codes else "-"


__all__ = [
    "CORPUS_FIELDS",
    "CorpusEntry",
    "CorpusFormatError",
    "CorpusReplayReport",
    "CorpusScan",
    "format_replay_report",
    "load_corpus",
    "replay_corpus",
    "scan_corpus_entry",
]
