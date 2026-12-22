#!/usr/bin/env -S uv run python
"""Export or verify a portable, content-addressed MIP database vault snapshot."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from mip_store.database_vault import (
    DEFAULT_DESTINATION,
    DatabaseVaultError,
    export_snapshot,
    verify_snapshot,
)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(dest="action", required=True)

    export = actions.add_parser(
        "export",
        help="take one repeatable-read snapshot and publish it atomically",
    )
    export.add_argument("--dsn", required=True, help="PostgreSQL DSN; never written to output")
    export.add_argument(
        "--destination",
        type=Path,
        default=DEFAULT_DESTINATION,
        help=f"snapshot vault root (default: {DEFAULT_DESTINATION})",
    )
    export.add_argument(
        "--label",
        default="database-snapshot",
        help="human-readable suffix, e.g. post-member-research-import",
    )
    export.add_argument(
        "--table",
        action="append",
        default=[],
        help="public table to include; repeat; absent means every public table",
    )
    export.add_argument(
        "--exclude-table",
        action="append",
        default=[],
        help="public table to exclude; repeat",
    )
    export.add_argument(
        "--without-dump",
        action="store_true",
        help="omit the exact-recovery custom pg_dump and write reviewable NDJSON only",
    )
    export.add_argument(
        "--allow-sensitive-columns",
        action="store_true",
        help="allow non-null password/credential-named columns after explicit review",
    )

    verify = actions.add_parser("verify", help="verify hashes, JSON rows, counts, and pg_dump")
    verify.add_argument("snapshot", type=Path)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        if args.action == "verify":
            verification = verify_snapshot(args.snapshot)
            print(f"database vault verified  {verification.snapshot_id}")
            print(f"  path    {verification.path}")
            print(f"  tables  {verification.table_count}")
            print(f"  rows    {verification.row_count}")
            print(f"  bytes   {verification.byte_count}")
            print(f"  dump    {'yes' if verification.has_database_dump else 'no'}")
            return 0
        snapshot_report = export_snapshot(
            dsn=args.dsn,
            destination=args.destination,
            label=args.label,
            include_tables=args.table,
            exclude_tables=args.exclude_table,
            include_dump=not args.without_dump,
            allow_sensitive_columns=args.allow_sensitive_columns,
        )
        state = "reused" if snapshot_report.reused else "written"
        print(f"database vault {state}  {snapshot_report.snapshot_id}")
        print(f"  path    {snapshot_report.path}")
        print(f"  tables  {snapshot_report.table_count}")
        print(f"  rows    {snapshot_report.row_count}")
        print(f"  bytes   {snapshot_report.byte_count}")
        return 0
    except DatabaseVaultError as exc:
        print(f"database vault: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
