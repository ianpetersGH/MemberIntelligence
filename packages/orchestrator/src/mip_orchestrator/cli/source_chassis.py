"""Offline Phase 8.2 source-chassis operator commands."""

from __future__ import annotations

import argparse
import json
import os
from datetime import timedelta
from pathlib import Path
from typing import Any, TextIO

from mip_contracts.config import FirstPartyApplyConfig
from mip_contracts.errors import ConfigError
from mip_contracts.first_party import OriginClass
from mip_contracts.source_chassis import (
    CaptureFormat,
    EvidenceScope,
    MappingProposal,
    mapping_proposal_checksum,
)
from mip_contracts.timeutil import parse_client_datetime

from ..composition import build_foundation
from ..entrypoints import load_entrypoint


def _foundation(args: argparse.Namespace) -> Any:
    return build_foundation(config_path=args.config)


def _capture_service(foundation: Any) -> Any:
    return load_entrypoint("mip_ingest.source_chassis:CaptureService")(
        vault=foundation.vault(), store=foundation.store
    )


def _mapping_file(path: str) -> MappingProposal:
    return MappingProposal.model_validate_json(Path(path).read_text())


def _mapping_approval_store(runtime_store: Any) -> tuple[Any, str]:
    dsn = os.getenv("MIP_MAPPING_APPROVER_PG_DSN")
    if not dsn:
        raise ConfigError("mapping approval requires MIP_MAPPING_APPROVER_PG_DSN")
    store = load_entrypoint("mip_store:open_store")(dsn, migrate=False)
    try:
        runtime_target = runtime_store.mapping_approval_target_identity()
        approval_target = store.mapping_approval_target_identity()
        runtime_posture = runtime_store.mapping_approval_principal_posture()
        approval_posture = store.mapping_approval_principal_posture()
        if runtime_target != approval_target:
            raise ConfigError("runtime and mapping-approval database targets do not match")
        if runtime_posture.principal == approval_posture.principal:
            raise ConfigError("runtime and mapping-approval principals must be distinct")
        if (
            not runtime_posture.runtime_authority_allowed
            or runtime_posture.mapping_authority_allowed
            or runtime_posture.activation_authority_allowed
        ):
            raise ConfigError("MIP_PG_DSN has unsafe mapping/activation authority")
        if (
            not approval_posture.mapping_authority_allowed
            or approval_posture.runtime_authority_allowed
            or approval_posture.activation_authority_allowed
        ):
            raise ConfigError("MIP_MAPPING_APPROVER_PG_DSN has unsafe mixed authority")
        store.require_mapping_approver()
        return store, approval_posture.principal
    except BaseException:
        store.close()
        raise


def cmd_capture(args: argparse.Namespace, out: TextIO) -> int:
    foundation = _foundation(args)
    source = Path(args.file)
    artifact = _capture_service(foundation).capture(
        source.read_bytes(),
        source_id=args.source,
        filename=source.name,
        format_=CaptureFormat(args.format),
        evidence_scope=EvidenceScope(args.scope),
        completeness=args.completeness,
        inner_format=CaptureFormat(args.inner_format) if args.inner_format else None,
    )
    print(
        json.dumps(
            {
                "receipt_id": artifact.receipt_id,
                "artifact_checksum": artifact.artifact_checksum,
                "source_id": artifact.source_id,
                "evidence_scope": artifact.evidence_scope.value,
                "byte_count": artifact.byte_count,
            },
            sort_keys=True,
        ),
        file=out,
    )
    return 0


def cmd_profile(args: argparse.Namespace, out: TextIO) -> int:
    foundation = _foundation(args)
    artifact = foundation.store.captured_artifact(args.receipt)
    if artifact is None:
        raise ValueError("unknown capture receipt")
    profile = _capture_service(foundation).profile(artifact)
    rendered = load_entrypoint("mip_ingest.source_profile:profile_for_presentation")(profile)
    print(json.dumps(rendered, indent=2), file=out)
    return 0


def cmd_source_health(args: argparse.Namespace, out: TextIO) -> int:
    foundation = _foundation(args)
    health = foundation.store.source_health(args.source, EvidenceScope(args.scope))
    print(health.model_dump_json(indent=2), file=out)
    return 0


def cmd_mapping(args: argparse.Namespace, out: TextIO) -> int:
    foundation = _foundation(args)
    store = foundation.store
    if args.mapping_action == "propose":
        artifact = store.captured_artifact(args.receipt)
        if artifact is None:
            raise ValueError("unknown capture receipt")
        profile = _capture_service(foundation).profile(artifact)
        proposal = load_entrypoint("mip_ingest.source_mapping:propose_mapping")(
            profile,
            source_id=artifact.source_id,
            evidence_scope=artifact.evidence_scope,
            version=args.version,
        )
        rendered = proposal.model_dump_json(indent=2) + "\n"
        if args.output:
            output = Path(args.output)
            if output.exists():
                raise ValueError("mapping proposal output already exists")
            output.write_text(rendered)
        else:
            print(rendered, end="", file=out)
        return 0
    if args.mapping_action == "diff":
        diff = load_entrypoint("mip_ingest.source_mapping:diff_mappings")(
            _mapping_file(args.old), _mapping_file(args.new)
        )
        print(diff.model_dump_json(indent=2), file=out)
        return 0
    proposal = _mapping_file(args.mapping)
    if args.mapping_action == "approve":
        computed_checksum = mapping_proposal_checksum(proposal)
        if args.checksum != computed_checksum:
            raise ValueError("approval checksum does not match the edited mapping content")
        stored = store.propose_mapping(
            proposal.model_copy(update={"proposal_checksum": computed_checksum})
        )
        approval_store, principal = _mapping_approval_store(store)
        try:
            approval = load_entrypoint("mip_ingest.source_chassis:approve_mapping")(
                approval_store,
                stored,
                actor=principal,
                decision_ref=args.decision_ref,
                expected_proposal_checksum=args.checksum,
            )
        finally:
            approval_store.close()
        print(approval.model_dump_json(indent=2), file=out)
        return 0
    artifact = store.captured_artifact(args.receipt)
    if artifact is None:
        raise ValueError("unknown capture receipt")
    service = _capture_service(foundation)
    profile = service.profile(artifact)
    lint = load_entrypoint("mip_ingest.source_mapping:lint_mapping")(
        proposal, profile, service.rows(artifact)
    )
    print(lint.model_dump_json(indent=2), file=out)
    return 0 if not lint.quarantine_impact else 2


def cmd_replay(args: argparse.Namespace, out: TextIO) -> int:
    foundation = _foundation(args)
    artifact = foundation.store.captured_artifact(args.receipt)
    if artifact is None:
        raise ValueError("unknown capture receipt")
    receipt = load_entrypoint("mip_ingest.source_chassis:ReplayService")(
        capture=_capture_service(foundation), store=foundation.store
    ).replay(
        artifact,
        mapping=_mapping_file(args.mapping),
        effective_cutoff=parse_client_datetime(args.effective_cutoff),
        watermark=args.watermark,
        overlap=timedelta(seconds=args.overlap_seconds),
        expected_checkpoint_generation=args.expected_checkpoint_generation,
    )
    print(receipt.model_dump_json(indent=2), file=out)
    return 0


def cmd_note_import(args: argparse.Namespace, out: TextIO) -> int:
    """Explicitly materialize an approved staff-note mapping after source replay."""

    foundation = _foundation(args)
    artifact = foundation.store.captured_artifact(args.receipt)
    if artifact is None:
        raise ValueError("unknown capture receipt")
    result = load_entrypoint("mip_ingest.notes:NoteImportService")(
        foundation.store,
        tenant_id=args.tenant,
        namespace=args.namespace,
        chunk_size=args.chunk_size,
    ).import_replay(
        artifact,
        replay_id=args.replay,
        scope=artifact.evidence_scope,
    )
    print(
        json.dumps(
            {
                "receipts": [row.model_dump(mode="json") for row in result.receipts],
                "checkpoint": (
                    None if result.checkpoint is None else result.checkpoint.model_dump(mode="json")
                ),
            },
            indent=2,
            default=str,
        ),
        file=out,
    )
    return 0


def cmd_redact(args: argparse.Namespace, out: TextIO) -> int:
    load_entrypoint("mip_ingest.source_redaction:redact_file")(
        args.input,
        args.output,
        format_=CaptureFormat(args.format),
        key_fields=tuple(args.key_field),
    )
    print(json.dumps({"output": str(Path(args.output).resolve()), "status": "redacted"}), file=out)
    return 0


def _first_party_request(args: argparse.Namespace) -> FirstPartyApplyConfig:
    return FirstPartyApplyConfig(
        replay_id=args.replay,
        binding_id=args.binding,
        origin_class=args.origin_class,
        effective_cutoff=parse_client_datetime(args.effective_cutoff),
    )


def cmd_source_apply(args: argparse.Namespace, out: TextIO) -> int:
    receipt = _foundation(args).first_party_sources().apply(_first_party_request(args))
    print(receipt.model_dump_json(indent=2), file=out)
    return 0


def cmd_source_status(args: argparse.Namespace, out: TextIO) -> int:
    receipt = _foundation(args).first_party_sources().status(_first_party_request(args))
    print(
        json.dumps({"status": "absent"}, sort_keys=True)
        if receipt is None
        else receipt.model_dump_json(indent=2),
        file=out,
    )
    return 0 if receipt is not None else 1


def add_source_chassis_parsers(sub: argparse._SubParsersAction[Any]) -> None:
    source = sub.add_parser("source", help="apply or inspect canonical first-party evidence")
    source_sub = source.add_subparsers(dest="source_action", required=True)
    source_apply = source_sub.add_parser("apply")
    source_apply.add_argument("--replay", required=True)
    source_apply.add_argument("--binding", required=True)
    source_apply.add_argument(
        "--origin-class", required=True, choices=[item.value for item in OriginClass]
    )
    source_apply.add_argument("--effective-cutoff", required=True)
    source_apply.set_defaults(func=cmd_source_apply)

    source_status = source_sub.add_parser("status")
    source_status.add_argument("--replay", required=True)
    source_status.add_argument("--binding", required=True)
    source_status.add_argument(
        "--origin-class", required=True, choices=[item.value for item in OriginClass]
    )
    source_status.add_argument("--effective-cutoff", required=True)
    source_status.set_defaults(func=cmd_source_status)

    capture = sub.add_parser("capture", help="vault an operator-supplied source snapshot")
    capture.add_argument("file")
    capture.add_argument("--source", required=True)
    capture.add_argument("--format", required=True, choices=[item.value for item in CaptureFormat])
    capture.add_argument("--inner-format", choices=["csv", "json", "ndjson"])
    capture.add_argument("--scope", required=True, choices=[item.value for item in EvidenceScope])
    capture.add_argument(
        "--completeness", choices=["complete", "unestablished"], default="unestablished"
    )
    capture.set_defaults(func=cmd_capture)

    profile = sub.add_parser("profile", help="print a PII-safe structural source profile")
    profile.add_argument("receipt")
    profile.set_defaults(func=cmd_profile)

    source_health = sub.add_parser(
        "source-health", help="print durable health for one exact source and evidence scope"
    )
    source_health.add_argument("source")
    source_health.add_argument(
        "--scope", required=True, choices=[item.value for item in EvidenceScope]
    )
    source_health.set_defaults(func=cmd_source_health)

    mapping = sub.add_parser("mapping", help="author, lint, diff, or approve a mapping")
    mapping_sub = mapping.add_subparsers(dest="mapping_action", required=True)
    propose = mapping_sub.add_parser("propose", help="emit an inert mapping skeleton")
    propose.add_argument("receipt")
    propose.add_argument("--version", required=True)
    propose.add_argument("--output")
    propose.set_defaults(func=cmd_mapping)
    lint = mapping_sub.add_parser("lint", help="lint a draft against a captured artifact")
    lint.add_argument("mapping")
    lint.add_argument("--receipt", required=True)
    lint.set_defaults(func=cmd_mapping)
    diff = mapping_sub.add_parser("diff", help="compare two versioned mapping documents")
    diff.add_argument("old")
    diff.add_argument("new")
    diff.set_defaults(func=cmd_mapping)
    approve = mapping_sub.add_parser("approve", help="append a separately audited approval")
    approve.add_argument("mapping")
    approve.add_argument("--checksum", required=True)
    approve.add_argument("--decision-ref", required=True)
    approve.set_defaults(func=cmd_mapping)

    replay = sub.add_parser("replay", help="deterministically replay an approved mapping")
    replay.add_argument("receipt")
    replay.add_argument("--mapping", required=True)
    replay.add_argument("--effective-cutoff", required=True)
    replay.add_argument("--watermark", required=True)
    replay.add_argument("--overlap-seconds", type=int, default=0)
    replay.add_argument("--expected-checkpoint-generation", type=int, default=0)
    replay.set_defaults(func=cmd_replay)

    note_import = sub.add_parser(
        "note-import",
        help="materialize one completed, explicitly mapped staff-note replay",
    )
    note_import.add_argument("receipt", help="capture receipt for the replay artifact")
    note_import.add_argument("--replay", required=True)
    note_import.add_argument("--tenant", required=True)
    note_import.add_argument("--namespace", required=True)
    note_import.add_argument("--chunk-size", type=int, default=100)
    note_import.set_defaults(func=cmd_note_import)

    redact = sub.add_parser("redact", help="create a shape-preserving review fixture")
    redact.add_argument("input")
    redact.add_argument("output")
    redact.add_argument("--format", required=True, choices=["csv", "json", "ndjson"])
    redact.add_argument("--key-field", action="append", required=True)
    redact.set_defaults(func=cmd_redact)


__all__ = [
    "add_source_chassis_parsers",
    "cmd_capture",
    "cmd_mapping",
    "cmd_note_import",
    "cmd_profile",
    "cmd_redact",
    "cmd_replay",
    "cmd_source_health",
]
