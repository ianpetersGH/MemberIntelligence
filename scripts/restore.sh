#!/usr/bin/env bash
# Restore a backup only into a *fresh*, empty database and fresh filesystem roots.
# DSNs are command arguments on purpose: do not export a production DSN into a shell that
# might later run pytest.
set -euo pipefail

usage() {
  echo "usage: $0 --source <backup-directory> --dsn <fresh-postgres-dsn> --vault-dir <new-vault> --out-dir <new-out>" >&2
  exit 2
}

source_dir=""
dsn=""
vault_dir=""
out_dir=""
while [[ $# -gt 0 ]]; do
  case "$1" in
    --source) source_dir=${2:-}; shift 2 ;;
    --dsn) dsn=${2:-}; shift 2 ;;
    --vault-dir) vault_dir=${2:-}; shift 2 ;;
    --out-dir) out_dir=${2:-}; shift 2 ;;
    *) usage ;;
  esac
done
[[ -n "$source_dir" && -n "$dsn" && -n "$vault_dir" && -n "$out_dir" ]] || usage
[[ -f "$source_dir/database.dump" && -f "$source_dir/vault.tar.gz" && -f "$source_dir/out.tar.gz" ]] || {
  echo "restore: source does not contain a complete backup" >&2; exit 1;
}
[[ ! -e "$vault_dir" && ! -e "$out_dir" ]] || {
  echo "restore: vault and out targets must be fresh directories; refusing to overwrite" >&2; exit 1;
}

# A restored dump is an intentional write. Requiring no public tables prevents this script
# from becoming an accidental destructive restore command.
table_count=$(psql "$dsn" --tuples-only --no-align --command \
  "SELECT count(*) FROM pg_tables WHERE schemaname = 'public';")
[[ "$table_count" == "0" ]] || {
  echo "restore: target database is not fresh (public tables exist); refusing to overwrite" >&2; exit 1;
}

mkdir -m 700 "$vault_dir"
mkdir -m 700 "$out_dir"
# Roles are cluster-global and are not included in pg_dump. Every repository-owned group role
# must exist before restoring ACLs; otherwise pg_restore fails partway through on a fresh
# cluster. The supplied fresh-target DSN must therefore be able to create and alter roles.
psql "$dsn" --set=ON_ERROR_STOP=1 --command "
DO \$\$
DECLARE
    managed RECORD;
    parent_role TEXT;
BEGIN
    FOR managed IN
        SELECT * FROM (VALUES
            ('activation_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:activation-operator:v1'),
            ('backtest_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:backtest-operator:v1'),
            ('first_party_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:first-party-writer:v1'),
            ('graph_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:graph-operator:v1'),
            ('learning_operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:learning-operator:v1'),
            ('mapping_approver', TRUE,
             'MIP_MANAGED_ROLE:baseline:mapping-approver:v1'),
            ('operational_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:operational-writer:v1'),
            ('operator', TRUE,
             'MIP_MANAGED_ROLE:baseline:operator:v1'),
            ('phase85_writer', FALSE,
             'MIP_MANAGED_ROLE:baseline:phase85-writer:v1'),
            ('phase88_smtp_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:phase88-smtp-writer:v1'),
            ('phase88_timing_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:phase88-timing-writer:v1'),
            ('phase88_watch_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:phase88-watch-writer:v1'),
            ('render_ro', TRUE,
             'MIP_MANAGED_ROLE:baseline:render-ro:v1'),
            ('research_relationship_writer', TRUE,
             'MIP_MANAGED_ROLE:baseline:research-relationship-writer:v1')
        ) AS roles(role_name, role_inherit, role_comment)
    LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = managed.role_name) THEN
            EXECUTE pg_catalog.format('CREATE ROLE %I NOLOGIN', managed.role_name);
        END IF;

        -- A fresh database can still live in a reused cluster. Normalize every safety
        -- attribute and remove inherited authority before restoring object grants.
        EXECUTE pg_catalog.format(
            'ALTER ROLE %I NOLOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
            'NOREPLICATION NOBYPASSRLS %s',
            managed.role_name,
            CASE WHEN managed.role_inherit THEN 'INHERIT' ELSE 'NOINHERIT' END
        );
        FOR parent_role IN
            SELECT parent.rolname
              FROM pg_catalog.pg_auth_members membership
              JOIN pg_catalog.pg_roles member ON member.oid = membership.member
              JOIN pg_catalog.pg_roles parent ON parent.oid = membership.roleid
             WHERE member.rolname = managed.role_name
        LOOP
            EXECUTE pg_catalog.format(
                'REVOKE %I FROM %I', parent_role, managed.role_name
            );
        END LOOP;
        EXECUTE pg_catalog.format(
            'COMMENT ON ROLE %I IS %L', managed.role_name, managed.role_comment
        );
    END LOOP;
END
\$\$;
"
pg_restore --no-owner --dbname "$dsn" "$source_dir/database.dump"
tar -C "$vault_dir" -xzf "$source_dir/vault.tar.gz"
tar -C "$out_dir" -xzf "$source_dir/out.tar.gz"
printf '%s\n' "restore completed into fresh database and directories"
