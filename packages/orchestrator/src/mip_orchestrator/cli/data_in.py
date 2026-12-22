"""CLI data inlet commands: seed, ingest, backfill-addresses, and detect."""

from __future__ import annotations

import argparse
import json
import os
from calendar import monthrange
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.enums import SeedKind
from mip_contracts.errors import ConfigError
from mip_contracts.ingest import DateRange

from ..composition import build, build_foundation
from ..entrypoints import load_entrypoint
from .pipeline import _run_one

# --------------------------------------------------------------------------------------
# bootstrap roster
# --------------------------------------------------------------------------------------


def cmd_roster(args: argparse.Namespace, out: TextIO) -> int:
    """Inspect or materialize the inert, human-reviewed Issue #369 identity manifest."""

    if args.roster_action == "alias-sync":
        manifest_payload = Path(args.manifest).read_bytes()
        review_payload = Path(args.review).read_bytes()
        if not os.getenv("MIP_PG_DSN"):
            raise ConfigError(
                "roster alias sync requires durable MIP_PG_DSN; legacy DSN names are ignored"
            )
        store = load_entrypoint("mip_store:open_store")(os.environ["MIP_PG_DSN"], migrate=False)
        try:
            foundation = build_foundation(config_path=args.config, store=store)
            receipt = load_entrypoint("mip_ingest.bootstrap_roster:sync_roster_aliases")(
                foundation.store,
                manifest_payload,
                review_payload,
                apply=args.apply_aliases,
            )
        finally:
            store.close()
        print(receipt.model_dump_json(indent=2), file=out)
        return 0

    source = Path(args.file)
    payload = source.read_bytes()
    if args.roster_action == "inspect":
        inspection = load_entrypoint("mip_ingest.bootstrap_roster:inspect_roster")(payload)
        print(inspection.model_dump_json(indent=2), file=out)
        return 0

    if args.roster_action == "manifest":
        destination = Path(args.output)
        if destination.exists():
            raise ValueError("roster manifest output already exists")
        manifest = load_entrypoint("mip_ingest.bootstrap_roster:build_manifest")(payload)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
        inspection = load_entrypoint("mip_ingest.bootstrap_roster:inspect_roster")(payload)
        print(
            json.dumps(
                {
                    "households": inspection.household_count,
                    "manifest_checksum": manifest.manifest_checksum,
                    "output": str(destination.resolve()),
                    "profiles": inspection.profile_count,
                    "profiles_requiring_name_review": (inspection.profiles_requiring_name_review),
                    "review_status": manifest.review_status.value,
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    manifest_path = Path(args.manifest)
    manifest_payload = manifest_path.read_bytes()
    if args.roster_action == "verify":
        verification = load_entrypoint("mip_ingest.bootstrap_roster:verify_manifest")(
            payload, manifest_payload
        )
        print(verification.model_dump_json(indent=2), file=out)
        return 0

    if args.roster_action == "name-review":
        destination = Path(args.output)
        if destination.exists():
            raise ValueError("roster name-review output already exists")
        review = load_entrypoint("mip_ingest.bootstrap_roster:build_name_review")(manifest_payload)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(review.model_dump_json(indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "manifest_checksum": review.manifest_checksum,
                    "output": str(destination.resolve()),
                    "pending_name_reviews": len(review.reviews),
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    if args.roster_action == "resolve-names":
        destination = Path(args.output)
        if destination.exists():
            raise ValueError("name-reviewed roster manifest output already exists")
        review_payload = Path(args.review).read_bytes()
        resolved = load_entrypoint("mip_ingest.bootstrap_roster:resolve_name_review")(
            payload,
            manifest_payload,
            review_payload,
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(resolved.model_dump_json(indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "manifest_checksum": resolved.manifest_checksum,
                    "name_reviews_resolved": sum(
                        bool(profile.display_name_decision_ref)
                        for row in resolved.households
                        for profile in row.profiles
                    ),
                    "output": str(destination.resolve()),
                    "review_status": resolved.review_status.value,
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    if args.roster_action == "approve":
        inspection = load_entrypoint("mip_ingest.bootstrap_roster:inspect_roster")(payload)
        expected = f"approve {inspection.profile_count} profiles"
        if args.confirm != expected:
            raise ValueError(f"roster approval requires --confirm {expected!r}")
        try:
            effective_date = date.fromisoformat(args.effective_date)
        except ValueError as exc:
            raise ValueError("--effective-date must be YYYY-MM-DD") from exc
        approved = load_entrypoint("mip_ingest.bootstrap_roster:approve_manifest")(
            payload,
            manifest_payload,
            reviewed_by=args.operator,
            decision_ref=args.decision_ref,
            source_effective_date=effective_date,
        )
        destination = Path(args.output)
        if destination.exists():
            raise ValueError("approved roster manifest output already exists")
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(approved.model_dump_json(indent=2) + "\n", encoding="utf-8")
        print(
            json.dumps(
                {
                    "manifest_checksum": approved.manifest_checksum,
                    "output": str(destination.resolve()),
                    "profiles": inspection.profile_count,
                    "review_status": approved.review_status.value,
                    "source_effective_date": effective_date.isoformat(),
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    manifest = load_entrypoint("mip_ingest.bootstrap_roster:load_manifest")(manifest_payload)
    profile_count = sum(len(row.profiles) for row in manifest.households)
    if args.roster_action == "reconcile":
        if not os.getenv("MIP_PG_DSN"):
            raise ConfigError(
                "roster reconciliation requires durable MIP_PG_DSN; legacy DSN names are ignored"
            )
        destination = Path(args.output)
        if destination.exists():
            raise ValueError("roster reconciliation output already exists")
        foundation = build_foundation(config_path=args.config)
        reconciliation = load_entrypoint("mip_ingest.bootstrap_roster:build_reconciliation")(
            foundation.store,
            manifest_payload,
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(
            reconciliation.model_dump_json(indent=2) + "\n",
            encoding="utf-8",
        )
        print(
            json.dumps(
                {
                    "manifest_checksum": manifest.manifest_checksum,
                    "output": str(destination.resolve()),
                    "overlap_count": len(reconciliation.overlaps),
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    if args.roster_action == "resolve":
        if not os.getenv("MIP_PG_DSN"):
            raise ConfigError(
                "roster resolution requires durable MIP_PG_DSN; legacy DSN names are ignored"
            )
        destination = Path(args.output)
        if destination.exists():
            raise ValueError("reconciled roster manifest output already exists")
        reconciliation_payload = Path(args.reconciliation).read_bytes()
        foundation = build_foundation(config_path=args.config)
        resolved = load_entrypoint("mip_ingest.bootstrap_roster:resolve_reconciliation")(
            foundation.store,
            payload,
            manifest_payload,
            reconciliation_payload,
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(resolved.model_dump_json(indent=2) + "\n", encoding="utf-8")
        bound_households = sum(
            row.household_binding.value == "existing" for row in resolved.households
        )
        bound_people = sum(
            profile.person_binding.value == "existing"
            for row in resolved.households
            for profile in row.profiles
        )
        print(
            json.dumps(
                {
                    "households_bound_existing": bound_households,
                    "manifest_checksum": resolved.manifest_checksum,
                    "output": str(destination.resolve()),
                    "people_bound_existing": bound_people,
                    "review_status": resolved.review_status.value,
                },
                sort_keys=True,
            ),
            file=out,
        )
        return 0

    expected = f"import {len(manifest.households)} households / {profile_count} profiles"
    if args.confirm != expected:
        raise ValueError(f"roster apply requires --confirm {expected!r}")
    if not os.getenv("MIP_PG_DSN"):
        raise ConfigError("roster apply requires durable MIP_PG_DSN; legacy DSN names are ignored")
    receipt_path = Path(args.receipt)
    if receipt_path.exists():
        raise ValueError("roster import receipt output already exists")
    foundation = build_foundation(config_path=args.config)
    posture = foundation.store.first_party_principal_posture()
    if not posture.runtime_authority_allowed or posture.first_party_authority_allowed:
        raise ConfigError(
            "roster apply requires a least-privilege runtime principal: operator authority "
            "without superuser or first_party_writer authority"
        )
    assert manifest.reviewed_at is not None
    vault_path = foundation.vault().store_file(
        source, source_id=manifest.source_id, at=manifest.reviewed_at
    )
    receipt = load_entrypoint("mip_ingest.bootstrap_roster:apply_manifest")(
        foundation.store,
        payload,
        manifest_payload,
        vault_path=vault_path,
    )
    receipt_path.parent.mkdir(parents=True, exist_ok=True)
    receipt_path.write_text(receipt.model_dump_json(indent=2) + "\n", encoding="utf-8")
    print(receipt.model_dump_json(indent=2), file=out)
    return 0


# --------------------------------------------------------------------------------------
# seed
# --------------------------------------------------------------------------------------


def cmd_seed(args: argparse.Namespace, out: TextIO) -> int:
    composition = build(config_path=args.config, log=None)
    adapter = composition.seed_adapter(
        paths=[Path(p) for p in args.files],
        vault=composition.vault(),
        # `--kind member` overrides the file, so one exemplar file can be re-seeded as a
        # candidate (and vice versa) without editing it.
        kind=SeedKind(args.kind) if args.kind else None,
    )
    fire = composition.queue_writer()
    fired: list[Any] = []

    def on_candidate(candidate: Any) -> None:
        fired.append(
            fire(
                composition.store,
                candidate.household,
                person=candidate.person,
                fired_at=candidate.fired_at,
                strength=candidate.strength,
            )
        )

    run = adapter.seed_into(composition.store, on_candidate=on_candidate)

    for receipt in run.receipts:
        verb = "seeded" if receipt.created else "re-seeded (superseded, not overwritten)"
        print(f"{verb}  {receipt.household}  {receipt.label}", file=out)
        print(f"  vault        {receipt.vault_path}", file=out)
        print(f"  match key    {receipt.match_key_used}", file=out)
        print(f"  facts        {len(receipt.facts_written)} (source_kind=operator_seed)", file=out)
        print(
            f"  slots        {receipt.slots_initialized} initialised UNKNOWN; "
            f"{len(receipt.slots_resolved)} resolved by operator assertion",
            file=out,
        )
        for slot in receipt.slots_resolved:
            print(f"               · {slot}", file=out)
        if receipt.kind is SeedKind.member:
            print("  queue        none — an exemplar member is not a candidate", file=out)
        elif receipt.candidate is not None:
            print(f"  queue        fired: {receipt.candidate.surfaced_by}", file=out)

    if args.run:
        for receipt in run.receipts:
            if receipt.kind is SeedKind.candidate:
                print("", file=out)
                _run_one(composition, receipt.household, out, restart=False)
    return 0


# --------------------------------------------------------------------------------------
# ingest
# --------------------------------------------------------------------------------------

PARCEL_BATCH_SIZE = load_entrypoint("mip_ingest.feeds.parcel:PARCEL_BATCH_SIZE")


def cmd_ingest(args: argparse.Namespace, out: TextIO) -> int:
    """Run one explicitly requested area pull; cadence belongs to ``mip nightly`` (4.7)."""
    roll = args.source == "parcels-roll"
    if roll and not args.vault_only:
        print("mip ingest: parcels-roll requires --vault-only", file=out)
        return 2
    # No database initialization (or migrations) is needed for a raw roll capture.
    composition = (
        build_foundation(config_path=args.config, store=object())
        if roll
        else build_foundation(config_path=args.config)
    )
    try:
        window = _ingest_window(args.window, composition.config.territorial.window_days)
    except ValueError as exc:
        print(f"mip ingest: {exc}", file=out)
        return 2

    if getattr(args, "with_parcels", False) and not args.vault_only:
        print("mip ingest: --with-parcels requires --vault-only", file=out)
        return 2

    territorial = composition.config.territorial
    if roll:
        towns = set(territorial.catchment_municipalities)
        if "Brackett" in towns:
            towns.add("Brackett, Village")
        names = ",".join("'" + town.replace("'", "''") + "'" for town in sorted(towns))
        parcel_cls = load_entrypoint(composition.runtime.parcel_feed)
        parcels = parcel_cls(
            vault=composition.vault(),
            where=f"COUNTY_NAME = 'Larkspur' AND MUNI_NAME IN ({names})",
        )
        count = sum(page.row_count for page in parcels.pull_pages(window))
        print(
            f"ingest parcels-roll (vault-only): {count} rows captured; database writes 0", file=out
        )
        return 0

    if args.min_consideration is not None:
        if not args.vault_only:
            # The configured floor is operator policy for what qualifies as a find. A pull
            # that writes households must obey it, or the policy is whatever the last
            # command line happened to say. Widening is allowed only for capture.
            print(
                "mip ingest: --min-consideration requires --vault-only; the configured "
                "floor governs anything that writes canonical rows",
                file=out,
            )
            return 2
        # A one-pull override, never a config edit.
        territorial = territorial.model_copy(
            update={"min_consideration_usd": args.min_consideration}
        )

    vault = composition.vault()
    deed_cls = load_entrypoint(composition.runtime.deed_feed)
    parcel_cls = load_entrypoint(composition.runtime.parcel_feed)
    ingest_cls = load_entrypoint(composition.runtime.territorial_ingest)
    deeds = deed_cls(vault=vault, config=territorial)

    if args.vault_only:
        # Capture without interpreting. The source's ten-year window is rolling, so raw
        # history is perishable in a way canonical rows are not: this lands the encrypted
        # artifact now and leaves every threshold and identity decision to a later pass
        # that reprocesses from vault. No household, person, fact or deed row is written,
        # so a deliberately wide capture cannot flood the candidate pipeline.
        batch = deeds.pull(window)
        if getattr(args, "with_parcels", False):
            refs = sorted(
                {
                    str(row.get("printKey") or "").strip()
                    for row in batch.payload
                    if territorial.municipality_for(str(row.get("swisCd") or "").strip())
                    and str(row.get("printKey") or "").strip()
                }
            )
            # Bounded queries avoid URL/result limits. These are raw captures only.
            for start in range(0, len(refs), PARCEL_BATCH_SIZE):
                parcel_cls(vault=vault, parcel_refs=refs[start : start + PARCEL_BATCH_SIZE]).pull(
                    window
                )
            print(f"  parcel references captured {len(refs)}", file=out)
        print(f"ingest deeds  {window.start}..{window.end}  (vault-only)", file=out)
        print(f"  source rows       {batch.row_count}", file=out)
        print(f"  min consideration {territorial.min_consideration_usd}", file=out)
        print(f"  vault             {batch.vault_path}", file=out)
        print("  canonical writes  0 (capture only; reprocess from vault when needed)", file=out)
        return 0

    pipeline = ingest_cls(
        deeds=deeds,
        parcel_factory=lambda refs: parcel_cls(vault=vault, parcel_refs=refs),
        config=territorial,
    )
    report = pipeline.run(composition.store, window)
    print(f"ingest deeds  {window.start}..{window.end}", file=out)
    print(f"  rows             {report.rows}", file=out)
    print(f"  entity-grantees  {report.entity_grantees}", file=out)
    print(f"  ignored          {report.ignored}", file=out)
    for field, rate in sorted(report.fill_rates.items()):
        print(f"  fill {field:<15} {rate:.1%}", file=out)
    return 0


def _ingest_window(value: str | None, window_days: int) -> DateRange:
    today = datetime.now(tz=UTC).date()
    if value is None:
        return DateRange(start=today - timedelta(days=window_days - 1), end=today)
    try:
        parsed = date.fromisoformat(f"{value}-01")
    except ValueError as exc:
        raise ValueError("--window must be YYYY-MM") from exc
    return DateRange(
        start=parsed,
        end=date(parsed.year, parsed.month, monthrange(parsed.year, parsed.month)[1]),
    )


# --------------------------------------------------------------------------------------
# backfill-addresses
# --------------------------------------------------------------------------------------


def cmd_backfill_addresses(args: argparse.Namespace, out: TextIO) -> int:
    """One-off operator backfill of the street addresses on existing deed rows (ADR-0029).

    Rows ingested before migration 0011 carry no ``property_address``; the raw SalesWeb
    payload is still in the vault, so this re-parses it. Built on the same foundation as
    ``mip ingest`` — no LLM, no gates — and, like it, the parcel roll comes from the
    config-named feed so a fixture can stand in for the network.
    """
    composition = build_foundation(config_path=args.config)
    vault = composition.vault()
    parcel_cls = load_entrypoint(composition.runtime.parcel_feed)
    backfill = load_entrypoint("mip_ingest.feeds.territorial:backfill_addresses")

    report = backfill(
        composition.store,
        vault,
        parcel_factory=(
            (lambda refs: parcel_cls(vault=vault, parcel_refs=refs)) if args.with_parcels else None
        ),
        dry_run=args.dry_run,
    )
    mode = "  (dry-run)" if args.dry_run else ""
    print(f"backfill addresses{mode}", file=out)
    print(f"  rows             {report.rows}", file=out)
    print(f"  filled           {report.filled}", file=out)
    print(f"  already-filled   {report.already_filled}", file=out)
    print(f"  unmatched        {report.unmatched}", file=out)
    print(f"  tombstoned       {report.tombstoned}", file=out)
    print(f"  no-address       {report.no_address}", file=out)
    print(f"  parcels-pulled   {report.parcels_pulled}", file=out)
    if args.dry_run:
        print("  canonical writes 0 (dry-run; rerun without --dry-run to fill)", file=out)
    return 0


# --------------------------------------------------------------------------------------
# detect
# --------------------------------------------------------------------------------------


def cmd_detect(args: argparse.Namespace, out: TextIO) -> int:
    """Run configured entry detectors once and submit their events to the durable queue."""
    composition = build(config_path=args.config)
    try:
        since = datetime.fromisoformat(args.since.replace("Z", "+00:00"))
    except ValueError:
        print("mip detect: --since must be an ISO-8601 date or timestamp", file=out)
        return 2
    if since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    events = composition.detect_entries(since)
    for event in events:
        composition.store.fire(event)
    # ASSUMPTION(Phase 4.2): cadence is specified in 4.7 but its smallest independently
    # restartable detector boundary is not named. Expose it as `mip detect` so queue
    # idempotency can be proved across real processes and nightly can reuse the same seam.
    print(f"detect since {since.isoformat()}", file=out)
    print(f"  events submitted  {len(events)}", file=out)
    return 0


# --------------------------------------------------------------------------------------
