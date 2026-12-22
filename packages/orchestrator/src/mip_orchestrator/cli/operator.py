"""CLI operator tools: review, correction, identity, vault, delivery, bench, and replay."""

from __future__ import annotations

import argparse
import hashlib
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Literal, TextIO
from uuid import uuid4

from mip_contracts.config import AppConfig, BenchTier
from mip_contracts.enums import Disposition, TaskKind
from mip_contracts.ids import ClaimId, RenderId, RunId
from mip_contracts.outcomes import Correction
from mip_contracts.research import PersistedRejectReason
from mip_contracts.watch import (
    PHASE88_WHITESPACE,
    SmtpDefinitiveRejection,
    SmtpDrillAttempt,
    SmtpDrillResult,
    phase88_nonblank,
    smtp_drill_request_fingerprint,
    validate_smtp_drill_message,
)

from ..bridges import bridge_entrypoint, read_run, reviewer_conflict
from ..composition import Composition, _build_gates, _build_llm, build, build_foundation
from ..config_io import ConfigPaths, load_config, resolve_config_path
from ..entrypoints import load_entrypoint
from ..review_adoption import run_production_research_hold

SMTP_DRILL_SEND_LEASE_SECONDS = 300


def cmd_review_acceptance(args: argparse.Namespace, out: TextIO) -> int:
    """Run the reviewer-policy corpus without mistaking dry-run output for live evidence."""

    if args.dry_run and args.record is not None:
        print(
            "mip review-acceptance: --record requires a live receipt; dry-run is no-data", file=out
        )
        return 2

    config_path = resolve_config_path(args.config)
    config, runtime, _components = load_config(config_path, llm_cost_profile=args.profile)
    policy = next(
        (row for row in config.review.policies if row.task is TaskKind.render_review),
        None,
    )
    reviewer_route = config.routing.chain_for(TaskKind.render_review)
    if policy is None or not reviewer_route:
        print("mip review-acceptance: profile has no render-review policy and route", file=out)
        return 2

    run_acceptance = load_entrypoint("mip_gates.acceptance:run_review_acceptance")
    research_hold_runner = partial(
        run_production_research_hold,
        research_pass_entrypoint=config.watch.research_pass_entrypoint,
    )
    gates_type = load_entrypoint(runtime.gates)
    composition = None
    if args.dry_run:
        dry_config = config.model_copy(
            update={
                "dossier_prose_enabled": False,
                "adversarial_render_review_enabled": False,
            }
        )
        gates = gates_type(None, reviewer_model=reviewer_route[0], config=dry_config)
        result = run_acceptance(
            policy,
            gates,
            None,
            research_hold_runner=research_hold_runner,
        )
    else:
        composition = build(config_path=config_path, llm_cost_profile=args.profile)
        gates = gates_type(
            composition.llm,
            reviewer_model=reviewer_route[0],
            config=composition.config,
        )
        result = run_acceptance(
            policy,
            gates,
            composition.llm,
            research_hold_runner=research_hold_runner,
        )

    try:
        print(f"review acceptance  profile={args.profile}  policy={result.policy_key}", file=out)
        for row in result.cases:
            detail = f" — {row.no_data_reason}" if row.no_data_reason else ""
            print(f"  {row.acceptance_class.value:<23} {row.status}{detail}", file=out)
        print(f"  primary metric          {result.primary_metric}", file=out)
        print(f"  checksum                {result.content_checksum}", file=out)

        if args.record is not None:
            if not result.live_receipt:
                print(
                    "mip review-acceptance: refusing --record because one or more live "
                    "observations are NOT-MEASURED",
                    file=out,
                )
                return 2
            destination = Path(args.record)
            destination.mkdir(parents=True, exist_ok=True)
            receipt = destination / (
                f"review-acceptance-{args.profile}-{result.content_checksum[:12]}.json"
            )
            receipt.write_text(result.model_dump_json(indent=2) + "\n", encoding="utf-8")
            print(f"  receipt                 {receipt}", file=out)
        return 0 if result.deterministic_qualified else 1
    finally:
        if composition is not None:
            close = getattr(composition.store, "close", None)
            if callable(close):
                close()


def cmd_delivery_reconcile(args: argparse.Namespace, out: TextIO) -> int:
    """Reconcile durable delivery claims; inspection is the safe default."""
    foundation = build_foundation(config_path=args.config)
    reconcile = load_entrypoint("mip_delivery.file_channel:reconcile_file_delivery")
    report = reconcile(
        foundation.store,
        output_dir=foundation.paths.out_dir,
        dry_run=not args.apply,
    )
    mode = "applied" if args.apply else "dry-run"
    print(
        f"delivery reconcile ({mode}) finalized={len(report.finalized)} "
        f"unwound={len(report.unwound)} skipped={len(report.skipped)} "
        f"errors={len(report.errors)}",
        file=out,
    )
    for message in (*report.finalized, *report.unwound, *report.skipped, *report.errors):
        print(f"  {message}", file=out)
    return 1 if report.errors else 0


def cmd_delivery_resolve(args: argparse.Namespace, out: TextIO) -> int:
    """Settle an uncertain delivery send by marking it delivered or retryable."""
    foundation = build_foundation(config_path=args.config)
    delivery_key = args.delivery_key
    sent = bool(args.sent)
    try:
        foundation.store.resolve_delivery(
            delivery_key,
            sent=sent,
            note="operator confirmed sent" if sent else "operator marked not sent; retryable",
        )
    except KeyError:
        print(f"delivery resolve: unknown delivery key {delivery_key!r}", file=out)
        return 1
    except ValueError as exc:
        print(f"delivery resolve: {exc}", file=out)
        return 1
    if sent:
        print(f"delivery resolve: {delivery_key} marked delivered (operator confirmed)", file=out)
    else:
        print(f"delivery resolve: {delivery_key} marked retryable (not sent)", file=out)
    return 0


def cmd_delivery_test_send(args: argparse.Namespace, out: TextIO) -> int:
    """Send one contentless fixture message over the configured SMTP transport.

    The operator-attended drill Phase 5 §5.5 asks for before a live incident feed is
    enabled, and the cheapest way to tell a credential problem from a gate problem when a
    digest fails to arrive. It deliberately does not build a composition: a transport check
    must be runnable before the database is up, and it has no render row to advance.

    The destination is not free-form. It defaults to the configured recipient and may only
    be pointed at an address the config already names — the same fail-closed rule the
    channels enforce (F9.7), applied here so the drill cannot become a send path to anyone.
    """
    config, runtime, _ = load_config(args.config)
    email_config = config.delivery.email
    allowed = (email_config.recipient, *config.delivery.alert_recipient_allowlist)
    recipient = args.to or email_config.recipient
    if recipient not in allowed:
        print(
            f"mip delivery test-send: {recipient!r} is not a configured address.\n"
            f"  allowed: {', '.join(sorted(set(allowed)))}\n"
            "  add it to delivery.email.recipient or delivery.alert_recipient_allowlist first",
            file=out,
        )
        return 2

    settings = runtime.stage_settings.get("dossier", {})
    transport = bridge_entrypoint("build_smtp_transport", settings)(email_config)
    build_message = bridge_entrypoint("build_transport_check_message", settings)
    message = build_message(email_config, recipient=recipient)
    print(f"delivery test-send  {email_config.host}:{email_config.port}", file=out)
    print(f"  from         {email_config.from_address}", file=out)
    print(f"  to           {recipient}", file=out)
    transport.send_message(message)
    print(f"  message-id   {message['Message-ID']}", file=out)
    print("  accepted     the SMTP server accepted the message for delivery", file=out)
    print(
        "  note         acceptance is not arrival — confirm the message in the inbox before "
        "calling the drill passed",
        file=out,
    )
    return 0


def cmd_delivery_smtp_drill(args: argparse.Namespace, out: TextIO) -> int:
    """Run or reconcile the audited Phase 8.8 club-mailbox SMTP drill."""
    operator = args.operator.strip(PHASE88_WHITESPACE)
    request_key = args.request_key.strip(PHASE88_WHITESPACE)
    if not operator or not request_key:
        print("delivery smtp-drill: --operator and --request-key must be non-empty", file=out)
        return 2
    foundation = build_foundation(config_path=args.config)
    writer_factory = getattr(foundation, "phase88_writer_store", None)
    drill_store, owns_drill_store = (
        writer_factory("smtp", actor=operator)
        if callable(writer_factory)
        else (foundation.store, False)
    )
    try:
        return _run_delivery_smtp_drill(
            args,
            out,
            foundation=foundation,
            drill_store=drill_store,
            operator=operator,
            request_key=request_key,
        )
    finally:
        if owns_drill_store:
            drill_store.close()
        foundation.store.close()


def _run_delivery_smtp_drill(
    args: argparse.Namespace,
    out: TextIO,
    *,
    foundation: Any,
    drill_store: Any | None = None,
    operator: str,
    request_key: str,
) -> int:
    drill_store = drill_store or foundation.store
    config = foundation.config
    recipients = tuple(dict.fromkeys(config.delivery.alert_recipient_allowlist))
    if len(recipients) != 1 or not phase88_nonblank(recipients[0]):
        print(
            "delivery smtp-drill: requires exactly one configured club alert recipient",
            file=out,
        )
        return 2
    recipient = recipients[0]
    request_key_sha256 = hashlib.sha256(request_key.encode()).hexdigest()
    prior = next(
        (
            pair
            for pair in drill_store.smtp_drill_results()
            if pair[0].request_key_sha256 == request_key_sha256
        ),
        None,
    )
    if args.reconcile is not None:
        if prior is None:
            print("delivery smtp-drill: no durable attempt exists for this request key", file=out)
            return 2
        if prior[1] is not None:
            print(f"delivery smtp-drill: already {prior[1].status}; no mutation", file=out)
            return 0 if prior[1].status == "accepted" else 1
        if prior[0].operator != operator:
            print(
                "delivery smtp-drill: reconciliation operator must own the original attempt",
                file=out,
            )
            return 2
        result = _reconciled_smtp_drill_result(args, prior[0])
        if result is None:
            print("delivery smtp-drill: invalid reconciliation evidence", file=out)
            return 2
        try:
            drill_store.finish_smtp_drill(result)
        except (PermissionError, ValueError) as exc:
            print(
                f"delivery smtp-drill: reconciliation refused ({type(exc).__name__}); "
                "the send lease may still be live or another terminal result may have won",
                file=out,
            )
            return 3
        print(f"delivery smtp-drill: reconciled {result.status}; no message sent", file=out)
        return 0 if result.status == "accepted" else 1
    if prior is not None:
        if prior[1] is None:
            print(
                "delivery smtp-drill: INDETERMINATE prior attempt; refusing automatic resend. "
                "Reconcile attended evidence or use an explicitly new request key.",
                file=out,
            )
            return 3
        print(f"delivery smtp-drill: already {prior[1].status}; no message sent", file=out)
        return 0 if prior[1].status == "accepted" else 1

    attempted_at = datetime.now(tz=UTC)
    drill_id = f"smtp-drill-{request_key_sha256[:24]}"
    settings = foundation.runtime.stage_settings.get("dossier", {})
    build_message = bridge_entrypoint("build_smtp_drill_message", settings)
    message = build_message(
        config.delivery.email,
        recipient=recipient,
        drill_id=drill_id,
        attempted_at=attempted_at,
    )
    try:
        payload_sha256 = validate_smtp_drill_message(
            message,
            from_address=config.delivery.email.from_address,
            recipient=recipient,
            drill_id=drill_id,
            attempted_at=attempted_at,
        )
    except (TypeError, ValueError) as exc:
        print(
            f"delivery smtp-drill: refusing non-canonical message ({type(exc).__name__})", file=out
        )
        return 2
    request_fingerprint = smtp_drill_request_fingerprint(
        request_key_sha256=request_key_sha256,
        operator=operator,
        recipient=recipient,
        payload_sha256=payload_sha256,
    )
    send_claim_token = uuid4().hex
    send_claim_sha256 = hashlib.sha256(send_claim_token.encode()).hexdigest()
    attempt = SmtpDrillAttempt(
        drill_id=drill_id,
        request_key_sha256=request_key_sha256,
        request_fingerprint=request_fingerprint,
        operator=operator,
        recipient=recipient,
        payload_sha256=payload_sha256,
        attempted_at=attempted_at,
        send_claim_sha256=send_claim_sha256,
        send_lease_expires_at=attempted_at + timedelta(seconds=SMTP_DRILL_SEND_LEASE_SECONDS),
    )
    persisted = drill_store.begin_smtp_drill(attempt)
    if persisted != attempt:
        print(
            "delivery smtp-drill: INDETERMINATE concurrent prior attempt; no message sent",
            file=out,
        )
        return 3
    try:
        with drill_store.smtp_drill_send_operation(drill_id, send_claim_token):
            try:
                transport = bridge_entrypoint("build_smtp_transport", settings)(
                    config.delivery.email
                )
            except Exception as exc:
                drill_store.finish_smtp_drill(
                    _sender_smtp_result(
                        drill_id=drill_id,
                        operator=operator,
                        status="rejected",
                        failure_type=type(exc).__name__,
                        evidence_kind="construction-refused",
                    ),
                    send_claim_token=send_claim_token,
                )
                print(f"delivery smtp-drill: rejected ({type(exc).__name__})", file=out)
                return 1
            try:
                transport.send_message(message)
            except SmtpDefinitiveRejection as exc:
                drill_store.finish_smtp_drill(
                    _sender_smtp_result(
                        drill_id=drill_id,
                        operator=operator,
                        status="rejected",
                        failure_type=type(exc).__name__,
                        evidence_kind="definitive-rejection",
                    ),
                    send_claim_token=send_claim_token,
                )
                print(f"delivery smtp-drill: rejected ({type(exc).__name__})", file=out)
                return 1
            except Exception as exc:  # transport may have accepted before failure was visible
                print(
                    f"delivery smtp-drill: INDETERMINATE ({type(exc).__name__}); "
                    "no terminal result and no automatic resend",
                    file=out,
                )
                return 3
            drill_store.finish_smtp_drill(
                _sender_smtp_result(
                    drill_id=drill_id,
                    operator=operator,
                    status="accepted",
                    transport_message_id=message["Message-ID"],
                    payload_sha256=payload_sha256,
                ),
                send_claim_token=send_claim_token,
            )
    except (PermissionError, ValueError) as exc:
        print(
            f"delivery smtp-drill: send operation could not complete ({type(exc).__name__}); "
            "transport acceptance may be indeterminate; no automatic resend",
            file=out,
        )
        return 3
    print(f"delivery smtp-drill: SMTP accepted TEST ONLY message {drill_id}", file=out)
    print("  acceptance is not inbox arrival/read and does not activate a feed", file=out)
    return 0


def _sender_smtp_result(
    *,
    drill_id: str,
    operator: str,
    status: Literal["accepted", "rejected"],
    transport_message_id: str | None = None,
    failure_type: str = "",
    evidence_kind: str = "send-returned-accepted",
    payload_sha256: str = "",
) -> SmtpDrillResult:
    evidence_value = (
        f"accepted:{transport_message_id}:{payload_sha256}"
        if status == "accepted"
        else f"{evidence_kind}:{failure_type}"
    )
    return SmtpDrillResult(
        result_id=f"{drill_id}-{status}",
        drill_id=drill_id,
        status=status,
        completed_at=datetime.now(tz=UTC),
        transport_message_id=transport_message_id,
        failure_type=failure_type,
        completed_by=operator,
        evidence_ref=f"smtp-transport:{evidence_kind}",
        evidence_checksum=hashlib.sha256(evidence_value.encode()).hexdigest(),
        completion_kind="sender",
    )


def _reconciled_smtp_drill_result(
    args: argparse.Namespace, attempt: SmtpDrillAttempt
) -> SmtpDrillResult | None:
    try:
        evidence_ref = (args.evidence_ref or "").strip(PHASE88_WHITESPACE)
        evidence_checksum = (args.evidence_checksum or "").strip(PHASE88_WHITESPACE)
        message_id = (args.message_id or "").strip(PHASE88_WHITESPACE)
        failure_type = (args.failure_type or "").strip(PHASE88_WHITESPACE)
    except (AttributeError, TypeError):
        return None
    if (
        not evidence_ref
        or len(evidence_checksum) != 64
        or any(character not in "0123456789abcdef" for character in evidence_checksum)
    ):
        return None
    try:
        if args.reconcile == "accepted":
            if not message_id or failure_type:
                return None
            return SmtpDrillResult(
                result_id=f"{attempt.drill_id}-reconciled-accepted",
                drill_id=attempt.drill_id,
                status="accepted",
                completed_at=datetime.now(tz=UTC),
                transport_message_id=message_id,
                completed_by=attempt.operator,
                evidence_ref=evidence_ref,
                evidence_checksum=evidence_checksum,
                completion_kind="reconciliation",
                attended_takeover=args.takeover,
            )
        if message_id or failure_type not in {
            "operator_confirmed_not_accepted",
            "provider_rejected",
        }:
            return None
        return SmtpDrillResult(
            result_id=f"{attempt.drill_id}-reconciled-rejected",
            drill_id=attempt.drill_id,
            status="rejected",
            completed_at=datetime.now(tz=UTC),
            failure_type=failure_type,
            completed_by=attempt.operator,
            evidence_ref=evidence_ref,
            evidence_checksum=evidence_checksum,
            completion_kind="reconciliation",
            attended_takeover=args.takeover,
        )
    except (TypeError, ValueError):
        return None


def cmd_vault(args: argparse.Namespace, out: TextIO) -> int:
    """One-shot encrypted-vault migration and simple two-step key rotation."""

    # Vault migration is intentionally independent of the database: an operator must be
    # able to encrypt legacy raw artifacts before starting a runtime configured with the
    # newly separated non-superuser DB login.
    _, runtime, _ = load_config(args.config)
    paths = ConfigPaths.from_runtime(runtime)
    vault = load_entrypoint(runtime.vault)(paths.vault_dir)
    if args.vault_action == "encrypt":
        report = vault.encrypt_existing()
        print(
            f"vault encrypt  encrypted={report.encrypted} already_encrypted={report.already_encrypted}",
            file=out,
        )
        return 0
    report = vault.rotate(new_key_env=args.new_key_env)
    print(f"vault rotate  rotated={report.rotated} new_key_env={args.new_key_env}", file=out)
    return 0


def _print_identity_holds(store: Any, out: TextIO) -> None:
    """The operator's additive identity surface; a hold is visible, never a guess."""
    holds = store.open_identity_holds()
    if holds:
        pairs = ", ".join(f"{hold.existing_person_id}↔{hold.incoming_person_id}" for hold in holds)
        print(f"identity holds  {len(holds)} open — {pairs}", file=out)
        return
    print("identity holds  0 open", file=out)


def _print_uncertain_sends(store: Any, out: TextIO) -> None:
    """The operator's uncertain delivery surface; an uncertain send stays visible until settled."""
    getter = getattr(store, "list_uncertain_deliveries", None)
    sends = getter() if callable(getter) else []
    if sends:
        print(f"uncertain sends  {len(sends)} open", file=out)
        for claim in sends:
            reason = f" ({claim.failure})" if claim.failure else ""
            print(
                f"  {claim.delivery_key}  render_id={claim.render_id}  attempt={claim.attempt}{reason}",
                file=out,
            )
        return
    print("uncertain sends  0 open", file=out)


# --------------------------------------------------------------------------------------
# rereview — re-verdict a persisted run under today's gate code (Phase 2 §3 step 2.10)
# --------------------------------------------------------------------------------------


def cmd_rereview(args: argparse.Namespace, out: TextIO) -> int:
    """Re-run the gate's *code assertions* over a run already in the store.

    Zero model calls by default, and structurally so: the gate is constructed without an
    LLM, which is the same thing as saying it cannot call one. ``--full`` re-runs the
    adversarial reviewer, which costs money and is therefore opt-in — and the reviewer must
    again be a different model from the one that produced the run (F8.2b), checked against
    *this run's* producer rather than only against the config.

    Exit codes are the operator's: ``0`` the run now passes and its claims mapped, ``1``
    the rejection still reproduces, ``2`` the command could not run at all.
    """
    composition = build(config_path=args.config)
    run_id = RunId(args.run_id)
    run = read_run(composition.store, run_id)
    if run is None:
        print(
            f"mip rereview {run_id}: no such research run in this store.\n"
            "  a run id comes from `mip status <household-id>` or from the run report; "
            "without a persisted run there is nothing to re-verdict and nothing is re-run",
            file=out,
        )
        return 2

    gates, refusal = _rereview_gate(composition, run, full=args.full)
    if refusal is not None:
        print(f"mip rereview {run_id}: {refusal}", file=out)
        return 2

    pass_cls = bridge_entrypoint(
        "research_pass", composition.runtime.stage_settings.get("research_deep", {})
    )
    pass_ = pass_cls(
        household=run.household_id,
        store=composition.store,
        llm=composition.llm if args.full else None,
        gates=gates,
        config=composition.config,
    )
    try:
        outcome = pass_.rereview(run_id)
    except ValueError as refused:
        print(f"mip rereview {run_id}: {refused}", file=out)
        return 2

    print(f"run {run_id}  household {run.household_id}", file=out)
    print(f"  was          {outcome.previous_state.value}", file=out)
    for reason in outcome.previous_reasons:
        print(f"               · {PersistedRejectReason.from_value(reason).display()}", file=out)
    reviewer = (
        "adversarial (--full, billable)"
        if outcome.reviewer_called
        else "code assertions only — no model call"
    )
    print(f"  reviewer     {reviewer}", file=out)
    if not outcome.verdict.passed:
        codes = [reason.code for reason in outcome.verdict.reasons]
        print(f"  now          rejected — {', '.join(codes)}", file=out)
        print(
            "  the rejection still reproduces under today's gate; nothing was mapped and "
            "the new verdict is appended beside the original",
            file=out,
        )
        return 1

    report = outcome.report
    print("  now          passed", file=out)
    print(
        f"  claims       {report.claims_mapped}/{report.claims_returned} mapped "
        f"({len(report.quarantined)} quarantined)",
        file=out,
    )
    for slot in report.slots_resolved:
        print(f"  slot         {slot}", file=out)
    print(
        "  the original verdict is retained on the run and the new one appended "
        "(append-only audit)",
        file=out,
    )
    return 0


# --------------------------------------------------------------------------------------
# remap — repair persisted claims under today's slot-faithful mapping rules
# --------------------------------------------------------------------------------------


def cmd_remap(args: argparse.Namespace, out: TextIO) -> int:
    """Repair a gate-passed run without constructing an LLM collaborator."""
    composition = build(config_path=args.config)
    run_id = RunId(args.run_id)
    run = read_run(composition.store, run_id)
    if run is None:
        print(f"mip remap {run_id}: no such research run in this store", file=out)
        return 2
    if run.household_id is None:
        print(f"mip remap {run_id}: R3 hypotheses have no canonical slot surface", file=out)
        return 2

    pass_cls = bridge_entrypoint(
        "research_pass", composition.runtime.stage_settings.get("research_deep", {})
    )
    profile = None
    if run.profile_id is not None:
        if run.person_id is None:
            print(
                f"mip remap {run_id}: profiled run has incomplete profile ownership",
                file=out,
            )
            return 2
        profile = composition.store.profile_for_person(run.household_id, run.person_id)
        if profile is None or profile.profile_id != run.profile_id:
            print(
                f"mip remap {run_id}: profiled run no longer has its owning profile",
                file=out,
            )
            return 2
    pass_ = pass_cls(
        household=run.household_id,
        store=composition.store,
        llm=None,
        gates=None,
        config=composition.config,
        profile=profile,
    )
    try:
        outcome = pass_.remap(run_id)
    except ValueError as refused:
        print(f"mip remap {run_id}: {refused}", file=out)
        return 2

    print(f"run {run_id}  household {run.household_id}", file=out)
    print("  claim                         before                 after", file=out)
    if not outcome.changes:
        print("  unchanged — zero corrections; zero model calls", file=out)
        return 0
    for change in outcome.changes:
        after = change.after or f"quarantine:{change.quarantine_reason or 'unmapped'}"
        print(
            f"  {change.claim_id:<29} {(change.before or '—'):<22} {after}",
            file=out,
        )
    for replacement in outcome.replacements:
        # Issue #280: the one thing remap can do that changes what the dossier asserts is
        # to hand a slot to a different claim. It is never inferred from the table above.
        taken = replacement.taken_by_claim_id or "nothing (slot returned to UNKNOWN)"
        print(
            f"  slot replaced  {replacement.slot}: {replacement.vacated_claim_id} → {taken}",
            file=out,
        )
    for record in outcome.remap_records:
        target = record.to_slot or "unmapped"
        print(
            f"  remap audit    {record.remap_id}  {record.basis.value}: "
            f"{record.from_disposition} → {target}",
            file=out,
        )
    print(
        f"  corrections  {outcome.corrections}; slot replacements "
        f"{len(outcome.replacements)}; mapped {outcome.report.claims_mapped}/"
        f"{outcome.report.claims_returned}; zero model calls",
        file=out,
    )
    return 0


def _rereview_gate(composition: Composition, run: Any, *, full: bool) -> tuple[Any, str | None]:
    """The gate ``rereview`` runs the run past, and why it might refuse to build one.

    Default: a gate with **no** LLM. ``gates`` performs code validation only in that
    configuration and says so on the verdict — the zero-spend promise is a construction
    argument, not a flag some later branch could forget to honour.
    """
    gates_cls = load_entrypoint(composition.runtime.gates)
    if not full:
        return (
            _build_gates(gates_cls, None, composition.config, adoption_store=composition.store),
            None,
        )
    if not composition.components.get("llm"):
        if composition.config_path is None:
            config_source = "no config file (built-in defaults are active)"
        else:
            config_source = f"{composition.config_path}"
        return None, (
            "--full re-runs the adversarial reviewer, and the loaded config source "
            f"{config_source} has no `llm:` config block, so there is no reviewer to reach. "
            "Re-run without --full for the code assertions, which is what the gates fix "
            "changed anyway"
        )
    conflict = reviewer_conflict(run, composition.config)
    if conflict is not None:
        return None, f"--full refused: {conflict}"
    return (
        _build_gates(
            gates_cls,
            composition.llm,
            composition.config,
            adoption_store=composition.store,
        ),
        None,
    )


def cmd_bench(args: argparse.Namespace, out: TextIO) -> int:
    guard = build_foundation(config_path=args.config)
    try:
        bench_config = guard.config.bench
        selected_tier = getattr(args, "tier", None)
        if not bench_config.roster or not bench_config.tiers:
            print(
                "mip bench: bench.roster and bench.tiers must be configured; "
                "the live operator roster is intentionally not checked into the repository",
                file=out,
            )
            return 2
        if selected_tier is not None and not any(
            tier.name == selected_tier for tier in bench_config.tiers
        ):
            print(
                f"mip bench: unknown tier {selected_tier!r}; choose from "
                f"{[tier.name for tier in bench_config.tiers]}",
                file=out,
            )
            return 2
    finally:
        close = getattr(guard.store, "close", None)
        if close is not None:
            close()

    composition = build(config_path=args.config)
    bench_config = composition.config.bench
    if selected_tier is not None:
        tiers = [tier for tier in bench_config.tiers if tier.name == selected_tier]
        if not tiers:
            print(
                f"mip bench: unknown tier {selected_tier!r}; choose from "
                f"{[tier.name for tier in bench_config.tiers]}",
                file=out,
            )
            return 2
        bench_config = bench_config.model_copy(update={"tiers": tiers})

    harness = load_entrypoint(composition.runtime.bench_harness)
    runner = load_entrypoint(composition.runtime.bench_runner)
    gates_cls = load_entrypoint(composition.runtime.gates)
    profile_wrong_person = load_entrypoint("mip_gates.bench:wrong_person_for_profile")

    tier_contexts: dict[str, tuple[AppConfig, Any, Any]] = {}
    for tier in bench_config.tiers:
        tier_config = _bench_tier_config(composition.config, tier)
        tier_llm = _bench_tier_llm(composition, tier)
        tier_contexts[tier.name] = (
            tier_config,
            tier_llm,
            _build_gates(
                gates_cls,
                tier_llm,
                tier_config,
                adoption_store=composition.store,
            ),
        )

    def run_case(household: Any, tier: BenchTier) -> Any:
        tier_config, tier_llm, gates = tier_contexts[tier.name]
        return runner(
            household_id=household.household_id,
            config=tier_config,
            store=composition.store,
            llm=tier_llm,
            gates=gates,
            ttl_window="current",
            wrong_person_checker=lambda _profile, run: profile_wrong_person(household, run),
        )

    report = harness(config=bench_config, run_case=run_case)
    today = datetime.now(tz=UTC).date()
    composition.paths.out_dir.mkdir(parents=True, exist_ok=True)
    suffix = f"-{selected_tier}" if selected_tier else ""
    path = composition.paths.out_dir / f"bench-{today.isoformat()}{suffix}.md"
    path.write_text(report.to_markdown(run_date=today))
    print(f"bench report  {path}", file=out)
    print(
        f"  spend       ${report.spent} / ${report.ceiling}; "
        f"runs {len(report.results) - len(report.skipped)}; held {len(report.skipped)}",
        file=out,
    )
    return 0


def cmd_gates_replay(args: argparse.Namespace, out: TextIO) -> int:
    """Replay a narrative corpus through today's production gate assertions, at $0."""
    replay = load_entrypoint("mip_gates.replay:replay_corpus")
    format_report = load_entrypoint("mip_gates.replay:format_replay_report")
    try:
        report = replay(args.corpus)
    except (OSError, ValueError) as exc:
        print(f"mip gates replay: {exc}", file=out)
        return 2
    print(format_report(report), file=out)
    return 1 if report.divergences else 0


def _bench_tier_config(config: AppConfig, tier: BenchTier) -> AppConfig:
    """Replace only R2's chain; the rest of production config remains byte-for-byte data."""
    payload = config.model_dump(mode="json")
    replaced = False
    for entry in payload["routing"]["entries"]:
        if entry["task"] == TaskKind.research_r2.value:
            entry["chain"] = [str(model) for model in tier.chain]
            replaced = True
            break
    if not replaced:
        raise ValueError("bench needs a production routing entry for research_r2")
    return AppConfig.model_validate(payload)


def _bench_tier_llm(composition: Composition, tier: BenchTier) -> Any:
    """Build the service from the same tier route the connector receives.

    App routing and the LLM component intentionally validate independently. Replacing only
    the former makes a real ``mip bench --tier`` fail whenever the selected arm differs
    from the active cost profile, even though fixture runners that ignore the LLM appear
    healthy.
    """
    components = deepcopy(composition.components)
    block = components.get("llm")
    if not isinstance(block, dict):
        return composition.llm
    routing = block.get("routing")
    if not isinstance(routing, list):
        raise ValueError("bench needs an llm.routing list")
    replaced = False
    for entry in routing:
        if isinstance(entry, dict) and entry.get("task") == TaskKind.research_r2.value:
            entry["chain"] = [str(model) for model in tier.chain]
            replaced = True
            break
    if not replaced:
        raise ValueError("bench needs an LLM routing entry for research_r2")
    return _build_llm(composition.runtime, components, composition.store)


# --------------------------------------------------------------------------------------
# outcomes (Phase 4.6)
# --------------------------------------------------------------------------------------


def cmd_correct(args: argparse.Namespace, out: TextIO) -> int:
    composition = build(config_path=args.config)
    correction = Correction(
        render_id=RenderId(args.render_id),
        disposition=Disposition(args.disposition),
        claim_ref=ClaimId(args.claim) if args.claim else None,
        note=args.note or "",
    )
    load_entrypoint("mip_outcomes:apply_correction")(correction, store=composition.store)
    print(f"{correction.disposition.value}  {correction.render_id}", file=out)
    return 0


def cmd_rejections(args: argparse.Namespace, out: TextIO) -> int:
    composition = build(config_path=args.config)
    since = None
    if args.since:
        since = datetime.fromisoformat(args.since.replace("Z", "+00:00"))
        if since.tzinfo is None:
            since = since.replace(tzinfo=UTC)
    groups = load_entrypoint("mip_outcomes:rejection_report")(store=composition.store, since=since)
    if not groups:
        print("no rejections", file=out)
        return 0
    for group in groups:
        print(f"{group.reason}  {group.count}", file=out)
        for ref in group.refs:
            print(f"  {ref}", file=out)
    return 0


def _dial_value(raw: str) -> float | bool:
    if raw.lower() in {"true", "false"}:
        return raw.lower() == "true"
    return float(raw)


def cmd_dial(args: argparse.Namespace, out: TextIO) -> int:
    # Dial reads/writes durable policy only; loading a full composition would eagerly
    # construct the configured LLM and make this store-only command require credentials.
    foundation = build_foundation(config_path=args.config)
    if args.dial_action == "set":
        foundation.store.set(args.dial, _dial_value(args.value), args.reason)
    row = foundation.store.get(args.dial)
    if row is None:
        print(f"{args.dial}  unset", file=out)
        return 1
    print(f"{row.dial}  {row.value}  {row.reason}  {row.set_at.isoformat()}", file=out)
    return 0
