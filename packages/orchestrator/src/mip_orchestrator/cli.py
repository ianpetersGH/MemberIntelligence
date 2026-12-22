"""The mip command-line entry point, assembled from command-domain modules."""

from __future__ import annotations

import argparse
import hashlib
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.enums import DialName, Disposition, IdentitySourceKind, SeedKind
from mip_contracts.errors import MipError, NotInMVP
from mip_contracts.identity import SourceRecordRef
from mip_contracts.ids import HouseholdId, PersonId

# Keep mip_orchestrator.cli as the historical module path while allowing the moved
# command modules to be imported as mip_orchestrator.cli.<domain>.
__path__ = [str(Path(__file__).with_name("cli"))]

from .cli.activation import add_activation_parsers
from .cli.affiliation import add_affiliation_parser
from .cli.backtest import add_backtest_parsers
from .cli.bootstrap_research import add_bootstrap_research_parser
from .cli.cadence import (
    cmd_evaluation_worker,
    cmd_fastlane,
    cmd_nightly,
    cmd_retention,
    cmd_weekly,
)
from .cli.data_in import cmd_backfill_addresses, cmd_detect, cmd_ingest, cmd_roster, cmd_seed
from .cli.education import add_education_parser
from .cli.identity_linking import add_identity_linking_parser, cmd_identity_name_report
from .cli.model import add_learning_parsers
from .cli.monitor import add_monitor_parser
from .cli.operational import add_operational_parsers
from .cli.operator import (
    cmd_bench,
    cmd_correct,
    cmd_delivery_reconcile,
    cmd_delivery_resolve,
    cmd_delivery_smtp_drill,
    cmd_delivery_test_send,
    cmd_dial,
    cmd_gates_replay,
    cmd_rejections,
    cmd_remap,
    cmd_rereview,
    cmd_review_acceptance,
    cmd_vault,
)
from .cli.outcomes import add_outcomes_parser
from .cli.pipeline import (
    cmd_digest,
    cmd_dossier,
    cmd_feed_certification_status,
    cmd_run,
    cmd_status,
    cmd_watch_precision,
)
from .cli.reprocess import add_reprocess_parser
from .cli.resume import add_resume_parser
from .cli.retrieval import add_retrieval_parser
from .cli.source_chassis import add_source_chassis_parsers
from .composition import build
from .config_io import use_llm_cost_profile, use_llm_execution
from .identity_dry_run import (
    PREVIEW_IS_NOT_A_RESERVATION,
    UNREADABLE_STORE_REFUSAL,
    ReadOnlyRepairView,
    preview_merge,
    preview_split,
    print_identity_repair_preview,
)

PROG = "mip"


def _print_identity_holds(store: Any, out: TextIO) -> None:
    """Print open identity holds in stable order with their conflict evidence."""
    holds = sorted(store.open_identity_holds(), key=lambda hold: hold.hold_id)
    if holds:
        print(f"identity holds  {len(holds)} open", file=out)
        for hold in holds:
            fields = ", ".join(
                f"{field}={left or '∅'}→{right or '∅'}"
                for field, (left, right) in sorted(hold.conflicting_fields.items())
            )
            print(
                f"  {hold.hold_id}  {hold.existing_person_id}↔{hold.incoming_person_id}"
                f"  conflicts: {fields or 'none recorded'}",
                file=out,
            )
        return
    print("identity holds  0 open", file=out)


def _resolve_split_request(
    source_refs: Sequence[SourceRecordRef],
    args: argparse.Namespace,
    person: PersonId,
    out: TextIO,
) -> tuple[list[SourceRecordRef], HouseholdId, PersonId] | None:
    """Validate ``--source`` and derive the split's destination, or explain and refuse.

    Shared verbatim by the locked plan/apply path and by ``--dry-run`` so that a preview
    refuses exactly the arguments an apply refuses, with the same words: a preview that
    accepted a source the apply rejects would be describing a repair that cannot run.
    """

    available = {f"{ref.source_kind.value}:{ref.upstream_id}": ref for ref in source_refs}
    refs: list[SourceRecordRef] = []
    for raw in args.source:
        try:
            kind, _upstream_id = raw.split(":", 1)
            IdentitySourceKind(kind)
        except ValueError:
            print(
                f"mip identity split: --source must be kind:upstream_id, got {raw!r}",
                file=out,
            )
            return None
        ref = available.get(raw)
        if ref is None:
            print(f"mip identity split: source {raw!r} is not attached to {person}", file=out)
            return None
        refs.append(ref)
    digest = hashlib.sha256("|".join(sorted(args.source)).encode()).hexdigest()[:12]
    household = HouseholdId(args.household or f"{person}-split-{digest}")
    new_person = PersonId(args.new_person or f"{person}-split-{digest}")
    return refs, household, new_person


def _cmd_identity_dry_run(
    store: Any, args: argparse.Namespace, out: TextIO, *, reason: str, operator: str
) -> int:
    """The read-only preview (ADR-0024 §4, issue #295 slice 6).

    Separate from the locked plan below on purpose.  ``store.repair_merge(apply=False)``
    *is* a plan, but it runs inside the ``SERIALIZABLE`` repair transaction and takes every
    lock the apply takes — the store's own comment explains why the plan and the apply must
    share one transaction.  Slice 6 is specified as opening no write transaction at all, so
    it is necessarily the weaker artifact: a preview, not a reservation.  The store never
    reaches this function; only :class:`ReadOnlyRepairView` does, and it carries six reads
    and no writer.
    """

    view = ReadOnlyRepairView.of(store)
    if view is None:
        missing = ", ".join(ReadOnlyRepairView.missing_reads(store))
        print(f"identity {args.identity_action}  DRY RUN (read-only preview)", file=out)
        print(f"  refused      {UNREADABLE_STORE_REFUSAL} (missing: {missing})", file=out)
        print(f"  {PREVIEW_IS_NOT_A_RESERVATION}", file=out)
        return 2
    disposition_ref = (getattr(args, "disposition_ref", None) or "").strip() or None
    if args.identity_action == "merge":
        preview = preview_merge(
            view,
            PersonId(args.person_a),
            PersonId(args.person_b),
            reason=reason,
            operator=operator,
            disposition_ref=disposition_ref,
        )
    else:
        person = PersonId(args.person)
        resolved = _resolve_split_request(view.source_refs_for(person), args, person, out)
        if resolved is None:
            return 2
        _refs, household, new_person = resolved
        preview = preview_split(
            view,
            person,
            new_person_id=new_person,
            new_household_id=household,
            selected_source_refs=tuple(args.source),
            reason=reason,
            operator=operator,
            disposition_ref=disposition_ref,
        )
    return print_identity_repair_preview(preview, out)


def cmd_identity(args: argparse.Namespace, out: TextIO) -> int:
    """Inspect or apply an explicit, source-traceable identity repair."""
    composition = build(config_path=args.config)
    store = composition.store
    if args.identity_action == "holds":
        _print_identity_holds(store, out)
        return 0
    reason, operator = args.reason.strip(), args.operator.strip()
    if not reason or not operator:
        print("mip identity: --reason and --operator must be nonempty", file=out)
        return 2
    if getattr(args, "dry_run", False):
        return _cmd_identity_dry_run(store, args, out, reason=reason, operator=operator)
    # ADR-0024 §6.3 rules the named `--operator` string sufficient authority for identity
    # repair, and `--disposition-ref` is the evidence beside it.  Absent, the repair is the
    # pre-slice-3 one and refuses any profiled household.
    disposition_ref = (getattr(args, "disposition_ref", None) or "").strip() or None
    if args.identity_action == "merge":
        result = store.repair_merge(
            PersonId(args.person_a),
            PersonId(args.person_b),
            reason=reason,
            operator=operator,
            apply=args.apply,
            disposition_ref=disposition_ref,
        )
    else:
        person = PersonId(args.person)
        resolved = _resolve_split_request(store.source_refs_for(person), args, person, out)
        if resolved is None:
            return 2
        refs, household, new_person = resolved
        result = store.repair_split(
            person,
            refs,
            reason=reason,
            operator=operator,
            new_person_id=new_person,
            new_household_id=household,
            apply=args.apply,
            disposition_ref=disposition_ref,
        )
    print(f"identity {result.action}  {'APPLIED' if result.applied else 'DRY RUN'}", file=out)
    if result.refusal:
        print(f"  {result.refusal}", file=out)
        return 2
    if result.idempotent:
        print("  already applied — no changes", file=out)
        return 0
    print(f"  sources      {len(result.moved_sources)}", file=out)
    print(f"  facts        {len(result.moved_fact_ids)}", file=out)
    print(f"  slots        {len(result.moved_slots)}", file=out)
    if result.successor_profile_id:
        if result.superseded_profile_id:
            print(f"  superseded   {result.superseded_profile_id}", file=out)
        print(f"  successor    {result.successor_profile_id}", file=out)
    if result.reprojected_household_ids:
        print(f"  reprojected  {', '.join(result.reprojected_household_ids)}", file=out)
    if result.mixed_provenance_fact_ids:
        print("  mixed provenance (left in place; manual review required)", file=out)
        for fact_id in result.mixed_provenance_fact_ids:
            print(f"               · {fact_id}", file=out)
    if not args.apply:
        print("  no changes — rerun with --apply after reviewing this plan", file=out)
    return 0


def _add_identity_repair_modes(parser: argparse.ArgumentParser) -> None:
    """The three modes of a repair, of which at most one may be asked for at a time.

    Neither flag is the locked plan: it runs inside the ``SERIALIZABLE`` repair transaction
    and takes every lock the apply takes, which is why the plan and the apply may share one
    transaction at all.  ``--dry-run`` is the read-only preview slice 6 adds (ADR-0024 §4),
    and it is mutually exclusive with ``--apply`` because "preview it and then do it" is
    two commands by design — a preview that flowed into an apply would have re-acquired the
    authority it exists to give up.
    """

    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--apply", action="store_true", help="apply the reviewed plan")
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "read-only preview: name the successor profile id, the lineage row, and the "
            "re-projected households, taking no lock and opening no transaction"
        ),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog=PROG, description="Membership Intelligence Program")
    parser.add_argument("--config", default=None, help="path to config.yaml")
    parser.add_argument(
        "--llm-cost",
        choices=("high", "mid", "low"),
        default=None,
        help="select a named LLM-cost profile (overrides MIP_LLM_COST_PROFILE)",
    )
    parser.add_argument(
        "--llm-execution",
        choices=("remote", "local"),
        default=None,
        help="run LLM calls through remote OpenRouter or the local Codex subscription CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    add_activation_parsers(sub)
    add_backtest_parsers(sub)
    add_bootstrap_research_parser(sub)
    add_learning_parsers(sub)
    add_source_chassis_parsers(sub)
    add_outcomes_parser(sub)
    add_resume_parser(sub)
    add_retrieval_parser(sub)

    seed = sub.add_parser("seed", help="seed a person or an exemplar member from a file")
    seed.add_argument("files", nargs="+", help="person.yaml (or .json) seed files")
    seed.add_argument(
        "--kind",
        choices=[k.value for k in SeedKind],
        default=None,
        help="override the file's own kind; --kind member seeds an exemplar, no queue event",
    )
    seed.add_argument("--run", action="store_true", help="run the ladder immediately after seeding")
    seed.set_defaults(func=cmd_seed)

    roster = sub.add_parser(
        "roster", help="inspect and review the bootstrap member roster before import"
    )
    roster_sub = roster.add_subparsers(dest="roster_action", required=True)
    roster_inspect = roster_sub.add_parser(
        "inspect", help="validate the source and print PII-safe aggregate counts"
    )
    roster_inspect.add_argument("file")
    roster_inspect.set_defaults(func=cmd_roster)
    roster_manifest = roster_sub.add_parser(
        "manifest", help="create an inert opaque-ID manifest for human review"
    )
    roster_manifest.add_argument("file")
    roster_manifest.add_argument("--output", required=True)
    roster_manifest.set_defaults(func=cmd_roster)
    roster_verify = roster_sub.add_parser(
        "verify", help="verify a manifest against the exact roster content"
    )
    roster_verify.add_argument("file")
    roster_verify.add_argument("--manifest", required=True)
    roster_verify.set_defaults(func=cmd_roster)
    roster_name_review = roster_sub.add_parser(
        "name-review", help="write the private flagged display-name decision worksheet"
    )
    roster_name_review.add_argument("file")
    roster_name_review.add_argument("--manifest", required=True)
    roster_name_review.add_argument("--output", required=True)
    roster_name_review.set_defaults(func=cmd_roster)
    roster_resolve_names = roster_sub.add_parser(
        "resolve-names", help="apply reviewed display names to a new proposed manifest"
    )
    roster_resolve_names.add_argument("file")
    roster_resolve_names.add_argument("--manifest", required=True)
    roster_resolve_names.add_argument("--review", required=True)
    roster_resolve_names.add_argument("--output", required=True)
    roster_resolve_names.set_defaults(func=cmd_roster)
    roster_approve = roster_sub.add_parser(
        "approve", help="seal a reviewed manifest with named operator evidence"
    )
    roster_approve.add_argument("file")
    roster_approve.add_argument("--manifest", required=True)
    roster_approve.add_argument("--output", required=True)
    roster_approve.add_argument("--operator", required=True)
    roster_approve.add_argument("--decision-ref", required=True)
    roster_approve.add_argument("--effective-date", required=True)
    roster_approve.add_argument("--confirm", required=True)
    roster_approve.set_defaults(func=cmd_roster)
    roster_reconcile = roster_sub.add_parser(
        "reconcile", help="write a private exact-name binding review against the database"
    )
    roster_reconcile.add_argument("file")
    roster_reconcile.add_argument("--manifest", required=True)
    roster_reconcile.add_argument("--output", required=True)
    roster_reconcile.set_defaults(func=cmd_roster)
    roster_resolve = roster_sub.add_parser(
        "resolve", help="embed attended overlap decisions and preserve existing identities"
    )
    roster_resolve.add_argument("file")
    roster_resolve.add_argument("--manifest", required=True)
    roster_resolve.add_argument("--reconciliation", required=True)
    roster_resolve.add_argument("--output", required=True)
    roster_resolve.set_defaults(func=cmd_roster)
    roster_apply = roster_sub.add_parser(
        "apply", help="atomically import an approved manifest through the identity spine"
    )
    roster_apply.add_argument("file")
    roster_apply.add_argument("--manifest", required=True)
    roster_apply.add_argument("--receipt", required=True)
    roster_apply.add_argument("--confirm", required=True)
    roster_apply.set_defaults(func=cmd_roster)
    roster_alias_sync = roster_sub.add_parser(
        "alias-sync",
        help="diff or apply reviewed aliases to already-imported roster people",
        description=(
            "Use a newly name-resolved and approved manifest plus its review to update "
            "already-imported source identities; re-importing the roster is not required."
        ),
    )
    roster_alias_sync.add_argument("--manifest", required=True, help="approved resolved manifest")
    roster_alias_sync.add_argument("--review", required=True, help="matching name-review worksheet")
    alias_mode = roster_alias_sync.add_mutually_exclusive_group(required=True)
    alias_mode.add_argument("--dry-run", dest="apply_aliases", action="store_false")
    alias_mode.add_argument("--apply", dest="apply_aliases", action="store_true")
    roster_alias_sync.set_defaults(func=cmd_roster)

    ingest = sub.add_parser("ingest", help="run one configured public-record area pull")
    ingest.add_argument("--source", choices=("deeds", "parcels-roll"), required=True)
    ingest.add_argument("--window", default=None, help="calendar month as YYYY-MM")
    ingest.add_argument(
        "--vault-only",
        action="store_true",
        help="capture the raw source response to the vault and write no canonical rows",
    )
    ingest.add_argument(
        "--min-consideration",
        type=int,
        default=None,
        help="widen the price floor for this pull only; requires --vault-only",
    )
    ingest.add_argument(
        "--with-parcels",
        action="store_true",
        help="also capture parcel mailing records; requires --vault-only",
    )
    ingest.set_defaults(func=cmd_ingest)

    backfill_addresses = sub.add_parser(
        "backfill-addresses",
        help=(
            "re-parse vaulted deed payloads to fill the street addresses on existing "
            "territorial deed rows (ADR-0029)"
        ),
    )
    backfill_addresses.add_argument(
        "--dry-run", action="store_true", help="report what would be filled and write nothing"
    )
    backfill_addresses.add_argument(
        "--with-parcels",
        action="store_true",
        help="also pull the NYS parcel roll for the rows' parcels to fill the tax-mailing address",
    )
    backfill_addresses.set_defaults(func=cmd_backfill_addresses)

    detect = sub.add_parser("detect", help="run configured pure entry detectors once")
    detect.add_argument("--since", required=True, help="ISO-8601 date or timestamp")
    detect.set_defaults(func=cmd_detect)

    nightly = sub.add_parser("nightly", help="run the standing nightly batch in order")
    nightly.add_argument(
        "--dry-run", action="store_true", help="print the phase plan without executing it"
    )
    nightly.set_defaults(func=cmd_nightly)

    retention = sub.add_parser("retention", help="report Technical §9 retention candidates")
    retention.set_defaults(func=cmd_retention)

    delivery = sub.add_parser("delivery", help="inspect or reconcile durable delivery claims")
    delivery_sub = delivery.add_subparsers(dest="delivery_action", required=True)
    reconcile = delivery_sub.add_parser(
        "reconcile", help="reconcile file claims; defaults to a non-mutating dry-run"
    )
    reconcile.add_argument(
        "--apply", action="store_true", help="finalize complete manifests and unwind partial ones"
    )
    reconcile.set_defaults(func=cmd_delivery_reconcile)
    resolve = delivery_sub.add_parser(
        "resolve", help="settle an uncertain send as delivered or retryable"
    )
    resolve.add_argument(
        "--delivery-key",
        required=True,
        help="the delivery key to resolve (e.g. digest:2026-W32:email)",
    )
    resolve_group = resolve.add_mutually_exclusive_group(required=True)
    resolve_group.add_argument(
        "--sent",
        action="store_true",
        help="mark the send as confirmed delivered by the operator",
    )
    resolve_group.add_argument(
        "--not-sent",
        action="store_true",
        help="mark the send as not delivered, making it retryable on the next run",
    )
    resolve.set_defaults(func=cmd_delivery_resolve)
    test_send = delivery_sub.add_parser(
        "test-send",
        help="send one contentless fixture email over the configured SMTP transport",
    )
    test_send.add_argument(
        "--to",
        default=None,
        help="a configured address to send to; defaults to delivery.email.recipient",
    )
    test_send.set_defaults(func=cmd_delivery_test_send)
    smtp_drill = delivery_sub.add_parser(
        "smtp-drill", help="run the audited TEST ONLY club-mailbox SMTP drill"
    )
    smtp_drill.add_argument("--operator", required=True, help="authenticated operator identity")
    smtp_drill.add_argument(
        "--request-key", required=True, help="stable attended attempt key; reuse never resends"
    )
    smtp_drill.add_argument(
        "--reconcile",
        choices=("accepted", "rejected"),
        default=None,
        help="append attended evidence for an indeterminate prior attempt without sending",
    )
    smtp_drill.add_argument(
        "--message-id", default=None, help="provider message id for accepted reconciliation"
    )
    smtp_drill.add_argument(
        "--failure-type",
        choices=("operator_confirmed_not_accepted", "provider_rejected"),
        default=None,
        help="stable rejection class for rejected reconciliation",
    )
    smtp_drill.add_argument(
        "--evidence-ref",
        default=None,
        help="required external provider/mailbox evidence reference for reconciliation",
    )
    smtp_drill.add_argument(
        "--evidence-checksum",
        default=None,
        help="required lowercase SHA-256 of external reconciliation evidence",
    )
    smtp_drill.add_argument(
        "--takeover",
        action="store_true",
        help="attended evidence-backed takeover of a pending send lease",
    )
    smtp_drill.set_defaults(func=cmd_delivery_smtp_drill)

    vault = sub.add_parser(
        "vault", help="encrypt existing vault artifacts or rotate the Fernet key"
    )
    vault_sub = vault.add_subparsers(dest="vault_action", required=True)
    vault_encrypt = vault_sub.add_parser(
        "encrypt", help="one-shot in-place plaintext vault encryption"
    )
    vault_encrypt.set_defaults(func=cmd_vault)
    vault_rotate = vault_sub.add_parser("rotate", help="re-encrypt all vault files under a new key")
    vault_rotate.add_argument(
        "--new-key-env",
        required=True,
        help="environment variable containing the replacement Fernet key",
    )
    vault_rotate.set_defaults(func=cmd_vault)

    weekly = sub.add_parser("weekly", help="run ladder, digest, thresholds, and R4 rotation")
    weekly.add_argument(
        "--send", action="store_true", help="deliver the digest via email instead of a file"
    )
    weekly.add_argument(
        "--dry-run", action="store_true", help="print the phase plan without executing it"
    )
    weekly.set_defaults(func=cmd_weekly)

    run = sub.add_parser("run", help="walk a household down the configured ladder")
    run.add_argument("household", nargs="?", default=None)
    run.add_argument("--all-queued", action="store_true", help="run every queued household")
    run.add_argument("--restart", action="store_true", help="start a fresh run, ignoring run_state")
    run.add_argument("--verbose", action="store_true", help="log every stage admission decision")
    run.set_defaults(func=cmd_run)

    status = sub.add_parser("status", help="operator health, optionally with folio detail")
    status.add_argument("household", nargs="?", default=None)
    status_group = status.add_mutually_exclusive_group()
    status_group.add_argument("--watch", action="store_true", help="list possible watch matches")
    status_group.add_argument(
        "--entity-report", action="store_true", help="show unblended entity route hit rates"
    )
    status_group.add_argument(
        "--sources", action="store_true", help="show Phase 8.9 durable source and flow status"
    )
    status.set_defaults(func=cmd_status)

    identity = sub.add_parser("identity", help="inspect holds or repair source-record identity")
    identity_sub = identity.add_subparsers(dest="identity_action", required=True)
    identity_holds = identity_sub.add_parser("holds", help="list unresolved identity holds")
    identity_holds.set_defaults(func=cmd_identity)
    identity_name_report = identity_sub.add_parser(
        "name-report",
        help="report stored claims affected by current name matching (read-only; exit 3 on changes)",
    )
    identity_name_report.add_argument(
        "--household", default=None, help="limit the report to one household id"
    )
    identity_name_report.add_argument(
        "--output", default=None, help="write stable JSON to this path instead of stdout"
    )
    identity_name_report.set_defaults(func=cmd_identity_name_report)
    identity_merge = identity_sub.add_parser("merge", help="merge person-b into person-a")
    identity_merge.add_argument("person_a")
    identity_merge.add_argument("person_b")
    identity_merge.add_argument("--reason", required=True)
    identity_merge.add_argument("--operator", required=True)
    _add_identity_repair_modes(identity_merge)
    identity_merge.add_argument(
        "--disposition-ref",
        default=None,
        help="first-party record or written operator disposition the repair rests on; required to move a PersonProfile (ADR-0024), refused if it names only web research",
    )
    identity_merge.set_defaults(func=cmd_identity)
    identity_split = identity_sub.add_parser(
        "split", help="move named source records into a new person"
    )
    identity_split.add_argument("person")
    identity_split.add_argument(
        "--source",
        action="append",
        required=True,
        help="source kind and upstream id, e.g. manual_seed:abc",
    )
    identity_split.add_argument(
        "--household", default=None, help="optional destination household id"
    )
    identity_split.add_argument("--new-person", default=None, help="optional destination person id")
    identity_split.add_argument("--reason", required=True)
    identity_split.add_argument("--operator", required=True)
    _add_identity_repair_modes(identity_split)
    identity_split.add_argument(
        "--disposition-ref",
        default=None,
        help="first-party record or written operator disposition the repair rests on; required to move a PersonProfile (ADR-0024), refused if it names only web research",
    )
    identity_split.set_defaults(func=cmd_identity)
    add_identity_linking_parser(identity_sub)

    add_operational_parsers(sub)

    fastlane = sub.add_parser("fastlane", help="poll incident feeds and push confirmed alerts")
    fastlane_group = fastlane.add_mutually_exclusive_group(required=True)
    fastlane_group.add_argument("--once", action="store_true", help="run one cron-able cycle")
    fastlane_group.add_argument(
        "--loop", action="store_true", help="run the five-minute daemon loop"
    )
    fastlane.set_defaults(func=cmd_fastlane)

    evaluation_worker = sub.add_parser(
        "evaluation-worker", help="execute durable local evaluation jobs from Postgres"
    )
    evaluation_mode = evaluation_worker.add_mutually_exclusive_group(required=True)
    evaluation_mode.add_argument("--once", action="store_true", help="claim at most one job")
    evaluation_mode.add_argument("--loop", action="store_true", help="poll until graceful shutdown")
    evaluation_worker.add_argument("--worker-id", default=None)
    evaluation_worker.add_argument("--poll-seconds", type=float, default=1.0)
    evaluation_worker.set_defaults(func=cmd_evaluation_worker)

    watch_precision = sub.add_parser(
        "watch-precision", help="measure watch matching and routing against the labeled corpus"
    )
    watch_precision.set_defaults(func=cmd_watch_precision)
    feed_certification_status = sub.add_parser(
        "feed-certification-status",
        help="show persisted per-feed certification evidence without network or secrets",
    )
    feed_certification_status.add_argument("--feed-id", required=True)
    feed_certification_status.add_argument("--replay-id", required=True)
    feed_certification_status.set_defaults(func=cmd_feed_certification_status)

    add_education_parser(sub)
    add_affiliation_parser(sub)
    add_reprocess_parser(sub)
    add_monitor_parser(sub)

    dossier = sub.add_parser(
        "dossier", help="re-render from current slots, without re-researching (MVP §5.2)"
    )
    dossier.add_argument("household")
    dossier.add_argument(
        "--send", action="store_true", help="deliver via email instead of writing to file"
    )
    dossier.add_argument(
        "--rescore",
        action="store_true",
        help="recompute and append a fresh score row from current snapshot before rendering",
    )
    dossier.set_defaults(func=cmd_dossier)

    digest = sub.add_parser(
        "digest", help="render a weekly intelligence digest across live households (Functional §7)"
    )
    digest.add_argument(
        "--send", action="store_true", help="deliver via email instead of writing to file"
    )
    digest.set_defaults(func=cmd_digest)

    rereview = sub.add_parser(
        "rereview",
        help="re-verdict a persisted research run under today's gate code (no model call)",
    )
    rereview.add_argument("run_id", help="a run id from `mip status` or a run report")
    rereview.add_argument(
        "--full",
        action="store_true",
        help="also re-run the adversarial reviewer — this costs money (F8.2b applies)",
    )
    rereview.set_defaults(func=cmd_rereview)

    remap = sub.add_parser(
        "remap", help="repair a persisted run under today's slot-faithful mapper ($0)"
    )
    remap.add_argument("run_id", help="a gate-passed run id from `mip status`")
    remap.set_defaults(func=cmd_remap)

    correct = sub.add_parser("correct", help="record an action, dismissal, or claim correction")
    correct.add_argument("render_id")
    correct.add_argument(
        "--disposition", required=True, choices=[item.value for item in Disposition]
    )
    correct.add_argument("--claim", default=None, help="required for corrected dispositions")
    correct.add_argument("--note", default="")
    correct.set_defaults(func=cmd_correct)

    rejections = sub.add_parser("rejections", help="group research/render rejection backlog")
    rejections.add_argument("--since", default=None, help="ISO-8601 date or timestamp")
    rejections.set_defaults(func=cmd_rejections)

    dial = sub.add_parser("dial", help="inspect or set an outcomes dial")
    dial_sub = dial.add_subparsers(dest="dial_action", required=True)
    dial_get = dial_sub.add_parser("get")
    dial_get.add_argument("dial", choices=[item.value for item in DialName])
    dial_get.set_defaults(func=cmd_dial)
    dial_set = dial_sub.add_parser("set")
    dial_set.add_argument("dial", choices=[item.value for item in DialName])
    dial_set.add_argument("value")
    dial_set.add_argument("--reason", required=True)
    dial_set.set_defaults(func=cmd_dial)

    bench = sub.add_parser("bench", help="the step-9 validation harness")
    bench.add_argument(
        "--tier",
        default=None,
        help="run exactly one configured tier (required for isolated comparative arms)",
    )
    bench.set_defaults(func=cmd_bench)

    review_acceptance = sub.add_parser(
        "review-acceptance",
        help="run the six-class reviewer-policy acceptance corpus",
    )
    review_acceptance.add_argument(
        "--profile",
        choices=("high", "mid", "low", "local"),
        required=True,
        help="configured reviewer policy and route to evaluate",
    )
    review_acceptance.add_argument(
        "--dry-run",
        action="store_true",
        help="run deterministic cases only; reviewer-dependent cases are NOT-MEASURED",
    )
    review_acceptance.add_argument(
        "--record",
        default=None,
        help="directory for a complete live receipt; refused for dry-run or partial data",
    )
    review_acceptance.set_defaults(func=cmd_review_acceptance)

    gates = sub.add_parser("gates", help="deterministic gate utilities")
    gates_sub = gates.add_subparsers(dest="gates_action", required=True)
    replay = gates_sub.add_parser(
        "replay",
        help="replay a JSONL narrative corpus through production research assertions",
    )
    replay.add_argument(
        "--corpus",
        required=True,
        help="JSONL corpus with narrative, claims, expect, expected_codes, and provenance",
    )
    replay.set_defaults(func=cmd_gates_replay)

    return parser


def main(argv: Sequence[str] | None = None, out: TextIO | None = None) -> int:
    stream = out or sys.stdout
    args = build_parser().parse_args(list(argv) if argv is not None else None)

    def report_alias(alias: str, target: str) -> None:
        print(f"{PROG}: LLM cost profile {alias!r} resolves to {target!r}", file=stream)

    with (
        use_llm_execution(args.llm_execution),
        use_llm_cost_profile(args.llm_cost, alias_reporter=report_alias),
    ):
        try:
            return int(args.func(args, stream))
        except NotInMVP as exc:
            print(f"{PROG}: {exc}", file=stream)
            return 1
        except MipError as exc:
            print(f"{PROG}: {type(exc).__name__}: {exc}", file=stream)
            return 1
        except (KeyError, ValueError) as exc:
            print(f"{PROG}: {type(exc).__name__}: {exc}", file=stream)
            return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())


__all__ = ["_print_identity_holds", "build_parser", "main"]
