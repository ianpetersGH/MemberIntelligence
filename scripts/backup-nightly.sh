#!/usr/bin/env bash
# Complete recovery set for Restic. Secrets arrive only through the protected env file.
set +x
set -euo pipefail
umask 077

fail() { echo "backup-nightly: $1" >&2; exit 1; }
[[ -f ${MIP_BACKUP_ENV_FILE:-} ]] || fail 'missing environment file'
set -a
# shellcheck disable=SC1090
. "$MIP_BACKUP_ENV_FILE" >/dev/null 2>&1
set +a
[[ -n ${MIP_BACKUP_PG_DSN:-} && -n ${MIP_BACKUP_RETRIEVAL_PG_DSN:-} ]] || fail 'both database connections are required'
root=${MIP_BACKUP_DIR:-/srv/mip/backups}
vault=${MIP_BACKUP_VAULT_DIR:-/srv/mip/vault}
out=${MIP_BACKUP_OUT_DIR:-/srv/mip/out}
[[ -d $root && -d $vault && -d $out ]] || fail 'missing backup, vault, or output directory'
exec 9>"$root/.backup.lock"
flock -n 9 || fail 'another backup is running'
stage=$(mktemp -d "$root/.staging-XXXXXXXX")
trap 'rm -rf -- "$stage"' EXIT
trap 'exit 1' HUP INT TERM
# Match backup.sh: explicit libpq connection strings; never trace or log them.
pg_dump --dbname="$MIP_BACKUP_PG_DSN" -Fc -f "$stage/database.dump" 2>/dev/null || fail 'primary dump failed'
pg_dump --dbname="$MIP_BACKUP_RETRIEVAL_PG_DSN" -Fc -f "$stage/retrieval.dump" 2>/dev/null || fail 'retrieval dump failed'
tar -C "$vault" -czf "$stage/vault.tar.gz" . 2>/dev/null || fail 'vault archive failed'
tar -C "$out" -czf "$stage/out.tar.gz" . 2>/dev/null || fail 'output archive failed'
(cd "$stage" && sha256sum database.dump retrieval.dump vault.tar.gz out.tar.gz > SHA256SUMS)
# Same-filesystem directory rename publishes all four artifacts together.
final="$root/backup-$(date -u +%Y%m%dT%H%M%SZ)-${stage##*.staging-}"
mv -T -- "$stage" "$final"
# Seven rolling 24-hour days; never prune staging directories or unrelated files. Match
# only this script's own names, backup-<UTC timestamp>-<8-character mktemp suffix>, so a
# hand-made or renamed backup kept here (backup-pre-cutover, backup-<timestamp>-<suffix>-keep)
# is never swept up.
find "$root" -mindepth 1 -maxdepth 1 -type d \
  -name 'backup-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z-[[:alnum:]][[:alnum:]][[:alnum:]][[:alnum:]][[:alnum:]][[:alnum:]][[:alnum:]][[:alnum:]]' \
  -mmin +10080 -exec rm -rf -- {} +
echo 'backup-nightly: complete recovery set published'
