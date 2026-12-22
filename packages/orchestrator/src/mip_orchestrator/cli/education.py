"""``mip education-coverage`` / ``mip education inventory`` — issues #320 and #261 S1.

``education-coverage`` measures a **finished cohort's** route-bound outcome and is
reproducible: the same cohort, read from the same store, renders the same document. #256's
§5.2 deliverable was a pure function over rows nothing built; this is what builds them.

``education inventory`` (issue #261 S1) is a plainer, broader question: walk the roster —
or the named households — and count what education evidence is already recorded, with no
exclusion and no route requirement. It is the read-only precursor #261's go/no-go reads
before the live gap-filling run (#261 S3, explicitly not a closure blocker for this slice).

Both are read-only and buy nothing. Both open the foundation rather than the full
composition, so there is no ``llm``, no ``gates`` and no ``runner`` to reach by accident — a
report that could research a household to fill a gap in its own denominator would stop
being a measurement.
"""

from __future__ import annotations

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO, cast

from mip_contracts.education_projection import KNOWN_SEARCH_BACKENDS, UNKNOWN_SEARCH_BACKEND
from mip_contracts.ids import HouseholdId

from ..composition import build_foundation
from ..education_coverage import (
    EducationCoverageStore,
    build_education_coverage_report,
    coverage_report_with_stored_evidence,
)
from ..education_gaps import education_gap_candidates, gap_plan_json
from ..education_inventory import (
    MemberEducationInventoryStore,
    inventory_markdown,
    inventory_member_education,
    refuse_live_dsn_in_environment,
)
from ..entrypoints import load_entrypoint


def _households(args: argparse.Namespace) -> list[HouseholdId]:
    """The cohort, in the order the operator named it, with duplicates refused.

    Refused rather than folded: a household named twice would double every count it
    contributes, and silently collapsing the repeat would hide an operator's slip in the one
    place — the cohort list — where a slip changes the number.
    """
    named = [value.strip() for value in args.household if value.strip()]
    if not named:
        raise ValueError("a coverage measurement names the households it measured")
    seen: set[str] = set()
    for value in named:
        if value in seen:
            raise ValueError(
                f"household {value!r} is named twice in this cohort; a repeat would double "
                "every count it contributes"
            )
        seen.add(value)
    return [HouseholdId(value) for value in named]


def cmd_education_coverage(args: argparse.Namespace, out: TextIO) -> int:
    """Measure one cohort's education coverage and render the §5.2 report.

    Exit codes carry meaning an operator can act on: ``0`` measured every live profiled
    adult, ``3`` measured some of them and named the rest, and ``2`` measured none. A cohort
    that measured nobody still renders its report — a document that says *0 of 16, and here
    is why each one is missing* is the honest output, and suppressing it would leave the
    reason on a terminal rather than in a file.
    """
    households = _households(args)
    store: Any | None = None
    if args.dsn:
        refuse_live_dsn_in_environment()
        store = load_entrypoint("mip_store:open_store")(args.dsn, migrate=False)
    foundation = build_foundation(config_path=args.config, store=store)
    try:
        report = build_education_coverage_report(
            cast(EducationCoverageStore, foundation.store),
            households,
            cohort_label=args.cohort_label,
        )
    finally:
        close = getattr(foundation.store, "close", None)
        if close is not None:
            close()

    document = coverage_report_with_stored_evidence(
        report,
        config=foundation.config,
        llm_config=foundation.components.get("llm"),
    )
    if args.output:
        path = Path(args.output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(document, encoding="utf-8")
        print(f"education coverage → {path}", file=out)
        json_path = path.with_suffix(".json")
        json_path.write_bytes(report.to_json_bytes())
        print(f"education coverage → {json_path}", file=out)
    else:
        print(document, file=out)

    print(
        f"  measured     {len(report.route_coverage.outcomes)} of "
        f"{report.route_coverage.profiles_considered} live "
        f"profiled adults across {len(households)} households",
        file=out,
    )
    unknown_profiles = report.route_coverage.coverage.profiles_by_backend.get(
        UNKNOWN_SEARCH_BACKEND, 0
    )
    unrecognised_profiles = sum(
        count
        for backend, count in report.route_coverage.coverage.profiles_by_backend.items()
        if backend != UNKNOWN_SEARCH_BACKEND and backend not in KNOWN_SEARCH_BACKENDS
    )
    if unknown_profiles:
        print(
            f"  backend unknown       {unknown_profiles} profile"
            f"{'s' if unknown_profiles != 1 else ''} (snapshot metadata missing)",
            file=out,
        )
    if unrecognised_profiles:
        print(
            f"  backend unrecognised  {unrecognised_profiles} profile"
            f"{'s' if unrecognised_profiles != 1 else ''} (raw labels retained)",
            file=out,
        )
    for row in report.route_coverage.excluded:
        print(f"  not measured {row.display_name} ({row.household_id}) — {row.reason}", file=out)
    if not report.route_coverage.outcomes:
        return 2
    return 3 if report.route_coverage.excluded else 0


def cmd_education_inventory(args: argparse.Namespace, out: TextIO) -> int:
    """Inventory what education evidence already exists on the roster (issue #261 S1).

    Read-only: it never researches, enriches, or writes to the store — that is #261 S3, a
    separate slice and explicitly not a closure blocker for this one. Refuses to start
    while a live-database environment variable is exported (AGENT-PROTOCOL §4); a DSN for
    this command belongs inline on ``--dsn``, never in the shell that runs it.
    """
    refuse_live_dsn_in_environment()
    store: Any | None = None
    if args.dsn:
        store = load_entrypoint("mip_store:open_store")(args.dsn, migrate=False)
    foundation = build_foundation(config_path=args.config, store=store)
    try:
        households = [HouseholdId(value) for value in args.household] if args.household else None
        inventory = inventory_member_education(
            cast(MemberEducationInventoryStore, foundation.store),
            households=households,
            as_of=datetime.now(UTC),
            cohort_label=args.cohort_label,
        )
    finally:
        close = getattr(foundation.store, "close", None)
        if close is not None:
            close()

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    stamp = inventory.as_of.date().isoformat()
    json_path = output_dir / f"inventory-{stamp}.json"
    md_path = output_dir / f"inventory-{stamp}.md"
    json_path.write_bytes(inventory.to_json_bytes())
    md_path.write_text(
        inventory_markdown(
            inventory, configured_prompt_version=foundation.config.research.prompt_version
        ),
        encoding="utf-8",
    )

    print(f"education inventory → {md_path}", file=out)
    print(f"education inventory → {json_path}", file=out)
    print(f"  inventoried  {inventory.profiles_considered} live profiled adults", file=out)
    print(f"  with payload {inventory.payload_profile_count}", file=out)
    print(f"  with R2 snapshot {inventory.snapshot_count}", file=out)
    return 0


def cmd_education_gaps(args: argparse.Namespace, out: TextIO) -> int:
    """Render the pure #261 S2 gap plan; this command does not seal or run a batch."""
    refuse_live_dsn_in_environment()
    store: Any | None = None
    if args.dsn:
        store = load_entrypoint("mip_store:open_store")(args.dsn, migrate=False)
    foundation = build_foundation(config_path=args.config, store=store)
    now = datetime.now(UTC)
    try:
        households = [HouseholdId(value) for value in args.household] if args.household else None
        inventory = inventory_member_education(
            cast(MemberEducationInventoryStore, foundation.store),
            households=households,
            as_of=now,
            cohort_label=args.cohort_label,
        )
        available_versions = load_entrypoint("mip_research.prompts:AVAILABLE_PROMPT_VERSIONS")
        first_payload = tuple(available_versions).index("12-v2.4")
        candidates = education_gap_candidates(
            inventory,
            payload_prompt_versions=tuple(available_versions)[first_payload:],
            refresh_days=args.refresh_days,
            as_of=now,
        )
    finally:
        close = getattr(foundation.store, "close", None)
        if close is not None:
            close()

    output_dir = Path(args.output)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"gap-plan-{now.date().isoformat()}.json"
    path.write_text(
        json.dumps(gap_plan_json(candidates, as_of=now), indent=2, sort_keys=True) + "\n"
    )
    print(f"education gaps → {path}", file=out)
    print(f"  candidates  {len(candidates)}", file=out)
    return 0


def add_education_parser(sub: argparse._SubParsersAction) -> None:
    parser = sub.add_parser(
        "education-coverage",
        help="measure a finished cohort's education coverage and render the #256 §5.2 report",
    )
    parser.add_argument(
        "household",
        nargs="+",
        help="the household ids in the cohort; every live profiled adult of each is measured",
    )
    parser.add_argument(
        "--cohort-label",
        required=True,
        help=(
            "what this cohort is, in the report's own title — a number with no cohort cannot "
            "be told apart from any other"
        ),
    )
    parser.add_argument(
        "--output",
        help="write the report here instead of to stdout (e.g. out/education-coverage.md)",
    )
    parser.add_argument(
        "--dsn",
        help=(
            "Postgres DSN to read with migrations disabled, supplied inline on this command — "
            "never export MIP_PG_DSN/MIP_DATABASE_URL/DATABASE_URL into the shell "
            "(AGENT-PROTOCOL §4)"
        ),
    )
    parser.set_defaults(func=cmd_education_coverage)

    # Beside education-coverage: `mip education inventory` (issue #261 S1). A separate
    # top-level group rather than a flag on education-coverage, because the two answer
    # different questions — a finished cohort's route-bound outcome versus the whole
    # roster's currently-recorded evidence, with no exclusion and no route requirement.
    education = sub.add_parser("education", help="member education evidence inventory (#261)")
    education_sub = education.add_subparsers(dest="education_command", required=True)
    inventory = education_sub.add_parser(
        "inventory",
        help=(
            "read-only inventory of what education evidence is already recorded on the "
            "roster — never researches, enriches, or writes (#261 S1)"
        ),
    )
    inventory.add_argument(
        "household",
        nargs="*",
        help="restrict to these household ids; omit to inventory every household on the roster",
    )
    inventory.add_argument(
        "--cohort-label",
        default="whole roster",
        help="what this cohort is, in the report's own title",
    )
    inventory.add_argument(
        "--dsn",
        help=(
            "Postgres DSN to read, supplied inline on this command — never export "
            "MIP_PG_DSN/MIP_DATABASE_URL/DATABASE_URL into the shell (AGENT-PROTOCOL §4)"
        ),
    )
    inventory.add_argument(
        "--output",
        required=True,
        help="directory to write inventory-<date>.md and inventory-<date>.json into",
    )
    inventory.set_defaults(func=cmd_education_inventory)

    gaps = education_sub.add_parser(
        "gaps", help="write the pure, bounded education gap candidate plan (#261 S2)"
    )
    gaps.add_argument("household", nargs="*", help="restrict to these household ids")
    gaps.add_argument("--cohort-label", default="whole roster")
    gaps.add_argument("--refresh-days", type=int, default=180)
    gaps.add_argument("--dsn", help="Postgres DSN supplied inline on this command")
    gaps.add_argument("--output", required=True, help="directory for gap-plan-<date>.json")
    gaps.set_defaults(func=cmd_education_gaps)


__all__ = [
    "add_education_parser",
    "cmd_education_coverage",
    "cmd_education_inventory",
    "cmd_education_gaps",
]
