#!/usr/bin/env bash
# Backup one MIP deployment. DSNs are command arguments on purpose: do not export a
# production DSN into a shell that might later run pytest.
set -euo pipefail

usage() {
  echo "usage: $0 --dsn <postgres-dsn> --vault-dir <vault> --out-dir <out> --destination <new-directory>" >&2
  exit 2
}

dsn=""
vault_dir=""
out_dir=""
destination=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --dsn) dsn=${2:-}; shift 2 ;;
    --vault-dir) vault_dir=${2:-}; shift 2 ;;
    --out-dir) out_dir=${2:-}; shift 2 ;;
    --destination) destination=${2:-}; shift 2 ;;
    *) usage ;;
  esac
done
[[ -n "$dsn" && -n "$vault_dir" && -n "$out_dir" && -n "$destination" ]] || usage
[[ -d "$vault_dir" ]] || { echo "backup: vault directory does not exist" >&2; exit 1; }
[[ -d "$out_dir" ]] || { echo "backup: out directory does not exist" >&2; exit 1; }
[[ ! -e "$destination" ]] || { echo "backup: destination already exists; refusing to overwrite" >&2; exit 1; }

mkdir -m 700 "$destination"
pg_dump --format=custom --file "$destination/database.dump" "$dsn"
tar -C "$vault_dir" -czf "$destination/vault.tar.gz" .
tar -C "$out_dir" -czf "$destination/out.tar.gz" .
printf '%s\n' "backup written to $destination"
