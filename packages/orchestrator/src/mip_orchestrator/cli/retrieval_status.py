"""Status, GET-only result recovery, and explicit abandonment of lost dispatches."""

from __future__ import annotations

import argparse
import contextlib
import json
from typing import Any, TextIO

from mip_contracts.errors import ConfigError

from ..composition import build_foundation
from ..entrypoints import load_entrypoint
from ..retrieval_promotion import promotions_report
from ..retrieval_replay import build_replay_report
from ..retrieval_status import abandon_call, build_batch_status, reconcile_batch

RETRIEVAL_STORE_ENTRYPOINT = "mip_store.retrieval_postgres:PostgresRetrievalStore"
RECONCILE_TRANSPORT_ENTRYPOINT = "mip_retrieval.providers.parallel:build_reconciliation_transport"


def _open_store() -> Any:
    """Open the dedicated store, converting connection refusal to a ConfigError."""
    try:
        store = load_entrypoint(RETRIEVAL_STORE_ENTRYPOINT).connect()
    except Exception as exc:
        raise ConfigError("dedicated retrieval evaluation store is not configured") from exc
    if store is None:
        raise ConfigError("dedicated retrieval evaluation store is not configured")
    return store


def cmd_retrieval_status(args: argparse.Namespace, out: TextIO) -> int:
    """Print the redacted durable projection of one batch; read-only."""
    store = _open_store()
    try:
        status = build_batch_status(store, args.batch_id)
    finally:
        with contextlib.suppress(Exception):
            store.close()
    print(json.dumps(status.as_dict(), sort_keys=True), file=out)
    return 0


def cmd_retrieval_reconcile(args: argparse.Namespace, out: TextIO) -> int:
    """GET-only reconciliation of uncertain calls with durable provider IDs."""
    transport = load_entrypoint(RECONCILE_TRANSPORT_ENTRYPOINT)()
    if transport is None:
        raise ConfigError("retrieval reconciliation transport is unavailable")
    store = _open_store()
    try:
        from datetime import UTC, datetime

        outcomes = reconcile_batch(
            store,
            args.batch_id,
            transport=transport,
            now=lambda: datetime.now(tz=UTC),
            recover_completed=lambda call, run_id: _recover_completed(args, store, call, run_id),
        )
        status = build_batch_status(store, args.batch_id)
    finally:
        with contextlib.suppress(Exception):
            store.close()
    print(
        json.dumps(
            {
                "batch_id": args.batch_id,
                "outcomes": [vars(outcome) for outcome in outcomes],
                "status": status.as_dict(),
            },
            sort_keys=True,
        ),
        file=out,
    )
    return 0


def cmd_retrieval_replay_report(args: argparse.Namespace, out: TextIO) -> int:
    """Print a deterministic, read-only recovered-evidence report."""
    store = _open_store()
    foundation = build_foundation()
    try:
        # Promotions live in the primary ledger; use its established PII-free
        # aggregate rather than inferring recovery from retrieval call outcomes.
        report = build_replay_report(
            store,
            args.batch_id,
            promotion_report=promotions_report(foundation.store, args.batch_id),
        )
    finally:
        with contextlib.suppress(Exception):
            store.close()
        with contextlib.suppress(Exception):
            foundation.store.close()
    print(json.dumps(report.as_dict(), sort_keys=True), file=out)
    return 0


def add_retrieval_status_parser(actions: Any) -> None:
    status = actions.add_parser(
        "status", help="show the redacted durable projection of one retrieval batch"
    )
    status.add_argument("--batch-id", required=True, help="durable retrieval batch identifier")
    status.set_defaults(func=cmd_retrieval_status)


def add_retrieval_reconcile_parser(actions: Any) -> None:
    reconcile = actions.add_parser(
        "reconcile",
        help="GET-only reconciliation of timed-out or outcome-unknown retrieval calls",
    )
    reconcile.add_argument("--batch-id", required=True, help="durable retrieval batch identifier")
    reconcile.set_defaults(func=cmd_retrieval_reconcile)


def add_retrieval_replay_report_parser(actions: Any) -> None:
    replay = actions.add_parser(
        "replay-report", help="report recovered evidence and irrecoverable gaps"
    )
    replay.add_argument("--batch-id", required=True, help="durable retrieval batch identifier")
    replay.set_defaults(func=cmd_retrieval_replay_report)


__all__ = [
    "add_retrieval_abandon_parser",
    "cmd_retrieval_abandon",
    "add_retrieval_reconcile_parser",
    "add_retrieval_status_parser",
    "add_retrieval_replay_report_parser",
    "cmd_retrieval_reconcile",
    "cmd_retrieval_status",
    "cmd_retrieval_replay_report",
]


def _recover_completed(args: argparse.Namespace, store: Any, call: Any, run_id: str) -> bool:
    """Compose the same dedicated vault and admission boundaries as execution."""
    import os
    from pathlib import Path

    from ..config_io import resolve_config_path
    from ..retrieval_execution import LIFECYCLE_EPOCH, recover_completed_call
    from ..retrieval_plan import retrieval_config_checksum
    from . import retrieval_execute as execution

    config_path = resolve_config_path(args.config)
    if config_path is None:
        raise ConfigError("retrieval reconciliation requires the batch configuration")
    config = load_entrypoint(execution.RETRIEVAL_CONFIG_ENTRYPOINT)(config_path)
    batch = store.batch(call.batch_id)
    if batch is None or retrieval_config_checksum(config) != batch.config_checksum:
        raise ConfigError("retrieval reconciliation configuration does not match its batch")
    root_value = os.environ.get("MIP_RETRIEVAL_VAULT_ROOT", "")
    if not root_value:
        raise ConfigError("dedicated retrieval evaluation vault is not configured")
    root = Path(root_value).resolve(strict=True)
    vault = load_entrypoint(execution.MANIFEST_VAULT_ENTRYPOINT)(root)
    secrets = load_entrypoint(execution.SECRETS_ENTRYPOINT)()
    capabilities = load_entrypoint(execution.PROVIDER_CAPABILITIES_ENTRYPOINT)()

    def factory(capture: Any) -> Any:
        return load_entrypoint(execution.PROVIDER_FACTORY_ENTRYPOINT)(
            capabilities,
            api_key=secrets.parallel_api_key,
            pricing=config.pricing,
            raw_capture=capture,
            poll_interval_seconds=config.limits.poll_interval_seconds,
            call_timeout_seconds=config.limits.call_timeout_seconds,
            max_retry_attempts=config.limits.max_retry_attempts,
        )

    return recover_completed_call(
        call,
        run_id,
        store=store,
        provider_factory=factory,
        raw_sink=load_entrypoint(execution.RETRIEVAL_VAULT_SINK_ENTRYPOINT)(root),
        content_admission=load_entrypoint(execution.RETRIEVAL_ADMISSION_ENTRYPOINT)(
            now=LIFECYCLE_EPOCH
        ),
        vault_store=vault.store,
        admitted_namespace=load_entrypoint(
            "mip_contracts.retrieval_retention:RETRIEVAL_ADMITTED_NAMESPACE"
        ),
        artifact_epoch=load_entrypoint(execution.RETRIEVAL_ARTIFACT_EPOCH_ENTRYPOINT),
    )


def cmd_retrieval_abandon(args: argparse.Namespace, out: TextIO) -> int:
    from datetime import UTC, datetime

    store = _open_store()
    try:
        abandon_call(store, args.call_id, now=lambda: datetime.now(tz=UTC))
    finally:
        with contextlib.suppress(Exception):
            store.close()
    print(
        json.dumps(
            {"call_id": args.call_id, "status": "cancelled", "reason": "missing-provider-run-id"},
            sort_keys=True,
        ),
        file=out,
    )
    return 0


def add_retrieval_abandon_parser(actions: Any) -> None:
    abandon = actions.add_parser(
        "abandon", help="locally cancel one dispatch whose run ID was lost"
    )
    abandon.add_argument("--call-id", required=True, help="single irrecoverable retrieval call")
    abandon.set_defaults(func=cmd_retrieval_abandon)
